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

"""Shared ATIF-E event builder, turn accumulator, and helpers for OpenCode translation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import (
    EPOCH_ISO,
    first_present,
    parse_iso_time,
    safe_optional_int,
)
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import parse_tool_args

from .norm import (
    EXIT_CODE_CANONICAL_TYPES,
    classify_tool_error,
    extract_exit_code,
    extract_tool_output_parts,
    is_aborted_error,
    is_context_overflow_error,
    map_tool_action_type,
    normalize_opencode_action,
    normalize_stop_reason,
    unwrap_tool_metadata,
)
from .parser import normalize_opencode_timestamp

AGENT_NAME = "opencode"
OPENCODE_EXT_NAMESPACE = "ai.opencode"
_VCS_SYSTEMS = frozenset({"git", "jj", "hg", "perforce", "other"})
_OUTCOME_MAP = {
    "succeeded": "completed",
    "failed": "failed",
    "interrupted": "cancelled",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "aborted": "cancelled",
}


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


def clamp_end_time(start_time: str, end_time: str) -> str:
    if not start_time or not end_time:
        return end_time or start_time
    s_dt, e_dt = parse_iso_time(start_time), parse_iso_time(end_time)
    return start_time if (s_dt is not None and e_dt is not None and e_dt < s_dt) else end_time


def duration_ms_from_epoch(start_raw: Any, end_raw: Any) -> float | None:
    if (
        isinstance(start_raw, (int, float))
        and not isinstance(start_raw, bool)
        and isinstance(end_raw, (int, float))
        and not isinstance(end_raw, bool)
    ):
        diff = float(end_raw) - float(start_raw)
        if diff >= 0.0:
            return diff * 1000.0 if abs(float(start_raw)) < 100_000_000_000 else diff
    return None


def duration_ms_from_iso(start_ts: str, end_ts: str) -> float | None:
    s_dt, e_dt = parse_iso_time(start_ts), parse_iso_time(end_ts)
    if s_dt is None or e_dt is None:
        return None
    diff = (e_dt - s_dt).total_seconds() * 1000.0
    return diff if diff >= 0.0 else None


def build_model_meta(
    model_id: str, provider_id: str = "", variant: str = "", *, clear_parameters: bool = False
) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": model_id}
    if provider_id:
        meta["provider"] = provider_id
    if variant:
        meta["parameters"] = {"variant": variant}
    elif clear_parameters:
        meta["parameters"] = {}
    return meta


def extract_model_tuple(raw: Any) -> tuple[str, str, str]:
    if not isinstance(raw, Mapping):
        return "", "", ""
    return (
        str(first_present(raw, "id", "modelID", "model_id", "name") or "").strip(),
        str(first_present(raw, "providerID", "provider_id", "provider") or "").strip(),
        str(raw.get("variant") or "").strip(),
    )


def build_environment(
    cwd: str, *, vcs: Mapping[str, Any] | None = None, root_dir: str = ""
) -> dict[str, Any] | None:
    env: dict[str, Any] = {"cwd": cwd} if cwd else {}
    vcs_info: dict[str, Any] = {}
    if isinstance(vcs, Mapping):
        if sys_name := str(vcs.get("system") or "").strip().lower():
            vcs_info["system"] = sys_name if sys_name in _VCS_SYSTEMS else "other"
        if vcs.get("root_dir"):
            vcs_info["root_dir"] = str(vcs["root_dir"]).strip()
    if root_dir and vcs_info and "root_dir" not in vcs_info:
        vcs_info["root_dir"] = root_dir
    if vcs_info:
        env["vcs"] = vcs_info
    return env or None


def map_outcome_status(outcome: Any) -> str | None:
    return _OUTCOME_MAP.get(str(outcome or "").strip().lower())


def terminal_status_for_error(raw_error: Any) -> str:
    if is_aborted_error(raw_error):
        return "cancelled"
    return "context_limit" if is_context_overflow_error(raw_error) else "failed"


class _OpenCodeEventBuilder:
    """Deterministic ATIF-E event builder for a single OpenCode session."""

    def __init__(
        self,
        *,
        session_id: str,
        trajectory_id: str,
        info: Mapping[str, Any],
        schema_version: str,
        vcs: Mapping[str, Any] | None = None,
    ) -> None:
        self.session_id, self.trajectory_id = session_id, trajectory_id
        self.info, self.schema_version, self.vcs = info, schema_version, vcs
        self.cwd = str(
            as_mapping(info.get("location")).get("directory") or info.get("directory") or ""
        ).strip()
        self.root_dir = str((vcs or {}).get("root_dir") or "").strip()
        self.version = str(info.get("version") or "").strip()
        self.agent_role = str(info.get("agent") or "").strip()
        self.model_id, self.provider_id, self.variant = extract_model_tuple(info.get("model"))
        self.header_emitted = False
        self.first_ts = self.last_ts = self.max_ts = ""
        self.empty_ts_events: list[dict[str, Any]] = []
        self.seen_action_ids: set[str] = set()
        self._seen_response_ids: set[str] = set()
        self.events: list[dict[str, Any]] = []
        self._seq = 0
        self._window_first_step_event_id: str | None = None
        self._window_last_step_event_id: str | None = None
        self._info_outcome: str | None = map_outcome_status(info.get("outcome"))
        self.last_idle_outcome: str | None = None
        self.terminal_status: str | None = None
        self.terminal_error: dict[str, Any] | None = None
        if created := as_mapping(info.get("time")).get("created"):
            self.observe_ts(created)

    def next_event_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"

    def unique_action_id(self, base_id: str) -> str:
        clean = base_id.strip() or self.next_event_id("oc-call")
        cand, suffix = clean, 2
        while cand in self.seen_action_ids:
            cand, suffix = f"{clean}#{suffix}", suffix + 1
        self.seen_action_ids.add(cand)
        return cand

    def observe_ts(self, raw_ts: Any) -> str:
        if norm := normalize_opencode_timestamp(raw_ts):
            if not self.first_ts:
                self.first_ts = norm
                self._backfill_empty_ts(norm)
            self.last_ts = norm
            self.max_ts = clamp_end_time(self.max_ts, norm) if self.max_ts else norm
            return norm
        return ""

    def _backfill_empty_ts(self, fill_ts: str) -> None:
        for rec in self.empty_ts_events:
            ev = rec["event"]
            ev["timestamp"] = fill_ts
            if isinstance(step := ev.get("step"), dict):
                if not step.get("start_time"):
                    step["start_time"] = fill_ts
                for act in step.get("actions") or ():
                    if isinstance(act, dict) and not act.get("start_time"):
                        act["start_time"] = fill_ts
            if isinstance(act := ev.get("action"), dict) and not act.get("end_time"):
                act["end_time"] = fill_ts
        self.empty_ts_events.clear()

    def emit(
        self,
        prefix: str,
        ts: str,
        *,
        event_id: str = "",
        response_id: str | None = None,
        track_step_window: bool = True,
        **payload: Any,
    ) -> dict[str, Any]:
        eff_ts = ts or self.max_ts or self.last_ts or self.first_ts
        ev_id = event_id or self.next_event_id(prefix)
        rec = make_atif_event(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            event_id=ev_id,
            timestamp=eff_ts,
            response_id=response_id,
            **payload,
        )
        self.events.append(rec)
        if not eff_ts:
            self.empty_ts_events.append(rec)
        if "step" in payload and track_step_window:
            self._window_first_step_event_id = self._window_first_step_event_id or ev_id
            self._window_last_step_event_id = ev_id
        return rec

    def _build_trajectory_extensions(self) -> dict[str, Any]:
        ext: dict[str, Any] = {"schema_version": self.schema_version}
        for src_k, dst_k in (
            ("projectID", "project_id"),
            ("project_id", "project_id"),
            ("slug", "slug"),
            ("share_url", "share_url"),
            ("subpath", "subpath"),
        ):
            if isinstance(val := self.info.get(src_k), str) and val.strip():
                ext[dst_k] = val.strip()
        fork = self.info.get("fork")
        boundary = fork.get("boundary") if isinstance(fork, Mapping) else None
        if boundary is None:
            boundary = self.info.get("fork_boundary")
        if boundary:
            ext["fork_boundary"] = dict(boundary) if isinstance(boundary, Mapping) else boundary
        return {OPENCODE_EXT_NAMESPACE: ext}

    def ensure_header(
        self,
        ts: str,
        *,
        model_id: str = "",
        provider_id: str = "",
        variant: str = "",
        agent_role: str = "",
        cwd: str = "",
    ) -> None:
        if not self.header_emitted:
            if model_id and not self.model_id:
                self.model_id, self.provider_id, self.variant = model_id, provider_id, variant
            elif model_id and model_id == self.model_id:
                self.provider_id = self.provider_id or provider_id
                self.variant = self.variant or variant
            self.agent_role = self.agent_role or agent_role
            self.cwd = self.cwd or cwd

            agent: dict[str, Any] = {"name": AGENT_NAME}
            if self.version:
                agent["version"] = self.version
            if self.agent_role:
                agent["role"] = self.agent_role
            if self.model_id:
                agent["model"] = build_model_meta(self.model_id, self.provider_id, self.variant)
            patch: dict[str, Any] = {
                "agent": agent,
                "extensions": self._build_trajectory_extensions(),
            }
            if title := str(self.info.get("title") or "").strip():
                patch["title"] = title
            if env := build_environment(self.cwd, vcs=self.vcs, root_dir=self.root_dir):
                patch["environments"] = [env]

            parent_id = str(first_present(self.info, "parentID", "parent_id") or "").strip()
            fork_obj = self.info.get("fork")
            fork_sid = str(
                (
                    fork_obj.get("sessionID")
                    if isinstance(fork_obj, Mapping)
                    else self.info.get("fork_session_id")
                )
                or ""
            ).strip()
            if parent_id and parent_id != self.trajectory_id:
                patch["parent_trajectory_id"], patch["parent_reason"] = parent_id, "subagent"
            elif fork_sid and fork_sid != self.trajectory_id:
                patch["parent_trajectory_id"], patch["parent_reason"] = fork_sid, "fork"
            self.emit("oc-init", ts, trajectory=patch)
            self.header_emitted = True
            return

        inc_agent: dict[str, Any] = {}
        if model_id:
            model_changed = model_id != self.model_id
            prov_changed = bool(provider_id) and provider_id != self.provider_id
            var_changed = bool(variant) and variant != self.variant
            if model_changed:
                prev_var = self.variant
                self.model_id, self.provider_id, self.variant = model_id, provider_id, variant
                inc_agent["name"] = AGENT_NAME
                inc_agent["model"] = build_model_meta(
                    self.model_id,
                    self.provider_id,
                    self.variant,
                    clear_parameters=bool(prev_var and not self.variant),
                )
            elif prov_changed or var_changed:
                if prov_changed:
                    self.provider_id = provider_id
                if var_changed:
                    self.variant = variant
                inc_agent["name"] = AGENT_NAME
                inc_agent["model"] = build_model_meta(self.model_id, self.provider_id, self.variant)
        if agent_role and agent_role != self.agent_role:
            self.agent_role = agent_role
            inc_agent["name"], inc_agent["role"] = AGENT_NAME, agent_role
        inc_patch: dict[str, Any] = {"agent": inc_agent} if inc_agent else {}
        if cwd and cwd != self.cwd:
            self.cwd = cwd
            if env := build_environment(self.cwd, vcs=self.vcs, root_dir=self.root_dir):
                inc_patch["environments"] = [env]
        if inc_patch:
            self.emit("oc-meta", ts, trajectory=inc_patch)

    def emit_instant_step(
        self,
        prefix: str,
        ts: str,
        *,
        source: str,
        content: list[dict[str, Any]] | None = None,
        extensions: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
    ) -> None:
        step: dict[str, Any] = {"source": source}
        if content:
            step["content"] = content
        if error is not None:
            step["error"] = error
        if extensions:
            step["extensions"] = extensions
        if ts:
            step["start_time"] = step["end_time"] = ts
        self.emit(prefix, ts, step=step)

    def emit_compaction(
        self,
        ts: str,
        *,
        trigger: str,
        summary: str = "",
        metrics: dict[str, Any] | None = None,
        error: dict[str, Any] | None = None,
        failed: bool = False,
    ) -> None:
        comp: dict[str, Any] = {"trigger": trigger}
        if not failed:
            comp["boundary"] = "replace"
            if self._window_first_step_event_id:
                comp["event_id_start"] = self._window_first_step_event_id
            if self._window_last_step_event_id:
                comp["event_id_end"] = self._window_last_step_event_id
        if summary:
            comp["summary"] = summary
        step: dict[str, Any] = {"source": "system", "compaction": comp}
        if summary:
            step["content"] = [{"type": "text", "text": summary}]
        if ts:
            step["start_time"] = step["end_time"] = ts
        if metrics is not None:
            step["metrics"] = metrics
        if failed:
            step["stop_reason"] = "errored"
            if error is not None:
                step["error"] = error
        self.emit("oc-compact", ts, track_step_window=False, step=step)
        if not failed:
            self._window_first_step_event_id = self._window_last_step_event_id = None

    def prepare_tool_pair(
        self,
        *,
        raw_call_id: str,
        tool_name: str,
        state: Mapping[str, Any],
        fallback_ts: str,
        executed: bool | None = None,
        time_obj: Mapping[str, Any] | None = None,
        omit_unknown_errored: bool = False,
    ) -> tuple[dict[str, Any], dict[str, Any] | None, str]:
        action_id = self.unique_action_id(raw_call_id)
        status = str(state.get("status") or "").lower()
        args = parse_tool_args(state["input"]) if state.get("input") is not None else {}
        metadata = unwrap_tool_metadata(
            state.get("metadata") if isinstance(state.get("metadata"), Mapping) else None
        )
        st_time, top_time = as_mapping(state.get("time")), as_mapping(time_obj)
        start_ts = (
            self.observe_ts(
                first_present(st_time, "start", "created")
                or first_present(top_time, "ran", "created", "start")
            )
            or fallback_ts
        )
        output_parts, output_text = extract_tool_output_parts(state)
        ec = extract_exit_code(metadata)
        canon = normalize_opencode_action(
            tool_name,
            args,
            cwd=self.cwd,
            exit_code=ec,
            metadata=metadata,
            output_text=output_text,
            exclude_tid=self.trajectory_id,
        )
        decl: dict[str, Any] = {
            "action_id": action_id,
            "type": map_tool_action_type(tool_name),
            "name": tool_name,
            "arguments": args,
        }
        if executed is True:
            decl["executor"] = "provider"
        if canon is not None:
            decl["canonical"] = canon
            if canon.get("type") == "subagent" and (
                (
                    isinstance(metadata, Mapping)
                    and str(metadata.get("status") or "").strip().lower() == "running"
                )
                or "working in the background" in output_text.lower()
            ):
                decl["task_detached"] = True
                sub = canon.get("subagent")
                if isinstance(sub, Mapping) and (
                    child_tid := str(sub.get("trajectory_id") or "").strip()
                ):
                    decl["task_id"] = child_tid
        if start_ts:
            decl["start_time"] = start_ts
        if status not in ("completed", "error"):
            return decl, None, start_ts

        end_raw = first_present(st_time, "end", "completed") or first_present(
            top_time, "completed", "end"
        )
        end_ts = clamp_end_time(start_ts, self.observe_ts(end_raw) or start_ts)
        patch: dict[str, Any] = {"action_id": action_id}
        if output_parts:
            patch["output"] = output_parts
        if status == "error":
            errored, err_info, approval = classify_tool_error(
                state.get("error"), decision_time=end_ts
            )
            patch["errored"] = errored
            if err_info is not None:
                patch["error"] = err_info
            if approval is not None:
                patch["approval"] = approval
        else:
            ctype = canon.get("type") if isinstance(canon, Mapping) else None
            if ctype in EXIT_CODE_CANONICAL_TYPES and ec is not None and ec != 0:
                patch["errored"] = True
                patch["error"] = {"message": f"Command exited with code {ec}"}
            elif not (omit_unknown_errored and ec is None):
                patch["errored"] = False
        if end_ts:
            patch["end_time"] = end_ts
        return decl, patch, end_ts

    def emit_agent_step(
        self,
        acc: _TurnAccumulator,
        *,
        start_ts: str,
        end_ts: str = "",
        role: str = "",
        model_tuple: tuple[str, str, str] = ("", "", ""),
        finish: Any = None,
        err_info: dict[str, Any] | None = None,
        raw_error: Any = None,
        metrics: dict[str, Any] | None = None,
        response_id: str = "",
        extensions: dict[str, Any] | None = None,
    ) -> None:
        if not acc.has_content() and err_info is None and metrics is None:
            return
        mid, pid, var = model_tuple
        err_src = raw_error if raw_error is not None else err_info
        aborted = is_aborted_error(err_src) if err_info is not None else False
        overflow = is_context_overflow_error(err_src) if err_info is not None else False
        stop_reason = normalize_stop_reason(
            finish,
            has_tools=bool(acc.actions),
            has_error=err_info is not None,
            is_aborted=aborted,
            is_context_overflow=overflow,
        )
        step: dict[str, Any] = {"source": "agent"}
        if role:
            step["agent_name"] = role
        if mid:
            step["model"] = build_model_meta(mid, pid, var)
        if acc.content_parts:
            step["content"] = acc.content_parts
        if acc.actions:
            step["actions"] = acc.actions
        if err_info is not None:
            step["error"] = err_info
            self.terminal_status = terminal_status_for_error(err_src)
            self.terminal_error = err_info
        else:
            self.terminal_status = self.terminal_error = None
        if stop_reason:
            step["stop_reason"] = stop_reason
        if metrics is not None:
            step["metrics"] = metrics
        if extensions:
            step["extensions"] = extensions
        if start_ts:
            step["start_time"] = start_ts
        if end_ts:
            step["end_time"] = clamp_end_time(start_ts, end_ts)

        eff_rid: str | None = None
        if (clean_rid := response_id.strip()) and clean_rid not in self._seen_response_ids:
            self._seen_response_ids.add(clean_rid)
            eff_rid = clean_rid
        self.emit("oc-agent", start_ts, response_id=eff_rid, step=step)
        for comp_patch, comp_ts in acc.completions:
            self.emit("oc-tool", comp_ts, action=comp_patch)

    def finalize(self) -> list[dict[str, Any]]:
        if not self.events:
            return []
        if self.empty_ts_events:
            self._backfill_empty_ts(self.first_ts or EPOCH_ISO)
        end_patch: dict[str, Any] = {}
        end_status = self.last_idle_outcome or self.terminal_status or self._info_outcome
        if end_status is not None:
            end_patch["status"] = end_status
        if self.terminal_error is not None and end_status != "completed":
            end_patch["error"] = self.terminal_error
        if end_patch:
            self.emit(
                "oc-end",
                self.max_ts or self.last_ts or self.first_ts or EPOCH_ISO,
                trajectory=end_patch,
            )
        return self.events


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
