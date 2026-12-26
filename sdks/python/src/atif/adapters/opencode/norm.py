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


"""Metrics, stop-reason, error/approval, media-part, and metadata normalization for OpenCode."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, TypeGuard

from atif.adapters._common._helpers import first_present, safe_optional_int
from atif.adapters._common.normalize import (
    data_uri_mime,
    normalize_token_metrics,
    parse_non_negative_float,
)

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
_VCS_SYSTEMS = frozenset({"git", "jj", "hg", "perforce", "other"})
_OUTCOME_MAP = {
    "succeeded": "completed",
    "failed": "failed",
    "interrupted": "cancelled",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "aborted": "cancelled",
}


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


def build_model_meta(
    model_id: str, provider_id: str = "", variant: str = "", *, clear_parameters: bool = False
) -> dict[str, Any]:
    meta: dict[str, Any] = {"name": model_id}
    if provider_id:
        meta["provider"] = provider_id
    if variant:
        meta["parameters"] = {"variant": variant}
    elif clear_parameters:
        meta["parameters"] = {}
    return meta


def extract_model_tuple(raw: Any) -> tuple[str, str, str]:
    if not isinstance(raw, Mapping):
        return "", "", ""
    return (
        str(first_present(raw, "id", "modelID", "model_id", "name") or "").strip(),
        str(first_present(raw, "providerID", "provider_id", "provider") or "").strip(),
        str(raw.get("variant") or "").strip(),
    )


def build_environment(
    cwd: str, *, vcs: Mapping[str, Any] | None = None, root_dir: str = ""
) -> dict[str, Any] | None:
    env: dict[str, Any] = {"cwd": cwd} if cwd else {}
    vcs_info: dict[str, Any] = {}
    if isinstance(vcs, Mapping):
        if sys_name := str(vcs.get("system") or "").strip().lower():
            vcs_info["system"] = sys_name if sys_name in _VCS_SYSTEMS else "other"
        if vcs.get("root_dir"):
            vcs_info["root_dir"] = str(vcs["root_dir"]).strip()
    if root_dir and vcs_info and "root_dir" not in vcs_info:
        vcs_info["root_dir"] = root_dir
    if vcs_info:
        env["vcs"] = vcs_info
    return env or None


def map_outcome_status(outcome: Any) -> str | None:
    return _OUTCOME_MAP.get(str(outcome or "").strip().lower())


def terminal_status_for_error(raw_error: Any) -> str:
    if is_aborted_error(raw_error):
        return "cancelled"
    return "context_limit" if is_context_overflow_error(raw_error) else "failed"


__all__ = [
    "build_environment",
    "build_model_meta",
    "classify_tool_error",
    "convert_opencode_file_part",
    "extract_exit_code",
    "extract_model_tuple",
    "extract_opencode_metrics",
    "extract_tool_output_parts",
    "is_aborted_error",
    "is_context_overflow_error",
    "map_outcome_status",
    "normalize_error_info",
    "normalize_stop_reason",
    "terminal_status_for_error",
    "unwrap_tool_metadata",
]
