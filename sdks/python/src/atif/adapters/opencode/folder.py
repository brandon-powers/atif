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

"""Read OpenCode's pre-1.2 JSON-folder session storage."""

from __future__ import annotations

import os
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any

from atif.adapters._common._helpers import parse_iso_time
from atif.adapters.discovery import make_file_session_ref
from atif.adapters.protocol import PathLike, SessionRef

from .norm import as_str, load_json
from .parser import OpenCodeSessionPayload

_SESSION = "session"
_MESSAGE = "message"
_PART = "part"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    val = load_json(raw)
    return val if isinstance(val, dict) else None


def _is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def is_storage_root(path: Path) -> bool:
    """Return ``True`` when ``path`` is a pre-1.2 ``storage/`` directory."""
    return _is_dir(path / _SESSION) and _is_dir(path / _MESSAGE)


def storage_root_for(path: Path) -> Path | None:
    """Return the ``storage/`` root that contains ``path``, if any."""
    try:
        resolved = path.expanduser()
    except OSError:
        return None
    candidates = [resolved]
    if _is_file(resolved):
        candidates.append(resolved.parent)
    for start in candidates:
        cur = start
        for _ in range(6):
            if is_storage_root(cur):
                return cur
            if is_storage_root(cur / "storage"):
                return cur / "storage"
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def session_file_for(path: Path) -> Path | None:
    """Return ``path`` when it is a ``storage/session/<project>/<session>.json`` file."""
    if not _is_file(path) or path.suffix != ".json":
        return None
    root = storage_root_for(path)
    if root is None:
        return None
    try:
        rel = path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    parts = rel.parts
    if len(parts) == 3 and parts[0] == _SESSION and parts[2].endswith(".json"):
        return path
    return None


def _listdir(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def _json_files(directory: Path) -> list[Path]:
    return [p for p in _listdir(directory) if p.suffix == ".json" and _is_file(p)]


def _fill_ids(record: dict[str, Any], **ids: str) -> dict[str, Any]:
    filled = dict(record)
    for key, value in ids.items():
        if not filled.get(key) and value:
            filled[key] = value
    return filled


def _session_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for project in _listdir(root / _SESSION):
        if _is_dir(project):
            found.extend(_json_files(project))
    return found


def _part_files(root: Path, message_id: str) -> list[Path]:
    return _json_files(root / _PART / message_id)


def _message_files(root: Path, session_id: str) -> list[Path]:
    return _json_files(root / _MESSAGE / session_id)


def folder_session_files(root: Path, session_id: str) -> tuple[Path, ...]:
    """Return every JSON file that belongs to ``session_id``."""
    files: list[Path] = []
    for session in _session_files(root):
        if session.stem == session_id:
            files.append(session)
            break
    for message in _message_files(root, session_id):
        files.append(message)
        files.extend(_part_files(root, message.stem))
    return tuple(files)


def _created(record: dict[str, Any]) -> tuple[Any, str]:
    time = record.get("time")
    created = time.get("created") if isinstance(time, dict) else None
    return (created if created is not None else 0, as_str(record.get("id")))


def load_folder_session(root: Path, session_id: str) -> OpenCodeSessionPayload:
    """Rebuild a V1 export payload from ``storage/session|message|part`` files."""
    session_path = next((p for p in _session_files(root) if p.stem == session_id), None)
    if session_path is None:
        raise FileNotFoundError(f"OpenCode session {session_id!r} not found.")
    info = _read_json(session_path)
    if info is None:
        raise FileNotFoundError(f"OpenCode session {session_id!r} not found.")
    info = _fill_ids(info, id=session_id)
    if not info.get("projectID"):
        info["projectID"] = session_path.parent.name
    messages: list[dict[str, Any]] = []
    for message_path in _message_files(root, session_id):
        message = _read_json(message_path)
        if message is None:
            continue
        message = _fill_ids(message, id=message_path.stem, sessionID=session_id)
        parts: list[dict[str, Any]] = []
        for part_path in _part_files(root, message_path.stem):
            part = _read_json(part_path)
            if part is None:
                continue
            parts.append(
                _fill_ids(
                    part,
                    id=part_path.stem,
                    messageID=message_path.stem,
                    sessionID=session_id,
                )
            )
        parts.sort(key=lambda part: as_str(part.get("id")))
        messages.append({"info": message, "parts": parts})
    messages.sort(key=lambda item: _created(item["info"]))
    return OpenCodeSessionPayload(
        "v1",
        info,
        messages,
        vcs=_project_vcs(root, as_str(info.get("projectID"))),
        root_id=_root_id(root, session_id),
    )


def load_folder_session_from_path(path: Path) -> OpenCodeSessionPayload | None:
    """Load a folder session when ``path`` is its session JSON file."""
    session = session_file_for(path)
    if session is None:
        return None
    root = storage_root_for(session)
    if root is None:
        return None
    return load_folder_session(root, session.stem)


def _project_vcs(root: Path, project_id: str) -> dict[str, Any] | None:
    if not project_id:
        return None
    project = _read_json(root / "project" / f"{project_id}.json")
    if not project:
        return None
    if system := as_str(project.get("vcs")):
        return {"system": system, "root_dir": as_str(project.get("worktree"))}
    return None


def _root_id(root: Path, session_id: str) -> str:
    seen = {session_id}
    current = session_id
    while True:
        session_path = next((p for p in _session_files(root) if p.stem == current), None)
        info = _read_json(session_path) if session_path else None
        parent = as_str(info.get("parentID")) if info else ""
        if not parent or parent in seen:
            return current
        seen.add(parent)
        current = parent


def _ref(agent: str, root: Path, session_path: Path) -> SessionRef | None:
    info = _read_json(session_path)
    if info is None:
        return None
    session_id = session_path.stem
    messages = _message_files(root, session_id)
    if not messages:
        return None
    files = folder_session_files(root, session_id)
    size = 0
    newest = 0.0
    for path in files:
        with suppress(OSError):
            st = path.stat()
            size += st.st_size
            newest = max(newest, st.st_mtime)
    updated = None
    time = info.get("time")
    if isinstance(time, dict):
        updated = time.get("updated") or time.get("created")
    when = parse_iso_time(updated) if updated else None
    try:
        st = session_path.stat()
    except OSError:
        return None
    ref = make_file_session_ref(agent, session_path, st, session_id=session_id)
    return SessionRef(
        session_id=session_id,
        agent=agent,
        parent_session_id=as_str(info.get("parentID")) or None,
        etag=f"folder:{len(files)}:{size}:{int(newest)}",
        modified_at=when.timestamp() if when else ref.modified_at,
        size=size,
        path=session_path,
        extra={"schema": "folder", "storage": str(root)},
        backing_files=files,
    )


def find_folder_sessions(
    location: PathLike | None,
    agent: str,
    default_data_dirs: Sequence[Path],
) -> list[SessionRef]:
    """Discover pre-1.2 JSON-folder sessions at ``location`` or the default data dirs."""
    roots: list[Path] = []
    if location is not None:
        loc = Path(location).expanduser()
        if session := session_file_for(loc):
            root = storage_root_for(session)
            if root is None:
                return []
            ref = _ref(agent, root, session)
            return [ref] if ref else []
        if root := storage_root_for(loc):
            roots.append(root)
    else:
        for data in default_data_dirs:
            storage = data / "storage"
            if is_storage_root(storage):
                roots.append(storage)
    found: dict[str, SessionRef] = {}
    seen_roots: set[str] = set()
    for root in roots:
        key = os.path.realpath(root)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        for session_path in _session_files(root):
            ref = _ref(agent, root, session_path)
            if ref is None:
                continue
            prev = found.get(ref.session_id)
            if prev is None or (ref.modified_at or 0) > (prev.modified_at or 0):
                found[ref.session_id] = ref
    return list(found.values())


__all__ = [
    "find_folder_sessions",
    "folder_session_files",
    "is_storage_root",
    "load_folder_session",
    "load_folder_session_from_path",
    "session_file_for",
    "storage_root_for",
]
