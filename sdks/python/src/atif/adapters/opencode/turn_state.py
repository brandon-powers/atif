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


"""Per-turn accumulator and small mapping/text-part helpers for OpenCode translation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from atif.adapters._common._helpers import safe_optional_int

from .actions import normalize_opencode_action

if TYPE_CHECKING:
    from .builder import _OpenCodeEventBuilder


def as_mapping(val: Any) -> Mapping[str, Any]:
    return val if isinstance(val, Mapping) else {}


def as_seq(val: Any) -> Sequence[Any]:
    return val if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) else ()


def append_text_part(parts: list[dict[str, Any]], text: str) -> None:
    """Append discrete OpenCode text parts separated by ``\\n`` so consolidation won't glue them."""
    if not text:
        return
    if (
        parts
        and parts[-1].get("type") == "text"
        and set(parts[-1]) == {"type", "text"}
        and isinstance(prev := parts[-1].get("text"), str)
        and prev
    ):
        sep = "" if (prev[-1].isspace() or text[0].isspace()) else "\n"
        parts[-1]["text"] = f"{prev}{sep}{text}"
        return
    parts.append({"type": "text", "text": text})


class _TurnAccumulator:
    """Collects content parts, tool declarations/completions, retries, and deferred compactions."""

    def __init__(self) -> None:
        self.content_parts: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.completions: list[tuple[dict[str, Any], str]] = []
        self.patches: list[dict[str, Any]] = []
        self.deferred_compactions: list[tuple[str, str]] = []
        self.retry_count: int = 0

    def has_content(self) -> bool:
        return bool(self.content_parts or self.actions)

    def add_retry(self, raw_attempt: Any) -> None:
        att = safe_optional_int(raw_attempt)
        self.retry_count = (
            max(self.retry_count, att) if (att is not None and att > 0) else self.retry_count + 1
        )

    def add_part(
        self,
        builder: _OpenCodeEventBuilder,
        part: Mapping[str, Any],
        fallback_ts: str,
        *,
        ptype_override: str = "",
        allow_ignored: bool = False,
    ) -> None:
        ptype = (ptype_override or str(part.get("type") or "")).lower()
        if ptype == "text":
            if (
                not (allow_ignored and part.get("ignored") is True)
                and isinstance(part.get("text"), str)
                and part["text"]
            ):
                append_text_part(self.content_parts, part["text"])
        elif ptype == "reasoning":
            reas: dict[str, Any] = {}
            if isinstance(part.get("text"), str) and part["text"]:
                reas["text"] = part["text"]
            if isinstance(part.get("signature"), str) and part["signature"].strip():
                reas["signature"] = part["signature"].strip()
            if reas:
                self.content_parts.append({"type": "reasoning", "reasoning": reas})
        elif ptype in ("tool", "tool_use"):
            if not (tname := str(part.get("tool") or part.get("name") or "").strip()):
                return
            call_id = str(part.get("callID") or part.get("id") or part.get("partID") or "").strip()
            decl, comp_patch, comp_ts = builder.prepare_tool_pair(
                raw_call_id=call_id,
                tool_name=tname,
                state=as_mapping(part.get("state")),
                fallback_ts=fallback_ts,
                executed=part.get("executed") if isinstance(part.get("executed"), bool) else None,
                time_obj=as_mapping(part.get("time")) or None,
            )
            self.content_parts.append({"type": "action", "action_id": decl["action_id"]})
            self.actions.append(decl)
            if comp_patch is not None:
                self.completions.append((comp_patch, comp_ts))
        elif ptype == "subtask":
            sub_id = builder.unique_action_id(str(part.get("id") or ""))
            sub_args = {
                k: part[k] for k in ("agent", "description", "prompt", "command") if part.get(k)
            }
            canon = normalize_opencode_action(
                "task", sub_args, cwd=builder.cwd, exclude_tid=builder.trajectory_id
            )
            decl: dict[str, Any] = {
                "action_id": sub_id,
                "type": "tool",
                "name": "task",
                "arguments": sub_args,
            }
            if canon is not None:
                decl["canonical"] = canon
            if fallback_ts:
                decl["start_time"] = fallback_ts
            self.content_parts.append({"type": "action", "action_id": sub_id})
            self.actions.append(decl)
        elif ptype == "patch":
            self.patches.append(
                {"hash": str(part.get("hash") or ""), "files": list(as_seq(part.get("files")))}
            )
        elif ptype == "retry":
            self.add_retry(part.get("attempt"))
        elif ptype == "compaction":
            self.deferred_compactions.append(
                ("limit" if part.get("auto") is not False else "manual", fallback_ts)
            )


__all__ = ["_TurnAccumulator", "append_text_part", "as_mapping", "as_seq"]
