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

import io
import json
from typing import Any

import pytest

from atif import adapters
from atif.adapters._common import EPOCH_ISO
from atif.adapters.opencode.parser import (
    is_opencode_export_shape,
    iter_opencode_stream_payloads,
    looks_like_opencode,
    normalize_opencode_timestamp,
    parse_opencode_stream,
)
from atif.adapters.opencode.translator import translate_opencode_to_atif_events
from atif.errors import UnsupportedFormatError

from .helpers_opencode import _T0, _T_ALT, FIXTURES, _exp, _msg, _rj, _rj_stream, _rje


def _dumps(obj: Any) -> bytes:
    return json.dumps(obj).encode("utf-8")


def _stream(blob: bytes) -> tuple[bool, Any]:
    return iter_opencode_stream_payloads(io.BytesIO(blob))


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

    pretty = json.dumps(json.loads((FIXTURES / "opencode" / "minimal.jsonl").read_text()), indent=2)
    assert adapters.detect_adapter_bytes(pretty) == "opencode"

    for path in sorted(FIXTURES.rglob("*")):
        if (
            not path.is_file()
            or "opencode" in path.parts
            or path.name.endswith(".expected.atif.jsonl")
        ):
            continue
        assert looks_like_opencode(path.read_bytes(), filename=path.name) is False, path


def test_timestamp_normalization_and_determinism() -> None:
    """Epoch ms/s and ISO strings normalize deterministically without wall-clock drift."""
    for raw, expected in (
        (1761818400000, "2025-10-30T10:00:00Z"),
        (1761818400500, "2025-10-30T10:00:00.500Z"),
        (1761818400, "2025-10-30T10:00:00Z"),
        (True, ""),
        (0, ""),
    ):
        assert normalize_opencode_timestamp(raw) == expected

    asst = _msg(
        "msg_2",
        "assistant",
        0,
        agent="build",
        model={"id": "m1", "providerID": "p"},
        content=[{"type": "text", "text": "hello"}],
    )
    untimed = json.dumps(
        _exp("ses_untimed", [_msg("msg_1", "user", 0, text="hi"), asst], t0=0, projectID="p1")
    )
    events = list(adapters.iter_events_bytes(untimed, from_format="opencode"))
    assert events == list(adapters.iter_events_bytes(untimed, from_format="opencode"))
    assert all(ev["event"]["timestamp"] == EPOCH_ISO for ev in events)


def test_empty_or_unrecognized_input_raises() -> None:
    """Empty input yields no events; non-empty garbage raises ``UnsupportedFormatError``."""
    assert list(adapters.iter_events_bytes(b"", from_format="opencode")) == []
    with pytest.raises(UnsupportedFormatError):
        list(adapters.iter_events_bytes('{"unrelated": 1}', from_format="opencode"))


_VALID_RUN_LINE = json.dumps(_rje("step_start", "ses_run_t", _T0, "msg_1"))
_TRUNC_INFO = (
    '{"info":{"id":"ses_large_001","projectID":"p1","time":{"created":1730282400000}},'
    '"messages":[{"id":"msg_1","text":"' + "a" * 2000
)
_TRUNC_MSGS = (
    '{"messages":[{"info":{"id":"msg_1","role":"user","sessionID":"ses_mf_1"},"parts":['
    '{"type":"text","text":"' + "x" * 2000
)
_TRUNC_BRACE = (
    '{\n  "info": {\n    "id": "ses_trunc_brace",\n    "time": {"created": 1761818400000}\n  }'
)

_LOOKS_LIKE_CASES: list[tuple[bytes | str, bool]] = [
    (b'{"hello":"world"}', False),
    (b"", False),
    (b'{"info":{"id":"ses_1","time":{"created":' + b"9" * 5000 + b'}},"messages":[]}', False),
    ('{"info":{"id":"ses_"},"messages":[]}', False),
    (_TRUNC_INFO, True),
    (_TRUNC_MSGS, True),
    ('{"messages":[{"role":"user","content":"' + "x" * 2000, False),
    (_TRUNC_BRACE, True),
    (_VALID_RUN_LINE + '\n{"type":"text","timestamp":1761', True),
    (_VALID_RUN_LINE + "\n{bad-middle-line\n" + _VALID_RUN_LINE, False),
    (_dumps({**_exp("ses_excl", []), "trajectory_format": "atif"}), False),
    (_dumps({**_exp("ses_excl2", []), "cost_status": "reported"}), False),
    (_dumps(_rje("step_start", "   ", _T0, "m1")), False),
    (_dumps(_rje("step_start", "ses_r", True, "m1")), False),
    (_dumps(_rje("step_start", "ses_r", None, "m1")), False),
    (_dumps([_exp("ses_arr1", []), _exp("ses_arr2", [])]), True),
    (b"[]", False),
    (
        '{"info":{"id":"ses_nan","projectID":"p1","time":{"created":1761818400000}},'
        '"messages":[],"extra":NaN}',
        False,
    ),
]


@pytest.mark.parametrize(("payload", "expected"), _LOOKS_LIKE_CASES)
def test_looks_like_opencode_hardening_and_truncation(payload: bytes | str, expected: bool) -> None:
    """Covers >4300-digit ints, truncated exports/NDJSON, excluded formats, and strict run-json."""
    assert looks_like_opencode(payload) is expected


_CLAUDE_LIKE = {
    "info": {"version": "1"},
    "model": "claude-sonnet-4-5",
    "messages": [{"id": "msg_01ABC", "role": "user", "content": "hi"}],
}
_BOOL_TIME_SHAPE = {
    "info": {"id": "not_ses", "directory": "/w", "time": {"created": True}},
    "messages": [{"id": "msg_1", "type": "user", "time": {"created": True}}],
}
_CLAUDE_SES_SHAPE = {
    "info": {"id": "ses_123"},
    "messages": [{"role": "user", "content": "hi"}],
    "model": "claude-sonnet-4",
}
_CUSTOM_ASST_SHAPE = {
    "info": {"id": "custom_1"},
    "messages": [
        {
            "type": "assistant",
            "model": {"id": "claude-sonnet-4", "providerID": "anthropic"},
            "content": [{"type": "text", "text": "ok"}],
        }
    ],
}
_CUSTOM_IDLE_SHAPE = {
    "info": {"id": "custom_2"},
    "messages": [{"type": "idle", "outcome": "succeeded", "time": {"created": _T0}}],
}


@pytest.mark.parametrize(
    ("obj", "is_oc", "expected_adapter"),
    [
        (_CLAUDE_LIKE, False, "claude-code"),
        (_BOOL_TIME_SHAPE, False, None),
        (_CLAUDE_SES_SHAPE, False, None),
        (_CUSTOM_ASST_SHAPE, True, "opencode"),
        (_CUSTOM_IDLE_SHAPE, True, "opencode"),
    ],
)
def test_export_shape_and_detection_parity(
    obj: dict[str, Any], is_oc: bool, expected_adapter: str | None
) -> None:
    """Unified export-shape helper agrees with parser detection and adapter routing."""
    assert is_opencode_export_shape(obj) is is_oc
    if is_oc or expected_adapter is not None:
        assert adapters.detect_adapter_bytes(_dumps(obj)) == expected_adapter
    if not is_oc:
        assert looks_like_opencode(json.dumps(obj)) is False


def test_bom_and_collision_matrix() -> None:
    """Covers whitespace+BOM input and cross-adapter precedence/collision edge cases."""
    ws_bom = (
        b'  \xef\xbb\xbf{"info":{"id":"ses_bom","time":{"created":1730282400000}},'
        b'"messages":[{"id":"msg_1","type":"user","text":"hi","time":{"created":1730282400000}}]}'
    )
    pretty_ws_bom = (
        b'  \xef\xbb\xbf{\n  "info": {"id": "ses_pbom", "time": {"created": 1730282400000}},\n'
        b'  "messages": [{"id": "msg_1", "type": "user", "text": "hi",'
        b' "time": {"created": 1730282400000}}]\n}'
    )
    for sample in (ws_bom, pretty_ws_bom):
        assert looks_like_opencode(sample) is True
        assert len(parse_opencode_stream(sample)) == 1
        assert len(list(adapters.iter_events_bytes(sample, from_format="opencode"))) >= 1

    future_run = _rj_stream(
        _rje("step_start", "ses_f1", _T_ALT, "m1"),
        _rj("future_event", "ses_f1", _T_ALT + 1000),
    )
    cc_msg = {"info": {"id": "msg_1", "role": "user", "sessionID": "ses_cc_01"}, "parts": []}
    cc_collide = _dumps(
        {**_exp("ses_cc_01", [cc_msg], t0=_T_ALT, projectID="p1"), "model": "claude-sonnet-4"}
    )
    agy_collide = _dumps(
        _exp("ses_agy_01", [_msg("msg_1", "user", _T_ALT)], t0=_T_ALT, projectID="p1")
    )
    truncated_mini = (
        b'{"info":{"directory":"/w","time":{"created":1761818400000},'
        b'"exit_status":"Submitted"},"trajectory_format":"mini-swe-agent-1.1","messages":['
    )
    for raw, fname, expected in (
        (future_run, None, "opencode"),
        (cc_collide, None, "opencode"),
        (agy_collide, ".agy/session.json", "opencode"),
        (truncated_mini, None, None),
    ):
        assert adapters.detect_adapter_bytes(raw, filename=fname) == expected


def test_stream_payloads_and_buffered_parity() -> None:
    """Streaming fast path matches buffered translator across empty, SQLite, pretty, and mixed."""
    m_empty, p_empty = _stream(b"\n  \n")
    assert m_empty is False and list(p_empty) == []

    with pytest.raises(UnsupportedFormatError):
        _stream(b"SQLite format 3\x00" + b"\x00" * 32)

    exp_line = json.dumps(_exp("ses_s1", [_msg("msg_1", "user", _T0, text="hi")]))
    multi, payloads = _stream(f"{exp_line}\n{{}}\n".encode())
    assert multi is False and len(list(payloads)) == 1

    rj_line = json.dumps(_rje("text", "ses_r1", _T0 + 1000, "m1", {"id": "p1", "text": "yo"}))
    for blob in (f"{exp_line}\n{rj_line}\n".encode(), f"{rj_line}\n{exp_line}\n".encode()):
        m_flag, ps = _stream(blob)
        assert m_flag is True
        assert [(p.schema_version, p.info["id"]) for p in ps] == [
            ("v2", "ses_s1"),
            ("run-json", "ses_r1"),
        ]

    def _pexp(sid: str, dt: int) -> dict[str, Any]:
        return _exp(
            sid, [_msg(f"msg_{sid}", "user", _T0 + dt, text=sid)], t0=_T0 + dt, projectID="proj_p"
        )

    pretty = json.dumps(_pexp("ses_pretty", 0), indent=2).encode("utf-8")
    m_pretty, raw_pretty = _stream(pretty)
    assert m_pretty is False and raw_pretty == pretty
    assert list(
        adapters.iter_events_bytes(pretty, from_format="opencode")
    ) == translate_opencode_to_atif_events(pretty)

    mixed = _rj_stream(
        _pexp("ses_e1", 0),
        _rje("step_start", "ses_rj1", _T0 + 100, "m1"),
        _pexp("ses_e2", 1000),
        _rje("text", "ses_rj1", _T0 + 200, "m1", {"text": "hi"}),
        _pexp("ses_e3", 2000),
        _rje("step_finish", "ses_rj1", _T0 + 300, "m1", {"reason": "stop"}),
    )
    m_mixed, p_mixed = _stream(mixed)
    assert m_mixed is True
    assert [(p.schema_version, p.info["id"]) for p in p_mixed] == [
        ("v2", "ses_e1"),
        ("v2", "ses_e2"),
        ("v2", "ses_e3"),
        ("run-json", "ses_rj1"),
    ]
    assert list(adapters.iter_events_bytes(mixed)) == translate_opencode_to_atif_events(mixed)
