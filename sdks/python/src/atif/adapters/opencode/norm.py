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

"""Canonical action, token metrics, stop reason, and approval/error normalization for OpenCode."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any, TypeGuard

from atif.adapters._common._helpers import (
    first_present,
    infer_canonical_type,
    parse_json_safe,
    safe_optional_int,
)
from atif.adapters._common.canonical import canonicalize_action
from atif.adapters._common.canonical_mcp import clean_mcp_server_name
from atif.adapters._common.normalize import (
    data_uri_mime,
    normalize_token_metrics,
    parse_non_negative_float,
)

# Canonical action types whose non-zero integer exit code denotes tool execution failure.
EXIT_CODE_CANONICAL_TYPES = frozenset({"shell_command", "script_exec", "skill_script"})

_UNIFIED_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def count_diff_lines(diff_body: str | None) -> tuple[int | None, int | None]:
    """Count added and deleted lines in a unified diff or patch hunk body.

    Ignores leading diff headers (``Index: ``, ``===``, ``diff --git ``, ``--- ``, ``+++ ``)
    while counting hunk lines (including lines starting with ``-- `` or ``++ ``).
    """
    if not diff_body:
        return None, None
    lines = diff_body.splitlines()
    has_header = any(ln.startswith(("@@", "diff --git ", "Index: ")) for ln in lines) or (
        len(lines) >= 2 and lines[0].startswith("--- ") and lines[1].startswith("+++ ")
    )
    in_hunk = not has_header
    tracked = False
    old_rem = new_rem = added = deleted = 0
    for i, line in enumerate(lines):
        if tracked and old_rem == 0 and new_rem == 0 and not line.startswith("\\"):
            in_hunk = tracked = False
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
        if not tracked and (
            line.startswith(("diff --git ", "Index: "))
            or (
                i == 0
                and line.startswith("--- ")
                and i + 1 < len(lines)
                and lines[i + 1].startswith("+++ ")
            )
        ):
            in_hunk = False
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


_SHUTDOWN_CANCEL_PHRASES = (
    "cancelled because the location shut down",
    "canceled because the location shut down",
)
_POLICY_DENIAL_CODES = frozenset(
    {
        "permission.denied",
        "permission.blocked",
        "blockederror",
        "permission.blockederror",
        "deniederror",
        "permission.deniederror",
    }
)
_USER_DENIAL_CODES = frozenset(
    {"correctederror", "permission.correctederror", "declinederror", "permission.declinederror"}
)
_APPROVAL_TIMEOUT_CODES = frozenset(
    {"permission.timeout", "approval.timeout", "permission_timeout", "permission.timeouterror"}
)
_POLICY_DENIAL_PHRASES = (
    "blocked by permission",
    "permission rule",
    "permission denied:",
    "denied by policy",
    "denied by rule",
    "not allowed by permission",
    "permission policy",
)
_USER_DENIAL_PHRASES = (
    "user rejected",
    "user declined",
    "the user rejected",
    "the user declined",
    "the user doesn't want to proceed",
    "rejected by user",
    "declined by user",
    "permission denied by user",
    "permission rejected",
)
_ARG_KEY_ALIASES = (
    ("filePath", "file_path"),
    ("oldString", "old_string"),
    ("newString", "new_string"),
    ("patchText", "patch"),
)
_STOP_REASON_MAP = {
    "stop": "completed",
    "end_turn": "completed",
    "completed": "completed",
    "tool_calls": "tools",
    "tool_use": "tools",
    "tools": "tools",
    "length": "max_tokens",
    "max_tokens": "max_tokens",
    "output_limit": "max_tokens",
    "context_limit": "context_limit",
    "context_overflow": "context_limit",
    "contextoverflowerror": "context_limit",
    "context_length_exceeded": "context_limit",
    "content_filter": "refused",
    "refused": "refused",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "aborted": "cancelled",
    "interrupted": "cancelled",
    "timeout": "timed_out",
    "timed_out": "timed_out",
    "error": "errored",
    "errored": "errored",
}
_EXT_GLOB_RE = re.compile(r"^\*\.([A-Za-z0-9]+)$")
_SESSION_ID_TEXT_RE = re.compile(r"\bses_[A-Za-z0-9_-]+\b")
_MAX_BATCH_DEPTH = 4


def _is_seq(val: Any) -> TypeGuard[Sequence[Any]]:
    return isinstance(val, Sequence) and not isinstance(val, (str, bytes))


def _nn_opt_int(val: Any) -> int | None:
    parsed = safe_optional_int(val)
    return max(0, parsed) if parsed is not None else None


def unwrap_tool_metadata(metadata: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """Unwrap ``run --format json`` double-nested ``state.metadata.metadata`` when present."""
    if not isinstance(metadata, Mapping):
        return None
    inner = metadata.get("metadata")
    return {**metadata, **inner} if isinstance(inner, Mapping) else metadata


def extract_exit_code(metadata: Mapping[str, Any] | None) -> int | None:
    """Extract an integer process exit code from OpenCode tool metadata when present."""
    eff = unwrap_tool_metadata(metadata)
    return safe_optional_int(first_present(eff, "exit", "exitCode", "exit_code")) if eff else None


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
    for raw in (
        first_present(
            eff, "sessionID", "sessionId", "session_id", "childSessionID", "child_session_id"
        ),
        first_present(args, "sessionID", "sessionId", "task_id", "trajectory_id"),
    ):
        cand = str(raw).strip() if raw else ""
        if cand and cand != exclude_tid:
            return cand
    return next(
        (
            m.group(0)
            for m in _SESSION_ID_TEXT_RE.finditer(output_text or "")
            if m.group(0) != exclude_tid
        ),
        None,
    )


def _normalize_opencode_args(
    tool_lower: str,
    args: Mapping[str, Any],
    metadata: Mapping[str, Any] | None = None,
    *,
    exclude_tid: str = "",
) -> dict[str, Any]:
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
    if _is_seq(raw_files := meta.get("files")):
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
                _nn_opt_int(matched.get("additions")),
                _nn_opt_int(matched.get("deletions")),
            )
        elif entries:
            adds = [v for e in entries if (v := _nn_opt_int(e.get("additions"))) is not None]
            dels = [v for e in entries if (v := _nn_opt_int(e.get("deletions"))) is not None]
            files_add, files_del = (sum(adds) if adds else None), (sum(dels) if dels else None)

    if isinstance(fw.get("diff"), str) and fw["diff"]:
        for key, val in zip(
            ("lines_added", "lines_deleted"), count_diff_lines(fw["diff"]), strict=True
        ):
            if val is not None:
                if upstream_diff:
                    fw[key] = val
                else:
                    fw.setdefault(key, val)
    elif isinstance(filediff := meta.get("filediff"), Mapping):
        for src_k, dst_k in (("additions", "lines_added"), ("deletions", "lines_deleted")):
            if (val := _nn_opt_int(filediff.get(src_k))) is not None:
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
    norm_args = _normalize_opencode_args(t_lower, raw_args, eff_meta, exclude_tid=exclude_tid)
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
                norm_args["language"] = "typescript"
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


def extract_opencode_metrics(
    tokens: Mapping[str, Any] | None,
    *,
    cost: Any = None,
    duration_ms: float | None = None,
    time_to_first_token_ms: float | None = None,
    retry_count: int | None = None,
) -> dict[str, Any] | None:
    """Normalize OpenCode token usage and cost into ATIF v2.0 inclusive ``StepMetrics``."""
    metrics: dict[str, Any] = {}
    if isinstance(tokens, Mapping) and tokens:
        cache = tokens.get("cache")
        inp, out, reas = (
            _nn_opt_int(tokens.get("input")),
            _nn_opt_int(tokens.get("output")),
            _nn_opt_int(tokens.get("reasoning")),
        )
        cr = _nn_opt_int(
            cache.get("read") if isinstance(cache, Mapping) else tokens.get("cache_read")
        )
        cw = _nn_opt_int(
            cache.get("write") if isinstance(cache, Mapping) else tokens.get("cache_write")
        )
        raw_total = safe_optional_int(tokens.get("total"))
        if any(v is not None for v in (inp, out, reas, cr, cw)):
            # TokenUsage.total() sums disjoint parts; legacy inclusive payloads set total == in+out.
            inclusive = (
                raw_total is not None
                and inp is not None
                and out is not None
                and raw_total == inp + out
                and ((cr or 0) + (cw or 0) > 0 or (reas or 0) > 0)
            )
            metrics.update(
                normalize_token_metrics(
                    inp,
                    out,
                    cache_read=cr if cr else None,
                    cache_write=cw if cw else None,
                    reasoning=reas if reas else None,
                    additive_cache=not inclusive,
                    additive_reasoning=not inclusive,
                )
            )
    if (parsed_cost := parse_non_negative_float(cost)) is not None:
        metrics["cost_usd"], metrics["cost_source"] = parsed_cost, "reported"
    for key, val in (
        ("duration_ms", duration_ms),
        ("time_to_first_token_ms", time_to_first_token_ms),
    ):
        if val is not None and val >= 0.0:
            metrics[key] = round(val, 3)
    if retry_count is not None and retry_count > 0:
        metrics["retry_count"] = retry_count
    return metrics or None


def normalize_stop_reason(
    finish: Any,
    *,
    has_tools: bool = False,
    has_error: bool = False,
    is_aborted: bool = False,
    is_context_overflow: bool = False,
) -> str | None:
    """Map OpenCode V1/V2 ``finish`` / ``reason`` strings to ATIF v2.0 ``StopReason``."""
    raw = str(finish or "").strip().lower().replace("-", "_")
    if raw in ("", "error", "errored", "unknown"):
        if is_aborted:
            return "cancelled"
        if is_context_overflow:
            return "context_limit"
    if raw in _STOP_REASON_MAP:
        return _STOP_REASON_MAP[raw]
    if is_aborted:
        return "cancelled"
    if is_context_overflow:
        return "context_limit"
    return "errored" if has_error else ("tools" if has_tools else None)


def normalize_error_info(raw_error: Any) -> dict[str, Any] | None:
    """Convert an OpenCode V2 ``SessionError``, V1 error, or string into ``ErrorInfo``."""
    if raw_error is None:
        return None
    if isinstance(raw_error, Mapping):
        err_type = str(raw_error.get("type") or raw_error.get("name") or "").strip()
        msg = str(raw_error.get("message") or "").strip()
        if not msg and isinstance(raw_error.get("data"), Mapping):
            msg = str(raw_error["data"].get("message") or "").strip()
        out = {k: v for k, v in (("code", err_type), ("message", msg or err_type)) if v}
        return out or None
    text = str(raw_error).strip()
    return {"message": text} if text else None


def classify_tool_error(
    raw_error: Any, *, decision_time: str = ""
) -> tuple[bool, dict[str, Any] | None, dict[str, Any] | None]:
    """Classify a failed OpenCode tool state into ``(errored, error_info, approval_info)``.

    Upstream ``to-session-error.ts`` maps both ``Permission.BlockedError`` and
    ``Permission.CorrectedError`` onto ``permission.rejected``; policy phrases select
    ``authority="policy"`` and other messages fall back to ``authority="user"``.
    ``Permission.CancelledError`` shutdown messages return ``approval=None``.
    """
    error_info = normalize_error_info(raw_error)
    if error_info is None:
        return True, {"message": "Tool execution failed"}, None
    code = str(error_info.get("code") or "").strip().lower()
    msg = str(error_info.get("message") or "")
    msg_low = msg.lower()
    if any(p in msg_low for p in _SHUTDOWN_CANCEL_PHRASES):
        return True, error_info, None

    is_policy = any(p in msg_low for p in _POLICY_DENIAL_PHRASES)
    decision = authority = None
    if code in _APPROVAL_TIMEOUT_CODES or (
        "permission" in msg_low and "tim" in msg_low and "out" in msg_low
    ):
        decision, authority = "timeout", "user"
    elif code in _POLICY_DENIAL_CODES or is_policy:
        decision, authority = "rejected", "policy"
    elif (
        code in _USER_DENIAL_CODES
        or code == "permission.rejected"
        or any(p in msg_low for p in _USER_DENIAL_PHRASES)
        or (code == "aborted" and "permission" in msg_low)
    ):
        decision, authority = "rejected", "user"

    approval: dict[str, Any] | None = None
    if decision and authority:
        approval = {"decision": decision, "authority": authority}
        if msg:
            approval["reason"] = msg
        if decision_time:
            approval["decision_time"] = decision_time
    return True, error_info, approval


def is_aborted_error(raw_error: Any) -> bool:
    """Return ``True`` if ``raw_error`` represents an abort/cancellation rather than a crash."""
    info = normalize_error_info(raw_error)
    if info is None:
        return False
    code, msg = str(info.get("code") or "").lower(), str(info.get("message") or "").lower()
    return code in ("aborted", "messageabortederror", "cancelled", "canceled") or (
        "interrupted" in msg or "aborted" in msg
    )


def is_context_overflow_error(raw_error: Any) -> bool:
    """Return ``True`` if ``raw_error`` represents a context-window overflow."""
    info = normalize_error_info(raw_error)
    if info is None:
        return False
    code = str(info.get("code") or "").lower().replace("-", "_")
    msg = str(info.get("message") or "").lower()
    return (
        code in ("context_overflow", "contextoverflowerror", "context_length_exceeded")
        or "context_overflow" in code
        or any(
            p in msg
            for p in ("context overflow", "context length exceeded", "maximum context length")
        )
    )


def map_tool_action_type(tool_name: str) -> str:
    """Map OpenCode tool name to ATIF v2.0 ``Action.type``."""
    return "user_interaction" if tool_name.strip().lower() == "question" else "tool"


def _media_part_type(mime: str) -> str:
    low = mime.lower()
    return next(
        (
            t
            for p, t in (("image/", "image"), ("audio/", "audio"), ("video/", "video"))
            if low.startswith(p)
        ),
        "document",
    )


def convert_opencode_file_part(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """Convert an OpenCode V2 ``User.files[]``, tool file content, or V1 ``FilePart`` to ATIF."""
    explicit_mime = str(item.get("mime") or item.get("media_type") or "").strip()
    source_obj = item.get("source")
    uri = next(
        (
            cand.strip()
            for cand in (
                item.get("url"),
                item.get("uri"),
                source_obj.get("uri") if isinstance(source_obj, Mapping) else None,
            )
            if isinstance(cand, str) and cand.strip()
        ),
        "",
    )
    if not uri and isinstance(item.get("data"), str) and item["data"].strip():
        raw_data = item["data"].strip()
        uri = (
            raw_data
            if raw_data.startswith("data:")
            else f"data:{explicit_mime or 'application/octet-stream'};base64,{raw_data}"
        )
    if not uri:
        return None
    mime = explicit_mime or (
        data_uri_mime(uri) if uri.startswith("data:") else "application/octet-stream"
    )
    src: dict[str, Any] = {"uri": uri, "media_type": mime}
    if isinstance(fname := (item.get("filename") or item.get("name")), str) and fname.strip():
        src["filename"] = fname.strip()
    return {"type": _media_part_type(mime), "source": src}


def extract_tool_output_parts(state: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Extract ATIF ``Action.output`` content parts and concatenated plain text from tool state."""
    parts: list[dict[str, Any]] = []
    texts: list[str] = []
    raw_content = state.get("content")
    if not _is_seq(raw_content):
        meta = unwrap_tool_metadata(
            state.get("metadata") if isinstance(state.get("metadata"), Mapping) else None
        )
        raw_content = meta.get("content") if isinstance(meta, Mapping) else None
    if _is_seq(raw_content):
        for item in raw_content:
            if not isinstance(item, Mapping):
                continue
            itype = str(item.get("type") or "").lower()
            if itype == "text" and isinstance(item.get("text"), str) and item["text"]:
                parts.append({"type": "text", "text": item["text"]})
                texts.append(item["text"])
            elif itype == "file" and (conv := convert_opencode_file_part(item)) is not None:
                parts.append(conv)
    if not parts and isinstance(state.get("output"), str) and state["output"]:
        parts.append({"type": "text", "text": state["output"]})
        texts.append(state["output"])
    if _is_seq(attachments := state.get("attachments")):
        parts.extend(
            conv
            for att in attachments
            if isinstance(att, Mapping) and (conv := convert_opencode_file_part(att)) is not None
        )
    return parts, "\n".join(texts)


__all__ = [
    "EXIT_CODE_CANONICAL_TYPES",
    "classify_tool_error",
    "convert_opencode_file_part",
    "extract_exit_code",
    "extract_opencode_metrics",
    "extract_tool_output_parts",
    "is_aborted_error",
    "is_context_overflow_error",
    "map_tool_action_type",
    "normalize_error_info",
    "normalize_opencode_action",
    "normalize_stop_reason",
    "unwrap_tool_metadata",
]
