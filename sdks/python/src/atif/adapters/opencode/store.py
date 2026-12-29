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

"""Read-only SQLite :class:`StoreSession` for OpenCode ``opencode.db`` databases."""

from __future__ import annotations

import math
import os
import sqlite3
import warnings
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atif.adapters._common._helpers import parse_json_safe
from atif.adapters.protocol import ConvertOptions, PathLike, SessionRef

from .parser import OpenCodeSessionPayload
from .translator import AGENT_NAME, translate_opencode_session_to_atif_events

_SQLITE_TIMEOUT_SEC = 5.0
_SQLITE_BUSY_TIMEOUT_MS = int(_SQLITE_TIMEOUT_SEC * 1000)


@dataclass(frozen=True, slots=True)
class _SchemaSpec:
    schema: str
    sess_tbl: str
    msg_tbl: str
    part_tbl: str
    req_msg_cols: frozenset[str]
    req_part_cols: frozenset[str]
    discover_cols: tuple[str, ...]
    info_cols: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _DiscoveredSession:
    rank: tuple[float, int]
    ref: SessionRef
    db_key: str
    schema: str


_SCHEMA_SPECS = (
    _SchemaSpec(
        schema="v2",
        sess_tbl="session_v2",
        msg_tbl="session_message",
        part_tbl="session_part",
        req_msg_cols=frozenset({"id", "session_id", "type", "time_created", "data"}),
        req_part_cols=frozenset({"session_id", "message_id", "ordinal", "data"}),
        discover_cols=(
            "id",
            "parent_id",
            "fork_session_id",
            "title",
            "directory",
            "time_created",
            "time_updated",
        ),
        info_cols=(
            "id",
            "project_id",
            "workspace_id",
            "parent_id",
            "fork_session_id",
            "fork_boundary",
            "slug",
            "directory",
            "path",
            "title",
            "version",
            "share_url",
            "agent",
            "model",
            "idle_outcome",
            "time_created",
            "time_updated",
        ),
    ),
    _SchemaSpec(
        schema="v1",
        sess_tbl="session",
        msg_tbl="message",
        part_tbl="part",
        req_msg_cols=frozenset({"id", "session_id", "time_created", "data"}),
        req_part_cols=frozenset({"id", "session_id", "message_id", "data"}),
        discover_cols=("id", "parent_id", "title", "directory", "time_created", "time_updated"),
        info_cols=(
            "id",
            "project_id",
            "parent_id",
            "slug",
            "directory",
            "title",
            "version",
            "share_url",
            "agent",
            "model",
            "time_created",
            "time_updated",
        ),
    ),
)
_SPEC_BY_SCHEMA = {spec.schema: spec for spec in _SCHEMA_SPECS}
_SCALAR_FIELDS = ("slug", "title", "version", "share_url", "agent")


def _sqlite_ro_uri(db_path: Path, *, immutable: bool = False) -> str:
    # Path.as_uri() handles POSIX, Windows drive letters, UNC paths, and RFC 3986 escaping.
    return f"{db_path.resolve().as_uri()}?mode=ro{'&immutable=1' if immutable else ''}"


def _is_readonly_fs_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return False
    return any(k in msg for k in ("readonly", "read-only", "unable to open database file"))


def _open_ro_conn(uri: str) -> sqlite3.Connection:
    conn = sqlite3.connect(uri, uri=True, timeout=_SQLITE_TIMEOUT_SEC, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.text_factory = lambda raw: raw.decode("utf-8", errors="replace")
        conn.execute(f"PRAGMA busy_timeout = {_SQLITE_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA query_only = ON")
        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
        return conn
    except BaseException:
        with suppress(sqlite3.Error):
            conn.close()
        raise


def _connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open ``db_path`` strictly read-only, falling back to ``immutable=1`` only on ROFS."""
    try:
        return _open_ro_conn(_sqlite_ro_uri(db_path))
    except sqlite3.OperationalError as exc:
        if not _is_readonly_fs_error(exc):
            raise
        conn = _open_ro_conn(_sqlite_ro_uri(db_path, immutable=True))
        wal_path = db_path.with_name(f"{db_path.name}-wal")
        wal_size = 0
        with suppress(OSError):
            wal_size = wal_path.stat().st_size
        if wal_size > 0:
            warnings.warn(
                f"Opening {db_path} with immutable=1 due to read-only filesystem error "
                f"({exc}); uncheckpointed WAL frames in {wal_path.name} cannot be read cleanly.",
                RuntimeWarning,
                stacklevel=2,
            )
        return conn


def _parse_json_dict(raw: Any) -> dict[str, Any]:
    parsed = parse_json_safe(raw)
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _qi(name: str) -> str:
    return f'"{name.replace(chr(34), chr(34) * 2)}"'


def _epoch_ms_to_sec(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
        try:
            fval = float(val)
        except OverflowError:
            return None
        if not math.isfinite(fval):
            return None
        return fval / 1000.0 if fval >= 100_000_000_000 else fval
    return None


def _safe_realpath(path: Path) -> str | None:
    with suppress(OSError, RuntimeError):
        return os.path.realpath(path)
    return None


def _dedup_existing_files(candidates: Sequence[Path]) -> list[Path]:
    deduped, seen = [], set()
    for path in candidates:
        if path.is_file() and (rp := _safe_realpath(path)) is not None and rp not in seen:
            seen.add(rp)
            deduped.append(path)
    return deduped


def _scan_dir_for_dbs(directory: Path) -> list[Path]:
    primary = directory / "opencode.db"
    found = [primary] if primary.is_file() else []
    found.extend(
        p for p in sorted(directory.glob("opencode-*.db")) if p.is_file() and p not in found
    )
    if not found:
        for pat in ("*.db", "*.sqlite", "*.sqlite3"):
            found.extend(p for p in sorted(directory.glob(pat)) if p.is_file() and p not in found)
    return found


def resolve_opencode_db_paths(
    location: PathLike | None, default_locations: Sequence[str]
) -> list[Path]:
    """Resolve existing OpenCode SQLite DB files following ``database-path.ts`` semantics."""
    if location is not None:
        loc_path = Path(location).expanduser()
        if loc_path.is_file():
            return _dedup_existing_files([loc_path])
        return _dedup_existing_files(_scan_dir_for_dbs(loc_path)) if loc_path.is_dir() else []
    if not default_locations:
        return []

    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    roots = (
        [Path(xdg_data) / "opencode"]
        if xdg_data and os.path.isabs(xdg_data)
        else [Path(loc).expanduser() for loc in default_locations]
    )
    if env_db := os.environ.get("OPENCODE_DB", "").strip():
        if env_db == ":memory:":
            return []
        env_path = Path(env_db).expanduser()
        return _dedup_existing_files(
            [env_path] if env_path.is_absolute() else [r / env_path for r in roots]
        )

    candidates: list[Path] = []
    seen_dirs: set[str] = set()
    for root in roots:
        # Allow symlinked explicit $XDG_DATA_HOME/opencode roots while deduping by realpath.
        if root.is_dir() and (rp := _safe_realpath(root)) is not None and rp not in seen_dirs:
            seen_dirs.add(rp)
            candidates.extend(_scan_dir_for_dbs(root))
    return _dedup_existing_files(candidates)


class OpenCodeStoreSession:
    """Open read-only SQLite :class:`StoreSession` over one or more ``opencode.db`` files."""

    def __init__(
        self,
        db_paths: Sequence[Path],
        *,
        agent: str = AGENT_NAME,
        explicit_single_db: bool = False,
    ) -> None:
        self._agent = agent
        self._db_paths = list(db_paths)
        self._explicit_single_db = explicit_single_db
        self._conns: dict[str, tuple[sqlite3.Connection, set[str]]] = {}
        self._columns: dict[tuple[str, str], set[str]] = {}
        self._session_index: dict[str, tuple[str, str]] = {}
        self._allowed_keys: frozenset[str] | None = None

    def _get_conn(self, db_key: str) -> tuple[sqlite3.Connection, set[str]]:
        entry = self._conns.get(db_key)
        if entry is None:
            conn = _connect_readonly(Path(db_key))
            try:
                rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                tables = {str(r["name"]) for r in rows}
            except BaseException:
                with suppress(sqlite3.Error):
                    conn.close()
                raise
            entry = (conn, tables)
            self._conns[db_key] = entry
        return entry

    def _get_columns(self, conn: sqlite3.Connection, db_key: str, table: str) -> set[str]:
        key = (db_key, table)
        if (cols := self._columns.get(key)) is None:
            rows = conn.execute(f"PRAGMA table_info({_qi(table)})").fetchall()
            cols = self._columns[key] = {str(r["name"]) for r in rows}
        return cols

    def discover(self) -> list[SessionRef]:
        """Discover V2 and V1 OpenCode sessions across opened DBs, sorted newest-first."""
        best: dict[str, _DiscoveredSession] = {}
        for db_path in self._db_paths:
            try:
                db_key = _safe_realpath(db_path) or str(db_path.resolve())
                conn, tables = self._get_conn(db_key)
            except (sqlite3.Error, OSError, RuntimeError) as exc:
                if self._explicit_single_db:
                    raise ValueError(
                        f"Failed to read OpenCode SQLite database {db_path}: {exc}"
                    ) from exc
                continue
            for spec in _SCHEMA_SPECS:
                if spec.sess_tbl in tables and spec.msg_tbl in tables:
                    try:
                        self._discover_schema(conn, db_key, tables, spec, best)
                    except sqlite3.Error as exc:
                        if self._explicit_single_db:
                            raise ValueError(
                                f"Failed to read OpenCode SQLite database {db_path}: {exc}"
                            ) from exc
        self._session_index = {sid: (d.db_key, d.schema) for sid, d in best.items()}
        refs = [d.ref for d in best.values()]
        refs.sort(key=lambda r: (r.modified_at or 0.0, r.session_id), reverse=True)
        return refs

    def _discover_schema(
        self,
        conn: sqlite3.Connection,
        db_key: str,
        tables: set[str],
        spec: _SchemaSpec,
        best: dict[str, _DiscoveredSession],
    ) -> None:
        msg_cols = self._get_columns(conn, db_key, spec.msg_tbl)
        if not spec.req_msg_cols.issubset(msg_cols):
            return
        sess_cols = self._get_columns(conn, db_key, spec.sess_tbl)
        wanted = [c for c in spec.discover_cols if c in sess_cols]
        if "id" not in wanted:
            return
        rk = set(wanted)
        part_cols = (
            self._get_columns(conn, db_key, spec.part_tbl) if spec.part_tbl in tables else set()
        )
        has_parts = spec.req_part_cols.issubset(part_cols)
        has_msg_upd = "time_updated" in msg_cols
        has_part_upd = has_parts and "time_updated" in part_cols

        select_cols = [*(f"s.{_qi(c)}" for c in wanted)]
        joins: list[str] = []
        agg_specs = [(spec.msg_tbl, "m", "_msg", has_msg_upd)]
        if has_parts:
            agg_specs.append((spec.part_tbl, "p", "_part", has_part_upd))
        for tbl, alias, prefix, has_upd in agg_specs:
            select_cols.append(f"COALESCE({alias}.cnt, 0) AS {prefix}_count")
            upd_agg = ""
            if has_upd:
                select_cols.append(f"COALESCE({alias}.max_upd, 0) AS {prefix}_max_upd")
                upd_agg = ", MAX(time_updated) AS max_upd"
            joins.append(
                f"LEFT JOIN (SELECT session_id, COUNT(*) AS cnt{upd_agg} "
                f"FROM {_qi(tbl)} GROUP BY session_id) {alias} ON {alias}.session_id = s.id"
            )
        query = f"SELECT {', '.join(select_cols)} FROM {_qi(spec.sess_tbl)} s {' '.join(joins)}"
        schema_rank = 2 if spec.schema == "v2" else 1
        for row in conn.execute(query).fetchall():
            sid = str(row["id"] or "").strip()
            msg_count = int(row["_msg_count"] or 0)
            if not sid or msg_count == 0:
                continue
            t_upd = row["time_updated"] if "time_updated" in rk else None
            mod = _epoch_ms_to_sec(t_upd) or _epoch_ms_to_sec(
                row["time_created"] if "time_created" in rk else None
            )
            rank = (mod or 0.0, schema_rank)
            if (prev := best.get(sid)) is not None and rank <= prev.rank:
                continue
            extra: dict[str, Any] = {"db_path": db_key, "schema": spec.schema}
            for col in ("title", "directory"):
                if col in rk and row[col]:
                    extra[col] = str(row[col])
            if "fork_session_id" in rk and (fork_sid := str(row["fork_session_id"] or "").strip()):
                extra["fork_session_id"] = fork_sid
            parent_id = str(row["parent_id"] or "").strip() or None if "parent_id" in rk else None
            part_count = int(row["_part_count"] or 0) if has_parts else 0
            msg_max_upd = row["_msg_max_upd"] if has_msg_upd else 0
            part_max_upd = row["_part_max_upd"] if has_part_upd else 0
            best[sid] = _DiscoveredSession(
                rank=rank,
                ref=SessionRef(
                    session_id=sid,
                    agent=self._agent,
                    parent_session_id=parent_id,
                    etag=(
                        f"{spec.schema}:{t_upd or 0}:{msg_count}:"
                        f"{part_count}:{msg_max_upd or 0}:{part_max_upd or 0}"
                    ),
                    modified_at=mod,
                    size=None,
                    path=None,
                    extra=extra,
                ),
                db_key=db_key,
                schema=spec.schema,
            )

    def _load_project_vcs(
        self, conn: sqlite3.Connection, db_key: str, tables: set[str], project_id: str
    ) -> dict[str, Any] | None:
        if not project_id or "project" not in tables:
            return None
        cols = self._get_columns(conn, db_key, "project")
        if "id" not in cols:
            return None
        wanted = [c for c in ("vcs", "worktree") if c in cols]
        if not wanted:
            return None
        row = conn.execute(
            f"SELECT {', '.join(_qi(c) for c in wanted)} FROM project WHERE id = ?", (project_id,)
        ).fetchone()
        if row is None:
            return None
        vcs_sys = str(row["vcs"]).strip() if "vcs" in wanted and row["vcs"] else ""
        if not vcs_sys:
            return None
        vcs: dict[str, Any] = {"system": vcs_sys}
        if "worktree" in wanted and row["worktree"]:
            vcs["root_dir"] = str(row["worktree"])
        return vcs

    def _load_session_info(
        self, conn: sqlite3.Connection, db_key: str, session_id: str, spec: _SchemaSpec
    ) -> dict[str, Any]:
        is_v2 = spec.schema == "v2"
        cols = self._get_columns(conn, db_key, spec.sess_tbl)
        wanted = [c for c in spec.info_cols if c in cols]
        if "id" not in wanted:
            raise FileNotFoundError(
                f"OpenCode {spec.schema.upper()} session table missing 'id' column."
            )
        row = conn.execute(
            f"SELECT {', '.join(_qi(c) for c in wanted)} FROM {_qi(spec.sess_tbl)} WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise FileNotFoundError(
                f"OpenCode {spec.schema.upper()} session {session_id!r} not found."
            )
        rk = set(wanted)
        info: dict[str, Any] = {"id": session_id}
        field_map: list[tuple[str, str]] = [
            ("project_id", "projectID"),
            ("parent_id", "parentID"),
            *((k, k) for k in _SCALAR_FIELDS),
        ]
        if is_v2:
            field_map.extend((("path", "subpath"), ("idle_outcome", "outcome")))
        else:
            field_map.append(("directory", "directory"))
        for col, key in field_map:
            if col in rk and row[col]:
                info[key] = str(row[col])
        if is_v2 and "fork_session_id" in rk and row["fork_session_id"]:
            fork_obj: dict[str, Any] = {"sessionID": str(row["fork_session_id"])}
            if "fork_boundary" in rk and (raw_fb := row["fork_boundary"]):
                if fb := _parse_json_dict(raw_fb):
                    fork_obj["boundary"] = fb
                elif isinstance(raw_fb, str) and raw_fb.strip():
                    fork_obj["boundary"] = raw_fb.strip()
            info["fork"] = fork_obj
        if is_v2 and "directory" in rk and row["directory"]:
            loc: dict[str, Any] = {"directory": str(row["directory"])}
            if "workspace_id" in rk and row["workspace_id"]:
                loc["workspaceID"] = str(row["workspace_id"])
            info["location"] = loc
        if "model" in rk and row["model"] and (model := _parse_json_dict(row["model"])):
            info["model"] = model
        if time_obj := {
            k: row[c]
            for c, k in (("time_created", "created"), ("time_updated", "updated"))
            if c in rk and row[c] is not None
        }:
            info["time"] = time_obj
        return info

    def _load_payload(
        self, conn: sqlite3.Connection, db_key: str, tables: set[str], session_id: str, schema: str
    ) -> OpenCodeSessionPayload:
        spec = _SPEC_BY_SCHEMA[schema]
        is_v2 = schema == "v2"
        started_tx = False
        if not conn.in_transaction:
            conn.execute("BEGIN")
            started_tx = True
        try:
            info = self._load_session_info(conn, db_key, session_id, spec)
            msg_cols = (
                self._get_columns(conn, db_key, spec.msg_tbl) if spec.msg_tbl in tables else set()
            )
            if not spec.req_msg_cols.issubset(msg_cols):
                raise FileNotFoundError(
                    f"OpenCode {schema.upper()} {spec.msg_tbl} missing required columns "
                    f"for {session_id!r}."
                )

            parts_by_msg: dict[str, list[dict[str, Any]]] = {}
            if spec.part_tbl in tables and spec.req_part_cols.issubset(
                self._get_columns(conn, db_key, spec.part_tbl)
            ):
                part_sql = (
                    "SELECT message_id, ordinal, data FROM session_part "
                    "WHERE session_id = ? ORDER BY message_id ASC, ordinal ASC"
                    if is_v2
                    else "SELECT id, message_id, data FROM part "
                    "WHERE session_id = ? ORDER BY message_id ASC, id ASC"
                )
                for prow in conn.execute(part_sql, (session_id,)).fetchall():
                    if not (pdict := _parse_json_dict(prow["data"])):
                        continue
                    if not is_v2:
                        pdict.setdefault("id", str(prow["id"]))
                        pdict.setdefault("messageID", str(prow["message_id"]))
                        pdict.setdefault("sessionID", session_id)
                    parts_by_msg.setdefault(str(prow["message_id"]), []).append(pdict)

            order_clause = (
                "(seq IS NULL) ASC, seq ASC, time_created ASC, id ASC"
                if (is_v2 and "seq" in msg_cols)
                else "time_created ASC, id ASC"
            )
            msg_sql = (
                f"SELECT id, type, time_created, data FROM session_message "
                f"WHERE session_id = ? ORDER BY {order_clause}"
                if is_v2
                else "SELECT id, time_created, data FROM message "
                "WHERE session_id = ? ORDER BY time_created ASC, id ASC"
            )
            messages: list[dict[str, Any]] = []
            for mrow in conn.execute(msg_sql, (session_id,)).fetchall():
                mid, parsed = str(mrow["id"]), _parse_json_dict(mrow["data"])
                if mrow["time_created"] is not None:
                    raw_time = parsed.get("time")
                    if not isinstance(raw_time, Mapping):
                        parsed["time"] = {"created": mrow["time_created"]}
                    elif raw_time.get("created") is None:
                        parsed["time"] = {**raw_time, "created": mrow["time_created"]}
                if is_v2:
                    mtype = str(mrow["type"] or parsed.get("type") or "")
                    parsed["id"], parsed["type"] = mid, mtype
                    if mtype.lower() == "assistant":
                        inline = parsed.get("content")
                        inline_list = (
                            [dict(x) for x in inline if isinstance(x, Mapping)]
                            if isinstance(inline, list)
                            else []
                        )
                        split = parts_by_msg.get(mid, [])
                        parsed["content"] = split or inline_list
                    messages.append(parsed)
                else:
                    parsed.setdefault("id", mid)
                    parsed.setdefault("sessionID", session_id)
                    messages.append({"info": parsed, "parts": parts_by_msg.get(mid, [])})

            vcs = self._load_project_vcs(conn, db_key, tables, str(info.get("projectID") or ""))
            return OpenCodeSessionPayload(
                schema_version=schema, info=info, messages=messages, vcs=vcs
            )
        finally:
            if started_tx and conn.in_transaction:
                with suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")

    def iter_events(
        self, ref: SessionRef, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        """Read ``ref`` from SQLite (read-only) and yield ATIF v2.0 ``EventRecord`` dicts."""
        opts = options or ConvertOptions()
        target = self._session_index.get(ref.session_id)
        if target is None:
            extra = ref.extra if isinstance(ref.extra, Mapping) else {}
            db_hint, schema_hint = str(extra.get("db_path") or ""), str(extra.get("schema") or "")
            if self._allowed_keys is None:
                self._allowed_keys = frozenset(
                    rp for p in self._db_paths if (rp := _safe_realpath(p)) is not None
                )
            if db_hint and db_hint in self._allowed_keys and schema_hint in _SPEC_BY_SCHEMA:
                target = (db_hint, schema_hint)
            else:
                self.discover()
                target = self._session_index.get(ref.session_id)
        if target is None:
            raise FileNotFoundError(f"OpenCode session {ref.session_id!r} not found.")
        db_key, schema = target
        try:
            conn, tables = self._get_conn(db_key)
            payload = self._load_payload(conn, db_key, tables, ref.session_id, schema)
        except sqlite3.Error as exc:
            raise ValueError(f"Failed to read OpenCode SQLite database {db_key}: {exc}") from exc
        yield from translate_opencode_session_to_atif_events(
            payload, session_id=opts.session_id or "", trajectory_id=opts.trajectory_id or ""
        )

    def close(self) -> None:
        """Close all open read-only SQLite connections."""
        for conn, _ in self._conns.values():
            with suppress(sqlite3.Error):
                conn.close()
        self._conns.clear()
        self._columns.clear()
        self._session_index.clear()
        self._allowed_keys = None


__all__ = ["OpenCodeStoreSession", "resolve_opencode_db_paths"]
