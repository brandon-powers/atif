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


"""Shared synthetic fixture helpers for OpenCode adapter tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import atif
from atif import adapters
from atif.findings import Severity

FIXTURES = Path(__file__).parent / "fixtures"


def _assert_valid_doc(tmp_path: Path, doc: Any, stem: str) -> Path:
    out = tmp_path / f"{stem}.atif.jsonl"
    atif.dump(doc, out)
    findings = atif.validate(out)
    assert findings == [], findings
    return out


def _assert_valid_events(tmp_path: Path, events: list[dict[str, Any]], stem: str) -> Path:
    ev_path = tmp_path / f"{stem}.atif-e.jsonl"
    with atif.EventWriter(
        ev_path,
        auto_seq=False,
        extensions=adapters.adapter_meta_extensions("opencode"),
    ) as writer:
        for ev in events:
            writer.write(ev)
    findings = atif.validate(ev_path)
    errors = [f for f in findings if f.severity == Severity.ERROR]
    assert errors == [], errors
    return ev_path


_T0 = 1761818400000
_T_V1 = 1761800000000
_PROJ_DDL = (
    "CREATE TABLE IF NOT EXISTS project (id TEXT PRIMARY KEY, worktree TEXT NOT NULL, "
    "vcs TEXT, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL);"
)


def _create_v2_db(db_path: Path, *, with_part_table: bool = True) -> None:
    """Create a synthetic OpenCode V2 SQLite database."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            _PROJ_DDL
            + """
            CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, project_id TEXT NOT NULL, workspace_id TEXT,
                parent_id TEXT, fork_session_id TEXT, fork_boundary TEXT, slug TEXT NOT NULL,
                directory TEXT NOT NULL, path TEXT, title TEXT, version TEXT NOT NULL,
                agent TEXT, model TEXT, idle_outcome TEXT,
                time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL
            );
            CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, type TEXT NOT NULL,
                seq INTEGER NOT NULL, time_created INTEGER NOT NULL,
                time_updated INTEGER NOT NULL, data TEXT NOT NULL
            );
            """
            + (
                """
                CREATE TABLE session_part (
                    message_id TEXT NOT NULL, session_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
                    type TEXT NOT NULL, call_id TEXT, time_created INTEGER NOT NULL,
                    time_updated INTEGER NOT NULL, data TEXT NOT NULL,
                    PRIMARY KEY (message_id, ordinal)
                );
                """
                if with_part_table
                else ""
            )
        )
        m_sonnet = {"id": "claude-sonnet-4-5", "providerID": "anthropic"}
        m_haiku = {"id": "claude-haiku-4-5", "providerID": "anthropic"}

        def ins_sess(
            sid: str,
            slug: str,
            title: str,
            agent: str,
            model: dict[str, str],
            tc: int,
            tu: int,
            *,
            parent: str | None = None,
            fork_sid: str | None = None,
            fork_boundary: dict[str, str] | None = None,
        ) -> None:
            conn.execute(
                "INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    sid,
                    "proj_1",
                    None,
                    parent,
                    fork_sid,
                    json.dumps(fork_boundary) if fork_boundary else None,
                    slug,
                    "/workspace/repo",
                    None,
                    title,
                    "2.0.0",
                    agent,
                    json.dumps(model),
                    "succeeded",
                    tc,
                    tu,
                ),
            )

        def ins_msg(mid: str, sid: str, tp: str, seq: int, tc: int, tu: int, data: Any) -> None:
            conn.execute(
                "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                (mid, sid, tp, seq, tc, tu, json.dumps(data)),
            )

        conn.execute(
            "INSERT INTO project VALUES (?,?,?,?,?)",
            ("proj_1", "/workspace/repo", "git", 1761818000000, 1761818500000),
        )
        ins_sess(
            "ses_root_v2", "root-session", "Inspect repository", "build", m_sonnet, _T0, _T0 + 10000
        )
        ins_sess(
            "ses_child_v2",
            "child-subagent",
            "Search tests",
            "explore",
            m_haiku,
            _T0 + 5000,
            _T0 + 8000,
            parent="ses_root_v2",
        )
        ins_sess(
            "ses_fork_v2",
            "fork-branch",
            "Forked exploration",
            "plan",
            m_sonnet,
            _T0 + 12000,
            _T0 + 15000,
            fork_sid="ses_root_v2",
            fork_boundary={"type": "through", "messageID": "msg_u1"},
        )

        assistant_parts = [
            {"type": "reasoning", "text": "Use glob to find tests."},
            {
                "type": "tool",
                "id": "call_glob_1",
                "name": "glob",
                "time": {"created": _T0 + 1000, "completed": _T0 + 2000},
                "state": {
                    "status": "completed",
                    "input": {"pattern": "tests/**/*.py", "path": "/workspace/repo"},
                    "content": [{"type": "text", "text": "tests/test_app.py"}],
                },
            },
        ]
        ins_msg(
            "msg_u1",
            "ses_root_v2",
            "user",
            1,
            _T0,
            _T0,
            {"text": "Find test files.", "time": {"created": _T0}},
        )
        ins_msg(
            "msg_a1",
            "ses_root_v2",
            "assistant",
            2,
            _T0 + 1000,
            _T0 + 2000,
            {
                "agent": "build",
                "model": m_sonnet,
                "content": [] if with_part_table else assistant_parts,
                "finish": "tool-calls",
                "cost": 0.0011,
                "tokens": {
                    "input": 100,
                    "output": 20,
                    "reasoning": 5,
                    "cache": {"read": 50, "write": 10},
                },
                "time": {"created": _T0 + 1000, "completed": _T0 + 2000},
            },
        )
        if with_part_table:
            for ord_i, part in enumerate(assistant_parts):
                conn.execute(
                    "INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)",
                    (
                        "msg_a1",
                        "ses_root_v2",
                        ord_i,
                        part["type"],
                        part.get("id"),
                        _T0 + 1000,
                        _T0 + 2000,
                        json.dumps(part),
                    ),
                )
        ins_msg(
            "msg_a2",
            "ses_root_v2",
            "assistant",
            3,
            _T0 + 3000,
            _T0 + 4000,
            {
                "agent": "build",
                "model": m_sonnet,
                "content": [{"type": "text", "text": "Found tests/test_app.py."}],
                "finish": "stop",
                "tokens": {
                    "input": 140,
                    "output": 10,
                    "reasoning": 0,
                    "cache": {"read": 80, "write": 0},
                },
                "time": {"created": _T0 + 3000, "completed": _T0 + 4000},
            },
        )
        ins_msg(
            "msg_cu1",
            "ses_child_v2",
            "user",
            1,
            _T0 + 5000,
            _T0 + 5000,
            {"text": "Search for test_app", "time": {"created": _T0 + 5000}},
        )
        ins_msg(
            "msg_ca1",
            "ses_child_v2",
            "assistant",
            2,
            _T0 + 6000,
            _T0 + 8000,
            {
                "agent": "explore",
                "model": m_haiku,
                "content": [{"type": "text", "text": "Located tests/test_app.py."}],
                "finish": "stop",
                "time": {"created": _T0 + 6000, "completed": _T0 + 8000},
            },
        )
        ins_msg(
            "msg_fu1",
            "ses_fork_v2",
            "user",
            1,
            _T0 + 12000,
            _T0 + 12000,
            {"text": "Try alternative plan.", "time": {"created": _T0 + 12000}},
        )
        ins_msg(
            "msg_fa1",
            "ses_fork_v2",
            "assistant",
            2,
            _T0 + 13000,
            _T0 + 15000,
            {
                "agent": "plan",
                "model": m_sonnet,
                "content": [{"type": "text", "text": "Here is the alternative plan."}],
                "finish": "stop",
                "time": {"created": _T0 + 13000, "completed": _T0 + 15000},
            },
        )
        conn.commit()
    finally:
        conn.close()


def _create_v1_tables(conn: sqlite3.Connection, *, include_migrated_id: str | None = None) -> None:
    """Create synthetic OpenCode V1 legacy tables (`session`, `message`, `part`, `todo`)."""
    conn.executescript(
        _PROJ_DDL
        + """
        CREATE TABLE session (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_id TEXT, slug TEXT NOT NULL,
            directory TEXT NOT NULL, title TEXT NOT NULL, version TEXT NOT NULL,
            time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
            time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL
        );
        CREATE TABLE todo (
            session_id TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL,
            priority TEXT NOT NULL, position INTEGER NOT NULL,
            time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL,
            PRIMARY KEY (session_id, position)
        );
        """
    )
    conn.execute(
        "INSERT OR IGNORE INTO project VALUES (?,?,?,?,?)",
        ("proj_v1", "/workspace/legacy", "git", _T_V1, _T_V1 + 100000),
    )
    conn.execute(
        "INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)",
        (
            "ses_legacy_v1",
            "proj_v1",
            None,
            "legacy-run",
            "/workspace/legacy",
            "Legacy V1 session",
            "1.19.6",
            _T_V1,
            _T_V1 + 10000,
        ),
    )
    conn.execute(
        "INSERT INTO message VALUES (?,?,?,?,?)",
        (
            "msg_v1_u1",
            "ses_legacy_v1",
            _T_V1,
            _T_V1,
            json.dumps({"role": "user", "time": {"created": _T_V1}}),
        ),
    )
    conn.execute(
        "INSERT INTO part VALUES (?,?,?,?,?,?)",
        (
            "prt_001",
            "msg_v1_u1",
            "ses_legacy_v1",
            _T_V1,
            _T_V1,
            json.dumps({"type": "text", "text": "Check git status"}),
        ),
    )
    conn.execute(
        "INSERT INTO message VALUES (?,?,?,?,?)",
        (
            "msg_v1_a1",
            "ses_legacy_v1",
            _T_V1 + 1000,
            _T_V1 + 8000,
            json.dumps(
                {
                    "role": "assistant",
                    "modelID": "gpt-5",
                    "providerID": "openai",
                    "agent": "build",
                    "path": {"cwd": "/workspace/legacy", "root": "/workspace/legacy"},
                    "time": {"created": _T_V1 + 1000, "completed": _T_V1 + 8000},
                }
            ),
        ),
    )
    v1_parts = [
        ("prt_002", {"type": "step-start"}),
        (
            "prt_003",
            {
                "type": "tool",
                "callID": "call_v1_bash",
                "tool": "bash",
                "state": {
                    "status": "completed",
                    "input": {"command": "git status --short"},
                    "output": "M app.py\n",
                    "metadata": {"exit": 0},
                    "time": {"start": _T_V1 + 2000, "end": _T_V1 + 4000},
                },
            },
        ),
        (
            "prt_004",
            {
                "type": "step-finish",
                "reason": "tool-calls",
                "cost": 0.0009,
                "tokens": {
                    "input": 90,
                    "output": 15,
                    "reasoning": 0,
                    "cache": {"read": 30, "write": 0},
                },
            },
        ),
        ("prt_005", {"type": "step-start"}),
        ("prt_006", {"type": "text", "text": "Only app.py is modified."}),
        (
            "prt_007",
            {
                "type": "step-finish",
                "reason": "stop",
                "cost": 0.0004,
                "tokens": {
                    "input": 110,
                    "output": 8,
                    "reasoning": 0,
                    "cache": {"read": 40, "write": 0},
                },
            },
        ),
    ]
    conn.executemany(
        "INSERT INTO part VALUES (?,?,?,?,?,?)",
        [
            (pid, "msg_v1_a1", "ses_legacy_v1", _T_V1 + 1000, _T_V1 + 8000, json.dumps(d))
            for pid, d in v1_parts
        ],
    )
    if include_migrated_id:
        conn.execute(
            "INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)",
            (
                include_migrated_id,
                "proj_v1",
                None,
                "dup-v1",
                "/workspace/legacy",
                "Stale V1 copy",
                "1.19.6",
                _T_V1,
                _T_V1 + 1000,
            ),
        )
