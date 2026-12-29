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
import warnings
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from atif import adapters
from atif.adapters.opencode import store as oc_store
from atif.adapters.protocol import ConvertOptions, SessionRef
from atif.cli import main as cli_main
from atif.errors import UnsupportedFormatError

from .helpers_opencode import (
    _T_V1,
    FIXTURES,
    _assert_valid_doc,
    _assert_valid_events,
    _create_v1_tables,
    _create_v2_db,
)


def _sql(db_path: Path, sql: str, *params: Any) -> None:
    """Run a parameterized statement or SQL script against ``db_path`` and commit."""
    with closing(sqlite3.connect(db_path)) as conn:
        if params:
            conn.execute(sql, params)
        else:
            conn.executescript(sql)
        conn.commit()


def _discover_map(location: Path) -> dict[str, SessionRef]:
    with adapters.open_store("opencode", location=location) as store:
        return {r.session_id: r for r in store.discover()}


def _single_store(db_path: Path) -> oc_store.OpenCodeStoreSession:
    return oc_store.OpenCodeStoreSession([db_path], agent="opencode", explicit_single_db=True)


def _cli(capsys: pytest.CaptureFixture[str], *args: str, code: int = 0) -> tuple[str, str]:
    assert cli_main(list(args)) == code
    out = capsys.readouterr()
    return out.out, out.err


@pytest.mark.parametrize("with_part_table", [True, False])
def test_sqlite_session_store_v2_subagents_and_forks(tmp_path: Path, with_part_table: bool) -> None:
    """SQLite SessionStore discovers V2 sessions (split ``session_part`` or inline) read-only."""
    db_dir = tmp_path / "opencode"
    db_dir.mkdir()
    _create_v2_db(db_dir / "opencode.db", with_part_table=with_part_table)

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
        vcs = root_traj.trajectory.environments[0].vcs
        assert vcs is not None and vcs.system == "git"
        act = root_traj.steps[1].actions[0]
        assert act.name == "glob" and act.canonical is not None
        assert act.canonical.type == "file_list"

        # Subagent and forked trajectories record their respective parent lineage reasons.
        for sid, reason in (("ses_child_v2", "subagent"), ("ses_fork_v2", "fork")):
            sub_doc = store.load(sid)
            _assert_valid_doc(tmp_path, sub_doc, f"v2_{reason}_{with_part_table}")
            sub_traj = sub_doc.trajectories[0].trajectory
            assert sub_traj.parent_trajectory_id == "ses_root_v2"
            assert sub_traj.parent_reason == reason


def test_sqlite_session_store_v1_and_hybrid_dedup_and_readonly(tmp_path: Path) -> None:
    """Hybrid V1+V2 DB deduplicates migrated sessions and opens strictly read-only."""
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path, with_part_table=True)
    with closing(sqlite3.connect(db_path)) as conn:
        _create_v1_tables(conn, include_migrated_id="ses_root_v2")
        conn.commit()

    enforce_ro = os.name != "nt" and (not hasattr(os, "geteuid") or os.geteuid() != 0)
    mtime_before = db_path.stat().st_mtime_ns
    if enforce_ro:
        os.chmod(db_path, 0o444)
        os.chmod(tmp_path, 0o555)
    try:
        with adapters.open_store("opencode", location=db_path) as store:
            refs = store.discover()
            # V2 `ses_root_v2` wins over V1 copy; V1-only `ses_legacy_v1` is still discovered.
            expected = ["ses_fork_v2", "ses_root_v2", "ses_child_v2", "ses_legacy_v1"]
            assert [r.session_id for r in refs] == expected
            by_id = {r.session_id: r for r in refs}
            assert by_id["ses_root_v2"].extra["schema"] == "v2"
            assert by_id["ses_legacy_v1"].extra["schema"] == "v1"
            assert any(ev.get("event", {}).get("step") for ev in store.iter_events("ses_legacy_v1"))
            legacy = store.load("ses_legacy_v1").trajectories[0]
            assert legacy.trajectory.version is None
            assert legacy.trajectory.agent.version == "1.19.6"
            assert len(legacy.steps) == 3 and legacy.steps[1].actions[0].name == "bash"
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

    agent_info = json.loads(_cli(capsys, "agents", "opencode", "--json")[0])
    assert agent_info["format"] == "opencode"
    assert set(agent_info["capabilities"]) == {"import", "store"}

    sess_rows = json.loads(_cli(capsys, "sessions", "opencode", "--json")[0])
    assert [r["session_id"] for r in sess_rows] == ["ses_fork_v2", "ses_root_v2", "ses_child_v2"]

    latest_out, latest_ev = tmp_path / "latest.atif.jsonl", tmp_path / "latest.atif-e.jsonl"
    _cli(
        capsys,
        *("convert", "--from", "opencode", "--latest", "-o", str(latest_out)),
        *("--events-out", str(latest_ev)),
    )
    _cli(capsys, "validate", "--strict", str(latest_out), str(latest_ev))

    sess_out = tmp_path / "root.atif.jsonl"
    _cli(capsys, "convert", "--from", "opencode", "--session", "ses_root_v2", "-o", str(sess_out))
    _cli(capsys, "validate", "--strict", str(sess_out))

    sync_dir = tmp_path / "synced"
    sync_args = (
        "sync",
        "--from",
        "opencode",
        *("--in", f"{db_path}", "--out", f"{sync_dir}", "--events"),
    )
    _cli(capsys, *sync_args)
    synced_trajs = sorted(sync_dir.glob("*.atif.jsonl"))
    synced_evs = sorted(sync_dir.glob("*.atif-e.jsonl"))
    assert len(synced_trajs) == 3 and len(synced_evs) == 3
    all_synced = [str(p) for p in [*synced_trajs, *synced_evs]]
    _cli(capsys, "validate", "--strict", *all_synced)

    # Re-running unchanged keeps etag stable and output byte-identical.
    root_traj, root_ev = sync_dir / "ses_root_v2.atif.jsonl", sync_dir / "ses_root_v2.atif-e.jsonl"
    etag_1 = _discover_map(db_path)["ses_root_v2"].etag
    snap_1 = (root_traj.read_bytes(), root_ev.read_bytes())
    _cli(capsys, *sync_args)
    assert _discover_map(db_path)["ses_root_v2"].etag == etag_1
    assert (root_traj.read_bytes(), root_ev.read_bytes()) == snap_1

    # In-place UPDATE on session_part (same row count & session_v2.time_updated) bumps etag
    # and re-syncs updated content cleanly under `validate --strict`.
    _sql(
        db_path,
        "UPDATE session_part SET time_updated = time_updated + 5000, data = ? "
        "WHERE session_id = 'ses_root_v2' AND message_id = 'msg_a1' AND ordinal = 0",
        json.dumps({"type": "reasoning", "text": "Updated glob plan."}),
    )
    assert _discover_map(db_path)["ses_root_v2"].etag != etag_1
    _cli(capsys, *sync_args)
    assert "Updated glob plan." in root_traj.read_text(encoding="utf-8")
    assert "Updated glob plan." in root_ev.read_text(encoding="utf-8")
    _cli(capsys, "validate", "--strict", *all_synced)


def test_zero_dependency_store_event_streaming(tmp_path: Path) -> None:
    """OpenCode SQLite store event streaming never imports ``pydantic``."""
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path, with_part_table=True)
    code = (
        "import sys\nfrom pathlib import Path\nfrom atif import adapters\n"
        f"with adapters.open_store('opencode', location=Path({str(db_path)!r})) as store:\n"
        "    assert len(store.discover()) == 3\n"
        "    assert any('step' in r.get('event', {}) for r in store.iter_events('ses_root_v2'))\n"
        "assert 'pydantic' not in sys.modules and 'pydantic_core' not in sys.modules\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


def test_store_safety_wal_dedup_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Covers locked DB rejection, bad schema, UTF-8, etag, dedup, env precedence, URI chars."""
    # URI special characters round-trip cleanly.
    special_dir = tmp_path / "dir with spaces #?%20"
    special_dir.mkdir()
    special_db = special_dir / "opencode.db"
    _create_v2_db(special_db, with_part_table=True)
    by_id = _discover_map(special_db)
    assert len(by_id) == 3 and all(r.size is None for r in by_id.values())
    before_etag = by_id["ses_root_v2"].etag

    # Inserting a session_part row bumps etag even if time_updated is unchanged.
    _sql(
        special_db,
        "INSERT INTO session_part "
        "(session_id, message_id, ordinal, type, time_created, time_updated, data) "
        "VALUES ('ses_root_v2', 'msg_a1', 99, 'text', 1730282405000, 1730282405000, ?)",
        json.dumps({"type": "text", "text": "appended"}),
    )
    assert _discover_map(special_db)["ses_root_v2"].etag != before_etag

    # Active EXCLUSIVE lock must NOT bypass lock via immutable=1 fallback.
    lock_db = tmp_path / "locked.db"
    _create_v2_db(lock_db, with_part_table=True)
    with closing(sqlite3.connect(lock_db, isolation_level=None)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        try:
            monkeypatch.setattr(oc_store, "_SQLITE_TIMEOUT_SEC", 0.05)
            monkeypatch.setattr(oc_store, "_SQLITE_BUSY_TIMEOUT_MS", 50)
            with pytest.raises(sqlite3.OperationalError):
                oc_store._connect_readonly(lock_db)
        finally:
            writer.execute("ROLLBACK")

    # Missing-column DB is isolated without aborting other DBs; bad UTF-8 doesn't crash.
    _sql(
        tmp_path / "opencode-bad.db",
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_updated INTEGER);"
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT);"
        "INSERT INTO session_v2 VALUES ('ses_bad', 1000);",
    )
    good_db = tmp_path / "opencode.db"
    _create_v2_db(good_db, with_part_table=True)
    _sql(
        good_db,
        "INSERT INTO session_part "
        "(session_id, message_id, ordinal, type, time_created, time_updated, data) "
        "VALUES ('ses_root_v2', 'msg_a1', 100, 'text', 1730282406000, 1730282406000, "
        "CAST(X'7B2274797065223A2274657874222C2274657874223A22FFFE227D' AS TEXT));",
    )
    with adapters.open_store("opencode", location=tmp_path) as store:
        ids = {r.session_id for r in store.discover()}
        assert "ses_root_v2" in ids and "ses_bad" not in ids
        emitted = list(store.iter_events("ses_root_v2"))
        assert emitted and "\ufffd" in json.dumps(emitted, ensure_ascii=False)

    # Multi-DB dedup keeps newer snapshot across channel DBs.
    dedup_dir = tmp_path / "dedup"
    dedup_dir.mkdir()
    v2_min_ddl = (
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, title TEXT, "
        "location TEXT, time_created INTEGER, time_updated INTEGER, data TEXT);"
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, "
        "type TEXT, time_created INTEGER, data TEXT);"
    )
    for name, t_upd in (("opencode.db", 1000), ("opencode-beta.db", 9999999999)):
        _sql(
            dedup_dir / name,
            f"{v2_min_ddl}INSERT INTO session_v2 VALUES "
            f"('ses_shared', 'p', 't={t_upd}', '{{}}', 1000, {t_upd}, '{{}}');"
            "INSERT INTO session_message VALUES "
            f"('m1', 'ses_shared', 1, 'user', 1000, '{{\"text\":\"hi\"}}');"
            "INSERT INTO session_v2 VALUES "
            f"('ses_empty', 'p', 'empty', '{{}}', 1000, {t_upd}, '{{}}');",
        )
    dedup_refs = _discover_map(dedup_dir)
    assert dedup_refs["ses_shared"].extra["title"] == "t=9999999999"
    assert "ses_empty" not in dedup_refs

    # Relative $OPENCODE_DB resolves against data root; missing returns []; rel XDG ignored.
    data_root = tmp_path / "xdg" / "opencode"
    data_root.mkdir(parents=True)
    rel_db = data_root / "custom.db"
    rel_db.write_bytes(b"")
    resolve = oc_store.resolve_opencode_db_paths
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OPENCODE_DB", "custom.db")
    assert resolve(None, ("~/.local/share/opencode",)) == [rel_db]
    monkeypatch.setenv("OPENCODE_DB", "does-not-exist.db")
    assert resolve(None, ("~/.local/share/opencode",)) == []
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", "relative/xdg")
    fallback_default = tmp_path / "def_oc"
    fallback_default.mkdir()
    def_db = fallback_default / "opencode.db"
    def_db.write_bytes(b"")
    assert resolve(None, (str(fallback_default),)) == [def_db]


def test_sqlite_errors_and_global_vcs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Covers SQLite convert error, corrupt DB error, and global/non-git vcs omission."""
    # 1. Direct `atif convert <opencode.db> --from opencode` gives actionable guidance.
    db_path = tmp_path / "opencode.db"
    _create_v2_db(db_path, with_part_table=True)
    with pytest.raises(UnsupportedFormatError, match="--session"):
        list(adapters.iter_events(db_path, from_format="opencode"))

    # 2. Explicit corrupt single DB surfaces a SQLite read error instead of "No matching".
    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a real sqlite database file")
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=corrupt_db)
    _, err = _cli(
        capsys,
        *("sync", "--from", "opencode", "--in", str(corrupt_db)),
        *("--out", str(tmp_path / "corrupt_out")),
        code=1,
    )
    assert "Failed to read OpenCode SQLite database" in err

    # 3. Global/non-git project row (worktree='/', vcs=NULL) omits bogus vcs.root_dir='/'.
    global_db = tmp_path / "global.db"
    with closing(sqlite3.connect(global_db)) as conn:
        _create_v1_tables(conn)
        conn.execute("UPDATE project SET worktree = '/', vcs = NULL WHERE id = 'proj_v1'")
        conn.commit()
    with adapters.open_store("opencode", location=global_db) as store:
        envs = store.load("ses_legacy_v1").trajectories[0].trajectory.environments
    assert envs and envs[0].vcs is None


def test_store_rofs_fallback_and_warnings(tmp_path: Path) -> None:
    """ROFS errors with non-empty -wal fall back to immutable=1 with a warning only on success."""
    rofs_db = tmp_path / "rofs.db"
    _create_v2_db(rofs_db, with_part_table=True)
    rofs_db.with_name("rofs.db-wal").write_bytes(b"wal-frame-bytes")
    real_open_ro = oc_store._open_ro_conn
    seen_uris: list[str] = []

    def _fail_first(uri: str) -> sqlite3.Connection:
        seen_uris.append(uri)
        if len(seen_uris) == 1:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        return real_open_ro(uri)

    with (
        patch("atif.adapters.opencode.store._open_ro_conn", side_effect=_fail_first),
        pytest.warns(RuntimeWarning, match="immutable=1"),
        closing(oc_store._connect_readonly(rofs_db)),
    ):
        pass
    assert len(seen_uris) == 2 and "immutable=1" in seen_uris[1]

    with (
        patch(
            "atif.adapters.opencode.store._open_ro_conn",
            side_effect=sqlite3.OperationalError("unable to open database file"),
        ),
        warnings.catch_warnings(record=True) as caught,
        pytest.raises(sqlite3.OperationalError),
    ):
        warnings.simplefilter("always")
        oc_store._connect_readonly(rofs_db)
    assert not caught


def test_store_env_and_missing_sessions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """OPENCODE_DB=':memory:' returns []; unknown/unscoped sessions raise FileNotFoundError."""
    monkeypatch.setenv("OPENCODE_DB", ":memory:")
    assert oc_store.resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == []
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    assert oc_store.resolve_opencode_db_paths(None, ()) == []

    db_path = tmp_path / "valid.db"
    _create_v2_db(db_path, with_part_table=True)
    other_db = tmp_path / "other.db"
    other_db.write_bytes(b"corrupt")
    direct = _single_store(db_path)
    with closing(direct):
        for ref in (
            SessionRef(session_id="ses_missing", agent="opencode"),
            SessionRef("ses_missing", "opencode", extra={"db_path": str(other_db), "schema": "v2"}),
        ):
            with pytest.raises(FileNotFoundError):
                list(direct.iter_events(ref))
        ref_ok = direct.discover()[0]
        ov = list(
            direct.iter_events(
                ref_ok, options=ConvertOptions(session_id="custom-s", trajectory_id="custom-t")
            )
        )
        assert ov and ov[0]["trajectory_id"] == "custom-t"
        assert ov[0]["session_id"] == "custom-s"
    assert direct._session_index == {}


def test_store_symlink_fastpath_and_etag_updates(tmp_path: Path) -> None:
    """In-place part update bumps etag; symlinked DB uses hint fast-path and rolls back tx."""
    in_place_db = tmp_path / "inplace.db"
    _create_v2_db(in_place_db, with_part_table=True)
    sym_db = tmp_path / "sym-opencode.db"
    sym_db.symlink_to(in_place_db)
    ref_before = _discover_map(sym_db)["ses_root_v2"]
    with closing(sqlite3.connect(in_place_db)) as upd_conn:
        upd_conn.execute(
            "UPDATE session_part SET time_updated = time_updated + 5000 "
            "WHERE session_id = 'ses_root_v2' AND message_id = 'msg_a1'"
        )
        upd_conn.execute(
            "UPDATE session_message SET data = ? "
            "WHERE session_id = 'ses_root_v2' AND id = 'msg_u1'",
            (json.dumps({"type": "user", "text": "hello", "time": {}}),),
        )
        upd_conn.commit()
    ref_after = _discover_map(sym_db)["ses_root_v2"]
    assert ref_after.etag != ref_before.etag

    fresh_sym = _single_store(sym_db)
    with (
        closing(fresh_sym),
        patch.object(fresh_sym, "discover", side_effect=AssertionError("should use fast-path")),
    ):
        assert list(fresh_sym.iter_events(ref_after))
        assert all(not c.in_transaction for c, _ in fresh_sym._conns.values())


def test_store_v2_schema_edge_cases(tmp_path: Path) -> None:
    """Covers NULL/empty/mixed-case type, NULL seq, fork_boundary, split vs inline, project."""
    null_type_db = tmp_path / "null_type.db"
    _sql(
        null_type_db,
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_created INTEGER);"
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT, "
        "time_created INTEGER, data TEXT);"
        "INSERT INTO session_v2 VALUES ('ses_nt', 1730282400000);"
        "INSERT INTO session_message VALUES "
        "('m1', 'ses_nt', NULL, 1730282401000, "
        '\'{"type":"user","text":"from data.type","time":{}}\'),'
        "('m2', 'ses_nt', '', 1730282402000, "
        '\'{"type":"user","text":"from empty col","time":{}}\');',
    )
    with adapters.open_store("opencode", location=null_type_db) as store:
        nt_steps = store.load("ses_nt").trajectories[0].steps
    assert [s.content[0].text for s in nt_steps] == ["from data.type", "from empty col"]
    assert nt_steps[0].start_time == "2024-10-30T10:00:01Z"

    edge_db = tmp_path / "edge_v2.db"
    _sql(
        edge_db,
        "CREATE TABLE project (vcs TEXT, worktree TEXT);"
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT, "
        "fork_session_id TEXT, fork_boundary TEXT, time_created INTEGER);"
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, seq INTEGER, "
        "type TEXT, time_created INTEGER, data TEXT);"
        "CREATE TABLE session_part (session_id TEXT, message_id TEXT, ordinal INTEGER, "
        "data TEXT);"
        "INSERT INTO session_v2 VALUES "
        "('ses_ed', 'p_noid', '   ', '   ', 'msg_cut', 1730282400000);"
        "INSERT INTO session_message VALUES "
        "('m1', 'ses_ed', 1, 'user', 1730282401000, '{\"text\":\"FIRST\"}'),"
        "('m2', 'ses_ed', 2, 'Assistant', 1730282402000, "
        '\'{"model":{"id":"m","providerID":"p"},"content":[{"type":"text","text":"INLINE"}],'
        '"cost":NaN}\'),'
        "('m3', 'ses_ed', NULL, 'user', 1730282403000, '{\"text\":\"THIRD\"}');"
        "INSERT INTO session_part VALUES "
        '(\'ses_ed\', \'m2\', 0, \'{"type":"text","text":"SPLIT"}\');',
    )
    edge_ref = _discover_map(edge_db)["ses_ed"]
    assert edge_ref.parent_session_id is None and "fork_session_id" not in edge_ref.extra
    with adapters.open_store("opencode", location=edge_db) as store:
        ed_traj = store.load("ses_ed").trajectories[0]
    assert [s.content[0].text for s in ed_traj.steps] == ["FIRST", "SPLIT", "THIRD"]

    # Plain-string fork_boundary is preserved when fork_session_id is non-empty.
    _sql(
        edge_db,
        "UPDATE session_v2 SET fork_session_id = 'ses_parent' WHERE id = 'ses_ed';",
    )
    with adapters.open_store("opencode", location=edge_db) as store:
        ed_traj2 = store.load("ses_ed").trajectories[0]
    assert ed_traj2.trajectory.extensions is not None
    assert ed_traj2.trajectory.extensions["ai.opencode"]["fork_boundary"] == "msg_cut"


def test_store_corruption_and_overflow_guards(tmp_path: Path) -> None:
    """Corrupt B-trees, missing id columns, overflow epochs, and post-discover corruption."""
    btree_db = tmp_path / "corrupt_btree.db"
    _create_v2_db(btree_db, with_part_table=True)
    with closing(sqlite3.connect(btree_db)) as bc:
        rootpage = int(
            bc.execute("SELECT rootpage FROM sqlite_master WHERE name = 'session_v2'").fetchone()[0]
        )
    raw_bytes = bytearray(btree_db.read_bytes())
    page_size = int.from_bytes(raw_bytes[16:18], "big")
    raw_bytes[(rootpage - 1) * page_size : rootpage * page_size] = b"\xff" * page_size
    btree_db.write_bytes(bytes(raw_bytes))
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=btree_db)

    iso_dir = tmp_path / "iso"
    iso_dir.mkdir()
    _create_v2_db(iso_dir / "opencode.db", with_part_table=True)
    (iso_dir / "opencode-corrupt.db").write_bytes(b"not sqlite")
    (iso_dir / "opencode-btree.db").write_bytes(bytes(raw_bytes))
    no_id_db = iso_dir / "opencode-noid.db"
    _sql(
        no_id_db,
        "CREATE TABLE session_v2 (title TEXT); CREATE TABLE session_message "
        "(id TEXT, session_id TEXT, type TEXT, time_created INTEGER, data TEXT);",
    )
    assert "ses_root_v2" in _discover_map(iso_dir)
    with (
        closing(_single_store(no_id_db)) as s,
        pytest.raises(FileNotFoundError, match="missing 'id' column"),
    ):
        ref = SessionRef(
            "ses_x", "opencode", extra={"db_path": str(no_id_db.resolve()), "schema": "v2"}
        )
        list(s.iter_events(ref))

    assert oc_store._epoch_ms_to_sec(10**400) is None
    assert oc_store._epoch_ms_to_sec(float("inf")) is None

    corrupt_after_db = tmp_path / "corrupt_after.db"
    _create_v2_db(corrupt_after_db, with_part_table=True)
    target_ref = _discover_map(corrupt_after_db)["ses_root_v2"]
    corrupt_after_db.write_bytes(b"corrupted after discover")
    with (
        adapters.open_store("opencode", location=corrupt_after_db) as store,
        pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"),
    ):
        list(store.iter_events(target_ref))


def test_sqlite_wal_concurrent_writer_snapshot(tmp_path: Path) -> None:
    """Reads uncheckpointed WAL frames via ``?mode=ro`` cleanly beside an uncommitted writer."""
    wal_db = tmp_path / "opencode.db"
    _create_v2_db(wal_db, with_part_table=True)
    upd = (
        "UPDATE session_part SET data = ? "
        "WHERE session_id = 'ses_root_v2' AND message_id = 'msg_a1' AND ordinal = 0"
    )
    with (
        closing(sqlite3.connect(wal_db, isolation_level=None)) as writer,
        closing(_single_store(wal_db)) as store,
    ):
        try:
            assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("BEGIN IMMEDIATE")
            writer.execute(upd, ('{"type":"reasoning","text":"committed wal frame"}',))
            writer.execute("COMMIT")
            assert wal_db.with_name("opencode.db-wal").stat().st_size > 0
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE session_v2 SET title = 'Uncommitted' WHERE id = 'ses_root_v2'")
            writer.execute(upd, ('{"type":"reasoning","text":"uncommitted dirty"}',))
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                root_ref = next(r for r in store.discover() if r.session_id == "ses_root_v2")
                dumped = json.dumps(list(store.iter_events(root_ref)))
            assert not caught and root_ref.extra["title"] == "Inspect repository"
            assert "committed wal frame" in dumped and "uncommitted dirty" not in dumped
            assert store._conns and all(not c.in_transaction for c, _ in store._conns.values())
        finally:
            if writer.in_transaction:
                writer.execute("ROLLBACK")


def test_v1_subagent_and_db_export_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verifies V1 child-subagent lineage discovery and SQLite DB vs export JSON parity."""
    v1_db, t = tmp_path / "v1_sub.sqlite", _T_V1
    with closing(sqlite3.connect(v1_db)) as c:
        _create_v1_tables(c)
        c.executescript(
            f"INSERT INTO session VALUES ('ses_child_v1','proj_v1','ses_legacy_v1','c',"
            f"'/workspace/legacy','V1 sub','1.19.6',{t + 2000},{t + 5000});"
            f"INSERT INTO message VALUES ('m_cu','ses_child_v1',{t + 2000},{t + 2000},"
            '\'{"role":"user"}\'),'
            f"('m_ca','ses_child_v1',{t + 3000},{t + 5000},"
            '\'{"role":"assistant","agent":"explore","modelID":"gpt-5"}\');'
            f"INSERT INTO part VALUES ('p1','m_cu','ses_child_v1',{t + 2000},{t + 2000},"
            '\'{"type":"text","text":"Hi"}\'),'
            f"('p2','m_ca','ses_child_v1',{t + 3000},{t + 5000},"
            '\'{"type":"text","text":"Ok"}\'),'
            f"('p3','m_ca','ses_child_v1',{t + 5000},{t + 5000},"
            '\'{"type":"step-finish","reason":"stop"}\');'
        )
    with adapters.open_store("opencode", location=tmp_path) as store:
        ref = next(r for r in store.discover() if r.session_id == "ses_child_v1")
        assert ref.parent_session_id == "ses_legacy_v1" and ref.extra["schema"] == "v1"
        _assert_valid_events(tmp_path, list(store.iter_events(ref)), "v1_child")
        doc = store.load(ref)
        _assert_valid_doc(tmp_path, doc, "v1_child")
        assert doc.trajectories[0].trajectory.parent_trajectory_id == "ses_legacy_v1"
        assert doc.trajectories[0].trajectory.parent_reason == "subagent"

    exp_path = FIXTURES / "opencode" / "minimal.jsonl"
    raw = json.loads(exp_path.read_text(encoding="utf-8"))
    info, sid, parity_db = raw["info"], raw["info"]["id"], tmp_path / "parity.db"
    _create_v2_db(parity_db, with_part_table=True, seed=False)
    with closing(sqlite3.connect(parity_db)) as pc:
        s_row = [info[k] for k in ("id", "projectID", "slug")] + [info["location"]["directory"]]
        s_row += [info[k] for k in ("title", "version", "agent")] + [json.dumps(info["model"])]
        s_row += [info["outcome"], info["time"]["created"], info["time"]["updated"]]
        pc.execute(
            "INSERT INTO session_v2 (id,project_id,slug,directory,title,version,agent,model,"
            "idle_outcome,time_created,time_updated) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            s_row,
        )
        for seq, msg in enumerate(raw["messages"], 1):
            ts, row_msg = msg["time"]["created"], msg
            if msg["id"] == "msg_002":
                parts = [
                    (msg["id"], sid, i, p["type"], None, ts, ts, json.dumps(p))
                    for i, p in enumerate(msg["content"])
                ]
                pc.executemany("INSERT INTO session_part VALUES (?,?,?,?,?,?,?,?)", parts)
                row_msg = {**msg, "content": []}
            pc.execute(
                "INSERT INTO session_message VALUES (?,?,?,?,?,?,?)",
                (msg["id"], sid, msg["type"], seq, ts, ts, json.dumps(row_msg)),
            )
        pc.commit()
    db_out, exp_out = tmp_path / "from_db.atif.jsonl", tmp_path / "from_export.atif.jsonl"
    with adapters.open_store("opencode", location=parity_db) as store:
        store.convert(sid, db_out)
    adapters.convert(exp_path, exp_out, from_format="opencode")
    out, _ = _cli(capsys, "diff", str(db_out), str(exp_out))
    assert "No differences." in out
    assert db_out.read_text(encoding="utf-8") == exp_out.read_text(encoding="utf-8")
