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


"""Format detection and parsing for OpenCode exports and ``run --format json`` logs."""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from atif.adapters._common._helpers import is_opencode_export
from atif.errors import UnsupportedFormatError

SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_STREAM_MSG = (
    "OpenCode SQLite database detected; use 'atif sync --from opencode --in <db> --out <dir>' "
    "instead of converting the .db file directly."
)

RUN_JSON_PART_TYPES = {
    "step_start": "step-start",
    "step_finish": "step-finish",
    "tool_use": "tool",
    "text": "text",
    "reasoning": "reasoning",
}
RUN_JSON_EVENT_TYPES = frozenset({*RUN_JSON_PART_TYPES, "error", "retry", "background_wait"})

_EXPORT_START_RE = re.compile(r'^(?:\[\s*)?\{\s*"info"\s*:\s*(?=\{)')


@dataclass
class OpenCodeSessionPayload:
    """Normalized OpenCode session shared by export streams and the SQLite store."""

    schema_version: str  # "v2" | "v1" | "run-json"
    info: dict[str, Any]
    messages: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    vcs: dict[str, Any] | None = None
    root_id: str = ""
    parent_action_id: str = ""


def _finite_float(raw: str) -> float | None:
    val = float(raw)
    return val if val not in (float("inf"), float("-inf")) else None


# One decoder for every OpenCode input; non-finite numbers become null.
_DECODER = json.JSONDecoder(parse_float=_finite_float, parse_constant=lambda _: None)


def load_json(text: str) -> Any:
    """Decode JSON text, returning ``None`` when it is malformed."""
    try:
        return _DECODER.decode(text)
    except (ValueError, RecursionError):
        return None


def _decode(raw: str | bytes | bytearray) -> str:
    text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", errors="replace")
    return text.strip().lstrip("\ufeff").strip()


def _is_run_json(obj: Any) -> bool:
    if not isinstance(obj, Mapping):
        return False
    etype, sid, ts = obj.get("type"), obj.get("sessionID"), obj.get("timestamp")
    if not isinstance(etype, str) or etype not in RUN_JSON_EVENT_TYPES:
        return False
    if not isinstance(sid, str) or not sid.strip():
        return False
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
        return False
    if etype in RUN_JSON_PART_TYPES:
        part = obj.get("part")
        return (
            isinstance(part, Mapping)
            and part.get("type") == RUN_JSON_PART_TYPES[etype]
            and ("messageID" in part or "sessionID" in part)
        )
    if etype == "error":
        return isinstance(obj.get("error"), Mapping)
    if etype == "retry":
        return "messageID" in obj and "attempt" in obj
    return isinstance(obj.get("jobs"), list)


def _is_future_run_json(obj: Mapping[str, Any]) -> bool:
    etype, sid = obj.get("type"), obj.get("sessionID")
    return (
        isinstance(etype, str)
        and bool(etype)
        and isinstance(sid, str)
        and sid.startswith("ses_")
        and "timestamp" in obj
    )


def _is_truncated_export(text: str) -> bool:
    """Detect an export cut off by detection sampling by decoding only its ``info``."""
    if not (match := _EXPORT_START_RE.match(text)):
        return False
    try:
        info, end = _DECODER.raw_decode(text, match.end())
    except (ValueError, RecursionError):
        return False
    return re.match(r'\s*,\s*"messages"\s*:\s*\[', text[end : end + 64]) is not None and (
        is_opencode_export({"info": info, "messages": []}) and isinstance(info.get("time"), Mapping)
    )


def _items(text: str) -> list[dict[str, Any]]:
    whole = load_json(text)
    if isinstance(whole, dict):
        return [whole]
    if isinstance(whole, list):
        return [x for x in whole if isinstance(x, dict)]
    out: list[dict[str, Any]] = []
    for line in text.split("\n"):
        if isinstance(obj := load_json(line.strip()), dict):
            out.append(obj)
    return out


def looks_like_opencode(raw: str | bytes | bytearray) -> bool:
    """Return ``True`` if ``raw`` is an OpenCode export or ``run --format json`` log."""
    text = _decode(raw)
    if not text.startswith(("{", "[")):
        return False
    whole = load_json(text) if text.endswith(("}", "]")) else None
    if isinstance(whole, dict):
        return is_opencode_export(whole) or _is_run_json(whole)
    if isinstance(whole, list):
        return bool(whole) and all(is_opencode_export(x) for x in whole)
    if _is_truncated_export(text):
        return True

    lines = [ln for ln in text.split("\n") if ln.strip()]
    matched = False
    for idx, line in enumerate(lines[:16]):
        obj = load_json(line.strip())
        if obj is None:
            # Detection sampling can cut the final NDJSON line.
            return matched and idx == len(lines) - 1
        if not isinstance(obj, dict):
            return False
        if is_opencode_export(obj) or _is_run_json(obj):
            matched = True
        elif not _is_future_run_json(obj):
            return False
    return matched


def _export_payload(item: Mapping[str, Any]) -> OpenCodeSessionPayload:
    info = dict(item["info"])
    messages = [dict(m) for m in item["messages"] if isinstance(m, Mapping)]
    is_v1 = any(isinstance(m.get("parts"), list) for m in messages) or (
        not messages and "location" not in info
    )
    return OpenCodeSessionPayload("v1" if is_v1 else "v2", info, messages)


def parse_opencode_stream(
    raw: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
) -> list[OpenCodeSessionPayload]:
    """Parse OpenCode export JSON/JSONL or ``run --format json`` NDJSON into sessions."""
    if isinstance(raw, (bytes, bytearray)) and bytes(raw[:16]) == SQLITE_MAGIC:
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)
    if isinstance(raw, (str, bytes, bytearray)):
        items: Sequence[Any] = _items(_decode(raw))
    elif isinstance(raw, Mapping):
        items = [raw]
    else:
        items = raw

    exports: list[OpenCodeSessionPayload] = []
    runs: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if is_opencode_export(item):
            exports.append(_export_payload(item))
        elif _is_run_json(item):
            runs.setdefault(item["sessionID"].strip(), []).append(dict(item))
    return exports + [
        OpenCodeSessionPayload("run-json", {"id": sid}, events=evs) for sid, evs in runs.items()
    ]


def _parse_json_line(raw_line: bytes, *, strip_bom: bool = False) -> dict[str, Any] | None:
    text = raw_line.decode("utf-8", errors="replace").strip()
    if strip_bom:
        text = text.lstrip("\ufeff").strip()
    if not text.startswith("{"):
        return None
    parsed = load_json(text)
    return parsed if isinstance(parsed, dict) else None


def _iter_json_lines(stream: Any) -> Iterator[dict[str, Any]]:
    for line in stream:
        if line.strip() and (obj := _parse_json_line(line)) is not None:
            yield obj


def _run_payloads(grouped: dict[str, list[dict[str, Any]]]) -> Iterator[OpenCodeSessionPayload]:
    for sid in list(grouped):
        yield OpenCodeSessionPayload("run-json", {"id": sid}, events=grouped.pop(sid))


def iter_opencode_stream_payloads(stream: Any) -> tuple[bool, Any]:
    """Stream JSONL line by line, returning ``(multi_session, payloads_or_raw_bytes)``.

    Returns ``(False, raw_bytes)`` when the first non-empty line is not one JSON object, so the
    caller can fall back to buffered parsing of pretty-printed JSON or an array.
    """
    first_line = b""
    while chunk := stream.readline():
        if chunk.strip():
            first_line = chunk
            break
    if not first_line:
        return False, iter(())
    if first_line.startswith(SQLITE_MAGIC):
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)

    first_obj = _parse_json_line(first_line, strip_bom=True)
    if first_obj is None:
        return False, first_line + stream.read()

    if is_opencode_export(first_obj):
        second_export: dict[str, Any] | None = None
        grouped_tail: dict[str, list[dict[str, Any]]] = {}
        for obj in _iter_json_lines(stream):
            if is_opencode_export(obj):
                second_export = obj
                break
            if _is_run_json(obj):
                grouped_tail.setdefault(obj["sessionID"].strip(), []).append(obj)

        def _yield_exports() -> Iterator[OpenCodeSessionPayload]:
            yield _export_payload(first_obj)
            if second_export is not None:
                yield _export_payload(second_export)
                for obj in _iter_json_lines(stream):
                    if is_opencode_export(obj):
                        yield _export_payload(obj)
                    elif _is_run_json(obj):
                        grouped_tail.setdefault(obj["sessionID"].strip(), []).append(obj)
            yield from _run_payloads(grouped_tail)

        return (second_export is not None or bool(grouped_tail)), _yield_exports()

    trailing_exports: list[dict[str, Any]] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    for obj in itertools.chain((first_obj,), _iter_json_lines(stream)):
        if is_opencode_export(obj):
            trailing_exports.append(obj)
        elif _is_run_json(obj):
            grouped.setdefault(obj["sessionID"].strip(), []).append(obj)

    def _yield_groups() -> Iterator[OpenCodeSessionPayload]:
        for exp in trailing_exports:
            yield _export_payload(exp)
        yield from _run_payloads(grouped)

    return ((len(trailing_exports) + len(grouped)) > 1), _yield_groups()


__all__ = [
    "RUN_JSON_EVENT_TYPES",
    "SQLITE_MAGIC",
    "OpenCodeSessionPayload",
    "iter_opencode_stream_payloads",
    "load_json",
    "looks_like_opencode",
    "parse_opencode_stream",
]
