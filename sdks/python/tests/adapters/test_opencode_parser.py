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


"""Tests for OpenCode format detection, collisions, timestamps, and streaming parser."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atif import adapters
from atif.adapters._common import EPOCH_ISO
from atif.adapters.opencode.parser import looks_like_opencode, normalize_opencode_timestamp
from atif.errors import UnsupportedFormatError

from .helpers_opencode import FIXTURES, _assert_valid_doc


def test_detection_no_collision_with_other_adapters() -> None:
    """OpenCode detection matches V2, V1, and run-json without colliding with other adapters."""
    for rel, expected in (
        ("antigravity_cli/minimal.jsonl", "antigravity-cli"),
        ("claude_code/minimal.jsonl", "claude-code"),
        ("codex/minimal.jsonl", "codex"),
        ("cursor_cli/minimal.jsonl", "cursor-cli"),
        ("opencode/minimal.jsonl", "opencode"),
        ("opencode/rich_session.jsonl", "opencode"),
    ):
        path = FIXTURES / rel
        assert adapters.detect_adapter(path) == expected
        if expected != "opencode":
            assert not looks_like_opencode(path.read_bytes())

    # Pretty-printed multi-line V2 export JSON
    pretty = json.dumps(
        json.loads((FIXTURES / "opencode" / "minimal.jsonl").read_text(encoding="utf-8")),
        indent=2,
    )
    assert adapters.detect_adapter_bytes(pretty) == "opencode"

    # Unrelated JSON is rejected
    assert not looks_like_opencode(b'{"hello":"world"}')
    assert not looks_like_opencode(b"")


def test_timestamp_normalization_and_determinism() -> None:
    """Epoch ms/s and ISO strings normalize deterministically without wall-clock drift."""
    assert normalize_opencode_timestamp(1761818400000) == "2025-10-30T10:00:00Z"
    assert normalize_opencode_timestamp(1761818400500) == "2025-10-30T10:00:00.500Z"
    assert normalize_opencode_timestamp(1761818400) == "2025-10-30T10:00:00Z"
    assert normalize_opencode_timestamp(True) == ""
    assert normalize_opencode_timestamp(0) == ""

    untimed = json.dumps(
        {
            "info": {"id": "ses_untimed", "projectID": "p1", "time": {"created": 0}},
            "messages": [
                {"id": "msg_1", "type": "user", "text": "hi", "time": {"created": 0}},
                {
                    "id": "msg_2",
                    "type": "assistant",
                    "agent": "build",
                    "model": {"id": "m1", "providerID": "p"},
                    "content": [{"type": "text", "text": "hello"}],
                    "time": {"created": 0},
                },
            ],
        }
    )
    a = list(adapters.iter_events_bytes(untimed, from_format="opencode"))
    b = list(adapters.iter_events_bytes(untimed, from_format="opencode"))
    assert a == b
    assert all(ev["event"]["timestamp"] == EPOCH_ISO for ev in a)


def test_empty_or_unrecognized_input_raises() -> None:
    """Non-empty garbage explicitly routed to opencode raises ``UnsupportedFormatError``."""
    with pytest.raises(UnsupportedFormatError):
        list(adapters.iter_events_bytes('{"unrelated": 1}', from_format="opencode"))


def test_detection_hardening_and_collision_matrix() -> None:
    """Covers >4300-digit ints, truncated >64 KB export, false positives, and sibling fixtures."""
    huge_int = b'{"info":{"id":"ses_1","time":{"created":' + b"9" * 5000 + b'}},"messages":[]}'
    assert looks_like_opencode(huge_int) is False

    # Empty/minimal false positives rejected.
    assert looks_like_opencode('{"info":{"id":"ses_"},"messages":[]}') is False

    # Truncated >64 KB export prefix detected.
    trunc = (
        '{"info":{"id":"ses_large_001","projectID":"p1","time":{"created":1730282400000}},'
        '"messages":[{"id":"msg_1","text":"' + "a" * 2000
    )
    assert looks_like_opencode(trunc) is True

    # Unknown future run-json line alongside known event still detected.
    future_run = (
        '{"type":"step_start","timestamp":1730282400000,"sessionID":"ses_f1",'
        '"part":{"type":"step-start","sessionID":"ses_f1","messageID":"m1"}}\n'
        '{"type":"future_event","timestamp":1730282401000,"sessionID":"ses_f1"}\n'
    )
    assert adapters.detect_adapter_bytes(future_run) == "opencode"

    # Synthetic claude-code & antigravity-cli collision cases resolve unambiguously to opencode.
    cc_collide = json.dumps(
        {
            "info": {"id": "ses_cc_01", "projectID": "p1", "time": {"created": 1730282400000}},
            "model": "claude-sonnet-4",
            "messages": [
                {"info": {"id": "msg_1", "role": "user", "sessionID": "ses_cc_01"}, "parts": []}
            ],
        }
    )
    assert adapters.detect_adapter_bytes(cc_collide) == "opencode"

    agy_collide = json.dumps(
        {
            "info": {"id": "ses_agy_01", "projectID": "p1", "time": {"created": 1730282400000}},
            "messages": [{"id": "msg_1", "type": "user", "time": {"created": 1730282400000}}],
        }
    )
    assert adapters.detect_adapter_bytes(agy_collide, filename=".agy/session.json") == "opencode"

    # Every non-opencode fixture in tests/adapters/fixtures/ must NOT match opencode.
    for path in sorted(FIXTURES.rglob("*")):
        if (
            not path.is_file()
            or "opencode" in path.parts
            or path.name.endswith(".expected.atif.jsonl")
        ):
            continue
        assert looks_like_opencode(path.read_bytes(), filename=path.name) is False, path


def test_stream_edge_cases_and_translator_regressions(tmp_path: Path) -> None:
    """Covers parser, diff-counter, and translator edge cases across v1, v2, and run-json."""
    import io

    from atif.adapters._common._helpers import is_opencode_export_shape
    from atif.adapters.opencode.actions import count_diff_lines
    from atif.adapters.opencode.parser import iter_opencode_stream_payloads

    # 1. Anthropic/Claude JSON with msg_ ID is not misclassified as OpenCode export.
    claude_like = {
        "info": {"version": "1"},
        "model": "claude-sonnet-4-5",
        "messages": [{"id": "msg_01ABC", "role": "user", "content": "hi"}],
    }
    assert is_opencode_export_shape(claude_like) is False
    assert adapters.detect_adapter_bytes(json.dumps(claude_like).encode()) == "claude-code"

    # 2. Truncated mini-swe-agent prefix (PR #52) does not trigger OpenCode detection.
    truncated_mini = (
        '{"info":{"directory":"/w","time":{"created":1761818400000},'
        '"exit_status":"Submitted"},"trajectory_format":"mini-swe-agent-1.1","messages":['
    )
    assert adapters.detect_adapter_bytes(truncated_mini.encode()) is None

    # 3. Headerless body with mid-body --- / +++ is counted, not treated as a diff header.
    assert count_diff_lines("+keep\n--- old\n+++ new\n") == (2, 1)

    # 4. iter_opencode_stream_payloads preserves caller hints and handles mixed/trailing lines.
    exp_line = json.dumps(
        {
            "info": {"id": "ses_s1", "time": {"created": 1761818400000}},
            "messages": [
                {"id": "msg_1", "type": "user", "text": "hi", "time": {"created": 1761818400000}}
            ],
        }
    )
    multi, payloads = iter_opencode_stream_payloads(
        io.BytesIO(f"{exp_line}\n{{}}\n".encode()), session_id_hint="ses_hint"
    )
    assert multi is False
    assert len(list(payloads)) == 1

    rj_line = json.dumps(
        {
            "type": "text",
            "timestamp": 1761818401000,
            "sessionID": "ses_r1",
            "part": {
                "id": "p1",
                "sessionID": "ses_r1",
                "messageID": "m1",
                "type": "text",
                "text": "yo",
            },
        }
    )
    multi_mix, payloads_mix = iter_opencode_stream_payloads(
        io.BytesIO(f"{exp_line}\n{rj_line}\n".encode())
    )
    assert multi_mix is True
    assert [(p.schema_version, p.info["id"]) for p in payloads_mix] == [
        ("v2", "ses_s1"),
        ("run-json", "ses_r1"),
    ]
    multi_rev, payloads_rev = iter_opencode_stream_payloads(
        io.BytesIO(f"{rj_line}\n{exp_line}\n".encode())
    )
    assert multi_rev is True
    assert [(p.schema_version, p.info["id"]) for p in payloads_rev] == [
        ("v2", "ses_s1"),
        ("run-json", "ses_r1"),
    ]

    # 5. Interleaved multi-session run-json, retry, background_wait, standalone error, no-msgID.
    interleaved = "\n".join(
        json.dumps(x)
        for x in (
            {
                "type": "step_start",
                "timestamp": 1761818400000,
                "sessionID": "ses_a",
                "part": {"id": "p0", "sessionID": "ses_a", "type": "step-start"},
            },
            {
                "type": "text",
                "timestamp": 1761818400500,
                "sessionID": "ses_a",
                "part": {"id": "p1", "sessionID": "ses_a", "type": "text", "text": "t1"},
            },
            {
                "type": "step_start",
                "timestamp": 1761818401000,
                "sessionID": "ses_a",
                "part": {"id": "p2", "sessionID": "ses_a", "messageID": "m2", "type": "step-start"},
            },
            {
                "type": "retry",
                "timestamp": 1761818401100,
                "sessionID": "ses_a",
                "messageID": "m2",
                "attempt": 2,
            },
            {
                "type": "text",
                "timestamp": 1761818401200,
                "sessionID": "ses_a",
                "part": {
                    "id": "p3",
                    "sessionID": "ses_a",
                    "messageID": "m2",
                    "type": "text",
                    "text": "t2",
                },
            },
            {
                "type": "background_wait",
                "timestamp": 1761818401300,
                "sessionID": "ses_a",
                "jobs": ["job_1"],
            },
            {
                "type": "step_finish",
                "timestamp": 1761818401500,
                "sessionID": "ses_a",
                "part": {
                    "id": "p4",
                    "sessionID": "ses_a",
                    "messageID": "m2",
                    "type": "step-finish",
                    "reason": "stop",
                },
            },
            {
                "type": "error",
                "timestamp": 1761818402000,
                "sessionID": "ses_b",
                "error": {"type": "api_error", "message": "boom"},
            },
        )
    )
    idoc = adapters.load_bytes(interleaved.encode())
    _assert_valid_doc(tmp_path, idoc, "interleaved_run")
    by_id = {t.trajectory_id: t for t in idoc.trajectories}
    assert len(by_id["ses_a"].steps) == 2
    assert by_id["ses_a"].steps[1].metrics is not None
    assert by_id["ses_a"].steps[1].metrics.retry_count == 2
    assert by_id["ses_b"].trajectory.status == "failed"

    # 6. V2 Turn-1 idle(succeeded) + Turn-2 error emits failed (not completed+error);
    # synthetic.metadata, skill, agent-switched, location-switched, and failed shell are preserved.
    v2_doc = {
        "info": {"id": "ses_v2_edges", "version": "2.6.7", "time": {"created": 1761818400000}},
        "messages": [
            {
                "id": "msg_1",
                "type": "user",
                "text": "go",
                "time": {"created": 1761818400000},
            },
            {
                "id": "msg_2",
                "type": "idle",
                "outcome": "succeeded",
                "time": {"created": 1761818401000},
            },
            {
                "id": "msg_3",
                "type": "synthetic",
                "text": "<background-result/>",
                "description": "Child done",
                "metadata": {"source": "subagent", "childID": "ses_child", "state": "completed"},
                "time": {"created": 1761818401500},
            },
            {
                "id": "msg_4",
                "type": "skill",
                "skill": "pytest",
                "name": "Pytest Guide",
                "text": "Run pytest -q.",
                "time": {"created": 1761818401600},
            },
            {
                "id": "msg_5",
                "type": "agent-switched",
                "agent": "reviewer",
                "time": {"created": 1761818401700},
            },
            {
                "id": "msg_6",
                "type": "location-switched",
                "location": {"directory": "/workspace/sub"},
                "time": {"created": 1761818401800},
            },
            {
                "id": "msg_7",
                "type": "shell",
                "command": "false",
                "status": "failed",
                "time": {"created": 1761818401900},
            },
            {
                "id": "msg_8",
                "type": "assistant",
                "agent": "reviewer",
                "model": {"id": "mock-m", "providerID": "mock"},
                "content": [{"type": "text", "text": "oops"}],
                "error": {"type": "provider_error", "message": "HTTP 500"},
                "time": {"created": 1761818402000, "completed": 1761818402500},
            },
        ],
    }
    loaded_v2 = adapters.load_bytes(json.dumps(v2_doc).encode())
    _assert_valid_doc(tmp_path, loaded_v2, "v2_edges")
    t_v2 = loaded_v2.trajectories[0]
    assert t_v2.trajectory.status == "failed"
    assert t_v2.trajectory.error is not None
    synth = next(
        s
        for s in t_v2.steps
        if s.extensions and s.extensions["ai.opencode"]["message_type"] == "synthetic"
    )
    assert synth.extensions is not None
    assert synth.extensions["ai.opencode"]["metadata"]["childID"] == "ses_child"
    skill_s = next(
        s
        for s in t_v2.steps
        if s.extensions and s.extensions["ai.opencode"]["message_type"] == "skill"
    )
    assert skill_s.extensions is not None
    assert skill_s.extensions["ai.opencode"]["skill_id"] == "pytest"
    shell_s = next(s for s in t_v2.steps if s.actions)
    assert shell_s.actions[0].errored is True

    # 7. V1 trailing compaction keeps Turn 0 metrics/response_id with no phantom step;
    # assistant-first non-git V1 session omits bogus vcs.root_dir.
    v1_trailing = {
        "info": {"id": "ses_v1_trail", "version": "1.19.6", "time": {"created": 1761818400000}},
        "messages": [
            {
                "info": {
                    "id": "msg_a_only",
                    "role": "assistant",
                    "modelID": "claude-sonnet-4-5",
                    "providerID": "anthropic",
                    "path": {"cwd": "/workspace/nogit", "root": "/"},
                    "time": {"created": 1761818401000, "completed": 1761818404000},
                    "tokens": {
                        "input": 42,
                        "output": 8,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                    "cost": 0.01,
                },
                "parts": [
                    {"type": "step-start"},
                    {"type": "text", "text": "done"},
                    {"type": "step-finish", "reason": "stop"},
                    {"type": "compaction", "auto": True},
                ],
            }
        ],
    }
    loaded_v1 = adapters.load_bytes(json.dumps(v1_trailing).encode())
    _assert_valid_doc(tmp_path, loaded_v1, "v1_trailing")
    t_v1 = loaded_v1.trajectories[0]
    assert [s.source for s in t_v1.steps] == ["agent", "system"]
    assert t_v1.steps[0].metrics is not None
    assert t_v1.steps[0].metrics.response_id == "msg_a_only"
    assert t_v1.trajectory.environments and t_v1.trajectory.environments[0].vcs is None
