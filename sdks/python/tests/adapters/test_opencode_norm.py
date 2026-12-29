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

"""Unit tests for OpenCode canonical actions, diffs, metrics, approvals, and media parts."""

from __future__ import annotations

from typing import Any

import pytest

from atif.adapters.opencode.actions import count_diff_lines, normalize_opencode_action
from atif.adapters.opencode.builder import duration_ms_from_epoch, duration_ms_from_iso
from atif.adapters.opencode.norm import (
    build_environment,
    classify_tool_error,
    convert_opencode_file_part,
    extract_exit_code,
    extract_opencode_metrics,
    extract_tool_output_parts,
    is_aborted_error,
    normalize_error_info,
)

_WS = "/workspace"
_NPM_DIFF = (
    "Index: app.py\n===================================================================\n"
    "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-old\n+new\n ctx\n"
)


def _act(kind: str, *, mcp: dict[str, str] | None = None, **fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"type": kind}
    if fields:
        out[kind] = fields
    if mcp is not None:
        out["mcp"] = mcp
    return out


def _ws(kind: str, *, mcp: dict[str, str] | None = None, **fields: Any) -> dict[str, Any]:
    return _act(kind, mcp=mcp, scope="workspace", **fields)


def _mcp(server: str, tool: str) -> dict[str, str]:
    return {"server_name": server, "tool_name": tool}


def _case(
    tool: str, args: dict[str, Any], expected: dict[str, Any], **kw: Any
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, Any]]:
    return tool, args, kw, expected


def _fw(tool: str, args: dict[str, Any], metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    res = normalize_opencode_action(tool, args, metadata=metadata)
    assert res is not None and res["type"] == "file_write"
    return res["file_write"]


def _te(kind: str, message: str) -> dict[str, str]:
    return {"type": kind, "message": message}


_Q_ARGS = {
    "questions": [
        {"question": "Which database?", "options": [{"label": "SQLite"}, {"label": "Postgres"}]}
    ]
}

_ACTION_CASES = [
    _case(
        "bash",
        {"command": "pytest -q", "workdir": _WS, "timeout": 5000},
        _act("shell_command", command="pytest -q", cwd=_WS, exit_code=0, timeout_sec=5.0),
        exit_code=0,
    ),
    _case(
        "read",
        {"filePath": f"{_WS}/src/main.py", "offset": 10, "limit": 20},
        _ws("file_read", path=f"{_WS}/src/main.py", line_start=10, line_end=29),
    ),
    _case(
        "grep",
        {"pattern": "TODO", "path": f"{_WS}/src", "include": "*.py"},
        _ws("file_search", query="TODO", directory=f"{_WS}/src", file_extensions=[".py"]),
    ),
    _case(
        "glob",
        {"pattern": "**/*.ts", "path": _WS},
        _ws("file_list", directory=_WS, glob_pattern="**/*.ts"),
    ),
    _case("list", {"path": f"{_WS}/src"}, _ws("file_list", directory=f"{_WS}/src")),
    _case(
        "list",
        {"path": "/repo"},
        _ws("file_list", directory="/repo", mcp=_mcp("fs-server", "list")),
        metadata={"mcpApp": {"server": "fs-server"}},
    ),
    _case(
        "websearch",
        {"query": "ATIF v2.0 spec"},
        _act("search", query="ATIF v2.0 spec", source="web"),
    ),
    _case(
        "task",
        {"subagent_type": "general", "prompt": "Review auth"},
        _act("subagent", trajectory_id="ses_sub_v1", agent_name="general", prompt="Review auth"),
        metadata={"sessionId": "ses_sub_v1"},
    ),
    _case(
        "question",
        _Q_ARGS,
        _act("elicitation", question="Which database?", choices=["SQLite", "Postgres"]),
    ),
    _case("skill", {"id": "code-review"}, _act("skill_activate", skill_name="code-review")),
    _case(
        "execute",
        {"code": "console.log(1)"},
        _act("script_exec", language="javascript", source="console.log(1)", exit_code=0),
        exit_code=0,
    ),
    _case(
        "execute",
        {"code": "console.log(1)"},
        _act(
            "script_exec",
            language="javascript",
            source="console.log(1)",
            mcp=_mcp("sandbox", "run_ts"),
        ),
        metadata={"mcp": {"server": "sandbox", "tool": "run_ts"}},
    ),
    _case(
        "github_get_issue",
        {"issue_number": 7},
        _act("mcp_tool", mcp=_mcp("github", "get_issue")),
        metadata={"mcp": {"server": "github", "tool": "get_issue"}},
    ),
    _case(
        "mcp__postgres__query", {"sql": "SELECT 1"}, _act("mcp_tool", mcp=_mcp("postgres", "query"))
    ),
]


@pytest.mark.parametrize(("tool", "args", "kw", "expected"), _ACTION_CASES)
def test_canonical_action_mappings(
    tool: str, args: dict[str, Any], kw: dict[str, Any], expected: dict[str, Any]
) -> None:
    """Native OpenCode V1/V2 tools and MCP provenance map accurately to ATIF canonical actions."""
    assert normalize_opencode_action(tool, args, **kw) == expected


_SUBAGENT_CASES: list[tuple[dict[str, Any], dict[str, Any] | None, str, str, str | None]] = [
    ({}, {"sessionID": "ses_sub_99"}, "", "", "ses_sub_99"),
    ({}, None, "seen ses_self_01 then ses_child_02", "ses_self_01", "ses_child_02"),
    (
        {},
        {"sessionID": "ses_self", "childSessionID": "ses_child_99"},
        "",
        "ses_self",
        "ses_child_99",
    ),
    ({"session_id": "ses_from_arg"}, None, "", "ses_self", "ses_from_arg"),
    ({"trajectory_id": "ses_self"}, None, "", "ses_self", None),
]


def test_webfetch_subagent_and_discovery_actions() -> None:
    """Covers web_fetch status bounds, subagent ID precedence/self-loop guard, and discovery."""
    for url, status, exp_st in (
        ("https://example.com/docs", 200, 200),
        ("https://example.com", 404, 404),
        ("https://example.com", 42, None),
    ):
        exp = {"url": url, **({"response_status": exp_st} if exp_st else {})}
        res = normalize_opencode_action("webfetch", {"url": url}, metadata={"status": status})
        assert res == {"type": "web_fetch", "web_fetch": exp}

    for extra, meta, out, excl, tid in _SUBAGENT_CASES:
        res = normalize_opencode_action(
            "subagent",
            {"agent": "explore", "prompt": "hi", **extra},
            metadata=meta,
            output_text=out,
            exclude_tid=excl,
        )
        exp = {"agent_name": "explore", "prompt": "hi", **({"trajectory_id": tid} if tid else {})}
        assert res == {"type": "subagent", "subagent": exp}

    for tool, args, query, rtype in (
        ("opencode_models", {"provider": "anthropic"}, "anthropic", "model"),
        ("opencode_list_mcp_resources", {"server": "gh"}, "gh", "mcp_resource"),
        ("opencode_read_mcp_resource", {"uri": "mcp://gh/1"}, "mcp://gh/1", "mcp_resource"),
    ):
        assert normalize_opencode_action(tool, args) == _act(
            "resource_discovery", query=query, types=[rtype]
        )


def test_file_write_patch_and_batch_actions() -> None:
    """Covers write/edit/patch file_write metadata fallbacks and recursive batch depth capping."""
    w = _fw("write", {"filePath": f"{_WS}/new.py", "content": "x = 1\n"})
    assert w["operation"] == "create" and w["path"] == f"{_WS}/new.py"

    fd_w = _fw(
        "write",
        {"filePath": "/r/x.py", "content": "x=2"},
        {"filediff": {"before": "x=1", "additions": 1, "deletions": 0}},
    )
    assert fd_w["operation"] == "edit" and fd_w["lines_added"] == 1

    ed = _fw("edit", {"path": f"{_WS}/app.py", "oldString": "a = 1", "newString": "a = 2"})
    assert ed["operation"] == "edit" and (ed["lines_added"], ed["lines_deleted"]) == (1, 1)
    assert "-a = 1" in ed["diff"] and "+a = 2" in ed["diff"]

    v2_f = {
        "file": "app.py",
        "patch": _NPM_DIFF,
        "status": "modified",
        "additions": 1,
        "deletions": 1,
    }
    v2_ed = _fw(
        "edit",
        {"filePath": "/repo/app.py", "oldString": "", "newString": "x = 1\n"},
        {"files": [v2_f]},
    )
    assert v2_ed["diff"] == _NPM_DIFF and v2_ed["operation"] == "edit"
    assert (v2_ed["lines_added"], v2_ed["lines_deleted"]) == (1, 1)

    hdr = _fw(
        "edit",
        {"path": "/w/a.py"},
        {
            "diff": "--- a/a.py\n+++ a/a.py\n",
            "files": [{"path": "a.py", "additions": 3, "deletions": 1}],
        },
    )
    assert (hdr["lines_added"], hdr["lines_deleted"]) == (3, 1)

    pt = _fw(
        "patch",
        {"patchText": "*** Begin Patch\n*** Add File: demo.py\n+print('ok')\n*** End Patch"},
    )
    assert pt["path"] == "demo.py" and pt["operation"] == "create"

    mfiles = [
        {"file": "a.py", "additions": 2, "deletions": 1},
        {"file": "b.py", "additions": 3, "deletions": 4},
    ]
    matched = _fw("patch", {"path": "/r/a.py"}, {"files": mfiles})
    assert (matched["lines_added"], matched["lines_deleted"]) == (2, 1)
    unmatched = _fw("multiedit", {"filePath": "/repo/other.py"}, {"files": mfiles})
    assert "lines_added" not in unmatched and "lines_deleted" not in unmatched
    assert normalize_opencode_action("patch", {}, metadata={"files": mfiles}) is None

    calls = [
        {"tool": "read", "parameters": {"filePath": "/repo/a.py"}},
        {"tool": "list", "parameters": {"path": "/repo"}},
        {"tool": "execute", "parameters": {"code": "1 + 1"}},
    ]
    batch = normalize_opencode_action("batch", {"tool_calls": calls})
    assert batch is not None and batch["type"] == "multi"
    assert [a["type"] for a in batch["multi"]["actions"]] == [
        "file_read",
        "file_list",
        "script_exec",
    ]

    nested: dict[str, Any] = {"tool": "list", "parameters": {"path": "/r"}}
    for _ in range(5):
        nested = {"tool": "batch", "parameters": {"tool_calls": [nested]}}
    leaf = normalize_opencode_action("batch", nested["parameters"])
    while leaf is not None and leaf["multi"]["actions"]:
        leaf = leaf["multi"]["actions"][0]
    assert leaf == {"type": "multi", "multi": {"actions": []}}


_DIFF_CASES = [
    (_NPM_DIFF, (1, 1)),
    ("diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n", (1, 1)),
    (
        "*** Begin Patch\n*** Add File: a.py\n+line1\n+line2\n"
        "*** Update File: b.py\n@@\n-old\n+new\n*** Delete File: c.py\n*** End Patch\n",
        (3, 1),
    ),
    (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,10 +1,10 @@\n-a1\n+a2\n"
        "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1,1 +1,1 @@\n-b1\n+b2\n",
        (2, 2),
    ),
    ("*** Delete File: old.py\n-line1\n-line2\n*** End Patch\n", (0, 2)),
    ("+keep\n--- old\n+++ new\n", (2, 1)),
]


@pytest.mark.parametrize(("diff_body", "expected"), _DIFF_CASES)
def test_count_diff_lines(diff_body: str, expected: tuple[int, int]) -> None:
    """Unified, git, headerless, truncated multi-file, and apply_patch diffs count accurately."""
    assert count_diff_lines(diff_body) == expected


def test_metrics_and_duration_normalization() -> None:
    """Covers inclusive/mixed tokens, cost=0.0, invalid fields, and non-finite/negative times."""
    toks = {"input": 100, "output": 50, "reasoning": 20, "cache": {"read": 300, "write": 40}}
    assert extract_opencode_metrics(
        toks, cost=0.015, duration_ms=1250.0, time_to_first_token_ms=180.0, retry_count=2
    ) == {
        "input_tokens": 440,
        "output_tokens": 70,
        "cache_read_tokens": 300,
        "cache_write_tokens": 40,
        "reasoning_tokens": 20,
        "cost_usd": 0.015,
        "cost_source": "reported",
        "duration_ms": 1250.0,
        "time_to_first_token_ms": 180.0,
        "retry_count": 2,
    }

    inc = {
        "total": 500,
        "input": 400,
        "output": 100,
        "reasoning": 20,
        "cache": {"read": 150, "write": 0},
    }
    m_inc = extract_opencode_metrics(inc)
    assert m_inc is not None and (m_inc["input_tokens"], m_inc["output_tokens"]) == (400, 100)

    m_zero = extract_opencode_metrics({"input": "bad", "output": 10}, cost=0.0)
    assert m_zero is not None and m_zero["cost_usd"] == 0.0
    assert "input_tokens" not in m_zero and m_zero["output_tokens"] == 10

    mix_t = {
        "input": 100,
        "output": 50,
        "cache": {"read": 30},
        "reasoning": 20,
        "total": 180,
    }
    mixed = extract_opencode_metrics(
        mix_t, duration_ms=float("inf"), time_to_first_token_ms=float("nan")
    )
    assert mixed is not None and (mixed["input_tokens"], mixed["output_tokens"]) == (130, 50)
    assert "duration_ms" not in mixed and "time_to_first_token_ms" not in mixed

    flat_cache = extract_opencode_metrics(
        {"input": 100, "output": 50, "cache": {}, "cache_read": 40}
    )
    assert flat_cache is not None and flat_cache["cache_read_tokens"] == 40
    assert flat_cache["input_tokens"] == 140

    huge_cost = extract_opencode_metrics({"input": 1, "output": 1}, cost=10**400)
    assert huge_cost is not None and "cost_usd" not in huge_cost
    huge_to = normalize_opencode_action("bash", {"command": "echo", "timeout": 10**400})
    assert huge_to is not None and "timeout_ms" not in huge_to["shell_command"]

    for start, end in (
        (0, 1761818400000),
        (-5, 1000),
        (float("nan"), 1000),
        (1000, float("inf")),
        (10**400, 10**400 + 1),
    ):
        assert duration_ms_from_epoch(start, end) is None
    assert duration_ms_from_iso("2025-10-30T10:00:05Z", "2025-10-30T10:00:01Z") is None


_TOOL_ERROR_CASES = [
    (
        _te("permission.rejected", "Blocked by permission rule: deny rm -rf"),
        "rejected",
        "policy",
        "2025-10-30T10:00:05Z",
    ),
    (_te("permission.rejected", "Permission denied: shell"), "rejected", "policy", ""),
    (_te("aborted", "The user declined this tool call"), "rejected", "user", ""),
    ("The user rejected permission for bash", "rejected", "user", ""),
    (_te("tool.execution", "ENOENT"), None, None, ""),
    (
        _te("aborted", "Permission request cancelled because the location shut down."),
        None,
        None,
        "",
    ),
    (_te("permission.timeout", "timed out"), "timeout", "user", ""),
    (_te("permission.rejected", "Permission denied: runtime/output.ts"), "rejected", "policy", ""),
    (_te("error", "Permission prompt timed out waiting for user"), "timeout", "user", ""),
    ("Timeout checking file permissions on /mnt/nfs", None, None, ""),
    ("open /etc/shadow: permission denied: EACCES", None, None, ""),
    ({"message": "Permission denied: /etc/shadow"}, None, None, ""),
    ({"code": "ETIMEDOUT", "message": "permission timeout"}, None, None, ""),
]


@pytest.mark.parametrize(("raw", "decision", "authority", "dt"), _TOOL_ERROR_CASES)
def test_tool_error_and_approval_classification(
    raw: Any, decision: str | None, authority: str | None, dt: str
) -> None:
    """Classifies policy/user rejections, timeouts, shutdown cancels, and OS/tool failures."""
    errored, err, appr = classify_tool_error(raw, decision_time=dt)
    msg = raw if isinstance(raw, str) else raw["message"]
    code = None if isinstance(raw, str) else (raw.get("type") or raw.get("code"))
    exp_err = {"message": msg, **({"code": code} if code else {})}
    exp_appr = (
        None
        if decision is None
        else {
            "decision": decision,
            "authority": authority,
            "reason": msg,
            **({"decision_time": dt} if dt else {}),
        }
    )
    assert (errored, err, appr) == (True, exp_err, exp_appr)


def test_aborts_error_info_exit_codes_and_environment() -> None:
    """Covers abort specificity, error normalization, exit codes, and vcs.root_dir trimming."""
    for msg, expected in (
        ("Connection aborted by peer", False),
        ("EINTR: interrupted system call", False),
        ("Connection interrupted by remote host", False),
        ("The task aborted with exit code 1", False),
        ("Operation aborted by user", True),
        ("The user cancelled the request", True),
    ):
        assert is_aborted_error(msg) is expected

    assert normalize_error_info(True) is None
    assert normalize_error_info({"code": "E_RATE", "message": "slow down"}) == {
        "code": "E_RATE",
        "message": "slow down",
    }
    assert extract_exit_code({"code": 200}) is None
    assert extract_exit_code({"metadata": {"exit": 7}}) == 7
    assert build_environment("/w", vcs={"system": "git", "root_dir": "   "}) == {
        "cwd": "/w",
        "vcs": {"system": "git"},
    }


_FILE_PART_CASES: list[tuple[dict[str, Any], str, str, str, str]] = [
    ({"url": "data:image/png;base64,iVBORw0KGgo="}, "image", "", "image/png", ""),
    (
        {"data": "iVBOR", "mime": "image/png", "name": "a.png"},
        "image",
        "data:image/png;base64,iVBOR",
        "image/png",
        "a.png",
    ),
    (
        {"data": "YWJj"},
        "document",
        "data:application/octet-stream;base64,YWJj",
        "application/octet-stream",
        "",
    ),
    (
        {"source": {"uri": "file:///d.pdf"}, "mime": "application/pdf", "filename": "d.pdf"},
        "document",
        "",
        "application/pdf",
        "d.pdf",
    ),
    ({"data": "DATA:image/png;base64,AAA"}, "image", "", "image/png", ""),
]


def test_file_parts_and_tool_output_parts() -> None:
    """Covers data/DATA URIs, MIME defaults, source.uri PDFs, and mixed tool output attachments."""
    for raw, kind, uri, mime, fname in _FILE_PART_CASES:
        exp_uri = uri or raw.get("url") or raw.get("data") or raw["source"]["uri"]
        src = {"uri": exp_uri, "media_type": mime, **({"filename": fname} if fname else {})}
        assert convert_opencode_file_part(raw) == {"type": kind, "source": src}

    payload = {
        "content": [
            {"type": "text", "text": "ok"},
            {"type": "file", "url": "data:image/png;base64,AA=="},
        ],
        "attachments": [{"data": "QQ==", "mime": "text/plain", "name": "n.txt"}],
    }
    parts, text = extract_tool_output_parts(payload)
    assert text == "ok" and [p["type"] for p in parts] == ["text", "image", "document"]
