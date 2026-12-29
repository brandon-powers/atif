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

"""Shared ATIF-E event builder and timestamp/duration helpers for OpenCode translation."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import EPOCH_ISO, first_present, parse_iso_time
from atif.adapters._common.events import make_atif_event
from atif.adapters._common.normalize import parse_tool_args

from .actions import (
    EXIT_CODE_CANONICAL_TYPES,
    map_tool_action_type,
    normalize_opencode_action,
)
from .norm import (
    as_mapping,
    build_environment,
    build_model_meta,
    classify_tool_error,
    extract_exit_code,
    extract_model_tuple,
    extract_tool_output_parts,
    is_aborted_error,
    is_context_overflow_error,
    map_outcome_status,
    normalize_error_info,
    normalize_stop_reason,
    terminal_status_for_error,
    unwrap_tool_metadata,
)
from .parser import normalize_opencode_timestamp
from .turn_state import _TurnAccumulator

AGENT_NAME = "opencode"
OPENCODE_EXT_NAMESPACE = "ai.opencode"


def _scrub_nonfinite(val: Any) -> Any:
    if isinstance(val, float):
        return val if math.isfinite(val) else None
    if isinstance(val, dict):
        return {k: _scrub_nonfinite(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_scrub_nonfinite(v) for v in val]
    return val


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
        try:
            s_val, e_val = float(start_raw), float(end_raw)
        except OverflowError:
            return None
        if not (math.isfinite(s_val) and math.isfinite(e_val) and s_val > 0.0 and e_val > 0.0):
            return None
        diff = e_val - s_val
        if diff >= 0.0:
            return diff * 1000.0 if s_val < 100_000_000_000 else diff
    return None


def duration_ms_from_iso(start_ts: str, end_ts: str) -> float | None:
    s_dt, e_dt = parse_iso_time(start_ts), parse_iso_time(end_ts)
    if s_dt is None or e_dt is None:
        return None
    diff = (e_dt - s_dt).total_seconds() * 1000.0
    return diff if diff >= 0.0 else None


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
        self.version = str(info.get("version") or "").strip()
        self.agent_role = str(info.get("agent") or "").strip()
        self.model_id, self.provider_id, self.variant = extract_model_tuple(info.get("model"))
        self._emitted_model_has_params = bool(self.variant)
        self.header_emitted = False
        self.first_ts = self.max_ts = ""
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

    def clear_terminal_state(self) -> None:
        self.last_idle_outcome = self.terminal_status = self.terminal_error = None

    def record_error_outcome(self, raw_error: Any, err_info: dict[str, Any]) -> str:
        status = terminal_status_for_error(raw_error)
        self.terminal_status = status
        self.terminal_error = err_info
        return status

    def record_idle_outcome(self, outcome: Any, raw_error: Any = None) -> None:
        mapped = map_outcome_status(outcome)
        idle_err = normalize_error_info(raw_error) if raw_error else None
        if mapped == "completed":
            self.last_idle_outcome = "completed"
            self.terminal_status = self.terminal_error = None
        elif idle_err is not None:
            self.terminal_error = idle_err
            err_status = terminal_status_for_error(raw_error)
            if mapped == "cancelled":
                self.last_idle_outcome = mapped
            elif err_status in ("context_limit", "cancelled") or not mapped:
                self.terminal_status = err_status
                self.last_idle_outcome = None if err_status == "context_limit" else err_status
            else:
                self.last_idle_outcome = mapped
        elif mapped:
            if mapped == "failed" and self.terminal_status == "context_limit":
                self.last_idle_outcome = None
            else:
                if mapped != "failed":
                    self.terminal_error = None
                self.last_idle_outcome = mapped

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
        eff_ts = ts or self.max_ts
        ev_id = event_id or self.next_event_id(prefix)
        clean_payload = {k: _scrub_nonfinite(v) for k, v in payload.items()}
        rec = make_atif_event(
            session_id=self.session_id,
            trajectory_id=self.trajectory_id,
            event_id=ev_id,
            timestamp=eff_ts,
            response_id=response_id,
            **clean_payload,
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
                self._emitted_model_has_params = bool(self.variant)
            patch: dict[str, Any] = {
                "agent": agent,
                "extensions": self._build_trajectory_extensions(),
            }
            if title := str(self.info.get("title") or "").strip():
                patch["title"] = title
            if env := build_environment(self.cwd, vcs=self.vcs):
                patch["environments"] = [env]

            parent_id = str(first_present(self.info, "parentID", "parent_id") or "").strip()
            fork_obj = self.info.get("fork")
            fork_sid = str(
                (
                    first_present(fork_obj, "sessionID", "sessionId", "session_id")
                    if isinstance(fork_obj, Mapping)
                    else None
                )
                or self.info.get("fork_session_id")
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
            if model_changed or prov_changed or var_changed:
                skip_traj_model = bool(model_changed and self.provider_id and not provider_id)
                if model_changed:
                    self.model_id, self.provider_id, self.variant = model_id, provider_id, variant
                else:
                    if prov_changed:
                        self.provider_id = provider_id
                    if var_changed:
                        self.variant = variant
                if not skip_traj_model:
                    clear_params = bool(self._emitted_model_has_params and not self.variant)
                    self._emitted_model_has_params = bool(self.variant)
                    inc_agent["name"] = AGENT_NAME
                    inc_agent["model"] = build_model_meta(
                        self.model_id,
                        self.provider_id,
                        self.variant,
                        clear_parameters=clear_params,
                    )
        if agent_role and agent_role != self.agent_role:
            self.agent_role = agent_role
            inc_agent["name"], inc_agent["role"] = AGENT_NAME, agent_role
        inc_patch: dict[str, Any] = {"agent": inc_agent} if inc_agent else {}
        if cwd and cwd != self.cwd:
            self.cwd = cwd
            if env := build_environment(self.cwd, vcs=self.vcs):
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
        stop_reason: str = "",
    ) -> None:
        step: dict[str, Any] = {"source": source}
        if content:
            step["content"] = content
        if error is not None:
            step["error"] = error
        if stop_reason:
            step["stop_reason"] = stop_reason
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
        stop_reason: str = "errored",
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
            step["stop_reason"] = stop_reason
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
        if not acc.has_content() and err_info is None and metrics is None and not stop_reason:
            return
        self.last_idle_outcome = None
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
        elif stop_reason != "errored":
            self.terminal_status = self.terminal_error = None
        if stop_reason:
            step["stop_reason"] = stop_reason
        if metrics is not None:
            step["metrics"] = metrics
        if extensions:
            step["extensions"] = extensions
        eff_start = start_ts or self.max_ts
        if start_ts:
            step["start_time"] = start_ts
        if end_ts:
            step["end_time"] = clamp_end_time(eff_start, end_ts)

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
                self.max_ts or EPOCH_ISO,
                trajectory=end_patch,
            )
        return self.events


__all__ = [
    "AGENT_NAME",
    "OPENCODE_EXT_NAMESPACE",
    "_OpenCodeEventBuilder",
    "clamp_end_time",
    "duration_ms_from_epoch",
    "duration_ms_from_iso",
]
