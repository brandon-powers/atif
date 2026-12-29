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

"""End-to-end stream and translator tests for OpenCode (V1, V2, and ``run --format json``)."""

from __future__ import annotations

import io
import json
import random
from pathlib import Path
from typing import Any

import pytest

from atif import adapters
from atif.adapters._common._helpers import parse_iso_time
from atif.adapters.opencode.translator import translate_opencode_to_atif_events
from atif.adapters.protocol import ConvertOptions

from .helpers_opencode import (
    _T0,
    _T_ALT,
    _T_V1,
    FIXTURES,
    _assert_valid_doc,
    _assert_valid_events,
    _msg,
    _rj_stream,
    _rje,
    _tm,
    _v2,
)

_OC_FIXTURES = FIXTURES / "opencode"


def _load(raw: bytes | str) -> Any:
    return adapters.load_bytes(raw, from_format="opencode")


def _mod(mid: str = "m1", pid: str = "p1", var: str = "") -> dict[str, str]:
    return {"id": mid, **({"providerID": pid} if pid else {}), **({"variant": var} if var else {})}


def _txt(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}


def _err(etype: str, msg: str = "err") -> dict[str, str]:
    return {"type": etype, "message": msg}


def _asst(
    mid: str, content: list[dict[str, Any]], t: int | None = None, end: int | None = None, **kw: Any
) -> dict[str, Any]:
    return _msg(mid, "assistant", t, end, content=content, **kw)


def _v1(
    sid: str, msgs: list[dict[str, Any]], *, directory: str = "/repo", time: Any = None
) -> bytes:
    hdr = {"id": sid, "directory": directory, "time": time or {"created": _T0}}
    return json.dumps({"info": hdr, "messages": msgs}).encode()


def _v1_msg(
    mid: str,
    role: str,
    parts: list[dict[str, Any]],
    t: int = _T0,
    end: int | None = None,
    **kw: Any,
) -> dict[str, Any]:
    tm = kw.pop("time", None)
    return {
        "info": {"id": mid, "role": role, "time": _tm(t, end) if tm is None else tm, **kw},
        "parts": parts,
    }


def test_v1_export_and_run_json_streams(tmp_path: Path) -> None:
    """V1 export JSON and ``opencode run --format json`` NDJSON detect and validate strictly."""
    docs: dict[str, Any] = {}
    for stem in ("v1_export", "run_json"):
        raw = (_OC_FIXTURES / f"{stem}.jsonl").read_bytes()
        assert adapters.detect_adapter_bytes(raw) == "opencode"
        _assert_valid_events(tmp_path, list(adapters.iter_events_bytes(raw)), stem)
        docs[stem] = adapters.load_bytes(raw)
        _assert_valid_doc(tmp_path, docs[stem], stem)

    v1_steps = docs["v1_export"].trajectories[0].steps
    assert [s.source for s in v1_steps] == ["user", "agent", "system", "agent"]
    denied = v1_steps[1].actions[0]
    assert denied.errored is True
    assert denied.approval is not None and denied.approval.decision == "rejected"
    assert v1_steps[2].compaction is not None and v1_steps[2].compaction.trigger == "limit"

    run_traj = docs["run_json"].trajectories[0]
    assert run_traj.trajectory.agent.name == "opencode" and len(run_traj.steps) == 1
    canon = run_traj.steps[0].actions[0].canonical
    assert canon is not None and canon.type == "shell_command"


def test_v2_special_messages_compaction_shell_and_switches(tmp_path: Path) -> None:
    """V2 compaction, user shell escapes, and model/outcome switches convert cleanly."""
    t, gem = _T0, _mod("gemini-2.5-pro", "google")
    toks = {"input": 40, "output": 10, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    sh = _msg(
        "m2",
        "shell",
        t + 1000,
        t + 2000,
        shellID="sh_1",
        command="uname -s",
        status="completed",
        exit=0,
        output="Linux\n",
    )
    comp = _msg(
        "m3",
        "compaction",
        t + 3000,
        status="completed",
        reason="manual",
        summary="Compacted.",
        cost=0.0002,
        tokens=toks,
    )
    asst = _asst(
        "m5",
        [_txt("Aborted.")],
        t + 5000,
        t + 6000,
        agent="build",
        model=gem,
        error=_err("aborted", "Step interrupted"),
    )
    msgs = [
        _msg("m1", "user", t, text="Start"),
        sh,
        comp,
        _msg("m4", "model-switched", t + 4000, model=gem),
        asst,
        _msg("m6", "idle", t + 6000, outcome="interrupted"),
    ]
    raw = _v2(
        "ses_special_001",
        msgs,
        projectID="proj_s",
        location={"directory": "/workspace/a"},
        time=_tm(t, t + 10000),
    )
    doc = _load(raw)
    _assert_valid_doc(tmp_path, doc, "special_v2")
    traj = doc.trajectories[0]
    assert traj.trajectory.status == "cancelled"
    assert [s.source for s in traj.steps] == ["user", "user", "system", "agent"]
    sh_canon = traj.steps[1].actions[0].canonical
    assert sh_canon is not None and sh_canon.type == "shell_command"
    assert traj.steps[2].compaction is not None and traj.steps[2].compaction.trigger == "manual"
    assert traj.steps[3].stop_reason == "cancelled"
    assert traj.steps[3].model is not None and traj.steps[3].model.name == "gemini-2.5-pro"
    meta_models = [
        ev["event"]["trajectory"]["agent"]["model"]["name"]
        for ev in adapters.iter_events_bytes(raw, from_format="opencode")
        if "model" in ev["event"].get("trajectory", {}).get("agent", {})
    ]
    assert "gemini-2.5-pro" in meta_models


def test_v2_fork_shell_compaction_and_model_switch(tmp_path: Path) -> None:
    """Covers fork.boundary, shell states, cancelled/failed compaction, and model switches."""
    t = _T_ALT
    wf_st = {
        "status": "completed",
        "input": {"url": "https://example.com"},
        "metadata": {"code": 200, "status": 200},
        "output": "ok",
        "time": {"start": t + 1000},
    }
    wf_tool = {
        "type": "tool",
        "callID": "wf_1",
        "tool": "webfetch",
        "executed": True,
        "state": wf_st,
    }
    a1_c = [{"type": "reasoning", "text": "", "signature": "sig_redacted_1"}, wf_tool]
    m1 = _asst(
        "msg_1",
        a1_c,
        t + 1000,
        t + 5000,
        model=_mod("claude-4", "anthropic", "high"),
        finish="tool-calls",
        cost=0.002,
        tokens={"input": 10, "output": 5},
    )
    m2 = _asst(
        "msg_2",
        [_txt("done")],
        t + 11000,
        t + 12000,
        model=_mod("gpt-5", ""),
        finish="stop",
        cost=0.0,
        tokens={"input": 20, "output": 10},
    )
    cf = _msg(
        "msg_comp_fail",
        "compaction",
        t + 10000,
        status="failed",
        reason="auto",
        error=_err("error", "compaction failed"),
    )
    cc = _msg(
        "msg_comp_cancel",
        "compaction",
        t + 10500,
        status="aborted",
        reason="manual",
    )
    msgs = [
        m1,
        _msg("msg_sh_to", "shell", t + 6000, command="sleep 99", status="timeout"),
        _msg("msg_sh_run", "shell", t + 7000, command="tail -f log", status="running"),
        _msg("msg_sh_ex", "shell", t + 8000, command="echo hi", status="exited"),
        _msg("msg_comp_run", "compaction", t + 9000, status="running"),
        cf,
        cc,
        m2,
    ]
    v2_raw = _v2(
        "ses_reg_v2",
        msgs,
        t0=t,
        projectID="proj_r",
        outcome="failed",
        fork={"sessionID": "ses_parent_01", "boundary": "msg_b1"},
        model=_mod("claude-4", "anthropic"),
    )
    doc = _load(v2_raw.decode())
    _assert_valid_doc(tmp_path, doc, "v2_reg")
    tr = doc.trajectories[0]
    assert tr.trajectory.extensions is not None
    assert tr.trajectory.extensions["ai.opencode"]["fork_boundary"] == "msg_b1"
    assert tr.trajectory.status == "failed"
    fm = tr.trajectory.final_metrics
    assert fm is not None and fm.total_cost_usd == pytest.approx(0.002)
    step1 = tr.steps[0]
    assert step1.content[0].reasoning is not None
    assert step1.content[0].reasoning.signature == "sig_redacted_1"
    assert step1.actions[0].executor == "provider"
    assert step1.actions[0].errored is False and step1.end_time == "2024-10-30T10:00:05Z"
    sh_steps = [s for s in tr.steps if s.source == "user" and s.actions]
    sh0 = sh_steps[0].actions[0]
    assert sh0.errored is True and sh0.error is not None and sh0.error.code == "timeout"
    assert sh_steps[1].actions[0].errored is None and sh_steps[2].actions[0].errored is None
    comp_steps = [s for s in tr.steps if s.compaction is not None]
    assert [s.stop_reason for s in comp_steps] == ["errored", "cancelled"]
    assert comp_steps[0].compaction is not None and comp_steps[0].compaction.boundary is None
    # Provider-less model switch must not leave mismatched (gpt-5, anthropic) at trajectory level.
    assert tr.trajectory.agent.model is not None
    assert (tr.trajectory.agent.model.name, tr.trajectory.agent.model.provider) == (
        "claude-4",
        "anthropic",
    )
    last_model = tr.steps[-1].model
    assert last_model is not None and last_model.name == "gpt-5"
    assert last_model.provider is None and not last_model.parameters

    # Subsequent switch with explicit provider updates trajectory.agent.model and clears parameters.
    m3 = _asst(
        "msg_3", [_txt("final")], t + 13000, t + 14000, model=_mod("gpt-5", "openai"), finish="stop"
    )
    doc3 = _load(_v2("ses_sw3", [m1, m2, m3], t0=t, projectID="p").decode())
    am3 = doc3.trajectories[0].trajectory.agent.model
    assert am3 is not None and (am3.name, am3.provider) == ("gpt-5", "openai")
    assert not am3.parameters


def test_v2_length_finish_omits_terminal_status() -> None:
    """Status omitted when finish='length' so Phase 3 derives (not forced 'completed')."""
    t = _T_ALT
    len_msg = _asst("msg_l1", [_txt("trunc")], t + 1000, t + 2000, finish="length")
    len_raw = _v2("ses_len_1", [len_msg], t0=t, projectID="p")
    len_evs = list(adapters.iter_events_bytes(len_raw.decode(), from_format="opencode"))
    assert not any(
        "status" in ev.get("event", {}).get("trajectory", {})
        for ev in len_evs
        if ev.get("event", {}).get("event_id", "").startswith("oc-end")
    )


def test_run_json_nested_metadata_and_abort(tmp_path: Path) -> None:
    """run --format json handles double-nested metadata, content output, and abort errors."""
    t = _T_ALT
    run_meta = {"metadata": {"exit": 3, "truncated": False}, "content": [_txt("boom")]}
    run_st = {
        "status": "completed",
        "input": {"command": "exit 3"},
        "metadata": run_meta,
        "time": {"start": t + 1000, "end": t + 2000},
    }
    run_raw = _rj_stream(
        _rje("step_start", "ses_run_reg", t, "m1"),
        _rje(
            "tool_use",
            "ses_run_reg",
            t + 1000,
            "m1",
            {"callID": "c1", "tool": "shell", "state": run_st},
        ),
        _rje("error", "ses_run_reg", t + 3000, error=_err("aborted", "User interrupted")),
    )
    run_doc = _load(run_raw)
    _assert_valid_doc(tmp_path, run_doc, "run_reg")
    rt = run_doc.trajectories[0]
    act = rt.steps[0].actions[0]
    assert act.errored is True and act.output[0].text == "boom"
    assert rt.steps[0].stop_reason == "cancelled" and rt.trajectory.status == "cancelled"


def test_v1_deferred_compaction_patch_and_retry_grouping(tmp_path: Path) -> None:
    """V1 keeps mid-message patch and leading retry attached without empty steps or double cost."""
    t = _T_ALT
    a1_parts = [
        {"type": "retry", "attempt": 2},
        {"type": "step-start"},
        _txt("t1"),
        {"type": "step-finish", "cost": 0.002, "reason": "tool-calls"},
        {"type": "patch", "files": ["a.py"]},
        {"type": "step-start"},
        _txt("t2"),
        {"type": "step-finish", "reason": "stop"},
    ]
    v1_u = _v1_msg(
        "msg_u1",
        "user",
        [_txt("hi"), {"type": "compaction", "auto": True}],
        t,
        sessionID="ses_v1_reg",
    )
    v1_a = _v1_msg(
        "msg_a1", "assistant", a1_parts, t + 1000, t + 5000, sessionID="ses_v1_reg", cost=0.005
    )
    raw = _v1("ses_v1_reg", [v1_u, v1_a], time={"created": t}).decode()
    raw_evs = list(adapters.iter_events_bytes(raw, from_format="opencode"))
    assert len([e for e in raw_evs if e["event"]["event_id"].startswith("oc-agent")]) == 2
    v1_loaded = _load(raw)
    _assert_valid_doc(tmp_path, v1_loaded, "v1_reg")
    v1_steps = v1_loaded.trajectories[0].steps
    assert v1_steps[0].source == "user" and v1_steps[1].compaction is not None
    assert v1_steps[2].metrics is not None and v1_steps[2].metrics.cost_usd == pytest.approx(0.002)
    assert v1_steps[2].metrics.retry_count == 2
    assert v1_steps[2].extensions is not None
    assert v1_steps[2].extensions["ai.opencode"]["patches"] == [{"hash": "", "files": ["a.py"]}]
    assert v1_steps[3].metrics is None or v1_steps[3].metrics.cost_usd is None


def test_subagent_task_detached_and_derived_children(tmp_path: Path) -> None:
    """Detached background subagents set task_detached/task_id; multi-session derives children."""
    t = _T0

    def _parent(output: str, metadata: dict[str, Any] | None = None) -> bytes:
        state: dict[str, Any] = {
            "status": "completed",
            "input": {"agent": "explore", "prompt": "check tests"},
            "output": output,
            "time": {"start": t + 500, "end": t + 600},
            **({"metadata": metadata} if metadata else {}),
        }
        tool = {"type": "tool", "id": "call_bg_sub", "tool": "subagent", "state": state}
        a = _asst(
            "msg_2", [tool], t + 100, t + 700, agent="build", model=_mod("mock-coder", "localmock")
        )
        return _v2(
            "ses_parent_bg", [_msg("msg_1", "user", t, text="spawn reviewer"), a], version="2.6.7"
        )

    bg_text = (
        "The subagent is working in the background (sessionID: ses_child_bg). "
        "You will receive a result later."
    )
    u3 = [_msg("msg_3", "user", t + 1000, text="check tests")]
    child = _v2(
        "ses_child_bg", u3, t0=t + 1000, parentID="ses_parent_bg", version="2.6.7", agent="explore"
    )
    doc = adapters.load_bytes(_parent(bg_text) + b"\n" + child + b"\n")
    _assert_valid_doc(tmp_path, doc, "subagent_detached_multi")
    parent_traj, child_traj = doc.trajectories
    act = parent_traj.steps[1].actions[0]
    assert act.task_detached is True and act.task_id == "ses_child_bg"
    assert act.canonical is not None and act.canonical.type == "subagent"
    assert parent_traj.trajectory.child_trajectory_ids == ["ses_child_bg"]
    assert child_traj.trajectory.parent_trajectory_id == "ses_parent_bg"
    assert child_traj.trajectory.parent_reason == "subagent"

    # metadata.status == "running" marks detached launch without wording dependency.
    meta_raw = _parent("launched", {"status": "running", "sessionID": "ses_child_meta"})
    act_meta = adapters.load_bytes(meta_raw).trajectories[0].steps[1].actions[0]
    assert act_meta.task_detached is True and act_meta.task_id == "ses_child_meta"


def test_translator_status_chronology_and_turn_regressions(tmp_path: Path) -> None:
    """Covers idle/context_limit, stale errors, chronology clamp, turn splits, and V1/run edges."""
    t = _T0
    # 1. V2 context_overflow + idle(failed) keeps status=context_limit & error; fork fallback;
    # aborted compaction, cancelled shell, empty refused step, missing created chronology clamp.
    ovf_err = _err("context_overflow", "context length exceeded")
    ovf_msgs = [
        _msg("msg_1", "user", t + 1000, text="go"),
        _asst("msg_2", [], t + 2000, t + 2500, model=_mod(), finish="content_filter"),
        _msg("msg_3", "shell", t + 3000, t + 3100, command="sleep 10", status="cancelled"),
        _msg(
            "msg_4",
            "compaction",
            t + 4000,
            status="aborted",
            error={"code": "aborted", "message": "aborted"},
        ),
        _asst("msg_5", [_txt("partial")], None, t + 1500, model=_mod(), error=ovf_err),
        _msg("msg_6", "idle", t + 5000, outcome="failed"),
    ]
    doc_ovf = adapters.load_bytes(
        _v2("ses_ovf_01", ovf_msgs, fork={}, fork_session_id="ses_fork_src")
    )
    _assert_valid_doc(tmp_path, doc_ovf, "v2_ovf")
    traj = doc_ovf.trajectories[0]
    assert traj.trajectory.parent_trajectory_id == "ses_fork_src"
    assert traj.trajectory.parent_reason == "fork" and traj.trajectory.status == "context_limit"
    assert traj.trajectory.error is not None and traj.trajectory.error.code == "context_overflow"
    assert traj.steps[1].source == "agent" and traj.steps[1].stop_reason == "refused"
    assert traj.steps[2].actions[0].errored is True
    assert traj.steps[3].compaction is not None and traj.steps[3].stop_reason == "cancelled"

    # 2. Stale terminal error is cleared by a subsequent user step.
    stale_msgs = [
        _asst(
            "msg_a",
            [_txt("err")],
            t + 1000,
            t + 1500,
            model=_mod(),
            error=_err("api_error", "HTTP 500"),
        ),
        _msg("msg_u", "user", t + 2000, text="retry please"),
    ]
    doc_stale = adapters.load_bytes(_v2("ses_stale_01", stale_msgs))
    _assert_valid_doc(tmp_path, doc_stale, "v2_stale")
    assert doc_stale.trajectories[0].trajectory.error is None

    # 3. V1 empty step-finish.tokens falls back to info.tokens; tool-less turns stay separate.
    v1_parts = [
        {"type": "step-start"},
        _txt("first turn"),
        {"type": "step-start"},
        _txt("second turn"),
        {"type": "step-finish", "reason": "stop", "tokens": {}},
    ]
    v1_kw = {
        "sessionID": "ses_v1_edge",
        "modelID": "m1",
        "providerID": "p1",
        "tokens": {"input": 30, "output": 12},
    }
    v1_m = _v1_msg("msg_a1", "assistant", v1_parts, t + 1000, t + 3000, **v1_kw)
    doc_v1 = adapters.load_bytes(_v1("ses_v1_edge", [v1_m], directory="/w"))
    _assert_valid_doc(tmp_path, doc_v1, "v1_edge")
    v1_steps = doc_v1.trajectories[0].steps
    assert len(v1_steps) == 2 and v1_steps[1].metrics is not None
    assert v1_steps[1].metrics.input_tokens == 30

    # 4. run-json msg_id switch after empty step_start+retry keeps 1 step; error sets stop_reason.
    sid = "ses_run_edge"
    run_evs = (
        _rje("step_start", sid, t, "msg_1"),
        _rje("retry", sid, t + 100, "msg_1", attempt=2),
        _rje("text", sid, t + 200, "msg_2", {"text": "recovered"}),
        _rje("step_finish", sid, t + 300, "msg_2", {"reason": "stop"}),
        _rje("retry", sid, t + 400, "msg_3", attempt=3),
        _rje("error", sid, t + 500, error=_err("api_error", "rate limited")),
        _rje("text", sid, t + 600, "msg_4", {"text": "after error"}),
        _rje("step_finish", sid, t + 700, "msg_4", {"reason": "stop"}),
    )
    doc_run = adapters.load_bytes(_rj_stream(*run_evs))
    _assert_valid_doc(tmp_path, doc_run, "run_edge")
    run_steps = doc_run.trajectories[0].steps
    assert [s.source for s in run_steps] == ["agent", "system", "agent"]
    assert run_steps[0].metrics is not None and run_steps[0].metrics.response_id == "msg_2"
    assert run_steps[0].metrics.retry_count is None and run_steps[1].stop_reason == "errored"
    assert run_steps[2].metrics is not None and run_steps[2].metrics.retry_count is None


def test_v1_parts_model_switches_backfill_and_hybrid_retry(tmp_path: Path) -> None:
    """Covers subtask/patch/retry/file V1 parts, provider/variant switch, backfill, hybrid V2."""
    t = _T0
    v1_parts = [
        {"type": "step-start"},
        {"type": "retry", "attempt": 2},
        {"type": "subtask", "id": "s1", "agent": "explore", "prompt": "scan"},
        _txt("ok"),
        {"type": "step-finish", "reason": "stop"},
        {"type": "patch", "hash": "abc", "files": ["a.py"]},
    ]
    v1_msgs = [
        _v1_msg("m_s", "system", []),
        _v1_msg("m_u", "user", [{"type": "file", "url": "data:image/png;base64,AA=="}], t + 1),
        _v1_msg("m_a", "assistant", v1_parts, t + 2, t + 9, modelID="m1", providerID="p1"),
    ]
    v1_raw = _v1("ses_v1_cov", v1_msgs)
    _assert_valid_events(tmp_path, translate_opencode_to_atif_events(v1_raw.decode()), "v1_cov_ev")
    s_v1 = adapters.load_bytes(v1_raw).trajectories[0].steps
    assert [s.source for s in s_v1] == ["user", "agent"] and s_v1[0].content[0].type == "image"
    assert s_v1[1].actions[0].canonical and s_v1[1].actions[0].canonical.type == "subagent"
    assert s_v1[1].metrics and s_v1[1].metrics.retry_count == 2
    assert s_v1[1].extensions and s_v1[1].extensions["ai.opencode"]["patches"] == [
        {"hash": "abc", "files": ["a.py"]}
    ]

    mods = (_mod("m1", "p1", "low"), _mod("m1", "p2"), _mod("m1", "p2", "high"))
    sw_msgs = [
        _asst(f"msg_{k}", [_txt("x")], t + k * 2, t + k * 2 + 1, model=m)
        for k, m in enumerate(mods, 1)
    ]
    meta_models = [
        e["event"]["trajectory"]["agent"]["model"]
        for e in adapters.iter_events_bytes(_v2("ses_sw", sw_msgs, projectID="p"))
        if e["event"]["event_id"].startswith("oc-meta-")
    ]
    assert meta_models == [
        {"name": "m1", "provider": "p2", "parameters": {"variant": "low"}},
        {"name": "m1", "provider": "p2", "parameters": {"variant": "high"}},
    ]

    bf_tool = {
        "type": "tool",
        "id": "c1",
        "name": "list",
        "state": {"status": "completed", "input": {"path": "/r"}},
    }
    bf_msgs = [_asst("msg_1", [bf_tool], model=_mod()), _msg("msg_2", "user", t, text="late")]
    bf_evs = translate_opencode_to_atif_events(
        _v2("ses_bf", bf_msgs, t0=None, projectID="p").decode()
    )
    _assert_valid_events(tmp_path, bf_evs, "backfill")
    ag = next(e for e in bf_evs if e["event"]["event_id"].startswith("oc-agent-"))
    tl = next(e for e in bf_evs if e["event"]["event_id"].startswith("oc-tool-"))
    assert ag["event"]["step"]["actions"][0]["start_time"] == "2025-10-30T10:00:00Z"
    assert tl["event"]["action"]["end_time"] == "2025-10-30T10:00:00Z"

    # Negative msg.retry.attempt falls back to acc.retry_count; hybrid patch/compaction drained.
    hy_parts = [
        _txt("done"),
        {"type": "retry", "attempt": 3},
        {"type": "patch", "hash": "abc", "files": ["a.py"]},
        {"type": "compaction", "auto": True},
    ]
    hy_m = _asst("a1", hy_parts, t, t + 1000, model=_mod(), retry={"attempt": -1})
    hy_doc = _load(_v2("ses_hybrid", [hy_m], projectID="p1"))
    _assert_valid_doc(tmp_path, hy_doc, "hybrid_v2")
    hy_steps = hy_doc.trajectories[0].steps
    assert hy_steps[0].metrics is not None and hy_steps[0].metrics.retry_count == 3
    assert hy_steps[0].extensions is not None and hy_steps[0].extensions["ai.opencode"]["patches"]
    assert any(s.compaction is not None for s in hy_steps)


@pytest.mark.parametrize(
    ("sid", "idles", "expect_status", "expect_err"),
    [
        ("i0", [("failed", "context_overflow")], "context_limit", "context_overflow"),
        ("i1", [("failed", "api_error")], "failed", "api_error"),
        ("i2", [(None, "api_error")], "failed", "api_error"),
        ("ab_idle", [("failed", "MessageAbortedError")], "cancelled", None),
        ("stale_err", [("failed", "APIError"), ("interrupted", None)], "cancelled", False),
        ("exp_cancel", [("cancelled", "ContextOverflowError")], "cancelled", None),
    ],
)
def test_v2_idle_outcome_and_error_precedence(
    sid: str,
    idles: list[tuple[str | None, str | None]],
    expect_status: str,
    expect_err: str | bool | None,
) -> None:
    """V2 idle outcome, error classification, and stale-error clearing."""
    msgs = [_msg("u1", "user", _T0, text="go")] + [
        _msg(
            f"i{k}",
            "idle",
            _T0 + k * 1000,
            **({"outcome": oc} if oc else {}),
            **({"error": _err(et)} if et else {}),
        )
        for k, (oc, et) in enumerate(idles, 1)
    ]
    traj = _load(_v2(f"ses_{sid}", msgs, projectID="p1")).trajectories[0].trajectory
    assert traj.status == expect_status
    if expect_err is False:
        assert traj.error is None
    elif isinstance(expect_err, str):
        assert traj.error is not None and traj.error.code == expect_err


def test_v2_empty_assistant_preserves_idle_outcome() -> None:
    """An empty trailing V2 assistant message preserves a prior idle(interrupted) outcome."""
    t = _T0
    msgs = [
        _asst("a1", [_txt("partial")], t, t + 500, model=_mod(), error=_err("APIError", "boom")),
        _msg("i1", "idle", t + 600, outcome="interrupted"),
        _asst("a2", [], t + 700),
    ]
    traj = _load(_v2("ses_empty_idle", msgs, projectID="p1")).trajectories[0].trajectory
    assert traj.status == "cancelled"


@pytest.mark.parametrize("with_text", [True, False])
@pytest.mark.parametrize("reason", ["error", "stop"])
def test_run_json_error_before_step_finish(tmp_path: Path, with_text: bool, reason: str) -> None:
    """run-json error followed by step_finish keeps 1 step and retains failed status + error."""
    t, sid = _T0, "ses_rj_err"
    evs = [_rje("step_start", sid, t, "m1")]
    if with_text:
        evs.append(_rje("text", sid, t + 100, "m1", {"text": "hi"}))
    err_ev = _rje(
        "error", sid, t + 200, "m1", error={"name": "APIError", "data": {"message": "boom"}}
    )
    fin_ev = _rje(
        "step_finish",
        sid,
        t + 300,
        "m1",
        {"reason": reason, "tokens": {"input": 100, "output": 20}},
    )
    doc = _load(_rj_stream(*evs, err_ev, fin_ev))
    _assert_valid_doc(tmp_path, doc, f"rj_err_{int(with_text)}_{reason}")
    assert len(doc.trajectories[0].steps) == 1
    traj = doc.trajectories[0].trajectory
    assert traj.status == "failed" and traj.error is not None and traj.error.code == "APIError"


def test_run_json_abort_pending_shell_and_nan_stream(tmp_path: Path) -> None:
    """Covers standalone abort stop_reason, unknown shell status, and NaN-safe import_stream."""
    t = _T0
    ab_doc = _load(
        _rj_stream(_rje("error", "ses_ab", t, error=_err("MessageAbortedError", "stop")))
    )
    assert ab_doc.trajectories[0].trajectory.status == "cancelled"
    assert ab_doc.trajectories[0].steps[0].stop_reason == "cancelled"

    pend_msg = _msg("m1", "shell", t, command="echo wait", status="pending")
    pend_doc = _load(_v2("ses_pend", [pend_msg], projectID="p1"))
    assert pend_doc.trajectories[0].steps[0].actions[0].end_time is None

    nan_raw = (
        '{"info":{"id":"ses_nan","projectID":"p1","time":{"created":'
        + str(t)
        + '}},"messages":[{"id":"a1","type":"assistant","model":{"id":"m","providerID":"p"},'
        '"content":[{"type":"tool","id":"c1","name":"bash","state":{"status":"completed",'
        '"input":{"command":"echo","x":NaN}}}],"time":{"created":' + str(t) + "}}]}"
    ).encode()
    dest = io.BytesIO()
    res = adapters.convert_stream(
        io.BytesIO(nan_raw), dest, from_format="opencode", to_format="atif-e@2.0"
    )
    assert res.records_written >= 1 and b"null" in dest.getvalue()
    assert b"NaN" not in dest.getvalue()
    _assert_valid_doc(tmp_path, _load(nan_raw), "nan_safe")


def test_anonymous_export_collision_and_convert_options() -> None:
    """Anonymous multi-session exports stay distinct; ConvertOptions applies only to single."""
    t = _T0
    exp1 = {
        "info": {"directory": "/repo", "time": {"created": t}},
        "messages": [{"id": "msg_1", "type": "user", "text": "one", "time": {"created": t}}],
    }
    exp2 = {
        "info": {"directory": "/repo", "time": {"created": t}},
        "messages": [{"id": "msg_2", "type": "user", "text": "two", "time": {"created": t}}],
    }
    multi_raw = (json.dumps(exp1) + "\n" + json.dumps(exp2)).encode()
    multi_evs = list(
        adapters.iter_events_bytes(
            multi_raw,
            from_format="opencode",
            options=ConvertOptions(session_id="override-s", trajectory_id="override-t"),
        )
    )
    tids = {ev["trajectory_id"] for ev in multi_evs}
    assert len(tids) == 2 and "override-t" not in tids

    single_evs = list(
        adapters.iter_events_bytes(
            json.dumps(exp1).encode(),
            from_format="opencode",
            options=ConvertOptions(session_id="override-s", trajectory_id="override-t"),
        )
    )
    assert {ev["session_id"] for ev in single_evs} == {"override-s"}
    assert {ev["trajectory_id"] for ev in single_evs} == {"override-t"}


def test_seeded_fuzz_determinism_and_invariants(tmp_path: Path) -> None:
    """Seeded fuzz over 60 V1/V2/run-json sessions enforces determinism, ordering, and validity."""
    rng, t, translated = random.Random(20261228), _T0, 0
    ch = rng.choice
    diffs = [
        "*** Begin Patch\n*** Add File: a.py\n+x\n*** End Patch",
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-o\n+n\n",
        "",
    ]
    errs: list[Any] = [
        None,
        _err("api_error", "boom"),
        _err("context_overflow", "context length exceeded"),
        _err("aborted", "User aborted"),
        {"code": "E1", "data": {"message": "x"}},
        "weird",
        True,
        {},
    ]

    def _rt() -> dict[str, int]:
        return {
            k: t + rng.randint(-5000, 5000)
            for k, p in (("created", 0.3), ("completed", 0.4))
            if rng.random() > p
        }

    def _v2_msg(j: int) -> dict[str, Any]:
        mt, mid = ch(["user", "assistant", "shell", "compaction", "idle"]), f"msg_{j}"
        if mt == "user":
            return _msg(mid, "user", text=ch(["", "hi"]), time=_rt())
        if mt == "shell":
            return _msg(
                mid,
                "shell",
                command="ls",
                status=ch(["completed", "failed", "timeout"]),
                time=_rt(),
            )
        if mt == "compaction":
            return _msg(mid, "compaction", status=ch(["completed", "failed"]), time=_rt())
        if mt == "idle":
            return _msg(
                mid, "idle", outcome=ch(["succeeded", "failed", None]), error=ch(errs), time=_rt()
            )
        st = {
            "status": ch(["completed", "error", "running"]),
            "input": {"command": "echo", "patchText": ch(diffs)},
            "error": ch(errs),
            "time": {"start": t + rng.randint(-2000, 2000), "end": t + rng.randint(-2000, 2000)},
        }
        tool = {"type": "tool", "id": f"c{j}", "name": ch(["bash", "patch", "list"]), "state": st}
        return _msg(
            mid,
            "assistant",
            model=_mod("m1", ch(["p1", "p2"])),
            content=[_txt(ch(["", "ok"])), tool],
            tokens=ch([{}, {"input": 5, "output": 2}]),
            error=ch(errs),
            time=_rt(),
        )

    def _rj_ev(sid: str) -> dict[str, Any]:
        etype = ch(["step_start", "text", "reasoning", "tool_use", "retry", "step_finish", "error"])
        ts, mid = t + rng.randint(-3000, 3000), f"msg_{rng.randint(0, 2)}"
        if etype in ("retry", "error"):
            return _rje(etype, sid, ts, mid, attempt=rng.randint(0, 3), error=ch(errs[:4]))
        if etype == "tool_use":
            cid, tool = f"c{rng.randint(0, 3)}", ch(["bash", "read", "list"])
            st = {
                "status": ch(["completed", "error"]),
                "input": {"command": "echo ok"},
                "output": "ok",
                "error": ch(errs[:3]),
            }
            return _rje(etype, sid, ts, mid, {"id": cid, "tool": tool, "state": st})
        return _rje(etype, sid, ts, mid, {"text": ch(["", "hi"]), "tokens": {}})

    for i in range(60):
        mode, sid = i % 3, f"ses_fz_{i}"
        if mode == 0:
            it = _rt()
            raw = _v2(sid, [_v2_msg(j) for j in range(rng.randint(1, 5))], projectID="pf", time=it)
        elif mode == 1:
            parts = [
                {"type": "step-start"},
                _txt(ch(["", "x"])),
                {"type": "retry", "attempt": rng.randint(0, 3)},
                {"type": "step-finish", "reason": ch(["stop", "tool-calls", None]), "tokens": {}},
            ]
            msgs = [
                _v1_msg(
                    f"msg_{j}",
                    ch(["user", "assistant", "system"]),
                    parts,
                    tokens=ch([{}, {"input": 1, "output": 1}]),
                    error=ch(errs),
                    time=_rt(),
                )
                for j in range(rng.randint(1, 4))
            ]
            raw = _v1(sid, msgs, directory="/w", time=_rt())
        else:
            raw = _rj_stream(*(_rj_ev(sid) for _ in range(rng.randint(1, 6))))
        ev_a = translate_opencode_to_atif_events(raw)
        assert ev_a == translate_opencode_to_atif_events(raw)
        if not ev_a:
            continue
        _assert_valid_events(tmp_path, ev_a, f"fuzz_{i}")
        if not any("step" in e["event"] or "action" in e["event"] for e in ev_a):
            continue
        translated += 1
        for traj in _load(raw).trajectories:
            for step in traj.steps:
                for item in (step, *step.actions):
                    if item.start_time and item.end_time:
                        s_dt, e_dt = parse_iso_time(item.start_time), parse_iso_time(item.end_time)
                        assert s_dt is not None and e_dt is not None and s_dt <= e_dt
    assert translated >= 40


def test_v1_adjacent_text_separation(tmp_path: Path) -> None:
    """Adjacent discrete V1 text parts keep a newline separator after consolidation."""
    msgs = [
        _v1_msg(
            "m_u1",
            "user",
            [_txt("Error: does-not-exist-model/."), _txt("Reply ok.")],
            _T_V1,
            sessionID="ses_txt_sep",
        ),
        _v1_msg(
            "m_a1",
            "assistant",
            [
                _txt("First paragraph."),
                _txt("Second paragraph."),
                {"type": "step-finish", "reason": "stop"},
            ],
            _T_V1 + 1000,
            _T_V1 + 2000,
            sessionID="ses_txt_sep",
        ),
    ]
    doc = _load(_v1("ses_txt_sep", msgs, time={"created": _T_V1}))
    _assert_valid_doc(tmp_path, doc, "txt_sep")
    steps = doc.trajectories[0].steps
    assert steps[0].content[0].text == "Error: does-not-exist-model/.\nReply ok."
    assert steps[1].content[0].text == "First paragraph.\nSecond paragraph."


def test_translator_multiformat_edge_cases(tmp_path: Path) -> None:
    """Covers interleaved run-json, V2 switches/shell/synthetic/skill, and V1 compaction."""
    t = _T0
    interleaved = _rj_stream(
        _rje("step_start", "ses_a", t, part={"id": "p0"}),
        _rje("text", "ses_a", t + 500, part={"id": "p1", "text": "t1"}),
        _rje("step_start", "ses_a", t + 1000, "m2", {"id": "p2"}),
        _rje("retry", "ses_a", t + 1100, "m2", attempt=2),
        _rje("text", "ses_a", t + 1200, "m2", {"id": "p3", "text": "t2"}),
        _rje("background_wait", "ses_a", t + 1300, jobs=["job_1"]),
        _rje("step_finish", "ses_a", t + 1500, "m2", {"id": "p4", "reason": "stop"}),
        _rje("error", "ses_b", t + 2000, error=_err("api_error", "boom")),
    )
    idoc = adapters.load_bytes(interleaved)
    _assert_valid_doc(tmp_path, idoc, "interleaved_run")
    by_id = {tr.trajectory_id: tr for tr in idoc.trajectories}
    assert len(by_id["ses_a"].steps) == 2
    assert by_id["ses_a"].steps[1].metrics and by_id["ses_a"].steps[1].metrics.retry_count == 2
    assert by_id["ses_b"].trajectory.status == "failed"

    syn_meta = {"source": "subagent", "childID": "ses_child", "state": "completed"}
    v2_msgs = [
        _msg("msg_1", "user", t, text="go"),
        _msg("msg_2", "idle", t + 1000, outcome="succeeded"),
        _msg(
            "msg_3",
            "synthetic",
            t + 1500,
            text="<background-result/>",
            description="Child done",
            metadata=syn_meta,
        ),
        _msg(
            "msg_4", "skill", t + 1600, skill="pytest", name="Pytest Guide", text="Run pytest -q."
        ),
        _msg("msg_5", "agent-switched", t + 1700, agent="reviewer"),
        _msg("msg_6", "location-switched", t + 1800, location={"directory": "/workspace/sub"}),
        _msg("msg_7", "shell", t + 1900, command="false", status="failed"),
        _asst(
            "msg_8",
            [_txt("oops")],
            t + 2000,
            t + 2500,
            agent="reviewer",
            model=_mod("mock-m", "mock"),
            error=_err("provider_error", "HTTP 500"),
        ),
    ]
    v2_bytes = _v2("ses_v2_edges", v2_msgs, version="2.6.7")
    loaded_v2 = adapters.load_bytes(v2_bytes)
    _assert_valid_doc(tmp_path, loaded_v2, "v2_edges")
    t_v2 = loaded_v2.trajectories[0]
    assert t_v2.trajectory.status == "failed" and t_v2.trajectory.error is not None
    by_mtype = {
        s.extensions["ai.opencode"]["message_type"]: s.extensions["ai.opencode"]
        for s in t_v2.steps
        if s.extensions and "message_type" in s.extensions.get("ai.opencode", {})
    }
    assert by_mtype["synthetic"]["metadata"]["childID"] == "ses_child"
    assert by_mtype["skill"]["skill_id"] == "pytest"
    assert next(s for s in t_v2.steps if s.actions).actions[0].errored is True
    assert t_v2.trajectory.environments is not None
    assert any(env.cwd == "/workspace/sub" for env in t_v2.trajectory.environments)
    assert any(
        ev["event"]["trajectory"]["agent"].get("role") == "reviewer"
        for ev in adapters.iter_events_bytes(v2_bytes, from_format="opencode")
        if "trajectory" in ev["event"] and "agent" in ev["event"]["trajectory"]
    )

    v1_m = _v1_msg(
        "msg_a_only",
        "assistant",
        [
            {"type": "step-start"},
            _txt("done"),
            {"type": "step-finish", "reason": "stop"},
            {"type": "compaction", "auto": True},
        ],
        t + 1000,
        t + 4000,
        modelID="claude-sonnet-4-5",
        providerID="anthropic",
        path={"cwd": "/workspace/nogit", "root": "/"},
        tokens={"input": 42, "output": 8, "reasoning": 0, "cache": {"read": 0, "write": 0}},
        cost=0.01,
    )
    loaded_v1 = adapters.load_bytes(
        json.dumps(
            {
                "info": {"id": "ses_v1_trail", "version": "1.19.6", "time": _tm(t)},
                "messages": [v1_m],
            }
        ).encode()
    )
    _assert_valid_doc(tmp_path, loaded_v1, "v1_trailing")
    t_v1 = loaded_v1.trajectories[0]
    assert [s.source for s in t_v1.steps] == ["agent", "system"]
    assert t_v1.steps[0].metrics is not None and t_v1.steps[0].metrics.response_id == "msg_a_only"
    assert t_v1.trajectory.environments and t_v1.trajectory.environments[0].vcs is None
