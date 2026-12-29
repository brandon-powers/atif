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


"""Canonical tool-action, diff-counting, batch, and file-write normalization for OpenCode."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from atif.adapters._common._helpers import (
    first_present,
    infer_canonical_type,
    parse_json_safe,
    safe_optional_int,
)
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.canonical_mcp import clean_mcp_server_name

from .norm import as_seq, extract_exit_code, nn_opt_int, unwrap_tool_metadata

# Canonical action types whose non-zero integer exit code denotes tool execution failure.
EXIT_CODE_CANONICAL_TYPES = frozenset({"shell_command", "script_exec", "skill_script"})

_UNIFIED_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_APPLY_PATCH_RESET_PREFIXES = (
    "*** Begin Patch",
    "*** Update File:",
    "*** Move to:",
    "*** End Patch",
    "*** End of File",
)
_DIFF_HEADER_PREFIXES = (
    "@@",
    "diff --git ",
    "Index: ",
    "*** Begin Patch",
    "*** Update File:",
    "*** Add File:",
    "*** Delete File:",
)
_ARG_KEY_ALIASES = (
    ("filePath", "file_path"),
    ("oldString", "old_string"),
    ("newString", "new_string"),
    ("patchText", "patch"),
)
_EXT_GLOB_RE = re.compile(r"^\*\.([A-Za-z0-9]+)$")
_SESSION_ID_TEXT_RE = re.compile(r"\bses_[A-Za-z0-9_-]+\b")
_MAX_BATCH_DEPTH = 4


def count_diff_lines(diff_body: str | None) -> tuple[int | None, int | None]:
    """Count added and deleted lines in a unified diff or patch hunk body.

    Ignores leading diff headers (``Index: `` and its ``===`` separator, ``diff --git ``,
    ``--- ``, ``+++ ``) and ``apply_patch`` envelopes while counting hunk lines (including
    ``-- `` or ``++ ``).
    """
    if not diff_body:
        return None, None
    lines = diff_body.splitlines()
    has_header = any(ln.startswith(_DIFF_HEADER_PREFIXES) for ln in lines) or (
        len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ ")
    )
    in_hunk = not has_header
    tracked = False
    old_rem = new_rem = added = deleted = 0
    for line in lines:
        if tracked and old_rem == 0 and new_rem == 0 and not line.startswith("\\"):
            in_hunk = tracked = False
        if line.startswith(("diff --git ", "Index: ")) or line.startswith(
            _APPLY_PATCH_RESET_PREFIXES
        ):
            in_hunk = tracked = False
            continue
        if line.startswith(("*** Add File:", "*** Delete File:")):
            in_hunk, tracked = True, False
            continue
        if line.startswith("@@"):
            if m := _UNIFIED_HUNK_RE.match(line):
                old_rem = int(m.group(2)) if m.group(2) is not None else 1
                new_rem = int(m.group(4)) if m.group(4) is not None else 1
                tracked = True
            else:
                tracked = False
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("+"):
            added += 1
            if tracked:
                new_rem = max(0, new_rem - 1)
        elif line.startswith("-"):
            deleted += 1
            if tracked:
                old_rem = max(0, old_rem - 1)
        elif tracked and (line.startswith(" ") or line == ""):
            old_rem = max(0, old_rem - 1)
            new_rem = max(0, new_rem - 1)
    return added, deleted


def _extract_mcp_from_metadata(
    tool_name: str, metadata: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """Extract orthogonal MCP provenance from ``metadata.{mcp,mcpApp,mcp_server}``.

    Flat ``<server>_<tool>`` names cannot be split unambiguously without server registry metadata,
    so only explicit metadata fields are used.
    """
    eff = unwrap_tool_metadata(metadata)
    if eff is None:
        return None
    nested = (("server", "server_name", "serverName", "name"), ("tool", "tool_name", "toolName"))
    sources = [
        (sub, *nested)
        for k in ("mcp", "mcpApp", "mcp_app")
        if isinstance(sub := eff.get(k), Mapping)
    ] + [
        (
            eff,
            ("mcp_server", "mcpServer", "server_name", "serverName"),
            ("mcp_tool", "mcpTool", "tool_name"),
        )
    ]
    for src, s_keys, t_keys in sources:
        srv = clean_mcp_server_name(first_present(src, *s_keys))
        if not srv:
            continue
        tname = str(first_present(src, *t_keys) or "").strip()
        if not tname and tool_name.startswith(f"{srv}_"):
            tname = tool_name[len(srv) + 1 :]
        return {"server_name": srv, "tool_name": tname or tool_name}
    return None


def _extract_subagent_trajectory_id(
    args: Mapping[str, Any],
    metadata: Mapping[str, Any] | None,
    output_text: str = "",
    *,
    exclude_tid: str = "",
) -> str | None:
    eff = unwrap_tool_metadata(metadata)
    meta_keys = ("childSessionID", "child_session_id", "sessionID", "sessionId", "session_id")
    arg_keys = ("sessionID", "sessionId", "session_id", "task_id", "trajectory_id")
    for src, keys in ((eff, meta_keys), (args, arg_keys)):
        if not src:
            continue
        for k in keys:
            if (cand := str(src.get(k) or "").strip()) and cand != exclude_tid:
                return cand
    return next(
        (
            m.group(0)
            for m in _SESSION_ID_TEXT_RE.finditer(output_text or "")
            if m.group(0) != exclude_tid
        ),
        None,
    )


def _normalize_opencode_args(tool_lower: str, args: Mapping[str, Any]) -> dict[str, Any]:
    """Translate OpenCode camelCase and V1/V2 argument keys for shared canonicalization."""
    out = dict(args)
    for src_key, dst_key in _ARG_KEY_ALIASES:
        if src_key in out and dst_key not in out:
            out[dst_key] = out[src_key]

    if tool_lower == "read":
        offset, limit = safe_optional_int(out.get("offset")), safe_optional_int(out.get("limit"))
        if offset is not None and offset >= 1:
            out.setdefault("line_start", offset)
            if limit is not None and limit >= 1:
                out.setdefault("line_end", offset + limit - 1)
        elif limit is not None and limit >= 1 and "line_start" not in out:
            out.setdefault("line_start", 1)
            out.setdefault("line_end", limit)
    elif tool_lower in ("subagent", "task"):
        if "agent" in out and "agent_name" not in out and "subagent_type" not in out:
            out["agent_name"] = out["agent"]
    elif tool_lower == "skill" and "id" in out and "skill_name" not in out and "name" not in out:
        out["skill_name"] = out["id"]
    elif tool_lower == "question" and isinstance(out.get("questions"), list) and out["questions"]:
        first_q = out["questions"][0]
        raw_opts = first_q.get("options") if isinstance(first_q, Mapping) else None
        if "options" not in out and isinstance(raw_opts, list):
            choices = [
                c
                for item in raw_opts
                if item is not None
                and (
                    c := str(
                        (item.get("label") or item.get("value") or "")
                        if isinstance(item, Mapping)
                        else item
                    ).strip()
                )
            ]
            if choices:
                out["options"] = choices
    return out


def _enrich_file_write(
    fw: dict[str, Any], t_lower: str, eff_meta: Mapping[str, Any] | None
) -> dict[str, Any]:
    meta = eff_meta if isinstance(eff_meta, Mapping) else {}
    upstream_diff = False
    if isinstance(meta_diff := meta.get("diff"), str) and meta_diff.strip():
        fw["diff"], upstream_diff = meta_diff, True

    matched: Mapping[str, Any] | None = None
    files_add = files_del = None
    if raw_files := as_seq(meta.get("files")):
        entries = [f for f in raw_files if isinstance(f, Mapping)]
        target = str(fw.get("path") or "").replace("\\", "/")
        matched = (
            entries[0]
            if len(entries) == 1
            else next(
                (
                    e
                    for e in entries
                    if target
                    and (ep := str(e.get("file") or e.get("path") or "").replace("\\", "/"))
                    and (ep == target or target.endswith(f"/{ep}") or ep.endswith(f"/{target}"))
                ),
                None,
            )
        )
        if matched is not None:
            patch = matched.get("patch") or matched.get("diff")
            if isinstance(patch, str) and patch.strip() and not upstream_diff:
                fw["diff"], upstream_diff = patch, True
            files_add, files_del = (
                nn_opt_int(matched.get("additions")),
                nn_opt_int(matched.get("deletions")),
            )
        elif entries:
            adds = [v for e in entries if (v := nn_opt_int(e.get("additions"))) is not None]
            dels = [v for e in entries if (v := nn_opt_int(e.get("deletions"))) is not None]
            files_add, files_del = (sum(adds) if adds else None), (sum(dels) if dels else None)

    if isinstance(fw.get("diff"), str) and fw["diff"]:
        added, deleted = count_diff_lines(fw["diff"])
        has_diff_body = (
            any(
                ln.startswith(("@@", "*** Add File:", "*** Delete File:"))
                for ln in fw["diff"].splitlines()
            )
            or (added or 0) > 0
            or (deleted or 0) > 0
        )
        if has_diff_body or (files_add is None and files_del is None):
            for key, val in (("lines_added", added), ("lines_deleted", deleted)):
                if val is not None:
                    if upstream_diff and has_diff_body:
                        fw[key] = val
                    else:
                        fw.setdefault(key, val)
    elif isinstance(filediff := meta.get("filediff"), Mapping):
        for src_k, dst_k in (("additions", "lines_added"), ("deletions", "lines_deleted")):
            if (val := nn_opt_int(filediff.get(src_k))) is not None:
                fw.setdefault(dst_k, val)
    for key, val in (("lines_added", files_add), ("lines_deleted", files_del)):
        if val is not None:
            fw.setdefault(key, val)

    if "operation" not in fw:
        fstatus = str((matched or {}).get("status") or "").strip().lower()
        has_before = isinstance(meta.get("filediff"), Mapping) and bool(
            meta["filediff"].get("before")
        )
        if fstatus in ("added", "created", "new"):
            fw["operation"] = "create"
        elif fstatus in ("modified", "updated", "changed") or t_lower in (
            "edit",
            "multiedit",
            "patch",
            "apply_patch",
        ):
            fw["operation"] = "edit"
        elif t_lower == "write":
            fw["operation"] = (
                "edit" if (has_before or (fw.get("lines_deleted") or 0) > 0) else "create"
            )
    return fw


def _normalize_batch_action(
    args: Mapping[str, Any], *, cwd: str, exclude_tid: str, depth: int
) -> dict[str, Any]:
    raw_calls = first_present(args, "tool_calls", "tool_uses", "actions", "invocations")
    if depth >= _MAX_BATCH_DEPTH or not isinstance(raw_calls, list):
        return {"type": "multi", "multi": {"actions": []}}
    sub_actions: list[dict[str, Any]] = []
    for item in raw_calls:
        if not isinstance(item, Mapping):
            continue
        sub_name = str(first_present(item, "tool", "name", "recipient_name") or "").strip()
        raw_sub = first_present(item, "parameters", "arguments", "input")
        if isinstance(raw_sub, str):
            raw_sub = parse_json_safe(raw_sub)
        sub_can = normalize_opencode_action(
            sub_name.removeprefix("functions."),
            raw_sub if isinstance(raw_sub, Mapping) else {},
            cwd=cwd,
            exclude_tid=exclude_tid,
            _depth=depth + 1,
        )
        if sub_can is not None:
            sub_actions.append(sub_can)
    return {"type": "multi", "multi": {"actions": sub_actions}}


def normalize_opencode_action(
    tool_name: str,
    arguments: Mapping[str, Any] | None,
    *,
    cwd: str = "",
    exit_code: int | None = None,
    metadata: Mapping[str, Any] | None = None,
    output_text: str = "",
    exclude_tid: str = "",
    _depth: int = 0,
) -> dict[str, Any] | None:
    """Normalize an OpenCode V1/V2 tool invocation into an ATIF v2.0 ``CanonicalAction`` dict."""
    t_name = str(tool_name or "").strip()
    if not t_name:
        return None
    t_lower = t_name.lower()
    eff_meta = unwrap_tool_metadata(metadata)
    raw_args = dict(arguments) if isinstance(arguments, Mapping) else {}
    norm_args = _normalize_opencode_args(t_lower, raw_args)
    eff_exit = exit_code if exit_code is not None else extract_exit_code(eff_meta)

    if t_lower in ("opencode_models", "opencode_list_mcp_resources", "opencode_read_mcp_resource"):
        canon: dict[str, Any] | None = {
            "type": "resource_discovery",
            "resource_discovery": {
                "query": str(first_present(norm_args, "query", "uri", "server", "provider") or ""),
                "types": ["mcp_resource"] if "mcp_resource" in t_lower else ["model"],
            },
        }
    elif t_lower == "batch":
        canon = _normalize_batch_action(norm_args, cwd=cwd, exclude_tid=exclude_tid, depth=_depth)
    else:
        eff_name = t_name
        if t_lower == "list":
            eff_name = "list_dir"
            if not first_present(norm_args, "directory", "path"):
                norm_args["directory"] = cwd or "."
        elif t_lower == "patch":
            eff_name = "apply_patch"
        elif (
            t_lower == "execute"
            and first_present(norm_args, "code", "script", "source") is not None
            and first_present(norm_args, "command") is None
        ):
            eff_name = "run_script"
            if not first_present(norm_args, "language", "lang"):
                norm_args["language"] = "javascript"
        canon = canonicalize_action(eff_name, norm_args, cwd=cwd, exit_code=eff_exit)

    if canon is not None:
        canon = dict(canon)
        ctype = canon.get("type")
        if ctype == "file_write" and isinstance(canon.get("file_write"), Mapping):
            canon["file_write"] = _enrich_file_write(dict(canon["file_write"]), t_lower, eff_meta)
        elif ctype == "file_search" and isinstance(canon.get("file_search"), Mapping):
            fs = dict(canon["file_search"])
            if isinstance(raw_args.get("include"), str) and (
                m := _EXT_GLOB_RE.match(raw_args["include"].strip())
            ):
                fs.setdefault("file_extensions", [f".{m.group(1)}"])
            canon["file_search"] = fs
        elif ctype == "web_fetch" and isinstance(canon.get("web_fetch"), Mapping):
            wf = dict(canon["web_fetch"])
            status = safe_optional_int(
                first_present(eff_meta, "status", "statusCode", "response_status")
            )
            if status is not None and 100 <= status <= 599:
                wf["response_status"] = status
            canon["web_fetch"] = wf
        elif ctype == "subagent" and isinstance(canon.get("subagent"), Mapping):
            sub = dict(canon["subagent"])
            if exclude_tid and str(sub.get("trajectory_id") or "").strip() == exclude_tid:
                sub.pop("trajectory_id", None)
            if child_tid := _extract_subagent_trajectory_id(
                raw_args, eff_meta, output_text, exclude_tid=exclude_tid
            ):
                sub["trajectory_id"] = child_tid
            canon["subagent"] = sub

    # Always attach orthogonal MCP provenance from metadata (never bypassed by special tools).
    if (meta_mcp := _extract_mcp_from_metadata(t_name, eff_meta)) is not None:
        canon = (
            {"type": "mcp_tool", "mcp": meta_mcp}
            if canon is None
            else {**canon, "mcp": canon.get("mcp") or meta_mcp}
        )
    return infer_canonical_type(canon)


def map_tool_action_type(tool_name: str) -> str:
    """Map OpenCode tool name to ATIF v2.0 ``Action.type``."""
    return "user_interaction" if tool_name.strip().lower() == "question" else "tool"


__all__ = [
    "EXIT_CODE_CANONICAL_TYPES",
    "count_diff_lines",
    "map_tool_action_type",
    "normalize_opencode_action",
]
