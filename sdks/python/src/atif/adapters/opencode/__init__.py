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

"""OpenCode harness adapter (Importer + Detectable + SQLite SessionStore) for ATIF v2.0."""

from __future__ import annotations

from collections.abc import Generator, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, BinaryIO, ClassVar

from atif._version import __version__
from atif.adapters.formats import ATIF_V2_EVENTS_FORMAT
from atif.adapters.protocol import (
    ADAPTER_EXTENSION_NAMESPACE,
    AdapterInfo,
    ConvertOptions,
    ConvertResult,
    EmitsFormat,
    PathLike,
    StoreSession,
)
from atif.adapters.streams import write_event_stream

from .parser import looks_like_opencode
from .store import (
    OpenCodeStoreSession,
    find_export_files,
    resolve_opencode_db_paths,
    resolved_locations,
)
from .translator import AGENT_NAME, translate_opencode_to_atif_events


class OpenCodeAdapter:
    """Built-in zero-dependency ATIF v2.0 adapter and SQLite session store for OpenCode.

    Reads v2.x and legacy v1.x ``opencode.db`` databases, ``session export`` JSON/JSONL,
    and ``run --format json`` NDJSON streams.
    """

    format: ClassVar[str] = AGENT_NAME
    supported_versions: ClassVar[str | None] = None
    emits_format: ClassVar[EmitsFormat] = ATIF_V2_EVENTS_FORMAT
    default_locations: ClassVar[tuple[str, ...]] = ("~/.local/share/opencode",)
    _fast_iter_events: ClassVar[bool] = True

    info: ClassVar[AdapterInfo] = AdapterInfo(
        format=AGENT_NAME,
        label="OpenCode",
        version=__version__,
        description=(
            "OpenCode v1/v2 read-only opencode.db store, session exports, "
            "and run --format json logs."
        ),
        source="builtin",
        emits_format=ATIF_V2_EVENTS_FORMAT,
        capabilities=("import", "store"),
    )

    def detect(self, sample: bytes, *, filename: str | None = None) -> bool:
        """Return ``True`` if ``sample`` looks like an OpenCode export or JSON event stream."""
        return looks_like_opencode(sample)

    def iter_events(
        self, stream: BinaryIO, *, options: ConvertOptions | None = None
    ) -> Iterator[dict[str, Any]]:
        """Yield ATIF v2.0 ``EventRecord`` dicts parsed from an OpenCode export or JSONL stream."""
        opts = options or ConvertOptions()
        yield from translate_opencode_to_atif_events(
            stream.read(), session_id=opts.session_id or "", trajectory_id=opts.trajectory_id or ""
        )

    def import_stream(
        self,
        source: BinaryIO,
        destination: BinaryIO,
        *,
        options: ConvertOptions | None = None,
    ) -> ConvertResult:
        """Convert an OpenCode export or JSONL binary stream into ATIF-E v2.0 NDJSON."""
        meta_ext = {ADAPTER_EXTENSION_NAMESPACE: {"name": AGENT_NAME, "version": self.info.version}}
        return write_event_stream(
            destination,
            self.iter_events(source, options=options),
            options=options,
            meta_extensions=meta_ext,
        )

    def resolved_locations(self) -> list[str]:
        """Return the data directories OpenCode uses under the current environment."""
        return resolved_locations(self.default_locations)

    def open(self, location: PathLike | None = None) -> AbstractContextManager[StoreSession]:
        """Open a read-only :class:`StoreSession` over OpenCode databases or export files."""

        @contextmanager
        def _ctx() -> Generator[StoreSession, None, None]:
            dbs = resolve_opencode_db_paths(location, self.default_locations)
            files = find_export_files(location, self.info.format)
            if (
                location is not None
                and Path(location).expanduser().is_file()
                and not dbs
                and not files
            ):
                raise ValueError(
                    f"{Path(location).expanduser()} is not an OpenCode database or session export."
                )
            session = OpenCodeStoreSession(
                dbs,
                agent=self.info.format,
                explicit=location is not None and dbs == [Path(location).expanduser()],
                files=files,
                adapter=self,
            )
            try:
                yield session
            finally:
                session.close()

        return _ctx()


__all__ = ["OpenCodeAdapter"]
