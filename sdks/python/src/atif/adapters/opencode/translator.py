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

"""ATIF v2.0 event translator for OpenCode sessions (V2, V1 legacy, and ``run --format json``)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from atif.adapters._common._helpers import EPOCH_ISO, fallback_id, parse_iso_time, safe_optional_int

from .builder import (
    AGENT_NAME,
    OPENCODE_EXT_NAMESPACE,
    _OpenCodeEventBuilder,
    clamp_end_time,
    duration_ms_from_epoch,
    duration_ms_from_iso,
)
from .norm import (
    as_mapping,
    as_seq,
    convert_opencode_file_part,
    extract_model_tuple,
    extract_opencode_metrics,
    map_outcome_status,
    normalize_error_info,
    terminal_status_for_error,
)
from .parser import OpenCodeSessionPayload, parse_opencode_stream
from .turn_state import _TurnAccumulator, append_text_part


def _turn_time_bounds(
    builder: _OpenCodeEventBuilder,
    turn_parts: Sequence[Mapping[str, Any]],
    step_finish: Mapping[str, Any] | None,
    fallback_end: str = "",
) -> tuple[str, str]:
    best_start, best_start_dt, best_end = "", None, fallback_end
    for part in turn_parts:
        p_time, st_time = (
            as_mapping(part.get("time")),
            as_mapping(as_mapping(part.get("state")).get("time")),
        )
        for raw in (p_time.get("start"), st_time.get("start")):
            if raw is not None and (cand := builder.observe_ts(raw)):
                cand_dt = parse_iso_time(cand)
                if best_start_dt is None or (cand_dt is not None and cand_dt < best_start_dt):
                    best_start, best_start_dt = cand, cand_dt
        for raw in (p_time.get("end"), st_time.get("end")):
            if raw is not None and (cand := builder.observe_ts(raw)):
                best_end = clamp_end_time(best_end, cand) if best_end else cand
    if step_finish is not None:
        sf_time = as_mapping(step_finish.get("time"))
        for raw in (sf_time.get("end"), sf_time.get("completed")):
            if raw is not None and (cand := builder.observe_ts(raw)):
                best_end = clamp_end_time(best_end, cand) if best_end else cand
    return best_start, best_end


def _translate_v2_shell(
    builder: _OpenCodeEventBuilder, msg: Mapping[str, Any], ts: str, time_obj: Mapping[str, Any]
) -> None:
    if not (cmd := str(msg.get("command") or "").strip()):
        return
    builder.ensure_header(ts)
    shell_status = str(msg.get("status") or "").strip().lower()
    ec = safe_optional_int(msg.get("exit"))
    out_raw = msg.get("output")
    out_text = (
        out_raw
        if isinstance(out_raw, str)
        else str(as_mapping(out_raw).get("text") or as_mapping(out_raw).get("output") or "")
    )
    synth_state: dict[str, Any] = {"input": {"command": cmd}, "time": time_obj}
    if out_text:
        synth_state["output"] = out_text
    if ec is not None:
        synth_state["metadata"] = {"exit": ec}
    if shell_status == "running":
        synth_state["status"] = "running"
    elif shell_status in (
        "timeout",
        "killed",
        "error",
        "failed",
        "aborted",
        "cancelled",
        "canceled",
    ):
        synth_state["status"] = "error"
        synth_state["error"] = {"type": shell_status, "message": f"Shell command {shell_status}"}
    elif shell_status in ("", "completed", "exited", "done", "ok", "succeeded"):
        synth_state["status"] = "completed"
    else:
        synth_state["status"] = shell_status
    decl, comp_patch, comp_ts = builder.prepare_tool_pair(
        raw_call_id=str(msg.get("shellID") or msg.get("id") or ""),
        tool_name="shell",
        state=synth_state,
        fallback_ts=ts,
        omit_unknown_errored=True,
    )
    step: dict[str, Any] = {
        "source": "user",
        "content": [
            {"type": "text", "text": f"!{cmd}"},
            {"type": "action", "action_id": decl["action_id"]},
        ],
        "actions": [decl],
    }
    if ts:
        step["start_time"] = ts
    builder.last_idle_outcome = builder.terminal_status = builder.terminal_error = None
    builder.emit("oc-shell-step", ts, step=step)
    if comp_patch is not None:
        builder.emit("oc-shell-res", comp_ts, action=comp_patch)


def _translate_v2_messages(
    builder: _OpenCodeEventBuilder, messages: Sequence[Mapping[str, Any]]
) -> None:
    for msg in messages:
        mtype = str(msg.get("type") or "").lower()
        time_obj = as_mapping(msg.get("time"))
        ts = builder.observe_ts(time_obj.get("created"))

        if mtype == "user":
            builder.ensure_header(ts)
            builder.last_idle_outcome = builder.terminal_status = builder.terminal_error = None
            content: list[dict[str, Any]] = []
            if isinstance(msg.get("text"), str) and msg["text"]:
                content.append({"type": "text", "text": msg["text"]})
            for fitem in as_seq(msg.get("files")):
                if isinstance(fitem, Mapping) and (part := convert_opencode_file_part(fitem)):
                    content.append(part)
            builder.emit_instant_step(
                "oc-user", ts, source="user", content=content or [{"type": "text", "text": ""}]
            )
        elif mtype == "assistant":
            mid, pid, var = extract_model_tuple(msg.get("model"))
            role = str(msg.get("agent") or "").strip()
            builder.ensure_header(ts, model_id=mid, provider_id=pid, variant=var, agent_role=role)
            acc = _TurnAccumulator()
            for item in as_seq(msg.get("content")):
                if isinstance(item, Mapping):
                    acc.add_part(builder, item, ts)
            raw_err = msg.get("error")
            raw_retry = safe_optional_int(as_mapping(msg.get("retry")).get("attempt"))
            retry_count = (
                (raw_retry if raw_retry is not None and raw_retry > 0 else None)
                or acc.retry_count
                or None
            )
            # Note: V2 `completed - created` spans the assistant turn including tool wall time.
            metrics = extract_opencode_metrics(
                as_mapping(msg.get("tokens")) or None,
                cost=msg.get("cost"),
                duration_ms=duration_ms_from_epoch(
                    time_obj.get("created"), time_obj.get("completed")
                ),
                time_to_first_token_ms=duration_ms_from_epoch(
                    time_obj.get("created"), time_obj.get("firstToken")
                ),
                retry_count=retry_count,
            )
            end_ts = builder.observe_ts(time_obj.get("completed")) or ts
            builder.emit_agent_step(
                acc,
                start_ts=ts,
                end_ts=end_ts,
                role=role,
                model_tuple=(mid, pid, var),
                finish=msg.get("finish"),
                err_info=normalize_error_info(raw_err),
                raw_error=raw_err,
                metrics=metrics,
                response_id=str(msg.get("id") or ""),
                extensions={OPENCODE_EXT_NAMESPACE: {"patches": acc.patches}}
                if acc.patches
                else None,
            )
            for comp_trigger, comp_ts in acc.deferred_compactions:
                builder.emit_compaction(end_ts or comp_ts or ts, trigger=comp_trigger)
        elif mtype in ("system", "synthetic", "skill"):
            if not (text := str(msg.get("text") or "")).strip():
                continue
            builder.ensure_header(ts)
            exts: dict[str, Any] | None = None
            if mtype != "system":
                ext_data: dict[str, Any] = {"message_type": mtype}
                for src_k, dst_k in (
                    (("skill", "skill_id"), ("name", "skill_name"))
                    if mtype == "skill"
                    else (("description", "description"),)
                ):
                    if msg.get(src_k):
                        ext_data[dst_k] = str(msg[src_k])
                if (
                    mtype == "synthetic"
                    and isinstance(meta := msg.get("metadata"), Mapping)
                    and meta
                ):
                    ext_data["metadata"] = dict(meta)
                exts = {OPENCODE_EXT_NAMESPACE: ext_data}
            builder.emit_instant_step(
                f"oc-{mtype}",
                ts,
                source="system",
                content=[{"type": "text", "text": text}],
                extensions=exts,
            )
        elif mtype == "shell":
            _translate_v2_shell(builder, msg, ts, time_obj)
        elif mtype == "compaction":
            comp_status = str(msg.get("status") or "").strip().lower()
            if comp_status == "running":
                continue
            builder.ensure_header(ts)
            failed = comp_status in ("failed", "aborted", "cancelled", "canceled")
            builder.emit_compaction(
                ts,
                trigger="manual"
                if str(msg.get("reason") or "auto").lower() == "manual"
                else "limit",
                summary=str(msg.get("summary") or "").strip(),
                metrics=extract_opencode_metrics(
                    as_mapping(msg.get("tokens")) or None, cost=msg.get("cost")
                ),
                error=normalize_error_info(msg.get("error")) if failed else None,
                failed=failed,
            )
        elif mtype == "idle":
            mapped = map_outcome_status(msg.get("outcome"))
            raw_idle_err = msg.get("error")
            idle_err = normalize_error_info(raw_idle_err) if raw_idle_err else None
            if mapped == "completed":
                builder.last_idle_outcome = "completed"
                builder.terminal_status = builder.terminal_error = None
            elif idle_err is not None:
                builder.terminal_error = idle_err
                err_status = terminal_status_for_error(raw_idle_err)
                if mapped == "cancelled":
                    builder.last_idle_outcome = mapped
                elif err_status in ("context_limit", "cancelled") or not mapped:
                    builder.terminal_status = err_status
                    builder.last_idle_outcome = (
                        None if err_status == "context_limit" else err_status
                    )
                else:
                    builder.last_idle_outcome = mapped
            elif mapped:
                if mapped == "failed" and builder.terminal_status == "context_limit":
                    builder.last_idle_outcome = None
                else:
                    if mapped != "failed":
                        builder.terminal_error = None
                    builder.last_idle_outcome = mapped
        elif mtype == "agent-switched" and (new_agent := str(msg.get("agent") or "").strip()):
            builder.ensure_header(ts, agent_role=new_agent)
        elif mtype == "model-switched":
            mid, pid, var = extract_model_tuple(msg.get("model"))
            if mid:
                builder.ensure_header(ts, model_id=mid, provider_id=pid, variant=var)
        elif mtype == "location-switched" and (
            loc_dir := str(as_mapping(msg.get("location")).get("directory") or "").strip()
        ):
            builder.ensure_header(ts, cwd=loc_dir)


def _translate_v1_messages(
    builder: _OpenCodeEventBuilder, messages: Sequence[Mapping[str, Any]]
) -> None:
    for item in messages:
        info, parts = as_mapping(item.get("info")), as_seq(item.get("parts"))
        role = str(info.get("role") or "").lower()
        time_obj = as_mapping(info.get("time"))
        ts = builder.observe_ts(time_obj.get("created"))
        path_obj = as_mapping(info.get("path"))
        msg_cwd = str(path_obj.get("cwd") or "").strip()

        if role == "user":
            builder.ensure_header(ts, cwd=msg_cwd)
            builder.last_idle_outcome = builder.terminal_status = builder.terminal_error = None
            content: list[dict[str, Any]] = []
            deferred_compactions: list[str] = []
            for p in parts:
                if not isinstance(p, Mapping):
                    continue
                ptype = str(p.get("type") or "").lower()
                if (
                    ptype == "text"
                    and p.get("ignored") is not True
                    and isinstance(p.get("text"), str)
                    and p["text"]
                ):
                    append_text_part(content, p["text"])
                elif ptype == "file" and (conv := convert_opencode_file_part(p)):
                    content.append(conv)
                elif ptype == "compaction":
                    deferred_compactions.append("limit" if p.get("auto") is not False else "manual")
            if content:
                builder.emit_instant_step("oc-user", ts, source="user", content=content)
            for comp_trigger in deferred_compactions:
                builder.emit_compaction(ts, trigger=comp_trigger)
            continue

        if role != "assistant":
            continue

        mid, pid, var = (
            str(info.get("modelID") or "").strip(),
            str(info.get("providerID") or "").strip(),
            str(info.get("variant") or "").strip(),
        )
        agent_role = str(info.get("agent") or info.get("mode") or "").strip()
        builder.ensure_header(
            ts,
            model_id=mid,
            provider_id=pid,
            variant=var,
            agent_role=agent_role,
            cwd=msg_cwd,
        )

        # Group V1 parts into LLM turns delimited by `step-start` / `step-finish`.
        # Keep trailing non-LLM `compaction`/`patch` parts attached so `is_last` stays accurate.
        turns: list[tuple[list[Mapping[str, Any]], Mapping[str, Any] | None]] = []
        cur_parts: list[Mapping[str, Any]] = []
        for p in parts:
            if not isinstance(p, Mapping):
                continue
            ptype = str(p.get("type") or "").lower()
            if ptype == "step-start":
                if cur_parts:
                    turns.append((cur_parts, None))
                    cur_parts = []
            elif ptype == "step-finish":
                turns.append((cur_parts, p))
                cur_parts = []
            else:
                cur_parts.append(p)
        if cur_parts:
            if turns and all(
                str(p.get("type") or "").lower() in ("compaction", "patch") for p in cur_parts
            ):
                turns[-1][0].extend(cur_parts)
            else:
                turns.append((cur_parts, None))
        elif not turns:
            turns.append(([], None))

        raw_msg_err = info.get("error")
        msg_err = normalize_error_info(raw_msg_err)
        has_sf_tokens = any(
            sf is not None and bool(as_mapping(sf.get("tokens"))) for _, sf in turns
        )
        has_sf_cost = any(sf is not None and sf.get("cost") is not None for _, sf in turns)
        msg_id = str(info.get("id") or "").strip()
        prev_turn_end_ts = ""

        for turn_idx, (turn_parts, step_finish) in enumerate(turns):
            is_last = turn_idx == len(turns) - 1
            last_end = builder.observe_ts(time_obj.get("completed")) if is_last else ""
            earliest_start, turn_end_ts = _turn_time_bounds(
                builder, turn_parts, step_finish, last_end
            )
            step_ts = (
                (ts or earliest_start)
                if turn_idx == 0
                else (earliest_start or prev_turn_end_ts or ts)
            )

            acc = _TurnAccumulator()
            for p in turn_parts:
                acc.add_part(builder, p, step_ts, allow_ignored=True)

            sf_tokens = as_mapping(step_finish.get("tokens")) or None if step_finish else None
            sf_cost = step_finish.get("cost") if step_finish else None
            tokens_src = sf_tokens or (
                as_mapping(info.get("tokens")) or None if is_last and not has_sf_tokens else None
            )
            cost_src = (
                sf_cost
                if sf_cost is not None
                else (info.get("cost") if is_last and not has_sf_cost else None)
            )
            dur_ms = (
                duration_ms_from_epoch(time_obj.get("created"), time_obj.get("completed"))
                if is_last and len(turns) == 1
                else None
            )
            turn_finish = (
                step_finish.get("reason")
                if step_finish and step_finish.get("reason")
                else (
                    info.get("finish")
                    if is_last
                    else ("completed" if (acc.has_content() and not acc.actions) else None)
                )
            )
            builder.emit_agent_step(
                acc,
                start_ts=step_ts,
                end_ts=turn_end_ts,
                role=agent_role,
                model_tuple=(mid, pid, var),
                finish=turn_finish,
                err_info=msg_err if is_last else None,
                raw_error=raw_msg_err if is_last else None,
                metrics=extract_opencode_metrics(
                    tokens_src,
                    cost=cost_src,
                    duration_ms=dur_ms,
                    retry_count=acc.retry_count or None,
                ),
                response_id=msg_id if len(turns) == 1 else "",
                extensions={OPENCODE_EXT_NAMESPACE: {"patches": acc.patches}}
                if acc.patches
                else None,
            )
            for comp_trigger, comp_ts in acc.deferred_compactions:
                builder.emit_compaction(turn_end_ts or comp_ts or step_ts, trigger=comp_trigger)
            prev_turn_end_ts = turn_end_ts or step_ts or prev_turn_end_ts


def _translate_run_json_events(
    builder: _OpenCodeEventBuilder, raw_events: Sequence[Mapping[str, Any]]
) -> None:
    """Translate ``opencode run --format json`` NDJSON events into ATIF-E records."""
    current_msg_id: str | None = None
    acc = _TurnAccumulator()
    turn_start_ts = ""

    def _flush_turn(
        *,
        finish_reason: Any = None,
        tokens: Mapping[str, Any] | None = None,
        cost: Any = None,
        end_ts: str = "",
        err_info: dict[str, Any] | None = None,
        raw_error: Any = None,
    ) -> None:
        nonlocal acc, turn_start_ts
        if (
            not acc.has_content()
            and err_info is None
            and tokens is None
            and cost is None
            and not finish_reason
        ):
            return
        start_ts = turn_start_ts or end_ts
        builder.ensure_header(start_ts)
        eff_start = start_ts or builder.max_ts
        eff_end = clamp_end_time(eff_start, end_ts) if end_ts else ""
        metrics = extract_opencode_metrics(
            tokens,
            cost=cost,
            duration_ms=duration_ms_from_iso(eff_start, eff_end)
            if (eff_start and eff_end)
            else None,
            retry_count=acc.retry_count or None,
        )
        builder.emit_agent_step(
            acc,
            start_ts=start_ts,
            end_ts=eff_end,
            finish=finish_reason,
            err_info=err_info,
            raw_error=raw_error,
            metrics=metrics,
            response_id=current_msg_id or "",
        )
        acc, turn_start_ts = _TurnAccumulator(), ""

    def _close_superseded_turn(ts: str) -> None:
        if acc.has_content():
            _flush_turn(finish_reason="completed" if not acc.actions else None, end_ts=ts)
        else:
            acc.retry_count = 0

    errored_turn = False
    errored_msg_id: str | None = None
    for ev in raw_events:
        etype = str(ev.get("type") or "").lower()
        ts = builder.observe_ts(ev.get("timestamp"))
        part = as_mapping(ev.get("part"))
        msg_id = str(part.get("messageID") or ev.get("messageID") or "").strip()

        if etype == "step_start":
            errored_turn, errored_msg_id = False, None
            _close_superseded_turn(ts)
            current_msg_id, turn_start_ts = msg_id or current_msg_id, ts
            builder.ensure_header(ts)
            continue
        if msg_id and current_msg_id and msg_id != current_msg_id:
            errored_turn, errored_msg_id = False, None
            _close_superseded_turn(ts)
            current_msg_id, turn_start_ts = msg_id, ts
        turn_start_ts = turn_start_ts or ts
        current_msg_id = current_msg_id or msg_id or None

        if etype in ("text", "reasoning", "tool_use"):
            errored_turn, errored_msg_id = False, None
            acc.add_part(builder, part, ts, ptype_override=etype)
        elif etype == "retry":
            acc.add_retry(ev.get("attempt"))
        elif etype == "step_finish":
            if (
                errored_turn
                and not acc.has_content()
                and (not msg_id or not errored_msg_id or msg_id == errored_msg_id)
            ):
                errored_turn, errored_msg_id, current_msg_id = False, None, None
                continue
            errored_turn, errored_msg_id = False, None
            _flush_turn(
                finish_reason=part.get("reason"),
                tokens=as_mapping(part.get("tokens")) or None,
                cost=part.get("cost"),
                end_ts=ts,
            )
            current_msg_id = None
        elif etype == "error":
            raw_err = ev.get("error")
            err_info = normalize_error_info(raw_err)
            if acc.has_content():
                errored_turn = True
                errored_msg_id = msg_id or current_msg_id or None
                _flush_turn(end_ts=ts, err_info=err_info, raw_error=raw_err)
                current_msg_id = None
            elif err_info is not None:
                errored_turn = True
                errored_msg_id = msg_id or current_msg_id or None
                builder.ensure_header(ts)
                builder.terminal_status = terminal_status_for_error(raw_err)
                builder.terminal_error = err_info
                acc.retry_count = 0
                current_msg_id, turn_start_ts = None, ""
                err_content = (
                    [{"type": "text", "text": str(err_info["message"])}]
                    if err_info.get("message")
                    else None
                )
                err_stop = (
                    builder.terminal_status
                    if builder.terminal_status in ("cancelled", "context_limit")
                    else "errored"
                )
                builder.emit_instant_step(
                    "oc-error",
                    ts,
                    source="system",
                    content=err_content,
                    error=err_info,
                    stop_reason=err_stop,
                )

    if acc.has_content():
        _flush_turn(end_ts=builder.max_ts or EPOCH_ISO)


def translate_opencode_session_to_atif_events(
    payload: OpenCodeSessionPayload, *, session_id: str = "", trajectory_id: str = ""
) -> list[dict[str, Any]]:
    """Translate a normalized :class:`OpenCodeSessionPayload` into ATIF v2.0 event dicts."""
    raw_sid = str(payload.info.get("id") or "").strip()
    eff_sid = session_id.strip() or raw_sid or fallback_id("opencode", payload.info)
    builder = _OpenCodeEventBuilder(
        session_id=eff_sid,
        trajectory_id=trajectory_id.strip() or raw_sid or eff_sid,
        info=payload.info,
        schema_version=payload.schema_version,
        vcs=payload.vcs,
    )
    if payload.schema_version == "run-json":
        _translate_run_json_events(builder, payload.events)
    elif payload.schema_version == "v1":
        _translate_v1_messages(builder, payload.messages)
    else:
        _translate_v2_messages(builder, payload.messages)
    return builder.finalize()


def translate_opencode_to_atif_events(
    raw: str | bytes | bytearray | Mapping[str, Any] | Sequence[Any],
    *,
    session_id: str = "",
    trajectory_id: str = "",
    filename: str = "",
) -> list[dict[str, Any]]:
    """Parse and translate an OpenCode export JSON, export JSONL, or run JSONL into ATIF events."""
    del filename
    payloads = parse_opencode_stream(raw, session_id_hint=session_id)
    multi = len(payloads) > 1
    out: list[dict[str, Any]] = []
    for payload in payloads:
        out.extend(
            translate_opencode_session_to_atif_events(
                payload,
                session_id="" if multi else session_id,
                trajectory_id="" if multi else trajectory_id,
            )
        )
    return out


__all__ = [
    "AGENT_NAME",
    "OPENCODE_EXT_NAMESPACE",
    "translate_opencode_session_to_atif_events",
    "translate_opencode_to_atif_events",
]
