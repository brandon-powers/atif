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
from contextlib import closing
from pathlib import Path
from typing import Any

import atif
from atif import adapters

FIXTURES = Path(__file__).parent / "fixtures"
_T0 = 1761818400000
_T_ALT = 1730282400000
_T_V1 = 1761800000000
_RJ_PTYPE = {
    "step_start": "step-start",
    "step_finish": "step-finish",
    "text": "text",
    "reasoning": "reasoning",
    "tool_use": "tool",
}
_PROJ_DDL = (
    "CREATE TABLE IF NOT EXISTS project (id TEXT PRIMARY KEY, worktree TEXT NOT NULL, "
    "vcs TEXT, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL);"
)
_V2_DDL = (
    _PROJ_DDL + "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, "
    "workspace_id TEXT, parent_id TEXT, fork_session_id TEXT, fork_boundary TEXT, "
    "slug TEXT NOT NULL, directory TEXT NOT NULL, path TEXT, title TEXT, "
    "version TEXT NOT NULL, agent TEXT, model TEXT, idle_outcome TEXT, "
    "time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL);"
    "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
    "type TEXT NOT NULL, seq INTEGER NOT NULL, time_created INTEGER NOT NULL, "
    "time_updated INTEGER NOT NULL, data TEXT NOT NULL);"
)
_V2_PART_DDL = (
    "CREATE TABLE session_part (message_id TEXT NOT NULL, session_id TEXT NOT NULL, "
    "ordinal INTEGER NOT NULL, type TEXT NOT NULL, call_id TEXT, "
    "time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL, "
    "PRIMARY KEY (message_id, ordinal));"
)
_V1_DDL = (
    _PROJ_DDL
    + "CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_id TEXT, "
    "slug TEXT NOT NULL, directory TEXT NOT NULL, title TEXT NOT NULL, version TEXT NOT NULL, "
    "time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL);"
    "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, "
    "time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, data TEXT NOT NULL);"
    "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT NOT NULL, "
    "session_id TEXT NOT NULL, time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL, "
    "data TEXT NOT NULL);"
    "CREATE TABLE todo (session_id TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL, "
    "priority TEXT NOT NULL, position INTEGER NOT NULL, time_created INTEGER NOT NULL, "
    "time_updated INTEGER NOT NULL, PRIMARY KEY (session_id, position));"
)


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
    assert findings == [], findings
    return ev_path


def _tm(t: int | None = None, end: int | None = None) -> dict[str, int]:
    return {
        **({"created": t} if t is not None else {}),
        **({"completed": end} if end is not None else {}),
    }


def _msg(
    mid: str, tp: str, t: int | None = None, end: int | None = None, /, **kw: Any
) -> dict[str, Any]:
    td = {"time": _tm(t, end)} if ("time" not in kw and (t is not None or end is not None)) else {}
    return {"id": mid, "type": tp, **td, **kw}


def _exp(
    sid: str, msgs: list[dict[str, Any]], *, t0: int | None = _T0, **info: Any
) -> dict[str, Any]:
    if t0 is not None and "time" not in info:
        info["time"] = {"created": t0}
    return {"info": {"id": sid, **info}, "messages": msgs}


def _v2(sid: str, msgs: list[dict[str, Any]], *, t0: int | None = _T0, **info: Any) -> bytes:
    return json.dumps(_exp(sid, msgs, t0=t0, **info)).encode("utf-8")


def _rj(
    etype: str,
    sid: str,
    ts: Any,
    *,
    mid: str = "",
    ptype: str = "",
    part_extra: dict[str, Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Build a compact ``opencode run --format json`` event dict."""
    ev: dict[str, Any] = {"type": etype, "timestamp": ts, "sessionID": sid, **extra}
    if ptype:
        part: dict[str, Any] = {"type": ptype, "sessionID": sid, **(part_extra or {})}
        if mid:
            part["messageID"] = mid
        ev["part"] = part
    elif mid:
        ev["messageID"] = mid
    return ev


def _rje(
    etype: str, sid: str, ts: Any, mid: str = "", part: dict[str, Any] | None = None, **kw: Any
) -> dict[str, Any]:
    return _rj(etype, sid, ts, mid=mid, ptype=_RJ_PTYPE.get(etype, ""), part_extra=part, **kw)


def _rj_stream(*events: dict[str, Any]) -> bytes:
    return ("\n".join(json.dumps(e) for e in events) + "\n").encode("utf-8")


def _create_v2_db(db_path: Path, *, with_part_table: bool = True, seed: bool = True) -> None:
    """Create a synthetic OpenCode V2 SQLite database (optionally schema-only)."""
    with closing(sqlite3.connect(db_path)) as conn:
        conn.executescript(_V2_DDL + (_V2_PART_DDL if with_part_table else ""))
        if not seed:
            conn.commit()
            return
        t, repo, r = _T0, "/workspace/repo", "ses_root_v2"
        m_s = {"id": "claude-sonnet-4-5", "providerID": "anthropic"}
        m_h = {"id": "claude-haiku-4-5", "providerID": "anthropic"}
        fb = json.dumps({"type": "through", "messageID": "msg_u1"})
        conn.execute(
            "INSERT INTO project VALUES (?,?,?,?,?)",
            ("proj_1", repo, "git", t - 400000, t + 100000),
        )
        s_ins = (
            "INSERT INTO session_v2 (id,project_id,parent_id,fork_session_id,fork_boundary,"
            "slug,directory,title,version,agent,model,idle_outcome,time_created,time_updated) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        )
        s_base = [
            (r, None, None, None, "root-session", "Inspect repository", "build", m_s, 0, 10),
            ("ses_child_v2", r, None, None, "child-subagent", "Search tests", "explore", m_h, 5, 8),
            ("ses_fork_v2", None, r, fb, "fork-branch", "Forked exploration", "plan", m_s, 12, 15),
        ]
        s_rows = [
            (
                a,
                "proj_1",
                p,
                f,
                b,
                sl,
                repo,
                ti,
                "2.0.0",
                ag,
                json.dumps(mo),
                "succeeded",
                t + c * 1000,
                t + u * 1000,
            )
            for a, p, f, b, sl, ti, ag, mo, c, u in s_base
        ]
        conn.executemany(s_ins, s_rows)
        glob_st = {
            "status": "completed",
            "input": {"pattern": "tests/**/*.py", "path": repo},
            "content": [{"type": "text", "text": "tests/test_app.py"}],
        }
        parts: list[dict[str, Any]] = [
            {"type": "reasoning", "text": "Use glob to find tests."},
            {
                "type": "tool",
                "id": "call_glob_1",
                "name": "glob",
                "time": _tm(t + 1000, t + 2000),
                "state": glob_st,
            },
        ]
        t1 = {"input": 100, "output": 20, "reasoning": 5, "cache": {"read": 50, "write": 10}}
        t2 = {"input": 140, "output": 10, "reasoning": 0, "cache": {"read": 80, "write": 0}}
        c1: list[dict[str, Any]] = [] if with_part_table else parts
        specs: list[tuple[Any, ...]] = [
            ("msg_u1", r, "user", 1, 0, 0, {"text": "Find test files."}),
            (
                "msg_a1",
                r,
                "assistant",
                2,
                1,
                2,
                {
                    "agent": "build",
                    "model": m_s,
                    "content": c1,
                    "finish": "tool-calls",
                    "cost": 0.0011,
                    "tokens": t1,
                },
            ),
            (
                "msg_a2",
                r,
                "assistant",
                3,
                3,
                4,
                {
                    "agent": "build",
                    "model": m_s,
                    "content": [{"type": "text", "text": "Found tests/test_app.py."}],
                    "finish": "stop",
                    "tokens": t2,
                },
            ),
            ("msg_cu1", "ses_child_v2", "user", 1, 5, 5, {"text": "Search for test_app"}),
            (
                "msg_ca1",
                "ses_child_v2",
                "assistant",
                2,
                6,
                8,
                {
                    "agent": "explore",
                    "model": m_h,
                    "content": [{"type": "text", "text": "Located tests/test_app.py."}],
                    "finish": "stop",
                },
            ),
            ("msg_fu1", "ses_fork_v2", "user", 1, 12, 12, {"text": "Try alternative plan."}),
            (
                "msg_fa1",
                "ses_fork_v2",
                "assistant",
                2,
                13,
                15,
                {
                    "agent": "plan",
                    "model": m_s,
                    "content": [{"type": "text", "text": "Here is the alternative plan."}],
                    "finish": "stop",
                },
            ),
        ]
        rows = [
            (
                m,
                s,
                tp,
                q,
                t + c * 1000,
                t + u * 1000,
                json.dumps(
                    {**d, "time": _tm(t + c * 1000, t + u * 1000 if tp == "assistant" else None)}
                ),
            )
            for m, s, tp, q, c, u, d in specs
        ]
        conn.executemany("INSERT INTO session_message VALUES (?,?,?,?,?,?,?)", rows)
        if with_part_table:
            p_rows = [
                ("msg_a1", r, i, p["type"], p.get("id"), t + 1000, t + 2000, json.dumps(p))
                for i, p in enumerate(parts)
            ]
            conn.executemany("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)", p_rows)
        conn.commit()


def _create_v1_tables(conn: sqlite3.Connection, *, include_migrated_id: str | None = None) -> None:
    """Create synthetic OpenCode V1 legacy tables (`session`, `message`, `part`, `todo`)."""
    conn.executescript(_V1_DDL)
    t, d, s = _T_V1, "/workspace/legacy", "ses_legacy_v1"
    conn.execute(
        "INSERT OR IGNORE INTO project VALUES (?,?,?,?,?)", ("proj_v1", d, "git", t, t + 100000)
    )
    rows = [(s, "proj_v1", None, "legacy-run", d, "Legacy V1 session", "1.19.6", t, t + 10000)]
    if include_migrated_id:
        rows.append(
            (
                include_migrated_id,
                "proj_v1",
                None,
                "dup-v1",
                d,
                "Stale V1 copy",
                "1.19.6",
                t,
                t + 1000,
            )
        )
    conn.executemany("INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?)", rows)
    a_meta = {
        "role": "assistant",
        "modelID": "gpt-5",
        "providerID": "openai",
        "agent": "build",
        "path": {"cwd": d, "root": d},
        "time": _tm(t + 1000, t + 8000),
    }
    conn.executemany(
        "INSERT INTO message VALUES (?,?,?,?,?)",
        [
            ("msg_v1_u1", s, t, t, json.dumps({"role": "user", "time": _tm(t)})),
            ("msg_v1_a1", s, t + 1000, t + 8000, json.dumps(a_meta)),
        ],
    )
    bash = {
        "status": "completed",
        "input": {"command": "git status --short"},
        "output": "M app.py\n",
        "metadata": {"exit": 0},
        "time": {"start": t + 2000, "end": t + 4000},
    }
    parts: list[tuple[str, str, dict[str, Any]]] = [
        ("prt_001", "msg_v1_u1", {"type": "text", "text": "Check git status"}),
        ("prt_002", "msg_v1_a1", {"type": "step-start"}),
        (
            "prt_003",
            "msg_v1_a1",
            {"type": "tool", "callID": "call_v1_bash", "tool": "bash", "state": bash},
        ),
        (
            "prt_004",
            "msg_v1_a1",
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
        ("prt_005", "msg_v1_a1", {"type": "step-start"}),
        ("prt_006", "msg_v1_a1", {"type": "text", "text": "Only app.py is modified."}),
        (
            "prt_007",
            "msg_v1_a1",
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
        [(p, m, s, t + 1000, t + 8000, json.dumps(data)) for p, m, data in parts],
    )
