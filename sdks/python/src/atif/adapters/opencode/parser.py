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


def _is_opencode_record(obj: Mapping[str, Any]) -> bool:
    """Return ``True`` for an export, a known run event, or a future ``ses_`` run event."""
    return is_opencode_export(obj) or _is_run_json(obj) or _is_future_run_json(obj)


def _is_truncated_export(text: str) -> bool:
    """Detect an export cut off by detection sampling by decoding only its ``info``.

    A finished export followed by trailing junk is not truncated: the first value
    decodes completely and leftover text remains. A cut sample fails that decode
    and is accepted only from the export prefix.
    """
    if not (match := _EXPORT_START_RE.match(text)):
        return False
    try:
        first, first_end = _DECODER.raw_decode(text)
    except (ValueError, RecursionError):
        first, first_end = None, 0
    if first is not None and text[first_end:].strip():
        return False
    try:
        info, end = _DECODER.raw_decode(text, match.end())
    except (ValueError, RecursionError):
        return False
    return re.match(r'\s*,\s*"messages"\s*:\s*\[', text[end : end + 64]) is not None and (
        is_opencode_export({"info": info, "messages": []}) and isinstance(info.get("time"), Mapping)
    )


_CORRUPT_JSONL = "OpenCode JSONL contains a corrupt record."
_FOREIGN_JSONL = "OpenCode JSONL contains a non-OpenCode record."


def _json_object_line(text: str) -> dict[str, Any] | None:
    """Decode one JSONL line. Empty lines are skipped; anything else must be an object."""
    line = text.strip()
    if not line:
        return None
    obj = load_json(line)
    if not isinstance(obj, dict):
        raise UnsupportedFormatError(_CORRUPT_JSONL)
    return obj


def _jsonl_objects(lines: Iterator[str] | Sequence[str]) -> list[dict[str, Any]]:
    """Decode JSONL objects, rejecting a corrupt non-empty record."""
    return [obj for raw in lines if (obj := _json_object_line(raw)) is not None]


def _items(text: str) -> list[dict[str, Any]]:
    if not text:
        return []
    whole = load_json(text)
    if isinstance(whole, dict):
        return [whole]
    if isinstance(whole, list):
        if not all(isinstance(x, dict) for x in whole):
            raise UnsupportedFormatError(_CORRUPT_JSONL)
        return list(whole)
    if not text.startswith(("{", "[")):
        return []
    return _jsonl_objects(text.split("\n"))


_JSON_LITERALS = ("true", "false", "null")
_JSON_NUMBER_PREFIX = re.compile(r"-?(?:0|[1-9]\d*)?(?:\.\d*)?(?:[eE][+-]?\d*)?")
_JSON_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")


def _cut_json_line(line: str) -> bool:
    """Return ``True`` if ``line`` is a JSON value cut off before it closed."""
    text = line.strip()
    if not text.startswith(("{", "[")):
        return False
    try:
        json.loads(text)
    except json.JSONDecodeError as exc:
        if exc.msg.startswith("Unterminated"):
            return True
        rest = text[exc.pos :]
        if not rest:
            return True
        if any(literal.startswith(rest) for literal in _JSON_LITERALS):
            return True
        return bool(_JSON_NUMBER_PREFIX.fullmatch(rest) and not _JSON_NUMBER.fullmatch(rest))
    except (ValueError, RecursionError):
        return False
    return False


def _looks_like_opencode_jsonl(lines: Sequence[str], *, complete_last: bool) -> bool:
    """Return ``True`` if sampled JSONL lines are OpenCode records."""
    matched = False
    last = len(lines) - 1
    for idx, line in enumerate(lines):
        stripped = line.strip()
        obj = load_json(stripped)
        if obj is None:
            # A newline-terminated line is complete, even when its JSON never closed.
            # Only an unterminated sample may treat that last line as a cut record.
            return matched and idx == last and not complete_last and _cut_json_line(stripped)
        if not isinstance(obj, dict) or not _is_opencode_record(obj):
            return False
        if is_opencode_export(obj) or _is_run_json(obj):
            matched = True
    return matched


def _filename_rejects_opencode(filename: str | None) -> bool:
    """Reject names that are databases or ATIF documents, even if the sample looks similar."""
    if not filename:
        return False
    name = filename.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return name.endswith((".db", ".sqlite", ".sqlite3", ".atif.jsonl", ".atif-e.jsonl"))


def looks_like_opencode(raw: str | bytes | bytearray, *, filename: str | None = None) -> bool:
    """Return ``True`` if ``raw`` is an OpenCode export or ``run --format json`` log."""
    if _filename_rejects_opencode(filename):
        return False
    text = _decode(raw)
    if not text.startswith(("{", "[")):
        return False
    whole = load_json(text) if text.endswith(("}", "]")) else None
    if isinstance(whole, dict):
        return is_opencode_export(whole) or _is_run_json(whole)
    if isinstance(whole, list):
        return bool(whole) and all(is_opencode_export(x) for x in whole)

    lines = [ln for ln in text.split("\n") if ln.strip()]
    # A complete first line means JSONL, even when a later record is foreign.
    if lines and isinstance(load_json(lines[0].strip()), dict):
        raw_text = raw if isinstance(raw, str) else bytes(raw).decode("utf-8", errors="replace")
        return _looks_like_opencode_jsonl(lines, complete_last=raw_text.endswith(("\n", "\r")))
    # Pretty-printed exports use the truncated prefix only when the sample is cut off.
    return _is_truncated_export(text)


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
    saw_opencode = False
    saw_foreign = False
    for item in items:
        if not isinstance(item, Mapping):
            raise UnsupportedFormatError(_CORRUPT_JSONL)
        if is_opencode_export(item):
            saw_opencode = True
            exports.append(_export_payload(item))
        elif _is_run_json(item):
            saw_opencode = True
            runs.setdefault(item["sessionID"].strip(), []).append(dict(item))
        elif _is_future_run_json(item):
            continue
        else:
            saw_foreign = True
    if saw_foreign and saw_opencode:
        raise UnsupportedFormatError(_FOREIGN_JSONL)
    if not saw_opencode:
        return []
    return exports + [
        OpenCodeSessionPayload("run-json", {"id": sid}, events=evs) for sid, evs in runs.items()
    ]


def _parse_json_line(raw_line: bytes, *, strip_bom: bool = False) -> dict[str, Any] | None:
    text = raw_line.decode("utf-8", errors="replace")
    if strip_bom:
        text = text.lstrip("\ufeff")
    return _json_object_line(text)


def _iter_json_lines(stream: Any) -> Iterator[dict[str, Any]]:
    for line in stream:
        if (obj := _parse_json_line(line)) is not None:
            yield obj


def _run_payloads(grouped: dict[str, list[dict[str, Any]]]) -> Iterator[OpenCodeSessionPayload]:
    for sid in list(grouped):
        yield OpenCodeSessionPayload("run-json", {"id": sid}, events=grouped.pop(sid))


def iter_opencode_stream_payloads(stream: Any) -> Any:
    """Yield JSONL session payloads as lines arrive, or return raw bytes for a buffered parse.

    Export payloads are yielded as soon as their line arrives. Run-json events are grouped
    by session and yielded when the stream ends, because one run session is incomplete until
    then. Pretty-printed JSON and arrays fall back to the buffered parser.
    """
    first_line = b""
    while chunk := stream.readline():
        if chunk.strip():
            first_line = chunk
            break
    if not first_line:
        return iter(())
    if first_line.startswith(SQLITE_MAGIC):
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)

    first_text = first_line.decode("utf-8", errors="replace").strip().lstrip("\ufeff").strip()
    if not first_text.startswith("{"):
        return first_line + stream.read()
    first_obj = load_json(first_text)
    if not isinstance(first_obj, dict):
        return first_line + stream.read()

    def _yield_payloads() -> Iterator[OpenCodeSessionPayload]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        pending_exports: list[OpenCodeSessionPayload] = []
        saw_opencode = False
        saw_foreign = False
        for obj in itertools.chain((first_obj,), _iter_json_lines(stream)):
            if is_opencode_export(obj):
                saw_opencode = True
                pending_exports.append(_export_payload(obj))
            elif _is_run_json(obj):
                saw_opencode = True
                grouped.setdefault(obj["sessionID"].strip(), []).append(obj)
            elif _is_future_run_json(obj):
                continue
            else:
                saw_foreign = True
            if saw_foreign and saw_opencode:
                raise UnsupportedFormatError(_FOREIGN_JSONL)
            yield from pending_exports
            pending_exports.clear()
        yield from _run_payloads(grouped)

    return _yield_payloads()


__all__ = [
    "RUN_JSON_EVENT_TYPES",
    "SQLITE_MAGIC",
    "OpenCodeSessionPayload",
    "iter_opencode_stream_payloads",
    "load_json",
    "looks_like_opencode",
    "parse_opencode_stream",
]
