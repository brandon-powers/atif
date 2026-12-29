# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Format detection, timestamp normalization, and stream parsing for OpenCode exports and logs."""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from atif.adapters._common._helpers import (
    is_opencode_export_shape,
    is_opencode_v1_message,
    is_opencode_v2_message,
    normalize_timestamp,
    parse_json_or_jsonl,
)
from atif.errors import UnsupportedFormatError

_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_STREAM_MSG = (
    "OpenCode SQLite database detected; pass '--session <id>' or use "
    "'atif sync --from opencode --in <path>' instead of converting the .db file directly."
)

# `opencode run --format json` NDJSON event types (packages/cli/src/run/noninteractive.ts).
RUN_JSON_EVENT_TYPES = frozenset(
    {
        "step_start",
        "step_finish",
        "tool_use",
        "text",
        "reasoning",
        "error",
        "retry",
        "background_wait",
    }
)
RUN_JSON_PART_TYPES = frozenset({"step-start", "step-finish", "tool", "text", "reasoning"})

_TRUNCATED_EXPORT_START_RE = re.compile(r'^\{\s*"info"\s*:\s*\{')
_TRUNCATED_EXPORT_MESSAGES_RE = re.compile(r'^\{\s*"messages"\s*:\s*\[')
_TRUNCATED_SES_ID_RE = re.compile(r'"id"\s*:\s*"ses_[A-Za-z0-9_-]+"')
_TRUNCATED_MSG_ID_RE = re.compile(r'"id"\s*:\s*"msg_[A-Za-z0-9_-]+"')
_TRUNCATED_EXCLUDED_MARKERS = (
    '"schema_version"',
    '"trajectory_format"',
    '"cost_status"',
    '"resourceSpans"',
    '"resource_spans"',
    '"resourceLogs"',
    '"resource_logs"',
    '"parentUuid"',
    '"logicalParentUuid"',
    '"record_type"',
    '"step_index"',
)


@dataclass
class OpenCodeSessionPayload:
    """Normalized OpenCode session payload shared by export streams and SQLite store."""

    schema_version: str  # "v2" | "v1" | "run-json"
    info: dict[str, Any]
    messages: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    vcs: dict[str, Any] | None = None


def decode_raw_text(raw: str | bytes | bytearray) -> str:
    """Decode bytes/str input and strip any leading UTF-8 BOM (even after whitespace)."""
    text = (
        raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    )
    stripped = text.lstrip()
    return stripped.lstrip("\ufeff") if stripped.startswith("\ufeff") else text


def normalize_opencode_timestamp(value: Any) -> str:
    """Normalize OpenCode epoch-ms ints/floats or ISO strings into RFC 3339 UTC ``Z``."""
    if value is None or isinstance(value, bool) or (isinstance(value, (int, float)) and value <= 0):
        return ""
    return normalize_timestamp(value, fallback="")


def _is_excluded_object(obj: Mapping[str, Any]) -> bool:
    """Reject ATIF, OTLP, Claude Code, Codex, Cursor, and Antigravity objects."""
    if (
        "schema_version" in obj
        or "trajectory_format" in obj
        or "cost_status" in obj
        or isinstance(obj.get("steps"), list)
    ):
        return True
    tp = obj.get("type")
    if tp in ("meta", "event", "header", "footer") and any(
        k in obj for k in ("event", "meta", "trajectory")
    ):
        return True
    if any(
        k in obj
        for k in (
            "resourceSpans",
            "resource_spans",
            "resourceLogs",
            "resource_logs",
            "parentUuid",
            "logicalParentUuid",
        )
    ):
        return True
    if isinstance(obj.get("payload"), Mapping) or obj.get("record_type") == "state":
        return True
    if isinstance(obj.get("session"), Mapping) and isinstance(obj.get("items"), list):
        return True
    if tp == "session" and str(obj.get("agent") or "").lower() == "cursor":
        return True
    if isinstance(obj.get("step_index"), int) and not isinstance(obj.get("step_index"), bool):
        return True
    return isinstance(obj.get("message"), Mapping) and tp in (
        "user",
        "assistant",
        "system",
        "summary",
        "progress",
    )


def _looks_like_export_object(obj: Mapping[str, Any]) -> bool:
    return not _is_excluded_object(obj) and is_opencode_export_shape(obj)


def _has_run_json_timestamp(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        return False
    return not isinstance(val, str) or bool(val.strip())


def _looks_like_run_json_line(obj: Mapping[str, Any]) -> bool:
    if _is_excluded_object(obj):
        return False
    otype, sid = obj.get("type"), obj.get("sessionID")
    if not isinstance(otype, str) or otype not in RUN_JSON_EVENT_TYPES:
        return False
    if (
        not isinstance(sid, str)
        or not sid.strip()
        or not _has_run_json_timestamp(obj.get("timestamp"))
    ):
        return False
    if otype in ("step_start", "step_finish", "tool_use", "text", "reasoning"):
        part = obj.get("part")
        return (
            isinstance(part, Mapping)
            and part.get("type") in RUN_JSON_PART_TYPES
            and ("messageID" in part or "sessionID" in part)
        )
    if otype == "error":
        return isinstance(obj.get("error"), Mapping)
    if otype == "retry":
        return "messageID" in obj and "attempt" in obj
    return otype == "background_wait" and isinstance(obj.get("jobs"), list)


def _looks_like_future_run_json_line(obj: Mapping[str, Any]) -> bool:
    """Tolerate unknown future ``run --format json`` event types alongside known lines."""
    return (
        isinstance(obj.get("type"), str)
        and bool(obj["type"].strip())
        and isinstance(obj.get("sessionID"), str)
        and bool(obj["sessionID"].strip())
        and _has_run_json_timestamp(obj.get("timestamp"))
    )


def _looks_like_truncated_export_prefix(text: str) -> bool:
    """Lightweight prefix sniff for >64 KB single-JSON exports truncated by detection sampling."""
    head = text[:8192]
    if any(m in head for m in _TRUNCATED_EXCLUDED_MARKERS):
        return False
    if _TRUNCATED_EXPORT_START_RE.match(head):
        return bool(_TRUNCATED_SES_ID_RE.search(head)) or (
            '"time"' in head
            and '"created"' in head
            and any(k in head for k in ('"projectID"', '"location"', '"directory"'))
        )
    if _TRUNCATED_EXPORT_MESSAGES_RE.match(head):
        return bool(
            _TRUNCATED_SES_ID_RE.search(head)
            or (_TRUNCATED_MSG_ID_RE.search(head) and '"parts"' in head and '"info"' in head)
            or (
                _TRUNCATED_MSG_ID_RE.search(head)
                and '"time"' in head
                and '"created"' in head
                and '"providerID"' in head
            )
        )
    return False


def _reject_nonfinite_const(constant: str) -> Any:
    raise ValueError(f"Non-standard JSON constant: {constant}")


def looks_like_opencode(raw: str | bytes | bytearray, *, filename: str | None = None) -> bool:
    """Return ``True`` if ``raw`` matches an OpenCode export JSON or ``run --format json`` log."""
    del filename
    text = decode_raw_text(raw).strip()
    if not text:
        return False

    if (text.startswith("{") and text.endswith("}")) or (
        text.startswith("[") and text.endswith("]")
    ):
        try:
            whole = json.loads(text, parse_constant=_reject_nonfinite_const)
            if isinstance(whole, Mapping):
                return _looks_like_export_object(whole) or _looks_like_run_json_line(whole)
            if isinstance(whole, list) and whole:
                return all(
                    isinstance(el, Mapping) and _looks_like_export_object(el) for el in whole
                )
            return False
        except json.JSONDecodeError:
            pass
        except (ValueError, RecursionError):
            return False
    elif text.startswith("{") and "\n" not in text and not text.endswith("}"):
        return _looks_like_truncated_export_prefix(text)

    pos, n, checked, saw_match = 0, len(text), 0, False
    while pos < n and checked < 16:
        nl = text.find("\n", pos)
        is_last = nl == -1
        item = text[pos : n if is_last else nl].strip()
        pos = n if is_last else nl + 1
        if not item:
            continue
        checked += 1
        try:
            obj = json.loads(item, parse_constant=_reject_nonfinite_const)
        except json.JSONDecodeError:
            if checked == 1:
                return _looks_like_truncated_export_prefix(text)
            # Detection slices inputs to 64 KiB, which can cut the final NDJSON line mid-JSON.
            return saw_match and is_last
        except (ValueError, RecursionError):
            return False
        if not isinstance(obj, Mapping) or _is_excluded_object(obj):
            return False
        if _looks_like_export_object(obj) or _looks_like_run_json_line(obj):
            saw_match = True
            continue
        if _looks_like_future_run_json_line(obj):
            continue
        return False
    return saw_match


def _classify_export_schema(info: Mapping[str, Any], messages: Sequence[Any]) -> str:
    for msg in messages:
        if is_opencode_v1_message(msg):
            return "v1"
        if is_opencode_v2_message(msg):
            return "v2"
    if isinstance(info.get("location"), Mapping) or "fork" in info or "outcome" in info:
        return "v2"
    return "v1" if "directory" in info and "location" not in info else "v2"


def _run_session_id(obj: Mapping[str, Any]) -> str:
    raw = str(obj.get("sessionID") or "").strip()
    if not raw and isinstance(obj.get("part"), Mapping):
        raw = str(obj["part"].get("sessionID") or "").strip()
    return raw


def parse_opencode_stream(
    raw: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
    *,
    session_id_hint: str = "",
) -> list[OpenCodeSessionPayload]:
    """Parse an OpenCode export JSON, export JSONL, or ``run --format json`` NDJSON stream."""
    del session_id_hint
    if isinstance(raw, (bytes, bytearray)) and bytes(raw[:16]) == _SQLITE_MAGIC:
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)
    doc, lines, _ = parse_json_or_jsonl(raw)
    if doc is not None:
        lines = [doc]
    if not lines:
        return []

    exports: list[OpenCodeSessionPayload] = []
    grouped_run: dict[str, list[dict[str, Any]]] = {}

    for item in lines:
        if _looks_like_export_object(item):
            info = dict(item.get("info") or {})
            messages = [dict(m) for m in (item.get("messages") or []) if isinstance(m, Mapping)]
            exports.append(
                OpenCodeSessionPayload(_classify_export_schema(info, messages), info, messages)
            )
        elif _looks_like_run_json_line(item):
            grouped_run.setdefault(_run_session_id(item), []).append(item)

    return exports + [
        OpenCodeSessionPayload("run-json", {"id": sid}, events=evs)
        for sid, evs in grouped_run.items()
    ]


def _parse_json_line_dict(raw_line: bytes, *, strip_bom: bool = False) -> dict[str, Any] | None:
    text = raw_line.decode("utf-8", errors="replace")
    stripped = text.strip()
    if strip_bom and stripped.startswith("\ufeff"):
        stripped = stripped.lstrip("\ufeff").strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _iter_json_lines(stream: Any) -> Any:
    for line in stream:
        if line.strip() and (obj := _parse_json_line_dict(line)) is not None:
            yield obj


def iter_opencode_stream_payloads(stream: Any, *, session_id_hint: str = "") -> tuple[bool, Any]:
    """Stream ``stream`` line-by-line, returning ``(multi_session, payloads_or_raw_bytes)``.

    Returns ``(False, raw_bytes)`` when the first non-empty line is not a single-line JSON object
    (e.g. pretty-printed JSON or an array) so the caller can fall back to buffered parsing.
    """
    first_line = b""
    while chunk := stream.readline():
        if chunk.strip():
            first_line = chunk
            break
    if not first_line:
        return False, iter(())
    if first_line.startswith(_SQLITE_MAGIC):
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)

    first_obj = _parse_json_line_dict(first_line, strip_bom=True)
    if first_obj is None:
        return False, first_line + stream.read()

    if _looks_like_export_object(first_obj):
        # 1-record lookahead determines multi_session without buffering every export in memory.
        second_export: dict[str, Any] | None = None
        grouped_tail: dict[str, list[dict[str, Any]]] = {}
        for obj in _iter_json_lines(stream):
            if _looks_like_export_object(obj):
                second_export = obj
                break
            if _looks_like_run_json_line(obj):
                grouped_tail.setdefault(_run_session_id(obj), []).append(obj)

        def _yield_exports() -> Any:
            yield from parse_opencode_stream(first_obj, session_id_hint=session_id_hint)
            if second_export is not None:
                yield from parse_opencode_stream(second_export, session_id_hint=session_id_hint)
                for obj in _iter_json_lines(stream):
                    if _looks_like_export_object(obj):
                        yield from parse_opencode_stream(obj, session_id_hint=session_id_hint)
                    elif _looks_like_run_json_line(obj):
                        grouped_tail.setdefault(_run_session_id(obj), []).append(obj)
            for key in list(grouped_tail):
                yield from parse_opencode_stream(
                    grouped_tail.pop(key), session_id_hint=session_id_hint
                )

        return (second_export is not None or bool(grouped_tail)), _yield_exports()

    trailing_exports: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for obj in itertools.chain((first_obj,), _iter_json_lines(stream)):
        if _looks_like_export_object(obj):
            trailing_exports.append(obj)
        elif _looks_like_run_json_line(obj):
            grouped.setdefault(_run_session_id(obj), []).append(obj)

    def _yield_groups() -> Any:
        for exp in trailing_exports:
            yield from parse_opencode_stream(exp, session_id_hint=session_id_hint)
        for key in list(grouped):
            yield from parse_opencode_stream(grouped.pop(key), session_id_hint=session_id_hint)

    return ((len(trailing_exports) + len(grouped)) > 1), _yield_groups()


__all__ = [
    "RUN_JSON_EVENT_TYPES",
    "RUN_JSON_PART_TYPES",
    "OpenCodeSessionPayload",
    "decode_raw_text",
    "iter_opencode_stream_payloads",
    "looks_like_opencode",
    "normalize_opencode_timestamp",
    "parse_opencode_stream",
]
