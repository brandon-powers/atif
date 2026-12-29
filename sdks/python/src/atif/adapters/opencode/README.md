# OpenCode adapter

Built-in ATIF v2.0 adapter for OpenCode (`opencode`, capabilities `import` and `store`). Reads are read-only. Convert and sync write ATIF files only. Package: [`sdks/python/src/atif/adapters/opencode/`](./). To add a different harness, use [Write an Adapter](https://atif.harborframework.com/guides/writing-an-adapter).

## Contents

- [Input formats](#input-formats)
- [Compatibility](#compatibility)
- [Local usage](#local-usage)
- [CLI](#cli)
- [Check conversion](#check-conversion)
- [Maintainers](#maintainers)

## Input formats

| Input | Shape | Read with |
| :--- | :--- | :--- |
| Session export | `{info, messages}`. V1 messages have `parts` ([1.19.6 `export.ts`](https://github.com/anomalyco/opencode/blob/v1.19.6/packages/opencode/src/cli/cmd/export.ts): `opencode export`). V2 uses typed messages ([CLI: `opencode session export`](https://opencode.ai/docs/cli/commands)). | `atif convert FILE`. Store only at an explicit `--in`. |
| SQLite | From [1.2.0](https://github.com/anomalyco/opencode/releases/tag/v1.2.0). Default file [`~/.local/share/opencode/opencode.db`](https://opencode.ai/docs/troubleshooting/); override with `OPENCODE_DB` or print the path with [`opencode debug paths db`](https://opencode.ai/docs/cli/). 1.x tables: `session` / `message` / `part`. 2.0 schema: [`session_v2` / `session_message` / `session_part`](https://github.com/anomalyco/opencode/blob/v2.6.7/packages/core/src/session/sql.ts). | `atif sync --from opencode --in <db>`, or `--session` / `--latest` / `sessions` on the default store. `atif convert` of a `.db` is refused. |
| Run log | NDJSON from [`opencode run --format json`](https://opencode.ai/docs/cli/commands). | Same as session exports. |
| Pre-1.2 JSON folders | From [0.6.0](https://github.com/anomalyco/opencode/releases/tag/v0.6.0) through before 1.2: [`storage/session`, `storage/message`, `storage/part`](https://github.com/anomalyco/opencode/blob/v0.6.0/packages/opencode/src/storage/storage.ts) under the data dir. | Default store, `atif sync --in` on the data dir or `storage/`, or `atif convert` of `storage/session/<project>/<session>.json` still in that tree. A lone session-info JSON is rejected. |

Default store lookup ([`store.py`](store.py)): `$XDG_DATA_HOME/opencode` when that value is absolute, else `~/.local/share/opencode`. `$OPENCODE_DB` overrides the DB path (`:memory:` is ignored). Default discovery reads SQLite and leftover `storage/` trees, and skips export files in that directory. If a folder session id is already in a discovered DB, the folder copy is dropped.

Below 0.6.0 is the unsupported `project/<slug>/storage/session/{info,message,part}` layout. [v0.5.29](https://github.com/anomalyco/opencode/blob/v0.5.29/packages/opencode/src/session/index.ts) still wrote slug folders. [v0.6.0](https://github.com/anomalyco/opencode/releases/tag/v0.6.0) is the first release with side-by-side [`storage/session`, `storage/message`, and `storage/part`](https://github.com/anomalyco/opencode/blob/v0.6.0/packages/opencode/src/storage/storage.ts) folders.

## Compatibility

| Input | below 0.6.0 | 0.6.0 through before 1.2 | 1.2 through before 2.0 | 2.0 onward |
| :--- | :--- | :--- | :--- | :--- |
| JSON-folder `storage/session`, `storage/message`, `storage/part` | not this layout | supported | leftover trees; DB wins on the same session id | same |
| SQLite `opencode.db` | no database | no database | SQLite `session` / `message` / `part` | SQLite with the 2.0 schema (`session_v2` / `session_message` / `session_part`) |
| Session export JSON | no `export` command | V1 `{info, messages}` | V1 | V2 typed messages |
| `run --format json` logs | no `--format json` | supported | supported | supported |
| Stream convert of a raw `.db` | no | no | use `atif sync` | use `atif sync` |
| [`project/<slug>/storage/session/{info,message,part}`](https://github.com/anomalyco/opencode/blob/v0.5.29/packages/opencode/src/session/index.ts) | unsupported | unsupported | unsupported | unsupported |

Checked-in captures: OpenCode 1.2.0, 1.19.6, 2.0.0, and 2.6.7 ([`PROVENANCE.txt`](../../../../tests/adapters/fixtures/opencode/PROVENANCE.txt)). V1 exports and V1 store rows copy CLI version onto `agent.version`. V2 exports omit `info.version`; pass `--agent-version` to fill it. V2 store rows copy `session_v2.version`. Run logs carry no CLI version.

## Local usage

Install `atif[cli]` or `atif[all]` ([Python SDK README](../../../../README.md)).

```bash
atif agents opencode
atif sessions --from opencode
atif convert --from opencode --latest -o latest.atif.jsonl
atif convert --from opencode --session ses_… -o session.atif.jsonl
atif sync --from opencode --out ./atif-out
```

Database or data directory that is not the default store (`sessions`, `--session`, and `--latest` have no `--in`):

```bash
opencode debug paths db
atif sync --from opencode --in "$(opencode debug paths db)" --out ./atif-out
OPENCODE_DB=/path/to/opencode.db atif convert --from opencode --session ses_… -o session.atif.jsonl
```

Portable files:

```bash
opencode session export ses_… > session.json          # V2; V1: opencode export ses_…
atif convert session.json --from opencode -o session.atif.jsonl

opencode run --format json "…" > run.jsonl
atif convert run.jsonl --from opencode -o run.atif.jsonl

atif sync --from opencode --in ./exports --out ./atif-out
```

JSON folders from 0.6.0 through before 1.2:

```bash
atif sync --from opencode --in ~/.local/share/opencode --out ./atif-out
atif convert ~/.local/share/opencode/storage/session/<project>/<session>.json -o session.atif.jsonl
```

SQLite may create empty `-wal` / `-shm` files beside a database it reads ([`store.py`](store.py)). Database contents stay unchanged. Convert and sync refuse to overwrite the source DB, WAL, or input file.

## CLI

Generic flags: `atif --help` and the [Python SDK README](../../../../README.md). Parser: [`sdks/python/src/atif/cli/__init__.py`](../../cli/__init__.py).

| Command | OpenCode behavior |
| :--- | :--- |
| `atif agents [opencode]` | Metadata, `import`/`store`, log root `~/.local/share/opencode`. |
| `atif sessions --from opencode` | Default-store sessions, newest first (default limit 20). DB rows have `path: null`. |
| `atif convert FILE` | One export, run log, or in-tree folder session JSON. `--from` optional when the file auto-detects. Directory input is a usage error. |
| `atif convert --from opencode --session ID` | That id from the default store. `--session` requires `--from`. |
| `atif convert --latest` | Newest default-store session. |
| `atif sync --from opencode --out DIR [--in PATH]` | Every discovered session. No `--in`: default store. `--in` DB: `<session_id>.atif.jsonl`. `--in` export/run-log file or directory: `<filename-stem>.atif.jsonl`. Folder sessions keep the relative `storage/session/...` path. Empty match exits 1. |
| `atif validate` / `inspect` / `diff` | ATIF files after conversion. |

`--in` accepts a DB file; an export, run-log, or in-tree session JSON; or a directory of top-level `*.db` / `*.sqlite`, top-level `.json` / `.jsonl`, and a `storage/` tree.

Re-runs rewrite destinations. Sync collisions get `-2`, `-3`, …. Mixed DB + export under one `--in` writes two files. Child sessions are separate files. Convert and sync of the same session are separate ingestions.

Python: `adapters.open_store("opencode", location=None|PATH)` uses the same discovery as sync. CLI `sessions` cannot pass `location=`.

## Check conversion

```bash
atif convert session.json --from opencode -o session.atif.jsonl --events-out session.atif-e.jsonl
atif validate --strict session.atif.jsonl session.atif-e.jsonl
atif inspect session.atif.jsonl
```

`inspect` should name `agent=opencode`. After sync: `atif validate --strict ./atif-out`.

## Maintainers

| Module | Job |
| :--- | :--- |
| [`__init__.py`](__init__.py) | Adapter class, detection, stream import, store open. |
| [`parser.py`](parser.py) | Exports, run logs, SQLite refusal. |
| [`folder.py`](folder.py) | Pre-1.2 tree reassembly. |
| [`norm.py`](norm.py) | Detection and field normalization. |
| [`translator.py`](translator.py), [`builder.py`](builder.py) | V1, V2, and run-log sessions to ATIF-E. |
| [`actions.py`](actions.py) | Tools to canonical actions (`bash` and `shell`). |
| [`store.py`](store.py) | Read-only SQLite and discovery. |

Entry point: [`pyproject.toml`](../../../../pyproject.toml) `opencode`. In-repo checklist: [Write an Adapter](https://atif.harborframework.com/guides/writing-an-adapter).

### Tests

From [`sdks/python/`](../../../../):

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

[`tests/test_no_pydantic.py`](../../../../tests/test_no_pydantic.py) imports, detects, converts, and opens this store with no `pydantic` extra.

### Fixtures

Inventory: [`tests/adapters/fixtures/opencode/PROVENANCE.txt`](../../../../tests/adapters/fixtures/opencode/PROVENANCE.txt).

| Kind | Where | Role |
| :--- | :--- | :--- |
| Core JSONL pairs | top-level `*.jsonl` + goldens | V2 minimal, rich, compaction, run log; V1 export, 1.2.0 export, V1 run log. |
| Scenario captures | `captures/*.jsonl` + goldens | Tools, MCP, fork, errors, location switch, and similar. |
| SQL dumps | `captures/*_db.sql` | Session tables from real databases. Store tests only. |
| Folder trees | constructed in [`test_opencode_store.py`](../../../../tests/adapters/test_opencode_store.py) | V1 export projected onto v1.1.65 storage records. Not a capture. |

Real captures: OpenCode 1.19.6, 2.0.0, and 2.6.7 with built-in models; local paths replaced with placeholders.

Scripted captures (OpenCode output, fake provider): `v1_legacy.jsonl` (1.2.0), `captures/v2_0_compaction.jsonl` (2.0.0), `captures/v1_error.jsonl` (1.19.6).

Constructed inputs: edits of a captured session, or the reconstructed pre-1.2 tree. `test_real_folder_capture_discovers_when_present` skips until a real pre-1.2 tree is added under the fixtures.
