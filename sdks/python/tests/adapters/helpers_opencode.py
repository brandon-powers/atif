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


"""Helpers for OpenCode adapter tests.

Fixtures under ``fixtures/opencode`` are OpenCode sessions. Top-level JSONL files are the
sibling-style core set. Extra scenario captures and SQL dumps live in ``captures/``.
``fixture()`` looks up a stem in the top-level directory first, then ``captures/``.
``PROVENANCE.txt`` lists every file, its origin, and the named tests that cover it.
Most sessions were recaptured with OpenCode's built-in models on 1.19.6, 2.0.0, and 2.6.7.
The ``.sql`` files hold the session tables of those databases. A few fixtures remain from
the earlier scripted-model captures where a real run did not produce the needed state: the
1.2.0 legacy session, 2.0.0 compaction, and the V1 error export. A failed V2 compaction
is a constructed edit of a captured session. ``captures/mac_v2_location.jsonl`` is the
macOS location-switch capture; other macOS sessions repeated fixtures already stored
here. Local paths in the captures are placeholders.
Recapture a file only when OpenCode's stored shape changes, and review the golden afterward.
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import atif
from atif import adapters

FIXTURES = Path(__file__).parent / "fixtures" / "opencode"
CAPTURES = FIXTURES / "captures"
_SEQ = itertools.count()


def fixture(name: str) -> Path:
    path = FIXTURES / f"{name}.jsonl"
    return path if path.exists() else CAPTURES / f"{name}.jsonl"


def load_export(name: str) -> dict[str, Any]:
    return json.loads(fixture(name).read_text(encoding="utf-8"))


def load_run(name: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in fixture(name).read_text(encoding="utf-8").splitlines()]


def encode(data: Any) -> bytes:
    if isinstance(data, list) and data and "type" in data[0]:
        return "".join(json.dumps(ev) + "\n" for ev in data).encode()
    return json.dumps(data).encode()


def validate(events: list[dict[str, Any]], tmp_path: Path) -> list[dict[str, Any]]:
    """Check that ``events`` validate as ATIF-E and return the consolidated records."""
    n = next(_SEQ)
    ev_path = tmp_path / f"events-{n}.atif-e.jsonl"
    with atif.EventWriter(ev_path, auto_seq=False) as writer:
        for ev in events:
            writer.write(ev)
    assert (found := atif.validate(ev_path)) == [], found
    doc = adapters.load(ev_path)
    out = tmp_path / f"out-{n}.atif.jsonl"
    atif.dump(doc, out)
    assert (found := atif.validate(out)) == [], found
    return [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]


def convert(
    data: str | dict[str, Any] | list[Any] | bytes, tmp_path: Path
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Convert an OpenCode input into its (trajectory, steps)."""
    raw = fixture(data).read_bytes() if isinstance(data, str) else data
    raw = raw if isinstance(raw, bytes) else encode(raw)
    records = validate(list(adapters.iter_events_bytes(raw, from_format="opencode")), tmp_path)
    return split(records)


def split(records: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    traj = next(r for r in records if r["type"] == "trajectory")
    steps = [r["step"] for r in records if r["type"] == "step"]
    return {
        "session_id": traj["session_id"],
        "id": traj["trajectory_id"],
        **traj["trajectory"],
    }, steps


def actions(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [a for s in steps for a in s.get("actions", [])]


def texts(step: dict[str, Any]) -> str:
    return "\n".join(c["text"] for c in step.get("content", []) if "text" in c)


def make_db(path: Path, name: str, *sql: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    script = (CAPTURES / f"{name}.sql").read_text(encoding="utf-8")
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script + "".join(f";{stmt}" for stmt in sql))
    return path
