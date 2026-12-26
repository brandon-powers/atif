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

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from atif.adapters._common._helpers import fallback_id, normalize_timestamp, parse_json_or_jsonl
from atif.errors import UnsupportedFormatError

_SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_STREAM_MSG = (
    "OpenCode SQLite database detected; pass '--session <id>' or use "
    "'atif sync --from opencode --in <path>' instead of converting the .db file directly."
)

# V2 `SessionMessage.Info` `type` discriminators (packages/schema/src/session-message.ts).
V2_MESSAGE_TYPES = frozenset(
    {
        "user",
        "assistant",
        "synthetic",
        "system",
        "skill",
        "shell",
        "compaction",
        "idle",
        "agent-switched",
        "model-switched",
        "location-switched",
    }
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

_V2_CONTROL_REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "idle": ("outcome", "error"),
    "agent-switched": ("agent",),
    "model-switched": ("model",),
    "location-switched": ("location",),
}
_TRUNCATED_EXPORT_START_RE = re.compile(r'^\{\s*"info"\s*:\s*\{')
_TRUNCATED_SES_ID_RE = re.compile(r'"id"\s*:\s*"ses_[A-Za-z0-9_-]+"')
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
    """Decode bytes/str input and strip any leading UTF-8 BOM."""
    text = (
        raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    )
    return text.lstrip("\ufeff")


def normalize_opencode_timestamp(value: Any) -> str:
    """Normalize OpenCode epoch-ms ints/floats or ISO strings into RFC 3339 UTC ``Z``."""
    if value is None or isinstance(value, bool) or (isinstance(value, (int, float)) and value <= 0):
        return ""
    return normalize_timestamp(value, fallback="")


def _is_excluded_object(obj: Mapping[str, Any]) -> bool:
    """Reject ATIF, OTLP, Claude Code, Codex, Cursor, and Antigravity objects."""
    if "schema_version" in obj or isinstance(obj.get("steps"), list):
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


def _is_opencode_v1_message(msg: Any) -> bool:
    if not isinstance(msg, Mapping):
        return False
    info, parts = msg.get("info"), msg.get("parts")
    if not isinstance(info, Mapping) or not isinstance(parts, list):
        return False
    if info.get("role") not in ("user", "assistant"):
        return False
    if any(k in info for k in ("sessionID", "modelID", "providerID")):
        return True
    msg_id = str(info.get("id") or "")
    return msg_id.startswith("msg_") and len(msg_id) > 4


def _is_opencode_v2_message(msg: Any) -> bool:
    if not isinstance(msg, Mapping):
        return False
    mtype = msg.get("type")
    if not isinstance(mtype, str) or mtype not in V2_MESSAGE_TYPES:
        return False
    msg_id = str(msg.get("id") or "")
    time_obj = msg.get("time")
    has_oc_time = isinstance(time_obj, Mapping) and bool(
        normalize_opencode_timestamp(time_obj.get("created"))
    )
    if msg_id.startswith("msg_") and len(msg_id) > 4 and has_oc_time:
        return True
    if (
        mtype == "assistant"
        and isinstance(msg.get("model"), Mapping)
        and "providerID" in msg["model"]
        and isinstance(msg.get("content"), list)
    ):
        return True
    req_keys = _V2_CONTROL_REQUIRED_KEYS.get(mtype)
    return bool(req_keys and has_oc_time and any(k in msg for k in req_keys))


def _looks_like_export_object(obj: Mapping[str, Any]) -> bool:
    if _is_excluded_object(obj):
        return False
    info, messages = obj.get("info"), obj.get("messages")
    if not isinstance(info, Mapping) or not isinstance(messages, list):
        return False
    sid = str(info.get("id") or "")
    has_ses_id = sid.startswith("ses_") and len(sid) > 4
    time_obj = info.get("time")
    has_info_shape = (
        ("projectID" in info or "directory" in info or isinstance(info.get("location"), Mapping))
        and isinstance(time_obj, Mapping)
        and bool(normalize_opencode_timestamp(time_obj.get("created")))
    )
    if has_ses_id and (has_info_shape or not messages):
        return True
    if any(_is_opencode_v1_message(m) or _is_opencode_v2_message(m) for m in messages[:8]):
        return True
    return has_info_shape and any(k in info for k in ("slug", "tokens", "cost"))


def _looks_like_run_json_line(obj: Mapping[str, Any]) -> bool:
    if _is_excluded_object(obj):
        return False
    otype, sid = obj.get("type"), obj.get("sessionID")
    if not isinstance(otype, str) or otype not in RUN_JSON_EVENT_TYPES:
        return False
    if not isinstance(sid, str) or "timestamp" not in obj:
        return False
    if otype in ("step_start", "step_finish", "tool_use", "text", "reasoning"):
        part = obj.get("part")
        return (
            isinstance(part, Mapping)
            and part.get("type") in RUN_JSON_PART_TYPES
            and ("messageID" in part or "sessionID" in part)
        )
    if otype == "error":
        return bool(sid.strip()) and isinstance(obj.get("error"), Mapping)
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
        and "timestamp" in obj
    )


def _looks_like_truncated_export_prefix(text: str) -> bool:
    """Lightweight prefix sniff for >64 KB single-JSON exports truncated by detection sampling."""
    head = text[:8192]
    if not _TRUNCATED_EXPORT_START_RE.match(head) or any(
        m in head for m in _TRUNCATED_EXCLUDED_MARKERS
    ):
        return False
    return bool(_TRUNCATED_SES_ID_RE.search(head)) or (
        '"time"' in head
        and '"created"' in head
        and any(k in head for k in ('"projectID"', '"location"', '"directory"'))
    )


def looks_like_opencode(raw: str | bytes | bytearray, *, filename: str | None = None) -> bool:
    """Return ``True`` if ``raw`` matches an OpenCode export JSON or ``run --format json`` log."""
    del filename
    text = decode_raw_text(raw).strip()
    if not text:
        return False

    if text.startswith("{") and text.endswith("}"):
        try:
            whole = json.loads(text)
            if isinstance(whole, Mapping):
                return _looks_like_export_object(whole) or _looks_like_run_json_line(whole)
        except (json.JSONDecodeError, ValueError, RecursionError):
            pass
    elif text.startswith("{") and "\n" not in text and not text.endswith("}"):
        return _looks_like_truncated_export_prefix(text)

    checked = 0
    saw_match = False
    for line in text.splitlines():
        item = line.strip()
        if not item:
            continue
        checked += 1
        if checked > 16:
            break
        try:
            obj = json.loads(item)
        except (json.JSONDecodeError, ValueError, RecursionError):
            if checked == 1 and not text.endswith("}"):
                return _looks_like_truncated_export_prefix(text)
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
        if _is_opencode_v1_message(msg):
            return "v1"
        if _is_opencode_v2_message(msg):
            return "v2"
    if isinstance(info.get("location"), Mapping) or "fork" in info or "outcome" in info:
        return "v2"
    return "v1" if "directory" in info and "location" not in info else "v2"


def parse_opencode_stream(
    raw: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
    *,
    session_id_hint: str = "",
) -> list[OpenCodeSessionPayload]:
    """Parse an OpenCode export JSON, export JSONL, or ``run --format json`` NDJSON stream."""
    if isinstance(raw, (bytes, bytearray)) and bytes(raw[:16]) == _SQLITE_MAGIC:
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)
    doc, lines, _ = parse_json_or_jsonl(raw)
    if doc is not None:
        lines = [doc]
    if not lines:
        return []

    exports: list[OpenCodeSessionPayload] = []
    grouped_run: dict[str, list[dict[str, Any]]] = {}
    default_sid = session_id_hint or fallback_id("opencode", lines[0])

    for item in lines:
        if _looks_like_export_object(item):
            info = dict(item.get("info") or {})
            messages = [dict(m) for m in (item.get("messages") or []) if isinstance(m, Mapping)]
            exports.append(
                OpenCodeSessionPayload(_classify_export_schema(info, messages), info, messages)
            )
        elif _looks_like_run_json_line(item):
            raw_sid = str(item.get("sessionID") or "").strip()
            if not raw_sid and isinstance(item.get("part"), Mapping):
                raw_sid = str(item["part"].get("sessionID") or "").strip()
            grouped_run.setdefault(raw_sid or default_sid, []).append(item)

    return exports + [
        OpenCodeSessionPayload("run-json", {"id": sid}, events=evs)
        for sid, evs in grouped_run.items()
    ]


def _parse_json_line_dict(raw_line: bytes, *, strip_bom: bool = False) -> dict[str, Any] | None:
    text = raw_line.decode("utf-8", errors="replace")
    stripped = (text.lstrip("\ufeff") if strip_bom else text).strip()
    if not stripped.startswith("{"):
        return None
    try:
        parsed = json.loads(stripped)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _run_session_id(obj: Mapping[str, Any]) -> str:
    raw = str(obj.get("sessionID") or "").strip()
    if not raw and isinstance(obj.get("part"), Mapping):
        raw = str(obj["part"].get("sessionID") or "").strip()
    return raw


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
        default_sid = session_id_hint or fallback_id("opencode", first_obj)
        for line in stream:
            if not line.strip() or (obj := _parse_json_line_dict(line)) is None:
                continue
            if _looks_like_export_object(obj):
                second_export = obj
                break
            if _looks_like_run_json_line(obj):
                grouped_tail.setdefault(_run_session_id(obj) or default_sid, []).append(obj)

        multi = second_export is not None or bool(grouped_tail)

        def _yield_exports() -> Any:
            yield from parse_opencode_stream(first_obj, session_id_hint=session_id_hint)
            if second_export is not None:
                yield from parse_opencode_stream(second_export, session_id_hint=session_id_hint)
                for line in stream:
                    if not line.strip() or (obj := _parse_json_line_dict(line)) is None:
                        continue
                    if _looks_like_export_object(obj):
                        yield from parse_opencode_stream(obj, session_id_hint=session_id_hint)
                    elif _looks_like_run_json_line(obj):
                        grouped_tail.setdefault(_run_session_id(obj) or default_sid, []).append(obj)
            for key in list(grouped_tail):
                yield from parse_opencode_stream(
                    grouped_tail.pop(key), session_id_hint=session_id_hint
                )

        return multi, _yield_exports()

    default_sid = session_id_hint or fallback_id("opencode", first_obj)
    trailing_exports: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    if _looks_like_run_json_line(first_obj):
        grouped.setdefault(_run_session_id(first_obj) or default_sid, []).append(first_obj)
    for line in stream:
        if not line.strip() or (obj := _parse_json_line_dict(line)) is None:
            continue
        if _looks_like_export_object(obj):
            trailing_exports.append(obj)
        elif _looks_like_run_json_line(obj):
            grouped.setdefault(_run_session_id(obj) or default_sid, []).append(obj)

    multi = (len(trailing_exports) + len(grouped)) > 1

    def _yield_groups() -> Any:
        for exp in trailing_exports:
            yield from parse_opencode_stream(exp, session_id_hint=session_id_hint)
        for key in list(grouped):
            yield from parse_opencode_stream(grouped.pop(key), session_id_hint=session_id_hint)

    return multi, _yield_groups()


__all__ = [
    "RUN_JSON_EVENT_TYPES",
    "RUN_JSON_PART_TYPES",
    "V2_MESSAGE_TYPES",
    "OpenCodeSessionPayload",
    "decode_raw_text",
    "iter_opencode_stream_payloads",
    "looks_like_opencode",
    "normalize_opencode_timestamp",
    "parse_opencode_stream",
]
