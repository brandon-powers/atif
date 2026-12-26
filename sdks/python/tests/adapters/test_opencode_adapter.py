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

import json
from pathlib import Path

import pytest

from atif import adapters

from .helpers_opencode import _assert_valid_doc, _assert_valid_events


def test_v1_export_and_run_json_streams(tmp_path: Path) -> None:
    """V1 export JSON and ``opencode run --format json`` NDJSON detect and validate strictly."""
    v1_export = {
        "info": {
            "id": "ses_v1_exp",
            "projectID": "proj_v1",
            "directory": "/workspace/v1",
            "title": "V1 export test",
            "version": "1.19.6",
            "time": {"created": 1761818400000, "updated": 1761818410000},
        },
        "messages": [
            {
                "info": {
                    "id": "msg_u1",
                    "sessionID": "ses_v1_exp",
                    "role": "user",
                    "time": {"created": 1761818400000},
                },
                "parts": [{"id": "prt_1", "type": "text", "text": "Edit config.toml"}],
            },
            {
                "info": {
                    "id": "msg_a1",
                    "sessionID": "ses_v1_exp",
                    "role": "assistant",
                    "modelID": "claude-sonnet-4-5",
                    "providerID": "anthropic",
                    "agent": "build",
                    "path": {"cwd": "/workspace/v1", "root": "/workspace/v1"},
                    "time": {"created": 1761818401000, "completed": 1761818409000},
                },
                "parts": [
                    {"id": "prt_2", "type": "step-start"},
                    {
                        "id": "prt_3",
                        "type": "tool",
                        "callID": "call_1",
                        "tool": "edit",
                        "state": {
                            "status": "error",
                            "input": {
                                "filePath": "/workspace/v1/config.toml",
                                "oldString": "a = 1",
                                "newString": "a = 2",
                            },
                            "error": "The user rejected permission to edit config.toml",
                            "time": {"start": 1761818402000, "end": 1761818403000},
                        },
                    },
                    {
                        "id": "prt_4",
                        "type": "step-finish",
                        "reason": "tool-calls",
                        "cost": 0.001,
                        "tokens": {
                            "input": 80,
                            "output": 20,
                            "reasoning": 0,
                            "cache": {"read": 10, "write": 0},
                        },
                    },
                    {"id": "prt_5", "type": "compaction", "auto": True},
                    {"id": "prt_6", "type": "step-start"},
                    {"id": "prt_7", "type": "text", "text": "Skipped editing config.toml."},
                    {
                        "id": "prt_8",
                        "type": "step-finish",
                        "reason": "stop",
                        "cost": 0.0005,
                        "tokens": {
                            "input": 60,
                            "output": 10,
                            "reasoning": 0,
                            "cache": {"read": 0, "write": 0},
                        },
                    },
                ],
            },
        ],
    }
    raw_v1 = json.dumps(v1_export).encode("utf-8")
    assert adapters.detect_adapter_bytes(raw_v1) == "opencode"
    v1_events = list(adapters.iter_events_bytes(raw_v1))
    _assert_valid_events(tmp_path, v1_events, "v1_export")
    v1_doc = adapters.load_bytes(raw_v1)
    _assert_valid_doc(tmp_path, v1_doc, "v1_export")

    steps = v1_doc.trajectories[0].steps
    # user, agent(turn 1 with denied edit), system(compaction), agent(turn 2)
    assert [s.source for s in steps] == ["user", "agent", "system", "agent"]
    denied_act = steps[1].actions[0]
    assert denied_act.errored is True
    assert denied_act.approval is not None
    assert denied_act.approval.decision == "rejected"
    assert steps[2].compaction is not None
    assert steps[2].compaction.trigger == "limit"

    # `opencode run --format json` NDJSON stream
    run_jsonl = "\n".join(
        json.dumps(line)
        for line in (
            {
                "type": "step_start",
                "timestamp": 1761818400000,
                "sessionID": "ses_run_001",
                "part": {
                    "id": "p1",
                    "sessionID": "ses_run_001",
                    "messageID": "msg_1",
                    "type": "step-start",
                },
            },
            {
                "type": "reasoning",
                "timestamp": 1761818401000,
                "sessionID": "ses_run_001",
                "part": {
                    "id": "p2",
                    "sessionID": "ses_run_001",
                    "messageID": "msg_1",
                    "type": "reasoning",
                    "text": "Run ls.",
                },
            },
            {
                "type": "tool_use",
                "timestamp": 1761818402000,
                "sessionID": "ses_run_001",
                "part": {
                    "partID": "p3",
                    "sessionID": "ses_run_001",
                    "messageID": "msg_1",
                    "type": "tool",
                    "id": "call_ls",
                    "tool": "shell",
                    "state": {
                        "status": "completed",
                        "input": {"command": "ls"},
                        "output": "README.md\n",
                        "metadata": {"exit": 0},
                        "time": {"start": 1761818401500, "end": 1761818402000},
                    },
                },
            },
            {
                "type": "text",
                "timestamp": 1761818403000,
                "sessionID": "ses_run_001",
                "part": {
                    "id": "p4",
                    "sessionID": "ses_run_001",
                    "messageID": "msg_1",
                    "type": "text",
                    "text": "Found README.md.",
                },
            },
            {
                "type": "step_finish",
                "timestamp": 1761818403500,
                "sessionID": "ses_run_001",
                "part": {
                    "id": "p5",
                    "sessionID": "ses_run_001",
                    "messageID": "msg_1",
                    "type": "step-finish",
                    "reason": "stop",
                    "cost": 0.0003,
                    "tokens": {
                        "input": 50,
                        "output": 10,
                        "reasoning": 5,
                        "cache": {"read": 0, "write": 0},
                    },
                },
            },
        )
    )
    assert adapters.detect_adapter_bytes(run_jsonl) == "opencode"
    run_events = list(adapters.iter_events_bytes(run_jsonl))
    _assert_valid_events(tmp_path, run_events, "run_json")
    run_doc = adapters.load_bytes(run_jsonl)
    _assert_valid_doc(tmp_path, run_doc, "run_json")
    assert run_doc.trajectories[0].trajectory.agent.name == "opencode"
    assert len(run_doc.trajectories[0].steps) == 1
    assert run_doc.trajectories[0].steps[0].actions[0].canonical is not None
    assert run_doc.trajectories[0].steps[0].actions[0].canonical.type == "shell_command"


def test_v2_special_messages_compaction_shell_and_switches(tmp_path: Path) -> None:
    """V2 compaction, user shell escapes, synthetic/skill messages, and switches convert cleanly."""
    payload = {
        "info": {
            "id": "ses_special_001",
            "projectID": "proj_s",
            "location": {"directory": "/workspace/a"},
            "time": {"created": 1761818400000, "updated": 1761818410000},
        },
        "messages": [
            {"id": "m1", "type": "user", "text": "Start", "time": {"created": 1761818400000}},
            {
                "id": "m2",
                "type": "shell",
                "shellID": "sh_1",
                "command": "uname -s",
                "status": "completed",
                "exit": 0,
                "output": "Linux\n",
                "time": {"created": 1761818401000, "completed": 1761818402000},
            },
            {
                "id": "m3",
                "type": "compaction",
                "status": "completed",
                "reason": "manual",
                "summary": "Compacted earlier context.",
                "cost": 0.0002,
                "tokens": {
                    "input": 40,
                    "output": 10,
                    "reasoning": 0,
                    "cache": {"read": 0, "write": 0},
                },
                "time": {"created": 1761818403000},
            },
            {
                "id": "m4",
                "type": "model-switched",
                "model": {"id": "gemini-4-neon", "providerID": "google"},
                "time": {"created": 1761818404000},
            },
            {
                "id": "m5",
                "type": "assistant",
                "agent": "build",
                "model": {"id": "gemini-4-neon", "providerID": "google"},
                "content": [{"type": "text", "text": "Aborted halfway."}],
                "error": {"type": "aborted", "message": "Step interrupted"},
                "time": {"created": 1761818405000, "completed": 1761818406000},
            },
            {
                "id": "m6",
                "type": "idle",
                "outcome": "interrupted",
                "time": {"created": 1761818406000},
            },
        ],
    }
    doc = adapters.load_bytes(json.dumps(payload), from_format="opencode")
    _assert_valid_doc(tmp_path, doc, "special_v2")
    traj = doc.trajectories[0]
    assert traj.trajectory.status == "cancelled"
    assert [s.source for s in traj.steps] == ["user", "user", "system", "agent"]
    assert traj.steps[1].actions[0].canonical is not None
    assert traj.steps[1].actions[0].canonical.type == "shell_command"
    assert traj.steps[2].compaction is not None
    assert traj.steps[2].compaction.trigger == "manual"
    assert traj.steps[3].stop_reason == "cancelled"


def test_translator_edge_cases_and_switches(tmp_path: Path) -> None:
    """Covers fork.boundary str, status derivation, model switch, shell, compaction, run-json."""
    # V2: string fork.boundary, info.outcome preserved, variant backfill & model-switch clear,
    # shell timeout/killed/running/exited, compaction failed/running, redacted reasoning signature.
    v2_doc = {
        "info": {
            "id": "ses_reg_v2",
            "projectID": "proj_r",
            "outcome": "failed",
            "fork": {"sessionID": "ses_parent_01", "boundary": "msg_b1"},
            "model": {"id": "claude-4", "providerID": "anthropic"},
            "time": {"created": 1730282400000},
        },
        "messages": [
            {
                "id": "msg_1",
                "type": "assistant",
                "model": {"id": "claude-4", "providerID": "anthropic", "variant": "high"},
                "time": {"created": 1730282401000, "completed": 1730282405000},
                "finish": "tool-calls",
                "cost": 0.002,
                "tokens": {"input": 10, "output": 5},
                "content": [
                    {"type": "reasoning", "text": "", "signature": "sig_redacted_1"},
                    {
                        "type": "tool",
                        "callID": "wf_1",
                        "tool": "webfetch",
                        "state": {
                            "status": "completed",
                            "input": {"url": "https://example.com"},
                            "metadata": {"code": 200, "status": 200},
                            "output": "ok",
                            "time": {"start": 1730282401000},
                        },
                    },
                ],
            },
            {
                "id": "msg_sh_to",
                "type": "shell",
                "command": "sleep 99",
                "status": "timeout",
                "time": {"created": 1730282406000},
            },
            {
                "id": "msg_sh_run",
                "type": "shell",
                "command": "tail -f log",
                "status": "running",
                "time": {"created": 1730282407000},
            },
            {
                "id": "msg_sh_ex",
                "type": "shell",
                "command": "echo hi",
                "status": "exited",
                "time": {"created": 1730282408000},
            },
            {
                "id": "msg_comp_run",
                "type": "compaction",
                "status": "running",
                "time": {"created": 1730282409000},
            },
            {
                "id": "msg_comp_fail",
                "type": "compaction",
                "status": "failed",
                "reason": "auto",
                "error": {"type": "error", "message": "compaction failed"},
                "time": {"created": 1730282410000},
            },
            {
                "id": "msg_2",
                "type": "assistant",
                "model": {"id": "gpt-5"},
                "time": {"created": 1730282411000, "completed": 1730282412000},
                "finish": "stop",
                "cost": 0.0,
                "tokens": {"input": 20, "output": 10},
                "content": [{"type": "text", "text": "done"}],
            },
        ],
    }
    doc = adapters.load_bytes(json.dumps(v2_doc), from_format="opencode")
    _assert_valid_doc(tmp_path, doc, "v2_reg")
    t = doc.trajectories[0]
    assert t.trajectory.extensions is not None
    assert t.trajectory.extensions["ai.opencode"]["fork_boundary"] == "msg_b1"
    # Explicit info.outcome="failed" is NOT wiped by intermediate or final non-errored steps.
    assert t.trajectory.status == "failed"
    # cost=0.0 preserved so total_cost_usd rolls up cleanly (0.002 + 0.0).
    fm = t.trajectory.final_metrics
    assert fm is not None and fm.total_cost_usd == pytest.approx(0.002)
    # Redacted reasoning signature preserved; webfetch metadata.code=200 NOT errored;
    # step end_time preserved even though tool lacks time.end.
    step1 = t.steps[0]
    assert step1.content[0].reasoning is not None
    assert step1.content[0].reasoning.signature == "sig_redacted_1"
    assert step1.actions[0].errored is False
    assert step1.end_time == "2024-10-30T10:00:05Z"
    # Shell timeout errored=True; running has errored=None; exited w/o exit has errored=None.
    sh_steps = [s for s in t.steps if s.source == "user" and s.actions]
    assert sh_steps[0].actions[0].errored is True
    assert sh_steps[0].actions[0].error is not None
    assert sh_steps[0].actions[0].error.code == "timeout"
    assert sh_steps[1].actions[0].errored is None
    assert sh_steps[2].actions[0].errored is None
    # Compaction running skipped; compaction failed has stop_reason=errored and no replace boundary.
    comp_steps = [s for s in t.steps if s.compaction is not None]
    assert len(comp_steps) == 1
    assert comp_steps[0].stop_reason == "errored"
    assert comp_steps[0].compaction is not None
    assert comp_steps[0].compaction.boundary is None
    # Model switch to gpt-5 clears stale provider & variant on the new step model;
    # trajectory.agent.model retains last non-null scalar per ATIF Phase 1 _merge_scalars.
    assert t.trajectory.agent.model is not None
    assert t.trajectory.agent.model.name == "gpt-5"
    assert not t.trajectory.agent.model.parameters
    last_model = t.steps[-1].model
    assert last_model is not None
    assert last_model.name == "gpt-5"
    assert last_model.provider is None
    assert not last_model.parameters

    # Status omitted when finish="length" so Phase 3 derives (not forced "completed").
    len_doc = {
        "info": {"id": "ses_len_1", "projectID": "p", "time": {"created": 1730282400000}},
        "messages": [
            {
                "id": "msg_l1",
                "type": "assistant",
                "finish": "length",
                "time": {"created": 1730282401000, "completed": 1730282402000},
                "content": [{"type": "text", "text": "truncated"}],
            }
        ],
    }
    len_events = list(adapters.iter_events_bytes(json.dumps(len_doc), from_format="opencode"))
    assert not any(
        "status" in ev.get("event", {}).get("trajectory", {})
        for ev in len_events
        if ev.get("event", {}).get("event_id", "").startswith("oc-end")
    )

    # run --format json double-nested state.metadata.metadata + state.metadata.content + abort.
    run_lines = [
        {
            "type": "step_start",
            "timestamp": 1730282400000,
            "sessionID": "ses_run_reg",
            "part": {"type": "step-start", "sessionID": "ses_run_reg", "messageID": "m1"},
        },
        {
            "type": "tool_use",
            "timestamp": 1730282401000,
            "sessionID": "ses_run_reg",
            "part": {
                "type": "tool",
                "sessionID": "ses_run_reg",
                "messageID": "m1",
                "callID": "c1",
                "tool": "shell",
                "state": {
                    "status": "completed",
                    "input": {"command": "exit 3"},
                    "metadata": {
                        "metadata": {"exit": 3, "truncated": False},
                        "content": [{"type": "text", "text": "boom"}],
                    },
                    "time": {"start": 1730282401000, "end": 1730282402000},
                },
            },
        },
        {
            "type": "error",
            "timestamp": 1730282403000,
            "sessionID": "ses_run_reg",
            "error": {"type": "aborted", "message": "User interrupted"},
        },
    ]
    run_raw = "\n".join(json.dumps(x) for x in run_lines) + "\n"
    run_doc = adapters.load_bytes(run_raw, from_format="opencode")
    _assert_valid_doc(tmp_path, run_doc, "run_reg")
    rt = run_doc.trajectories[0]
    assert rt.steps[0].actions[0].errored is True
    assert rt.steps[0].actions[0].output[0].text == "boom"
    assert rt.steps[0].stop_reason == "cancelled"
    assert rt.trajectory.status == "cancelled"

    # V1: deferred compaction follows enclosing turn step; cost not double-counted.
    v1_doc = {
        "info": {"id": "ses_v1_reg", "directory": "/repo", "time": {"created": 1730282400000}},
        "messages": [
            {
                "info": {
                    "id": "msg_u1",
                    "sessionID": "ses_v1_reg",
                    "role": "user",
                    "time": {"created": 1730282400000},
                },
                "parts": [
                    {"type": "text", "text": "hello"},
                    {"type": "compaction", "auto": True},
                ],
            },
            {
                "info": {
                    "id": "msg_a1",
                    "sessionID": "ses_v1_reg",
                    "role": "assistant",
                    "cost": 0.005,
                    "time": {"created": 1730282401000, "completed": 1730282405000},
                },
                "parts": [
                    {"type": "step-start"},
                    {"type": "text", "text": "t1"},
                    {"type": "step-finish", "cost": 0.002, "reason": "tool-calls"},
                    {"type": "step-start"},
                    {"type": "text", "text": "t2"},
                    {"type": "step-finish", "reason": "stop"},
                ],
            },
        ],
    }
    v1_loaded = adapters.load_bytes(json.dumps(v1_doc), from_format="opencode")
    _assert_valid_doc(tmp_path, v1_loaded, "v1_reg")
    v1_steps = v1_loaded.trajectories[0].steps
    assert v1_steps[0].source == "user"
    assert v1_steps[1].compaction is not None
    # Turn 1 has cost=0.002; Turn 2 must NOT also pull info.cost=0.005.
    assert v1_steps[2].metrics is not None
    assert v1_steps[2].metrics.cost_usd == pytest.approx(0.002)
    assert v1_steps[3].metrics is None or v1_steps[3].metrics.cost_usd is None


def test_subagent_task_detached_and_derived_children(tmp_path: Path) -> None:
    """Detached background subagents set task_detached/task_id; multi-session derives children."""
    parent = {
        "info": {"id": "ses_parent_bg", "version": "2.6.7", "time": {"created": 1761818400000}},
        "messages": [
            {
                "id": "msg_1",
                "type": "user",
                "text": "spawn reviewer",
                "time": {"created": 1761818400000},
            },
            {
                "id": "msg_2",
                "type": "assistant",
                "agent": "build",
                "model": {"id": "mock-coder", "providerID": "localmock"},
                "content": [
                    {
                        "type": "tool",
                        "id": "call_bg_sub",
                        "tool": "subagent",
                        "state": {
                            "status": "completed",
                            "input": {"agent": "explore", "prompt": "check tests"},
                            "output": (
                                "The subagent is working in the background "
                                "(sessionID: ses_child_bg). You will receive a result later."
                            ),
                            "time": {"start": 1761818400500, "end": 1761818400600},
                        },
                    }
                ],
                "time": {"created": 1761818400100, "completed": 1761818400700},
            },
        ],
    }
    child = {
        "info": {
            "id": "ses_child_bg",
            "parentID": "ses_parent_bg",
            "version": "2.6.7",
            "agent": "explore",
            "time": {"created": 1761818401000},
        },
        "messages": [
            {
                "id": "msg_3",
                "type": "user",
                "text": "check tests",
                "time": {"created": 1761818401000},
            }
        ],
    }
    raw_multi = (json.dumps(parent) + "\n" + json.dumps(child) + "\n").encode("utf-8")
    doc = adapters.load_bytes(raw_multi)
    _assert_valid_doc(tmp_path, doc, "subagent_detached_multi")
    parent_traj, child_traj = doc.trajectories
    act = parent_traj.steps[1].actions[0]
    assert act.task_detached is True
    assert act.task_id == "ses_child_bg"
    assert act.canonical is not None and act.canonical.type == "subagent"
    assert parent_traj.trajectory.child_trajectory_ids == ["ses_child_bg"]
    assert child_traj.trajectory.parent_trajectory_id == "ses_parent_bg"
    assert child_traj.trajectory.parent_reason == "subagent"

    # Also verify metadata.status == "running" marks detached launch without wording dependency.
    parent_meta = json.loads(json.dumps(parent))
    state = parent_meta["messages"][1]["content"][0]["state"]
    state["output"] = "launched"
    state["metadata"] = {"status": "running", "sessionID": "ses_child_meta"}
    doc_meta = adapters.load_bytes(json.dumps(parent_meta).encode("utf-8"))
    act_meta = doc_meta.trajectories[0].steps[1].actions[0]
    assert act_meta.task_detached is True
    assert act_meta.task_id == "ses_child_meta"
