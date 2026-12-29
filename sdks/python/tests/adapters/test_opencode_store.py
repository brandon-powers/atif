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


"""The read-only OpenCode SQLite session store."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import sqlite3
import warnings
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from atif import adapters
from atif.adapters.opencode.store import (
    OpenCodeStoreSession,
    _connect_readonly,
    _is_readonly_fs_error,
    resolve_opencode_db_paths,
)
from atif.cli import main
from atif.errors import UnsupportedFormatError

from .helpers_opencode import (
    FIXTURES,
    actions,
    convert,
    fixture,
    load_export,
    make_db,
    split,
    validate,
)

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAAEElEQVR4nGP4z8AARwzEcQCukw/x0F8jngAAAABJRU5ErkJggg=="
)
KEPT, DELETED = "ses_d3e7f972bffeSQAl3qK9e51nSp", "ses_d3e7f8963ffeZPkCkYycf5bfBB"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))


def _load(location: Path, tmp_path: Path) -> dict[str, tuple[dict[str, Any], list[dict[str, Any]]]]:
    with adapters.open_store("opencode", location=location) as store:
        return {
            ref.session_id: split(validate(list(store.iter_events(ref)), tmp_path))
            for ref in store.discover()
        }


@pytest.mark.parametrize(
    ("db_name", "export"), [("v2_rich_db", "rich_session"), ("v1_rich_db", "v1_export")]
)
def test_db_matches_export(db_name: str, export: str, tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", db_name)
    before = db.read_bytes()
    sessions = _load(db, tmp_path)
    src_id = load_export(export)["info"]["id"]
    traj, steps = sessions[src_id]
    exp_traj, exp_steps = convert(export, tmp_path)
    assert steps == exp_steps
    assert traj["final_metrics"] == exp_traj["final_metrics"]
    source = load_export(export)
    directory = source["info"].get("directory") or source["info"]["location"]["directory"]
    assert traj["environments"][0]["vcs"] == {"system": "git", "root_dir": directory}
    (child_id,) = set(sessions) - {src_id}
    child = sessions[child_id][0]
    assert child["session_id"] == src_id
    assert child["parent_action_id"] in {a["action_id"] for a in actions(steps)}
    assert db.read_bytes() == before


def test_media_db_matches_export(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    ((traj, steps),) = _load(db, tmp_path).values()
    exp_traj, exp_steps = convert("v2_media", tmp_path)
    assert traj["id"] == exp_traj["id"]
    assert steps == exp_steps
    image = next(c for c in steps[0]["content"] if c["type"] == "image")
    export_image = next(c for c in exp_steps[0]["content"] if c["type"] == "image")
    assert image["source"]["uri"] == export_image["source"]["uri"]


def test_split_and_inline_content_are_merged(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_rich_db")
    src = load_export("rich_session")
    last = next(
        m
        for m in reversed(src["messages"])
        if m.get("type") == "assistant"
        and any(p.get("type") == "text" and p.get("text") for p in m.get("content") or [])
    )
    previous = next(p["text"] for p in last["content"] if p.get("type") == "text" and p.get("text"))
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "UPDATE session_message SET data = json_set(data, '$.content', "
            'json(\'[{"type":"text","text":"inline"}]\')) WHERE id = ?',
            (last["id"],),
        )
        conn.commit()
    _, steps = _load(db, tmp_path)[src["info"]["id"]]
    assert any(
        previous in (c.get("text") or "") and "inline" in (c.get("text") or "")
        for c in steps[-1]["content"]
    )


def test_v2_store_copies_session_version(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_rich_db")
    sessions = _load(db, tmp_path)
    assert sessions
    assert all(traj["agent"]["version"] == "2.6.7" for traj, _ in sessions.values())
    export, _ = convert("rich_session", tmp_path)
    assert "version" not in export["agent"]

    migrated = make_db(tmp_path / "migrated.db", "v2_migrated_db")
    traj, _ = _load(migrated, tmp_path)[KEPT]
    assert traj["agent"]["version"] == "1.19.6"


def test_migrated_v1_sessions_are_not_resurrected(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_migrated_db")
    assert [r.session_id for r in adapters.discover_sessions("opencode", location=db)] == [KEPT]

    def ids(state: str) -> set[str]:
        path = make_db(
            tmp_path / f"{abs(hash(state))}.db",
            "v2_migrated_db",
            f"UPDATE kv SET value = '{state}' WHERE key = 'migration.v1-v2'",
        )
        return {r.session_id for r in adapters.discover_sessions("opencode", location=path)}

    assert ids('{"phase":"sessions"}') == {KEPT, DELETED}
    assert ids(f'{{"phase":"sessions","cursor":"{KEPT}"}}') == {KEPT, DELETED}
    assert ids(f'{{"phase":"sessions","cursor":"{DELETED}"}}') == {KEPT}


def test_media_refs_are_hydrated(tmp_path: Path) -> None:
    digest = hashlib.sha256(PNG).hexdigest()
    db = make_db(tmp_path / "store" / "opencode.db", "v2_media_db")

    def media() -> list[dict[str, Any]]:
        ((_, steps),) = _load(db, tmp_path).values()
        return [steps[0]["content"][-1]["source"], actions(steps)[0]["output"][-1]["source"]]

    want = f"data:image/png;base64,{base64.b64encode(PNG).decode()}"
    assert all(m.get("uri") == want for m in media())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DELETE FROM blob")
        conn.commit()
    assert all(m.get("digest") == f"urn:sha256:{digest}" for m in media())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute(
            "INSERT INTO blob (hash, mime, bytes, data, time_created) "
            "VALUES (?, 'image/png', ?, ?, 1)",
            (digest, len(PNG), PNG),
        )
        conn.commit()
    assert all(m.get("uri") == want for m in media())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DELETE FROM blob")
        conn.commit()
    (db.parent / "blobs").mkdir()
    (db.parent / "blobs" / digest).write_bytes(PNG)
    assert all(m.get("uri") == want for m in media())


def test_default_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "xdg" / "opencode"
    db = make_db(data / "opencode.db", "v2_media_db")
    make_db(data / "opencode-next.db", "v2_media_db")
    assert len(adapters.discover_sessions("opencode")) == 1

    custom = make_db(tmp_path / "elsewhere" / "custom.db", "v1_rich_db")
    monkeypatch.setenv("OPENCODE_DB", str(custom))
    assert len(adapters.discover_sessions("opencode")) == 2
    monkeypatch.setenv("OPENCODE_DB", "opencode.db")
    assert resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == [db]
    monkeypatch.setenv("OPENCODE_DB", ":memory:")
    assert adapters.discover_sessions("opencode") == []
    monkeypatch.delenv("OPENCODE_DB")
    monkeypatch.delenv("XDG_DATA_HOME")
    home_db = make_db(tmp_path / "home/.local/share/opencode/opencode.db", "v2_media_db")
    assert resolve_opencode_db_paths(None, ("~/.local/share/opencode",)) == [home_db]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_unreadable_and_readonly_directories(tmp_path: Path) -> None:
    data = tmp_path / "xdg" / "opencode"
    db = make_db(data / "opencode.db", "v2_media_db")
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
    data.chmod(0o555)
    try:
        assert len(adapters.discover_sessions("opencode")) == 1
        data.chmod(0)
        with pytest.warns(RuntimeWarning, match="Unable to read OpenCode data directory"):
            assert adapters.discover_sessions("opencode") == []
        assert adapters.discover_sessions("opencode", location=db) == []
    finally:
        data.chmod(0o755)


def test_only_readonly_filesystems_fall_back_to_immutable(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    exc = sqlite3.OperationalError("unable to open database file")
    exc.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
    assert not _is_readonly_fs_error(exc, db)
    exc.sqlite_errorcode = sqlite3.SQLITE_READONLY_DIRECTORY
    assert _is_readonly_fs_error(exc, db)
    exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
    assert not _is_readonly_fs_error(exc, db)
    with pytest.raises(sqlite3.OperationalError):
        _connect_readonly(tmp_path / "missing.db")


def test_unrelated_inputs_do_not_break_discovery(tmp_path: Path) -> None:
    claude = FIXTURES.parent / "claude_code" / "minimal.jsonl"
    with pytest.warns(RuntimeWarning, match="not an OpenCode database or session export"):
        assert all(r.agent != "opencode" for r in adapters.discover_sessions(location=claude))
    other = tmp_path / "other.db"
    with closing(sqlite3.connect(other)) as conn:
        conn.execute("CREATE TABLE t (x)")
    assert adapters.discover_sessions(location=other) == []
    broken = tmp_path / "broken.db"
    broken.write_bytes(make_db(tmp_path / "ok.db", "v2_media_db").read_bytes()[:100])
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=broken)
    mixed = tmp_path / "mixed"
    make_db(mixed / "opencode.db", "v2_media_db")
    (mixed / "opencode-broken.db").write_bytes(broken.read_bytes())
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=mixed)
    with pytest.warns(RuntimeWarning, match="Skipping opencode store during unscoped discovery"):
        assert adapters.discover_sessions(location=broken) == []
    notes = tmp_path / "notes.json"
    notes.write_text('{"a": 1}')
    with pytest.raises(ValueError, match="not an OpenCode database or session export"):
        adapters.discover_sessions("opencode", location=notes)
    with pytest.warns(RuntimeWarning, match="not an OpenCode database or session export"):
        assert all(r.agent != "opencode" for r in adapters.discover_sessions(location=notes))
    export = tmp_path / "session.json"
    shutil.copy(fixture("minimal"), export)
    assert adapters.discover_sessions("opencode", location=export)


def test_unscoped_discovery_does_not_swallow_unrelated_value_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")

    def boom(self: OpenCodeStoreSession) -> list[Any]:
        raise ValueError("unrelated store failure")

    monkeypatch.setattr(OpenCodeStoreSession, "discover", boom)
    with pytest.raises(ValueError, match="unrelated store failure"):
        adapters.discover_sessions(location=db)


def test_sessions_without_steps_are_hidden(tmp_path: Path) -> None:
    db = make_db(
        tmp_path / "opencode.db", "v2_media_db", "DELETE FROM session_message WHERE type != 'idle'"
    )
    assert adapters.discover_sessions("opencode", location=db) == []
    empty = make_db(
        tmp_path / "empty.db",
        "v2_media_db",
        "DELETE FROM session_message WHERE type != 'user'",
        "UPDATE session_message SET type = 'system', data = '{}'",
    )
    with adapters.open_store("opencode", location=empty) as store:
        (ref,) = store.discover()
        assert ref.size
        with pytest.raises(UnsupportedFormatError, match="no step or action"):
            list(store.iter_events(ref))


def test_etag_and_lookups(tmp_path: Path) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    with adapters.open_store("opencode", location=db) as store:
        (ref,) = store.discover()
    # A fresh handle resolves refs discovered earlier, as ``atif sync`` does.
    with adapters.open_store("opencode", location=db) as store:
        assert list(store.iter_events(ref))
        bare = adapters.SessionRef(ref.session_id, "opencode")
        assert list(store.iter_events(bare))
        with pytest.raises(FileNotFoundError):
            list(
                store.iter_events(
                    adapters.SessionRef(
                        "ses_none", "opencode", extra={"db_path": "/x.db", "schema": "v2"}
                    )
                )
            )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE session_message SET data = json_set(data, '$.x', 1)")
        conn.commit()
    assert adapters.discover_sessions("opencode", location=db)[0].etag != ref.etag


def test_conversion_never_overwrites_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = make_db(tmp_path / "opencode.db", "v2_media_db")
    before = db.read_bytes()
    monkeypatch.setenv("OPENCODE_DB", str(db))
    with adapters.open_store("opencode") as store:
        (ref,) = store.discover()
        with pytest.raises(ValueError, match="Refusing to overwrite"):
            store.convert(ref, db)
    for target in (db, db.with_name("opencode.db-wal")):
        assert (
            main(["convert", "--from", "opencode", "--session", ref.session_id, "-o", str(target)])
            != 0
        )
        assert main(["convert", "--latest", "--events-out", str(target)]) != 0
    err = capsys.readouterr().err.lower()
    assert err.count("refusing to overwrite") == 4
    out = tmp_path / "out"
    assert main(["sync", "--from", "opencode", "--in", str(db), "--out", str(out)]) == 0
    assert db.read_bytes() == before


def test_export_files_can_be_synced(tmp_path: Path) -> None:
    src = tmp_path / "exports"
    src.mkdir()
    shutil.copy(fixture("minimal"), src / "one.json")
    shutil.copy(fixture("run_json"), src)
    (src / "notes.json").write_text('{"a": 1}')
    refs = adapters.discover_sessions("opencode", location=src)
    assert sorted(r.session_id for r in refs) == ["one", "run_json"]
    with adapters.open_store("opencode", location=src / "one.json") as store:
        (ref,) = store.discover()
        assert list(store.iter_events(ref))
    out = tmp_path / "out"
    assert main(["sync", "--from", "opencode", "--in", str(src), "--out", str(out)]) == 0
    assert len(list(out.iterdir())) == 2


def test_duplicate_sessions_prefer_the_newest(tmp_path: Path) -> None:
    old = make_db(tmp_path / "old.db", "v2_media_db")
    new = make_db(
        tmp_path / "new.db", "v2_media_db", "UPDATE session_v2 SET time_updated = time_updated + 1"
    )
    session = OpenCodeStoreSession([old, new])
    try:
        (ref,) = session.discover()
    finally:
        session.close()
    assert ref.extra["db_path"] == str(new.resolve())


def test_corrupt_database_and_wal_snapshot(tmp_path: Path) -> None:
    db = make_db(tmp_path / "corrupt.db", "v2_media_db")
    raw = bytearray(db.read_bytes())
    page = int.from_bytes(raw[16:18], "big")
    page = 65536 if page == 1 else page
    with closing(sqlite3.connect(db)) as conn:
        root = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = 'session_v2'"
        ).fetchone()[0]
    raw[(root - 1) * page : root * page] = b"\xff" * page
    db.write_bytes(raw)
    with pytest.raises(ValueError, match="Failed to read OpenCode SQLite database"):
        adapters.discover_sessions("opencode", location=db)

    wal = make_db(tmp_path / "wal" / "opencode.db", "v2_media_db")
    with closing(sqlite3.connect(wal, isolation_level=None)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower() == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute(
            "UPDATE session_part SET data = ? WHERE type = 'text'",
            ('{"type":"text","text":"committed wal frame"}',),
        )
        assert wal.with_name("opencode.db-wal").stat().st_size > 0
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE session_v2 SET title = 'Uncommitted'")
        writer.execute(
            "UPDATE session_part SET data = ? WHERE type = 'text'",
            ('{"type":"text","text":"uncommitted dirty"}',),
        )
        try:
            with warnings.catch_warnings(record=True) as caught:
                warnings.simplefilter("always")
                with adapters.open_store("opencode", location=wal) as store:
                    (ref,) = store.discover()
                    dumped = json.dumps(list(store.iter_events(ref)))
            assert not caught
            assert ref.session_id == "ses_d3e8ac9beffem6p7WeFgINc171"
            assert "committed wal frame" in dumped
            assert "uncommitted dirty" not in dumped
        finally:
            writer.execute("ROLLBACK")


def test_db_fork_and_share_fields(tmp_path: Path) -> None:
    fork = make_db(
        tmp_path / "fork.db",
        "v2_media_db",
        """UPDATE session_v2 SET fork_session_id = 'ses_src',
           fork_boundary = '{"type":"through","messageID":"msg_x"}'""",
    )
    ((traj, steps),) = _load(fork, tmp_path).values()
    assert traj["parent_trajectory_id"] == "ses_src"
    assert traj["parent_reason"] == "fork"
    assert all(step.get("original_trajectory_reason") != "fork" for step in steps)
    copied = make_db(
        tmp_path / "copied.db",
        "v2_media_db",
        """UPDATE session_v2 SET fork_session_id = 'ses_src',
           fork_boundary = '{"type":"through","messageID":"msg_x"}',
           time_created = time_created + 100000""",
    )
    ((copied_traj, copied_steps),) = _load(copied, tmp_path).values()
    assert copied_traj["parent_trajectory_id"] == "ses_src"
    assert copied_steps
    assert all(step.get("original_trajectory_id") == "ses_src" for step in copied_steps)
    assert all(step.get("original_trajectory_reason") == "fork" for step in copied_steps)
    shared = make_db(tmp_path / "s.db", "v1_rich_db", "UPDATE session SET share_url = 'https://s'")
    trajs = [t for t, _ in _load(shared, tmp_path).values()]
    assert trajs[0]["extensions"]["ai.opencode"]["share_url"] == "https://s"


# OpenCode v1.1.65 storage records. Later V1 exports add session-level fields
# that a pre-1.2 folder never wrote.
_SESSION_INFO_KEYS = (
    "id",
    "slug",
    "projectID",
    "directory",
    "parentID",
    "summary",
    "share",
    "title",
    "version",
    "time",
    "permission",
    "revert",
)
_SESSION_TIME_KEYS = ("created", "updated", "compacting", "archived")
_SESSION_SUMMARY_KEYS = ("additions", "deletions", "files", "diffs")
_USER_MESSAGE_KEYS = (
    "id",
    "sessionID",
    "role",
    "time",
    "format",
    "summary",
    "agent",
    "model",
    "system",
    "tools",
    "variant",
)
_ASSISTANT_MESSAGE_KEYS = (
    "id",
    "sessionID",
    "role",
    "time",
    "error",
    "parentID",
    "modelID",
    "providerID",
    "mode",
    "agent",
    "path",
    "summary",
    "cost",
    "tokens",
    "structured",
    "variant",
    "finish",
)
_PART_KEYS = {
    "text": (
        "id",
        "sessionID",
        "messageID",
        "type",
        "text",
        "synthetic",
        "ignored",
        "time",
        "metadata",
    ),
    "reasoning": ("id", "sessionID", "messageID", "type", "text", "metadata", "time"),
    "file": ("id", "sessionID", "messageID", "type", "mime", "filename", "url", "source"),
    "tool": ("id", "sessionID", "messageID", "type", "callID", "tool", "state", "metadata"),
    "step-start": ("id", "sessionID", "messageID", "type", "snapshot"),
    "step-finish": ("id", "sessionID", "messageID", "type", "reason", "snapshot", "cost", "tokens"),
    "snapshot": ("id", "sessionID", "messageID", "type", "snapshot"),
    "patch": ("id", "sessionID", "messageID", "type", "hash", "files"),
    "agent": ("id", "sessionID", "messageID", "type", "name", "source"),
    "retry": ("id", "sessionID", "messageID", "type", "attempt", "error", "time"),
    "compaction": ("id", "sessionID", "messageID", "type", "auto"),
    "subtask": (
        "id",
        "sessionID",
        "messageID",
        "type",
        "prompt",
        "description",
        "agent",
        "model",
        "command",
    ),
}


def _pick(record: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: record[key] for key in keys if key in record}


def _write_storage_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _v165_session_info(info: dict[str, Any]) -> dict[str, Any]:
    session = _pick(info, _SESSION_INFO_KEYS)
    if isinstance(session.get("time"), dict):
        session["time"] = _pick(session["time"], _SESSION_TIME_KEYS)
    if isinstance(session.get("summary"), dict):
        session["summary"] = _pick(session["summary"], _SESSION_SUMMARY_KEYS)
        session["summary"].pop("diffs", None)
    return session


def _v165_message(info: dict[str, Any]) -> dict[str, Any]:
    if info.get("role") == "user":
        message = _pick(info, _USER_MESSAGE_KEYS)
        if isinstance(message.get("time"), dict):
            message["time"] = _pick(message["time"], ("created",))
        if isinstance(message.get("model"), dict):
            message["model"] = _pick(message["model"], ("providerID", "modelID"))
        return message
    message = _pick(info, _ASSISTANT_MESSAGE_KEYS)
    if isinstance(message.get("time"), dict):
        message["time"] = _pick(message["time"], ("created", "completed"))
    return message


def _v165_part(part: dict[str, Any]) -> dict[str, Any]:
    keys = _PART_KEYS.get(str(part.get("type") or ""), ())
    return _pick(part, keys) if keys else dict(part)


def _write_constructed_folder_tree(root: Path, export_name: str) -> Path:
    """Write a pre-1.2 storage tree from a V1 export.

    Payloads are projected onto OpenCode v1.1.65 ``Session.Info``,
    ``MessageV2.Info``, ``MessageV2.Part``, and ``Project.Info`` records.
    This is a constructed reconstruction for tests. It is not a real pre-1.2
    capture. Message content and ``version`` stay those of the source export
    so token layout still matches that capture.
    """
    export = load_export(export_name)
    info = export["info"]
    session = _v165_session_info(info)
    storage = root / "storage"
    created = info["time"]["created"]
    updated = info["time"]["updated"]
    worktree = info.get("directory", "")
    (storage / "session" / info["projectID"]).mkdir(parents=True)
    (storage / "message").mkdir(parents=True, exist_ok=True)
    (storage / "part").mkdir(parents=True, exist_ok=True)
    (storage / "migration").write_text("2", encoding="utf-8")
    _write_storage_json(storage / "session" / info["projectID"] / f"{info['id']}.json", session)
    _write_storage_json(
        storage / "project" / f"{info['projectID']}.json",
        {
            "id": info["projectID"],
            "worktree": worktree,
            "vcs": "git",
            "sandboxes": [worktree] if worktree else [],
            "time": {"created": created, "updated": updated},
        },
    )
    diffs = []
    if isinstance(info.get("summary"), dict) and isinstance(info["summary"].get("diffs"), list):
        diffs = info["summary"]["diffs"]
    _write_storage_json(storage / "session_diff" / f"{info['id']}.json", diffs)
    _write_storage_json(storage / "todo" / f"{info['id']}.json", [])
    permission = info.get("permission") if isinstance(info.get("permission"), list) else []
    _write_storage_json(storage / "permission" / f"{info['projectID']}.json", permission)
    share = info.get("share") if isinstance(info.get("share"), dict) else None
    if share and share.get("url"):
        _write_storage_json(
            storage / "session_share" / f"{info['id']}.json",
            {"id": info["id"], "secret": "constructed", "url": share["url"]},
        )
    for message in export["messages"]:
        msg = _v165_message(message["info"])
        _write_storage_json(storage / "message" / info["id"] / f"{msg['id']}.json", msg)
        for part in message["parts"]:
            stored = _v165_part(part)
            _write_storage_json(storage / "part" / msg["id"] / f"{stored['id']}.json", stored)
    return storage


def _assert_constructed_v165_tree(storage: Path, export_name: str) -> dict[str, Any]:
    export = load_export(export_name)
    info = export["info"]
    session_path = storage / "session" / info["projectID"] / f"{info['id']}.json"
    session = json.loads(session_path.read_text(encoding="utf-8"))
    assert set(session) <= set(_SESSION_INFO_KEYS)
    assert {"id", "slug", "projectID", "directory", "title", "version", "time"} <= set(session)
    assert not {"path", "agent", "model", "cost", "tokens", "workspaceID", "metadata"} & set(
        session
    )
    assert isinstance(session["time"]["created"], int)
    assert isinstance(session["time"]["updated"], int)
    project = json.loads(
        (storage / "project" / f"{info['projectID']}.json").read_text(encoding="utf-8")
    )
    assert {"id", "worktree", "time", "sandboxes"} <= set(project)
    assert isinstance(project["time"]["created"], int)
    assert isinstance(project["time"]["updated"], int)
    assert (storage / "migration").read_text(encoding="utf-8") == "2"
    assert (storage / "session_diff" / f"{info['id']}.json").is_file()
    assert json.loads((storage / "todo" / f"{info['id']}.json").read_text(encoding="utf-8")) == []
    assert (storage / "permission" / f"{info['projectID']}.json").is_file()
    for message in export["messages"]:
        stored = json.loads(
            (storage / "message" / info["id"] / f"{message['info']['id']}.json").read_text(
                encoding="utf-8"
            )
        )
        allowed = _USER_MESSAGE_KEYS if stored.get("role") == "user" else _ASSISTANT_MESSAGE_KEYS
        assert set(stored) <= set(allowed)
        assert isinstance(stored["time"]["created"], int)
        if stored.get("role") == "user":
            assert set(stored.get("model") or {}) <= {"providerID", "modelID"}
        for part in message["parts"]:
            part_path = storage / "part" / message["info"]["id"] / f"{part['id']}.json"
            stored_part = json.loads(part_path.read_text(encoding="utf-8"))
            keys = _PART_KEYS[part["type"]]
            assert set(stored_part) <= set(keys)
            if part["type"] == "file":
                assert "synthetic" not in stored_part
    return session


def test_constructed_folder_tree_matches_v1_export(tmp_path: Path) -> None:
    storage = _write_constructed_folder_tree(tmp_path / "data", "v1_export")
    session = _assert_constructed_v165_tree(storage, "v1_export")
    loaded = _load(storage, tmp_path)
    export_traj, export_steps = convert("v1_export", tmp_path)
    ((traj, steps),) = loaded.values()
    assert traj["id"] == export_traj["id"]
    assert [s.get("source") for s in steps] == [s.get("source") for s in export_steps]
    session_path = storage / "session" / session["projectID"] / f"{session['id']}.json"
    with adapters.open_store("opencode", location=session_path) as store:
        (ref,) = store.discover()
        assert ref.session_id == export_traj["id"]
        assert list(store.iter_events(ref))
    raw = session_path.read_bytes()
    assert adapters.detect_adapter_bytes(raw, filename=str(session_path)) == "opencode"
    converted = validate(list(adapters.iter_events(session_path, from_format="opencode")), tmp_path)
    assert split(converted)[0]["id"] == export_traj["id"]


def test_folder_session_json_without_tree_is_rejected(tmp_path: Path) -> None:
    info = load_export("v1_legacy")["info"]
    raw = json.dumps(info).encode()
    assert adapters.detect_adapter_bytes(raw) == "opencode"
    with pytest.raises(UnsupportedFormatError, match="storage/session"):
        list(adapters.iter_events_bytes(raw, from_format="opencode"))
    lone = tmp_path / "ses.json"
    lone.write_bytes(raw)
    with pytest.raises(UnsupportedFormatError, match="storage/session"):
        list(adapters.iter_events_bytes(lone.read_bytes(), from_format="opencode"))


def test_default_discovery_reads_folder_storage_without_a_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "xdg" / "opencode"
    storage = _write_constructed_folder_tree(data, "v1_legacy")
    _assert_constructed_v165_tree(storage, "v1_legacy")
    refs = adapters.discover_sessions("opencode")
    assert [ref.extra.get("schema") for ref in refs] == ["folder"]
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    assert adapters.discover_sessions("opencode")


def _real_folder_capture() -> Path | None:
    for path in FIXTURES.rglob("storage"):
        if (path / "session").is_dir() and (path / "message").is_dir() and (path / "part").is_dir():
            return path
    return None


def test_real_folder_capture_discovers_when_present(tmp_path: Path) -> None:
    storage = _real_folder_capture()
    if storage is None:
        pytest.skip("no real pre-1.2 folder capture in fixtures yet")
    loaded = _load(storage, tmp_path)
    assert loaded
    for traj, steps in loaded.values():
        assert traj["id"]
        assert steps


def test_database_hides_migrated_folder_copy(tmp_path: Path) -> None:
    data = tmp_path / "data"
    _write_constructed_folder_tree(data, "v1_export")
    make_db(data / "opencode.db", "v1_rich_db")
    refs = adapters.discover_sessions("opencode", location=data)
    assert refs
    assert all(ref.extra.get("schema") != "folder" for ref in refs)
