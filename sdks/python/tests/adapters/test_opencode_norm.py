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

from atif.adapters.opencode.actions import count_diff_lines, normalize_opencode_action
from atif.adapters.opencode.norm import (
    classify_tool_error,
    convert_opencode_file_part,
    extract_exit_code,
    extract_opencode_metrics,
)


def test_canonical_action_mappings() -> None:
    """Native OpenCode V1/V2 tools and MCP tools map accurately to ATIF canonical actions."""
    # bash / shell
    c_shell = normalize_opencode_action(
        "bash", {"command": "pytest -q", "workdir": "/workspace", "timeout": 5000}, exit_code=0
    )
    assert c_shell == {
        "type": "shell_command",
        "shell_command": {
            "command": "pytest -q",
            "cwd": "/workspace",
            "exit_code": 0,
            "timeout_sec": 5.0,
        },
    }

    # read (V1 camelCase filePath + offset/limit -> line_start/line_end)
    c_read = normalize_opencode_action(
        "read", {"filePath": "/workspace/src/main.py", "offset": 10, "limit": 20}
    )
    assert c_read == {
        "type": "file_read",
        "file_read": {
            "scope": "workspace",
            "path": "/workspace/src/main.py",
            "line_start": 10,
            "line_end": 29,
        },
    }

    # write -> operation="create"
    c_write = normalize_opencode_action(
        "write", {"filePath": "/workspace/new.py", "content": "x = 1\n"}
    )
    assert c_write is not None
    assert c_write["type"] == "file_write"
    assert c_write["file_write"]["operation"] == "create"
    assert c_write["file_write"]["path"] == "/workspace/new.py"

    # edit (oldString / newString -> unified diff + line counts)
    c_edit = normalize_opencode_action(
        "edit",
        {"path": "/workspace/app.py", "oldString": "a = 1", "newString": "a = 2"},
    )
    assert c_edit is not None
    assert c_edit["type"] == "file_write"
    assert c_edit["file_write"]["operation"] == "edit"
    assert c_edit["file_write"]["lines_added"] == 1
    assert c_edit["file_write"]["lines_deleted"] == 1
    assert "-a = 1" in c_edit["file_write"]["diff"]
    assert "+a = 2" in c_edit["file_write"]["diff"]

    # patch (V2 patchText using Codex patch grammar)
    patch_text = "*** Begin Patch\n*** Add File: demo.py\n+print('ok')\n*** End Patch"
    c_patch = normalize_opencode_action("patch", {"patchText": patch_text})
    assert c_patch is not None
    assert c_patch["type"] == "file_write"
    assert c_patch["file_write"]["path"] == "demo.py"
    assert c_patch["file_write"]["operation"] == "create"

    # grep with include ext glob
    c_grep = normalize_opencode_action(
        "grep", {"pattern": "TODO", "path": "/workspace/src", "include": "*.py"}
    )
    assert c_grep == {
        "type": "file_search",
        "file_search": {
            "scope": "workspace",
            "query": "TODO",
            "directory": "/workspace/src",
            "file_extensions": [".py"],
        },
    }

    # glob & V1 list
    c_glob = normalize_opencode_action("glob", {"pattern": "**/*.ts", "path": "/workspace"})
    assert c_glob == {
        "type": "file_list",
        "file_list": {"scope": "workspace", "directory": "/workspace", "glob_pattern": "**/*.ts"},
    }
    c_list = normalize_opencode_action("list", {"path": "/workspace/src"})
    assert c_list == {
        "type": "file_list",
        "file_list": {"scope": "workspace", "directory": "/workspace/src"},
    }

    # webfetch & websearch
    c_fetch = normalize_opencode_action(
        "webfetch", {"url": "https://example.com/docs"}, metadata={"status": 200}
    )
    assert c_fetch == {
        "type": "web_fetch",
        "web_fetch": {"url": "https://example.com/docs", "response_status": 200},
    }
    c_search = normalize_opencode_action("websearch", {"query": "ATIF v2.0 spec"})
    assert c_search == {"type": "search", "search": {"query": "ATIF v2.0 spec", "source": "web"}}

    # subagent (V2) & task (V1)
    c_sub = normalize_opencode_action(
        "subagent",
        {"agent": "explore", "prompt": "Find routes"},
        metadata={"sessionID": "ses_sub_99"},
    )
    assert c_sub == {
        "type": "subagent",
        "subagent": {
            "trajectory_id": "ses_sub_99",
            "agent_name": "explore",
            "prompt": "Find routes",
        },
    }
    c_task = normalize_opencode_action(
        "task",
        {"subagent_type": "general", "prompt": "Audit auth"},
        metadata={"sessionId": "ses_sub_v1"},
    )
    assert c_task == {
        "type": "subagent",
        "subagent": {
            "trajectory_id": "ses_sub_v1",
            "agent_name": "general",
            "prompt": "Audit auth",
        },
    }

    # question -> elicitation
    c_q = normalize_opencode_action(
        "question",
        {
            "questions": [
                {
                    "question": "Which database?",
                    "options": [{"label": "SQLite"}, {"label": "Postgres"}],
                }
            ]
        },
    )
    assert c_q == {
        "type": "elicitation",
        "elicitation": {"question": "Which database?", "choices": ["SQLite", "Postgres"]},
    }

    # skill -> skill_activate
    c_skill = normalize_opencode_action("skill", {"id": "code-review"})
    assert c_skill == {"type": "skill_activate", "skill_activate": {"skill_name": "code-review"}}

    # execute (V2 Code Mode) -> script_exec
    c_exec = normalize_opencode_action("execute", {"code": "console.log(1)"}, exit_code=0)
    assert c_exec == {
        "type": "script_exec",
        "script_exec": {"language": "typescript", "source": "console.log(1)", "exit_code": 0},
    }

    # MCP tools: prefix form & metadata form
    c_mcp1 = normalize_opencode_action("mcp__postgres__query", {"sql": "SELECT 1"})
    assert c_mcp1 is not None
    assert c_mcp1["mcp"] == {"server_name": "postgres", "tool_name": "query"}

    c_mcp2 = normalize_opencode_action(
        "github_get_issue",
        {"issue_number": 7},
        metadata={"mcp": {"server": "github", "tool": "get_issue"}},
    )
    assert c_mcp2 == {
        "type": "mcp_tool",
        "mcp": {"server_name": "github", "tool_name": "get_issue"},
    }


def test_metrics_and_approval_classification() -> None:
    """Inclusive token metrics and user/policy permission rejections normalize accurately."""
    m = extract_opencode_metrics(
        {"input": 100, "output": 50, "reasoning": 20, "cache": {"read": 300, "write": 40}},
        cost=0.015,
        duration_ms=1250.0,
        time_to_first_token_ms=180.0,
        retry_count=2,
    )
    assert m == {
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

    # Already-inclusive legacy total safeguard
    m_inc = extract_opencode_metrics(
        {
            "total": 500,
            "input": 400,
            "output": 100,
            "reasoning": 20,
            "cache": {"read": 150, "write": 0},
        }
    )
    assert m_inc is not None
    assert m_inc["input_tokens"] == 400
    assert m_inc["output_tokens"] == 100

    # Policy permission denial
    errored, err, appr = classify_tool_error(
        {"type": "permission.rejected", "message": "Blocked by permission rule: deny rm -rf"},
        decision_time="2025-10-30T10:00:05Z",
    )
    assert errored is True
    assert err == {
        "code": "permission.rejected",
        "message": "Blocked by permission rule: deny rm -rf",
    }
    assert appr == {
        "decision": "rejected",
        "authority": "policy",
        "reason": "Blocked by permission rule: deny rm -rf",
        "decision_time": "2025-10-30T10:00:05Z",
    }

    # Real OpenCode v2 Permission.BlockedError format (`Permission denied: <action>`)
    errored_real, err_real, appr_real = classify_tool_error(
        {"type": "permission.rejected", "message": "Permission denied: shell"}
    )
    assert errored_real is True
    assert err_real == {"code": "permission.rejected", "message": "Permission denied: shell"}
    assert appr_real == {
        "decision": "rejected",
        "authority": "policy",
        "reason": "Permission denied: shell",
    }

    # V2 aborted user decline
    errored2, err2, appr2 = classify_tool_error(
        {"type": "aborted", "message": "The user declined this tool call"}
    )
    assert errored2 is True
    assert err2 is not None and err2["code"] == "aborted"
    assert appr2 is not None and appr2["decision"] == "rejected" and appr2["authority"] == "user"

    # V1 string denial vs ordinary tool failure
    _, _, appr_v1 = classify_tool_error("The user rejected permission for bash")
    assert appr_v1 is not None and appr_v1["decision"] == "rejected"

    _, err_plain, appr_plain = classify_tool_error({"type": "tool.execution", "message": "ENOENT"})
    assert err_plain == {"code": "tool.execution", "message": "ENOENT"}
    assert appr_plain is None


def test_norm_edge_cases_and_permissions() -> None:
    """Covers web_fetch bounds, edit metadata.files, diff headers, batch, mcp, cost=0.0, perms."""
    # web_fetch.response_status enforces 100..599.
    wf_bad = normalize_opencode_action(
        "webfetch", {"url": "https://example.com"}, metadata={"status": 42}
    )
    assert wf_bad is not None and "response_status" not in wf_bad["web_fetch"]
    wf_ok = normalize_opencode_action(
        "webfetch", {"url": "https://example.com"}, metadata={"status": 404}
    )
    assert wf_ok is not None and wf_ok["web_fetch"]["response_status"] == 404

    # Generic metadata.code is NOT treated as a process exit code.
    assert extract_exit_code({"code": 200}) is None
    assert extract_exit_code({"metadata": {"exit": 7}}) == 7

    # Diff header counting ignores Index:/===/diff --git/---/+++.
    npm_diff = (
        "Index: app.py\n===================================================================\n"
        "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n-old\n+new\n ctx\n"
    )
    assert count_diff_lines(npm_diff) == (1, 1)
    git_diff = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n"
    assert count_diff_lines(git_diff) == (1, 1)

    # Real V2 edit metadata.files + empty oldString create/edit handling.
    v2_edit = normalize_opencode_action(
        "edit",
        {"filePath": "/repo/app.py", "oldString": "", "newString": "x = 1\n"},
        metadata={
            "files": [
                {
                    "file": "app.py",
                    "patch": npm_diff,
                    "status": "modified",
                    "additions": 1,
                    "deletions": 1,
                }
            ]
        },
    )
    assert v2_edit is not None
    fw = v2_edit["file_write"]
    assert fw["diff"] == npm_diff
    assert fw["lines_added"] == 1 and fw["lines_deleted"] == 1
    assert fw["operation"] == "edit"

    # Early-return tools (list/execute) still attach orthogonal MCP provenance + mcpApp.
    list_mcp = normalize_opencode_action(
        "list", {"path": "/repo"}, metadata={"mcpApp": {"server": "fs-server"}}
    )
    assert list_mcp is not None and list_mcp["type"] == "file_list"
    assert list_mcp["mcp"] == {"server_name": "fs-server", "tool_name": "list"}

    exec_mcp = normalize_opencode_action(
        "execute",
        {"code": "console.log(1)"},
        metadata={"mcp": {"server": "sandbox", "tool": "run_ts"}},
    )
    assert exec_mcp is not None and exec_mcp["type"] == "script_exec"
    assert exec_mcp["mcp"] == {"server_name": "sandbox", "tool_name": "run_ts"}

    # Recursive batch normalization.
    batch = normalize_opencode_action(
        "batch",
        {
            "tool_calls": [
                {"tool": "read", "parameters": {"filePath": "/repo/a.py"}},
                {"tool": "list", "parameters": {"path": "/repo"}},
                {"tool": "execute", "parameters": {"code": "1 + 1"}},
            ]
        },
    )
    assert batch is not None and batch["type"] == "multi"
    assert [a["type"] for a in batch["multi"]["actions"]] == [
        "file_read",
        "file_list",
        "script_exec",
    ]

    # Explicit cost=0.0 preserved; invalid token string omitted rather than coerced to 0.
    m = extract_opencode_metrics({"input": "bad", "output": 10}, cost=0.0)
    assert m is not None and m["cost_usd"] == 0.0 and "input_tokens" not in m
    assert m["output_tokens"] == 10

    # Permission.CancelledError shutdown is system cancel (no approval); timeout mapped.
    _, _, cancel_app = classify_tool_error(
        {
            "type": "aborted",
            "message": "Permission request cancelled because the location shut down.",
        }
    )
    assert cancel_app is None
    _, _, timeout_app = classify_tool_error({"type": "permission.timeout", "message": "timed out"})
    assert timeout_app is not None and timeout_app["decision"] == "timeout"

    # Subagent self-reference guard.
    sub = normalize_opencode_action(
        "subagent",
        {"agent": "explore", "prompt": "check"},
        output_text="seen ses_self_01 then ses_child_02",
        exclude_tid="ses_self_01",
    )
    assert sub is not None and sub["subagent"]["trajectory_id"] == "ses_child_02"

    # data: URI MIME sniffing when explicit mime absent.
    img = convert_opencode_file_part({"url": "data:image/png;base64,iVBORw0KGgo="})
    assert img is not None and img["type"] == "image"
    assert img["source"]["media_type"] == "image/png"
