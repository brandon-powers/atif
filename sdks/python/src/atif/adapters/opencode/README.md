# OpenCode adapter

Built-in, zero-dependency ATIF v2.0 adapter for OpenCode. Format name: `opencode`. Capabilities: `import`, `store`. Reads are read-only (`sqlite` `mode=ro` and `PRAGMA query_only`). Convert and sync write ATIF files only.

This page is the user and maintainer packet for this adapter. To add a different harness, use [Write an Adapter](https://atif.harborframework.com/guides/writing-an-adapter).

## Input formats

| Input | What it is | How to read it |
| :--- | :--- | :--- |
| Session export JSON / JSONL | `{info, messages}`. V1 (legacy 1.x, including 1.2.0) uses `parts` on messages. V2 uses typed messages and `info.location`. Pretty JSON, a JSON array of exports, JSONL, and a BOM are accepted. | `atif convert FILE`. Store only at an explicit `--in` file or directory. |
| SQLite `opencode.db` | From 1.2 onward. 1.2–1.x tables: `session` / `message` / `part`. 2.0 schema: `session_v2` / `session_message` / `session_part`, plus leftover V1 rows. Channel files `opencode-*.db` and other `.db` / `.sqlite` files work at an explicit path. | Store only: `atif sync --from opencode --in <db>`, `--session`, `--latest`, or `sessions`. Stream convert of a `.db` is refused. |
| `run --format json` logs | NDJSON events with `sessionID`, `type`, and `timestamp`. V1 tool parts use `callID` and `prt_` ids. V2 uses `partID`, and `id` is the call id. | Same as session exports. |
| Pre-1.2 JSON folders | `storage/session/<project>/<session>.json` plus sibling `storage/message/` and `storage/part/` files. | Default data dir, `atif sync --in` on the data dir or `storage/`, or `atif convert` of a session JSON that still sits in that tree. A lone session-info JSON with no tree is detected, then rejected. |

Default local store: `$XDG_DATA_HOME/opencode` when that env var is an absolute path, otherwise `~/.local/share/opencode`. `$OPENCODE_DB` overrides the default DB path (`:memory:` is ignored). Default discovery reads SQLite plus leftover `storage/` trees. It skips export and run-log files sitting in that directory. If a folder session id is already in a discovered DB, the folder copy is dropped. The same session id in two DBs keeps the newer `time_updated`.

The older `project/<slug>/storage/session/{info,message,part}` layout is unsupported.

## Compatibility

| Input | pre-1.2 | 1.2–1.x | 2.0 | later 2.x |
| :--- | :--- | :--- | :--- | :--- |
| JSON-folder `storage/session`, `storage/message`, `storage/part` | supported | supported when the tree is still present; default discovery prefers `opencode.db` when both exist | same as 1.2–1.x | same as 1.2–1.x |
| SQLite `opencode.db` | unsupported (no database) | supported (`session` / `message` / `part`) | supported (`session_v2` / `session_message` / `session_part`, leftover V1 rows) | supported |
| Session export JSON | supported (V1 `{info, messages}` with `parts`) | supported (V1) | supported (V2 typed messages) | supported (V2) |
| `run --format json` logs | supported | supported | supported | supported |
| Stream convert of a raw `.db` file | unsupported | unsupported (`atif sync`) | unsupported (`atif sync`) | unsupported (`atif sync`) |
| Older `project/<slug>/storage/session/{info,message,part}` layout | unsupported | unsupported | unsupported | unsupported |

Checked-in captures cover OpenCode 1.2.0, 1.19.6, 2.0.0, and 2.6.7. V1 exports and V1 store rows copy CLI version onto `agent.version`. V2 exports omit `info.version`, so converted V2 exports leave `agent.version` unset unless `--agent-version` is passed. V2 store rows copy `session_v2.version`. Run logs carry no CLI version.

## Local laptop flows

Install the CLI (`atif[cli]` or `atif[all]`), then use the default store or a file you already have.

```bash
# What the adapter can do, and whether the default store exists
atif agents opencode

# List local sessions (newest first, default limit 20)
atif sessions --from opencode
atif sessions opencode --json

# Convert the newest local session, or one id from `atif sessions`
atif convert --from opencode --latest -o latest.atif.jsonl
atif convert --from opencode --session ses_… -o session.atif.jsonl

# Convert every session in the default store (SQLite + leftover folders)
atif sync --from opencode --out ./atif-out
```

A database or data directory that is not the default store:

```bash
atif sync --from opencode --in ~/.local/share/opencode/opencode.db --out ./atif-out
atif sync --from opencode --in /path/to/opencode-data --out ./atif-out

# `sessions`, `--session`, and `--latest` have no `--in`. Point the env var at the DB:
OPENCODE_DB=/path/to/opencode.db atif convert --from opencode --session ses_… -o session.atif.jsonl
```

Portable files:

```bash
# V2: opencode session export <id>     V1: opencode export <id>
atif convert session.json --from opencode -o session.atif.jsonl

# Saved `opencode run --format json` NDJSON
atif convert run.jsonl --from opencode -o run.atif.jsonl

# Directory of exports or run logs (top-level .json / .jsonl only)
atif sync --from opencode --in ./exports --out ./atif-out
```

Pre-1.2 folders:

```bash
atif sync --from opencode --in ~/.local/share/opencode --out ./atif-out
atif convert ~/.local/share/opencode/storage/session/<project>/<session>.json -o session.atif.jsonl
```

SQLite may create empty `-wal` / `-shm` files beside a database it reads. Database contents stay unchanged. Convert and sync refuse to overwrite the source DB, WAL, or input file.

## CLI command reference

Generic `atif convert` / `validate` / `inspect` flags are in `atif --help` and the [Python SDK README](../../../../README.md). OpenCode-specific behavior:

| Command | OpenCode flow |
| :--- | :--- |
| `atif agents [opencode]` (`adapters` alias) `--json` | Read-only. Prints metadata, capabilities `import, store`, log root `~/.local/share/opencode`, and whether that root exists. |
| `atif sessions [opencode]` / `atif sessions --from opencode` `--limit N` `--json` | Read-only list of default-store sessions, newest first. DB rows have `path: null`. Folder sessions show the session JSON path. No ATIF write. |
| `atif convert FILE` / `atif convert -` `[--from opencode]` `[--to atif@2.0\|atif-e@2.0\|atif@1]` `[-o FILE]` `[--events-out FILE]` `[--self-contained]` `[--model]` `[--agent-version]` | One export, run log, or in-tree folder session JSON (stdin with `-`). Directory input is a usage error. Default `--to atif@2.0` writes `.atif.jsonl`. `--from` may be omitted when the file auto-detects as OpenCode. One file with several sessions becomes one ATIF document with several trajectories. |
| `atif convert --from opencode --session ID` | Same output flags. Reads that id from the default store. `--session` requires `--from`. Missing id is a usage error. |
| `atif convert --latest` `[--from opencode]` | Converts the newest default-store session. Without `--from`, prints the detected adapter on stderr. |
| `atif sync --from opencode --out DIR` `[--in PATH]` `[--to …]` `[--events]` `[--self-contained]` `[--model]` `[--agent-version]` | Converts every discovered session into `--out`. No `--in`: default store. `--in` DB: `<session_id>.atif.jsonl`. `--in` export, run log, or directory of those files: `<filename-stem>.atif.jsonl`. `--in` data dir or `storage/`: folder sessions keep the relative `storage/session/...` path. Empty match exits 1. |
| `atif validate` / `inspect` / `diff` | Operate on ATIF files after conversion. They do not read OpenCode storage. |

`--events-out` and sync `--events` are valid only with `--to atif@2.0`. `--to atif-e@2.0` writes the event stream (sync: `.atif-e.jsonl` only).

Explicit `--in` (sync and Python store only): a DB file; an export, run-log, or in-tree session JSON file; or a directory. A directory lists `*.db` / `*.sqlite` in that directory, top-level `.json` / `.jsonl` exports and run logs (not nested), and a `storage/` tree if the path is or contains one.

Re-run and duplicates:

- Convert and sync rewrite the destination. They do not append into an existing ATIF file.
- Sync dest collisions in one run get `-2`, `-3`, … suffixes. Re-run reconverts every current session and replaces matching dest files. It does not skip unchanged sessions and does not delete leftover dest files.
- Default store never picks up export files. Converting an export and syncing the DB are separate ingestions of the same session.
- Mixed DB + export under one `--in` directory writes two files. They are not merged. Child sessions are separate files.
- Repeating one session inside one convert input keeps the first event stream.

Python store: `adapters.open_store("opencode", location=None|PATH)` and `adapters.discover_sessions("opencode", location=PATH)` use the same discovery rules as sync. `location=` is how to list or load an explicit DB, export, directory, or folder tree. CLI `sessions` cannot pass that path. `open()` yields a read-only handle: `discover()`, `iter_events(ref)`, `load(ref)`, `convert(ref, dest)`. Close the handle when done.

## Check that conversion worked

```bash
atif convert session.json --from opencode -o session.atif.jsonl --events-out session.atif-e.jsonl
atif validate --strict session.atif.jsonl session.atif-e.jsonl
atif inspect session.atif.jsonl
```

A successful inspect line names `agent=opencode`. After a default-store sync, `atif validate --strict ./atif-out` checks every written file.

## Maintainer notes

Package: `sdks/python/src/atif/adapters/opencode/`. One colocated `OpenCodeAdapter` implements import, detect, and store.

| Module | Job |
| :--- | :--- |
| `__init__.py` | Adapter class, detection, stream import, store open. |
| `parser.py` | Exports, run logs, pretty JSON, SQLite refusal. |
| `folder.py` | Pre-1.2 `storage/session\|message\|part` reassembly. |
| `norm.py` | Detection helpers and field normalization. |
| `translator.py`, `builder.py` | V1, V2, and run-log sessions to ATIF-E. |
| `actions.py` | OpenCode tools to canonical actions (`bash` and `shell`). |
| `store.py` | Read-only SQLite, export-file discovery, `$OPENCODE_DB` / `$XDG_DATA_HOME`. |

How to write or register an adapter, including the in-repo checklist, stays in [Write an Adapter](https://atif.harborframework.com/guides/writing-an-adapter). This package follows that checklist: stdlib-only modules, one entry point `opencode`, fixtures under `tests/adapters/fixtures/opencode/`.

### Tests

From `sdks/python/`:

```bash
uv sync --dev --extra pydantic
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync ty check
uv run --no-sync pytest tests/adapters/test_opencode_adapter.py \
  tests/adapters/test_opencode_parser.py \
  tests/adapters/test_opencode_norm.py \
  tests/adapters/test_opencode_store.py \
  tests/adapters/test_goldens.py
```

`tests/test_no_pydantic.py` also imports, detects, converts, and opens this store with no `pydantic` extra.

### Fixtures and provenance

Full inventory: [`tests/adapters/fixtures/opencode/PROVENANCE.txt`](../../../../tests/adapters/fixtures/opencode/PROVENANCE.txt).

| Kind | Where | Role |
| :--- | :--- | :--- |
| Core JSONL pairs | top-level `*.jsonl` + `*.expected.atif.jsonl` | Sibling-style set: V2 minimal, rich tools, compaction, run log; V1 export, 1.2.0 legacy export, V1 run log. |
| Scenario captures | `captures/*.jsonl` + goldens | Extra real (or scripted) sessions: tools, MCP, fork, errors, location switch, and similar. |
| SQL dumps | `captures/*_db.sql` | Session tables from real databases. Store tests load them. No JSONL golden. |
| Folder trees | constructed in tests | V1 export projected onto the v1.1.65 `storage/` records. Not a capture. |

**Real captures** were recorded from OpenCode 1.19.6, 2.0.0, and 2.6.7 with built-in models. Local paths in those files are placeholders.

**Scripted captures** are still real OpenCode output, recorded with a fake provider where a live run did not produce the needed state: `v1_legacy.jsonl` (1.2.0), `captures/v2_0_compaction.jsonl` (2.0.0), and `captures/v1_error.jsonl` (1.19.6).

**Constructed inputs** are edits of a captured session (retry, running status, user-started shell, reasoning signature, failed V2 compaction) or a reconstructed pre-1.2 `storage/` tree whose JSON files follow the v1.1.65 storage schema. Those edits are not captures. `test_real_folder_capture_discovers_when_present` uses a real pre-1.2 tree if one is later added under the fixtures; until then it skips. Folder support does not wait on that capture.
