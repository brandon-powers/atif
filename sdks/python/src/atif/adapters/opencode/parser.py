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

"""Parse OpenCode exports and ``run --format json`` logs into session payloads."""

from __future__ import annotations

import itertools
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from atif.errors import UnsupportedFormatError

from .norm import (
    decode_opencode_text,
    is_future_run_json,
    is_opencode_export,
    is_run_json,
    load_json,
)

SQLITE_MAGIC = b"SQLite format 3\x00"
_SQLITE_STREAM_MSG = (
    "OpenCode SQLite database detected; use 'atif sync --from opencode --in <db> --out <dir>' "
    "instead of converting the .db file directly."
)
_CORRUPT_JSONL = "OpenCode JSONL contains a corrupt record."
_FOREIGN_JSONL = "OpenCode JSONL contains a non-OpenCode record."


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


def _export_payload(item: Mapping[str, Any]) -> OpenCodeSessionPayload:
    info = dict(item["info"])
    messages = [dict(m) for m in item["messages"] if isinstance(m, Mapping)]
    is_v1 = any(isinstance(m.get("parts"), list) for m in messages) or (
        not messages and "location" not in info
    )
    return OpenCodeSessionPayload("v1" if is_v1 else "v2", info, messages)


def _record_kind(item: Mapping[str, Any]) -> str:
    if is_opencode_export(item):
        return "export"
    if is_run_json(item):
        return "run"
    if is_future_run_json(item):
        return "future"
    return "foreign"


def _note_kind(kind: str, saw_opencode: bool, saw_foreign: bool) -> tuple[bool, bool]:
    if kind == "future":
        return saw_opencode, saw_foreign
    if kind == "foreign":
        saw_foreign = True
    else:
        saw_opencode = True
    if saw_foreign and saw_opencode:
        raise UnsupportedFormatError(_FOREIGN_JSONL)
    return saw_opencode, saw_foreign


def parse_opencode_stream(
    raw: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
) -> list[OpenCodeSessionPayload]:
    """Parse OpenCode export JSON/JSONL or ``run --format json`` NDJSON into sessions."""
    if isinstance(raw, (bytes, bytearray)) and bytes(raw[:16]) == SQLITE_MAGIC:
        raise UnsupportedFormatError(_SQLITE_STREAM_MSG)
    if isinstance(raw, (str, bytes, bytearray)):
        items: Sequence[Any] = _items(decode_opencode_text(raw))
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
        kind = _record_kind(item)
        if kind == "future":
            continue
        if kind == "foreign":
            saw_foreign = True
            continue
        saw_opencode = True
        if kind == "export":
            exports.append(_export_payload(item))
        else:
            runs.setdefault(item["sessionID"].strip(), []).append(dict(item))
    if saw_foreign and saw_opencode:
        raise UnsupportedFormatError(_FOREIGN_JSONL)
    if not saw_opencode:
        return []
    return exports + list(_run_payloads(runs))


def _iter_json_lines(stream: Any) -> Iterator[dict[str, Any]]:
    for line in stream:
        if (obj := _json_object_line(line.decode("utf-8", errors="replace"))) is not None:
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

    first_text = decode_opencode_text(first_line)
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
            kind = _record_kind(obj)
            saw_opencode, saw_foreign = _note_kind(kind, saw_opencode, saw_foreign)
            if kind == "export":
                pending_exports.append(_export_payload(obj))
            elif kind == "run":
                grouped.setdefault(obj["sessionID"].strip(), []).append(obj)
            yield from pending_exports
            pending_exports.clear()
        yield from _run_payloads(grouped)

    return _yield_payloads()


__all__ = [
    "SQLITE_MAGIC",
    "OpenCodeSessionPayload",
    "iter_opencode_stream_payloads",
    "parse_opencode_stream",
]
