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


"""Tests for the OpenCode read-only SQLite session store and CLI integration."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from atif import adapters
from atif.cli import main as cli_main
from atif.errors import UnsupportedFormatError

from .helpers_opencode import (
    _T_V1,
    FIXTURES,
    _assert_valid_doc,
    _create_v1_tables,
    _create_v2_db,
)


@pytest.mark.parametrize("with_part_table", [True, False])
def test_sqlite_session_store_v2_subagents_and_forks(tmp_path: Path, with_part_table: bool) -> None:
    """SQLite SessionStore discovers V2 sessions (split ``session_part`` or inline) read-only."""
    db_dir = tmp_path / "opencode"
    db_dir.mkdir()
    db_path = db_dir / "opencode.db"
    _create_v2_db(db_path, with_part_table=with_part_table)

    with adapters.open_store("opencode", location=db_dir) as store:
        refs = store.discover()
        assert [r.session_id for r in refs] == ["ses_fork_v2", "ses_root_v2", "ses_child_v2"]
        assert all(r.path is None for r in refs)
        by_id = {r.session_id: r for r in refs}
        assert by_id["ses_child_v2"].parent_session_id == "ses_root_v2"
        assert by_id["ses_fork_v2"].parent_session_id is None
        assert by_id["ses_fork_v2"].extra["fork_session_id"] == "ses_root_v2"

        # Root trajectory includes split `session_part` tool call and project VCS metadata.
        root_doc = store.load("ses_root_v2")
        _assert_valid_doc(tmp_path, root_doc, f"v2_root_{with_part_table}")
        root_traj = root_doc.trajectories[0]
        assert root_traj.trajectory.title == "Inspect repository"
        assert root_traj.trajectory.environments[0].vcs is not None
        assert root_traj.trajectory.environments[0].vcs.system == "git"
        assert root_traj.steps[1].actions[0].name == "glob"
        assert root_traj.steps[1].actions[0].canonical is not None
        assert root_traj.steps[1].actions[0].canonical.type == "file_list"

        # Subagent trajectory records parent lineage (`subagent`).
        child_doc = store.load("ses_child_v2")
        _assert_valid_doc(tmp_path, child_doc, f"v2_child_{with_part_table}")
        assert child_doc.trajectories[0].trajectory.parent_trajectory_id == "ses_root_v2"
        assert child_doc.trajectories[0].trajectory.parent_reason == "subagent"

        # Forked trajectory records fork lineage (`fork`).
        fork_doc = store.load("ses_fork_v2")
        _assert_valid_doc(tmp_path, fork_doc, f"v2_fork_{with_part_table}")
        assert fork_doc.trajectories[0].trajectory.parent_trajectory_id == "ses_root_v2"
        assert fork_doc.trajectories[0].trajectory.parent_reason == "fork"


def test_sqlite_session_store_v1_and_hybrid_dedup_and_readonly(tmp_path: Path) -> None:
    """Hybrid V1+V2 DB deduplicates migrated sessions and opens strictly read-only."""
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path, with_part_table=True)
    conn = sqlite3.connect(db_path)
    try:
        _create_v1_tables(conn, include_migrated_id="ses_root_v2")
        conn.commit()
    finally:
        conn.close()

    enforce_ro = os.name != "nt" and (not hasattr(os, "geteuid") or os.geteuid() != 0)
    mtime_before = db_path.stat().st_mtime_ns
    if enforce_ro:
        os.chmod(db_path, 0o444)
        os.chmod(tmp_path, 0o555)
    try:
        with adapters.open_store("opencode", location=db_path) as store:
            refs = store.discover()
            ids = [r.session_id for r in refs]
            # V2 `ses_root_v2` wins over V1 copy; V1-only `ses_legacy_v1` is still discovered.
            assert ids == ["ses_fork_v2", "ses_root_v2", "ses_child_v2", "ses_legacy_v1"]
            by_id = {r.session_id: r for r in refs}
            assert by_id["ses_root_v2"].extra["schema"] == "v2"
            assert by_id["ses_legacy_v1"].extra["schema"] == "v1"

            legacy_events = list(store.iter_events("ses_legacy_v1"))
            assert any(ev.get("event", {}).get("step") for ev in legacy_events)
            legacy_doc = store.load("ses_legacy_v1")
            assert legacy_doc.trajectories[0].trajectory.version is None
            assert legacy_doc.trajectories[0].trajectory.agent.version == "1.19.6"
            assert len(legacy_doc.trajectories[0].steps) == 3
            assert legacy_doc.trajectories[0].steps[1].actions[0].name == "bash"
    finally:
        if enforce_ro:
            os.chmod(tmp_path, 0o755)
            os.chmod(db_path, 0o644)

    assert db_path.stat().st_mtime_ns == mtime_before
    assert not (tmp_path / "opencode.db-wal").exists()
    assert not (tmp_path / "opencode.db-shm").exists()


def test_cli_sessions_sync_latest_and_validate_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """CLI ``agents``, ``sessions``, ``convert --latest/--session``, and ``sync`` work."""
    db_dir = tmp_path / "share" / "opencode"
    db_dir.mkdir(parents=True)
    db_path = db_dir / "opencode.db"
    _create_v2_db(db_path, with_part_table=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.delenv("OPENCODE_DB", raising=False)

    assert cli_main(["agents", "opencode", "--json"]) == 0
    agent_info = json.loads(capsys.readouterr().out)
    assert agent_info["format"] == "opencode"
    assert set(agent_info["capabilities"]) == {"import", "store"}

    assert cli_main(["sessions", "opencode", "--json"]) == 0
    sess_rows = json.loads(capsys.readouterr().out)
    assert [r["session_id"] for r in sess_rows] == ["ses_fork_v2", "ses_root_v2", "ses_child_v2"]

    latest_out = tmp_path / "latest.atif.jsonl"
    latest_ev = tmp_path / "latest.atif-e.jsonl"
    assert (
        cli_main(
            [
                "convert",
                "--from",
                "opencode",
                "--latest",
                "-o",
                str(latest_out),
                "--events-out",
                str(latest_ev),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert cli_main(["validate", "--strict", str(latest_out), str(latest_ev)]) == 0
    capsys.readouterr()

    sess_out = tmp_path / "root.atif.jsonl"
    assert (
        cli_main(["convert", "--from", "opencode", "--session", "ses_root_v2", "-o", str(sess_out)])
        == 0
    )
    capsys.readouterr()
    assert cli_main(["validate", "--strict", str(sess_out)]) == 0
    capsys.readouterr()

    sync_dir = tmp_path / "synced"
    assert (
        cli_main(
            [
                "sync",
                "--from",
                "opencode",
                "--in",
                str(db_path),
                "--out",
                str(sync_dir),
                "--events",
            ]
        )
        == 0
    )
    capsys.readouterr()
    synced_trajs = sorted(sync_dir.glob("*.atif.jsonl"))
    synced_evs = sorted(sync_dir.glob("*.atif-e.jsonl"))
    assert len(synced_trajs) == 3
    assert len(synced_evs) == 3
    assert cli_main(["validate", "--strict", *(str(p) for p in [*synced_trajs, *synced_evs])]) == 0


def test_zero_dependency_import_and_event_streaming(tmp_path: Path) -> None:
    """OpenCode stream import and SQLite store event streaming never import ``pydantic``."""
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path, with_part_table=True)
    fixture_path = FIXTURES / "opencode" / "minimal.jsonl"
    code = (
        "import io, sys\n"
        "from pathlib import Path\n"
        "from atif import adapters\n"
        f"fixture = Path({str(fixture_path)!r})\n"
        f"db_path = Path({str(db_path)!r})\n"
        "assert adapters.detect_adapter(fixture) == 'opencode'\n"
        "ev1 = list(adapters.iter_events(fixture))\n"
        "assert any('step' in r.get('event', {}) for r in ev1)\n"
        "buf = io.BytesIO()\n"
        "with fixture.open('rb') as fh:\n"
        "    res = adapters.convert_stream(\n"
        "        fh, buf, from_format='opencode', to_format='atif-e@2.0'\n"
        "    )\n"
        "assert res.records_written > 0\n"
        "with adapters.open_store('opencode', location=db_path) as store:\n"
        "    refs = store.discover()\n"
        "    assert len(refs) == 3\n"
        "    ev2 = list(store.iter_events('ses_root_v2'))\n"
        "    assert any('step' in r.get('event', {}) for r in ev2)\n"
        "assert 'pydantic' not in sys.modules, 'pydantic was imported'\n"
        "assert 'pydantic_core' not in sys.modules, 'pydantic_core was imported'\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_store_safety_wal_dedup_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Covers locked DB rejection, bad schema, UTF-8, etag, dedup, env precedence, URI chars."""
    from atif.adapters.opencode.store import resolve_opencode_db_paths

    # URI special characters round-trip cleanly.
    special_dir = tmp_path / "dir with spaces #?%20"
    special_dir.mkdir()
    special_db = special_dir / "opencode.db"
    _create_v2_db(special_db, with_part_table=True)
    with adapters.open_store("opencode", location=special_db) as store:
        refs = store.discover()
        assert len(refs) == 3
        assert all(r.size is None for r in refs)
        before_etag = next(r.etag for r in refs if r.session_id == "ses_root_v2")

    # Inserting a session_part row bumps etag even if time_updated is unchanged.
    conn = sqlite3.connect(special_db)
    conn.execute(
        "INSERT INTO session_part "
        "(session_id, message_id, ordinal, type, time_created, time_updated, data) "
        "VALUES ('ses_root_v2', 'msg_a1', 99, 'text', 1730282405000, 1730282405000, ?)",
        (json.dumps({"type": "text", "text": "appended"}),),
    )
    conn.commit()
    conn.close()
    with adapters.open_store("opencode", location=special_db) as store:
        after_etag = next(r.etag for r in store.discover() if r.session_id == "ses_root_v2")
    assert after_etag != before_etag

    # Active EXCLUSIVE lock must NOT bypass lock via immutable=1 fallback.
    lock_db = tmp_path / "locked.db"
    _create_v2_db(lock_db, with_part_table=True)
    writer = sqlite3.connect(lock_db, isolation_level=None)
    writer.execute("BEGIN EXCLUSIVE")
    try:
        from atif.adapters.opencode.store import _connect_readonly

        with pytest.raises(sqlite3.OperationalError):
            _connect_readonly(lock_db)
    finally:
        writer.execute("ROLLBACK")
        writer.close()

    # Corrupt/missing-column DB is isolated without aborting other DBs; bad UTF-8 doesn't crash.
    bad_db = tmp_path / "bad.db"
    bad_conn = sqlite3.connect(bad_db)
    bad_conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_updated INTEGER)")
    bad_conn.execute("CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT)")
    bad_conn.execute("INSERT INTO session_v2 VALUES ('ses_bad', 1000)")
    bad_conn.commit()
    bad_conn.close()

    good_db = tmp_path / "opencode.db"
    _create_v2_db(good_db, with_part_table=True)
    # Inject invalid UTF-8 bytes in a part row.
    gconn = sqlite3.connect(good_db)
    gconn.execute(
        "INSERT INTO session_part "
        "(session_id, message_id, ordinal, type, time_created, time_updated, data) "
        "VALUES ('ses_root_v2', 'msg_a1', 100, 'text', 1730282406000, 1730282406000, "
        "CAST(X'7B2274797065223A2274657874222C2274657874223A22FFFE227D' AS TEXT))"
    )
    gconn.commit()
    gconn.close()
    with adapters.open_store("opencode", location=tmp_path) as store:
        refs = store.discover()
        assert any(r.session_id == "ses_root_v2" for r in refs)
        assert not any(r.session_id == "ses_bad" for r in refs)
        emitted = list(store.iter_events("ses_root_v2"))
        assert emitted
        assert "\ufffd" in json.dumps(emitted, ensure_ascii=False)

    # Multi-DB dedup keeps newer snapshot across channel DBs.
    dedup_dir = tmp_path / "dedup"
    dedup_dir.mkdir()
    db_old = dedup_dir / "opencode.db"
    db_new = dedup_dir / "opencode-beta.db"
    for path, t_upd in ((db_old, 1000), (db_new, 9999999999)):
        c = sqlite3.connect(path)
        c.execute(
            "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, title TEXT, "
            "location TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)"
        )
        c.execute(
            "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, "
            "type TEXT, time_created INTEGER, data TEXT)"
        )
        c.execute(
            "INSERT INTO session_v2 VALUES ('ses_shared', 'p', ?, '{}', 1000, ?, '{}')",
            (f"t={t_upd}", t_upd),
        )
        c.commit()
        c.close()
    with adapters.open_store("opencode", location=dedup_dir) as store:
        shared = next(r for r in store.discover() if r.session_id == "ses_shared")
        assert shared.extra["title"] == "t=9999999999"

    # Relative $OPENCODE_DB resolves against data root; missing returns []; rel XDG ignored.
    data_root = tmp_path / "xdg" / "opencode"
    data_root.mkdir(parents=True)
    rel_db = data_root / "custom.db"
    rel_db.write_bytes(b"")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OPENCODE_DB", "custom.db")
    assert resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == [rel_db.resolve()]
    monkeypatch.setenv("OPENCODE_DB", "does-not-exist.db")
    assert resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == []
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", "relative/xdg")
    fallback_default = tmp_path / "def_oc"
    fallback_default.mkdir()
    def_db = fallback_default / "opencode.db"
    def_db.write_bytes(b"")
    assert resolve_opencode_db_paths(None, (str(fallback_default),)) == [def_db.resolve()]


def test_v1_text_separation_sqlite_errors_and_global_vcs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Covers adjacent text separation, SQLite convert error, corrupt DB error, and global vcs."""
    # 1. Adjacent discrete text parts keep a newline separator after consolidation.
    v1_multi_text = {
        "info": {"id": "ses_txt_sep", "directory": "/repo", "time": {"created": _T_V1}},
        "messages": [
            {
                "info": {
                    "id": "m_u1",
                    "sessionID": "ses_txt_sep",
                    "role": "user",
                    "time": {"created": _T_V1},
                },
                "parts": [
                    {"type": "text", "text": "Error: does-not-exist-model/."},
                    {"type": "text", "text": "Reply ok."},
                ],
            },
            {
                "info": {
                    "id": "m_a1",
                    "sessionID": "ses_txt_sep",
                    "role": "assistant",
                    "time": {"created": _T_V1 + 1000, "completed": _T_V1 + 2000},
                },
                "parts": [
                    {"type": "text", "text": "First paragraph."},
                    {"type": "text", "text": "Second paragraph."},
                    {"type": "step-finish", "reason": "stop"},
                ],
            },
        ],
    }
    doc = adapters.load_bytes(json.dumps(v1_multi_text), from_format="opencode")
    _assert_valid_doc(tmp_path, doc, "txt_sep")
    steps = doc.trajectories[0].steps
    assert steps[0].content[0].text == "Error: does-not-exist-model/.\nReply ok."
    assert steps[1].content[0].text == "First paragraph.\nSecond paragraph."

    # 2. Direct `atif convert <opencode.db> --from opencode` gives actionable guidance.
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path, with_part_table=True)
    with pytest.raises(UnsupportedFormatError, match="--session"):
        list(adapters.iter_events(db_path, from_format="opencode"))

    # 3. Explicit corrupt single DB surfaces a SQLite read error instead of "No matching".
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a real sqlite database file")
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=corrupt_db)
    assert (
        cli_main(
            [
                "sync",
                "--from",
                "opencode",
                "--in",
                str(corrupt_db),
                "--out",
                str(tmp_path / "corrupt_out"),
            ]
        )
        == 1
    )
    assert "Failed to read OpenCode SQLite database" in capsys.readouterr().err

    # 4. Global/non-git project row (worktree='/', vcs=NULL) omits bogus vcs.root_dir='/'.
    global_db = tmp_path / "global.db"
    conn = sqlite3.connect(global_db)
    _create_v1_tables(conn)
    conn.execute("UPDATE project SET worktree = '/', vcs = NULL WHERE id = 'proj_v1'")
    conn.commit()
    conn.close()
    with adapters.open_store("opencode", location=global_db) as store:
        loaded = store.load("ses_legacy_v1")
    envs = loaded.trajectories[0].trajectory.environments
    assert envs and envs[0].vcs is None


def test_store_rofs_fallback_and_error_wrapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Covers ROFS immutable=1 WAL warning, iter_events wrapping, :memory:, and close cleanup."""
    from unittest.mock import patch

    from atif.adapters.opencode.store import (
        OpenCodeStoreSession,
        _connect_readonly,
        _open_ro_conn,
        resolve_opencode_db_paths,
    )
    from atif.adapters.protocol import SessionRef

    # 1. ROFS error with non-empty -wal triggers immutable=1 fallback + RuntimeWarning.
    rofs_db = tmp_path / "rofs.db"
    _create_v2_db(rofs_db, with_part_table=True)
    rofs_db.with_name("rofs.db-wal").write_bytes(b"wal-frame-bytes")
    calls = 0

    def _fail_first(uri: str) -> sqlite3.Connection:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        return _open_ro_conn(uri)

    with (
        patch("atif.adapters.opencode.store._open_ro_conn", side_effect=_fail_first),
        pytest.warns(RuntimeWarning, match="immutable=1"),
    ):
        conn = _connect_readonly(rofs_db)
        conn.close()
    assert calls == 2

    # 2. OPENCODE_DB=":memory:" returns []; unknown session raises FileNotFoundError.
    monkeypatch.setenv("OPENCODE_DB", ":memory:")
    assert resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == []
    monkeypatch.delenv("OPENCODE_DB", raising=False)

    direct = OpenCodeStoreSession([rofs_db], agent="opencode", explicit_single_db=True)
    try:
        with pytest.raises(FileNotFoundError):
            list(direct.iter_events(SessionRef(session_id="ses_missing", agent="opencode")))
        # Unscoped db_path hint outside store._db_paths is rejected via rediscovery.
        other_db = tmp_path / "other.db"
        other_db.write_bytes(b"corrupt")
        bogus_ref = SessionRef(
            session_id="ses_missing",
            agent="opencode",
            extra={"db_path": str(other_db), "schema": "v2"},
        )
        with pytest.raises(FileNotFoundError):
            list(direct.iter_events(bogus_ref))
    finally:
        direct.close()
    assert direct._session_index == {}

    # 3. Corrupt DB read during iter_events wraps sqlite3.Error as ValueError.
    with adapters.open_store("opencode", location=rofs_db) as store:
        target_ref = next(r for r in store.discover() if r.session_id == "ses_root_v2")
    rofs_db.write_bytes(b"corrupted after discover")
    with (
        adapters.open_store("opencode", location=rofs_db) as store,
        pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"),
    ):
        list(store.iter_events(target_ref))
