"""Antigravity (`agy`) CLI wake adapter."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from local_artifacts.bridge.adapters.base import (
    BaseWakeAdapter,
    SubprocessRunner,
    is_project_allowed,
    resolve_allowed_cwd,
)
from local_artifacts.bridge.discovery import BinaryDiscovery
from local_artifacts.core.config import BridgePolicy
from local_artifacts.core.constants import Harness, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import DeliveryDispatchFrame

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{4,128}$")
_CONVERSATION_NOT_FOUND_RE = re.compile(
    r'warning:\s*conversation\s+"[^"]+"\s+not\s+found',
    re.IGNORECASE,
)


def _detect_antigravity_session_store(
    session_id: str,
    *,
    home: Path | None = None,
) -> Literal["cli", "app", "unknown"]:
    """Classify whether ``session_id`` lives in the ``agy`` CLI store or Desktop App store."""
    clean = (session_id or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean:
        return "unknown"
    base = home if home is not None else Path.home()
    cli_dir = base / ".gemini" / "antigravity-cli" / "conversations"
    if (cli_dir / f"{clean}.db").is_file() or (cli_dir / f"{clean}.pbtxt").is_file():
        return "cli"
    app_dir = base / ".gemini" / "antigravity" / "conversations"
    if (app_dir / f"{clean}.db").is_file() or (app_dir / f"{clean}.pbtxt").is_file():
        return "app"
    return "unknown"


def _parse_agy_json_envelope(stdout: str) -> dict[str, Any] | None:
    """Parse structured JSON envelope emitted by ``agy --output-format json`` on stdout."""
    text = (stdout or "").strip()
    if not text:
        return None
    if text.startswith("{") and text.endswith("}"):
        try:
            obj: Any = json.loads(text)
            if isinstance(obj, dict) and (
                "status" in obj or "conversation_id" in obj or "response" in obj
            ):
                return obj
        except json.JSONDecodeError:
            pass
    for raw_line in reversed(text.splitlines()):
        line = raw_line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and (
            "status" in obj or "conversation_id" in obj or "response" in obj
        ):
            return obj
    return None


def _extract_structured_conversation_id(stderr: str) -> str | None:
    """Extract a newly created conversation ID only from structured CLI stderr JSON lines."""
    for raw_line in stderr.splitlines():
        line = raw_line.strip()
        if not line.startswith("{") or not line.endswith("}"):
            continue
        try:
            obj: Any = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            cid = obj.get("conversation_id")
            if isinstance(cid, str) and _SAFE_SESSION_ID_RE.match(cid.strip()):
                return cid.strip()
    return None


def _extract_envelope_conversation_id(envelope: dict[str, Any] | None) -> str | None:
    if not isinstance(envelope, dict):
        return None
    cid = envelope.get("conversation_id")
    if isinstance(cid, str) and _SAFE_SESSION_ID_RE.match(cid.strip()):
        return cid.strip()
    return None


def _has_conversation_not_found_warning(stderr: str, session_id: str) -> bool:
    if not stderr:
        return False
    target = f'conversation "{session_id}" not found'.lower()
    low = stderr.lower()
    return target in low or bool(_CONVERSATION_NOT_FOUND_RE.search(stderr))


def _read_envelope_status_error(stdout: str) -> tuple[dict[str, Any] | None, str, str]:
    envelope = _parse_agy_json_envelope(stdout)
    if not envelope:
        return None, "", ""
    status = str(envelope.get("status") or "").strip().upper()
    err = str(envelope.get("error") or "").strip()
    return envelope, status, err


def _envelope_succeeded(envelope: dict[str, Any] | None, status: str) -> bool:
    return envelope is None or not status or status == "SUCCESS"


def _format_failure_diag(envelope_err: str, stderr: str, stdout: str, status: str) -> str:
    for candidate in (envelope_err, stderr, stdout):
        if candidate:
            return candidate
    if status and status != "SUCCESS":
        return f"agy status={status}"
    return ""


class AntigravityWakeAdapter(BaseWakeAdapter):
    """Wakes Antigravity CLI conversations directly and queues Desktop App chats for hook pickup."""

    harness = Harness.ANTIGRAVITY
    allow_batch_shim_with_query_file = False

    def __init__(
        self,
        discovery: BinaryDiscovery | None = None,
        *,
        subprocess_runner: SubprocessRunner | None = None,
        version_str: str = "",
        session_store_probe: Callable[[str], str] | None = None,
    ) -> None:
        super().__init__(
            discovery,
            subprocess_runner=subprocess_runner,
            version_str=version_str,
        )
        self._session_store_probe: Callable[[str], str] = (
            session_store_probe or _detect_antigravity_session_store
        )

    def _validate_wake_inputs(
        self,
        frame: DeliveryDispatchFrame,
    ) -> tuple[str, str, WakeResult | None]:
        binary = self.probe_binary()
        if not binary:
            return (
                "",
                "",
                WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=True,
                    diagnostic_code="binary_not_found",
                    harness_version=self._version_str,
                    message="Antigravity CLI binary not found",
                ),
            )

        shim_err = self._reject_batch_shim(binary)
        if shim_err is not None:
            return "", "", shim_err

        session_id, id_err = self._validate_arg(frame.target.session_id, field_name="session_id")
        if id_err is not None:
            return "", "", id_err

        return binary, session_id, None

    async def _run_primary_resume(
        self,
        binary: str,
        session_id: str,
        prompt_text: str,
        timeout_sec: int,
    ) -> tuple[WakeResult | None, bool, str]:
        argv = [binary, "--conversation", session_id, "-p", prompt_text, "--output-format", "json"]
        try:
            result = await self._exec(argv, timeout_sec=timeout_sec)
        except FileNotFoundError:
            return (
                WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=True,
                    diagnostic_code="binary_not_found",
                    harness_version=self._version_str,
                    message="Antigravity CLI executable disappeared",
                ),
                False,
                "",
            )

        if result.timed_out:
            return (
                WakeResult(
                    outcome=WakeOutcome.UNKNOWN,
                    retryable=False,
                    diagnostic_code="timeout",
                    harness_version=self._version_str,
                    message=f"Antigravity wake timed out after {timeout_sec}s",
                ),
                False,
                "",
            )

        envelope, envelope_status, envelope_err = _read_envelope_status_error(result.stdout)
        not_found_warning = _has_conversation_not_found_warning(result.stderr, session_id)
        trajectory_missing = "trajectory not found" in f"{result.stderr}\n{envelope_err}".lower()
        is_missing = trajectory_missing or not_found_warning

        if (
            result.returncode == 0
            and not is_missing
            and _envelope_succeeded(envelope, envelope_status)
        ):
            return (
                WakeResult(
                    outcome=WakeOutcome.ACCEPTED,
                    accepted=True,
                    diagnostic_code="ok",
                    harness_version=self._version_str,
                ),
                False,
                "",
            )

        diag_msg = _format_failure_diag(
            envelope_err, result.stderr, result.stdout, envelope_status
        )
        return None, is_missing, diag_msg

    def _validate_fallback_policy(
        self,
        fallback: dict[str, Any],
        policy: BridgePolicy,
    ) -> tuple[str, str | None, WakeResult | None]:
        project_id, proj_err = self._validate_arg(
            str(fallback.get("project_id", "")).strip(),
            field_name="project_id",
        )
        if proj_err is not None:
            return "", None, proj_err

        if not is_project_allowed(project_id, policy):
            return (
                "",
                None,
                WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=False,
                    diagnostic_code="project_not_allowed",
                    harness_version=self._version_str,
                    message="Antigravity project_fallback rejected by local policy",
                ),
            )

        fb_cwd = str(fallback.get("cwd", "")).strip()
        resolved_fb_cwd: str | None = None
        if fb_cwd or policy.allowed_cwds:
            resolved_fb_cwd = resolve_allowed_cwd(fb_cwd, policy)
            if resolved_fb_cwd is None:
                return (
                    "",
                    None,
                    WakeResult(
                        outcome=WakeOutcome.REJECTED,
                        retryable=False,
                        diagnostic_code="cwd_not_allowed",
                        harness_version=self._version_str,
                        message="Antigravity fallback cwd rejected by local policy",
                    ),
                )

        return project_id, resolved_fb_cwd, None

    async def _run_project_fallback(
        self,
        binary: str,
        prompt_text: str,
        fallback: dict[str, Any],
        policy: BridgePolicy,
        timeout_sec: int,
    ) -> WakeResult:
        project_id, resolved_fb_cwd, policy_err = self._validate_fallback_policy(fallback, policy)
        if policy_err is not None:
            return policy_err

        fb_argv = [binary, "--project", project_id, "-p", prompt_text, "--output-format", "json"]
        try:
            fb_result = await self._exec(
                fb_argv,
                cwd=resolved_fb_cwd,
                timeout_sec=timeout_sec,
            )
        except FileNotFoundError:
            return WakeResult(
                outcome=WakeOutcome.REJECTED,
                retryable=True,
                diagnostic_code="binary_not_found",
                harness_version=self._version_str,
                message="Antigravity CLI executable disappeared during fallback",
            )

        if fb_result.timed_out:
            return WakeResult(
                outcome=WakeOutcome.UNKNOWN,
                retryable=False,
                diagnostic_code="timeout",
                harness_version=self._version_str,
                message=f"Antigravity project fallback timed out after {timeout_sec}s",
            )

        fb_envelope, fb_status, fb_err = _read_envelope_status_error(fb_result.stdout)
        if fb_result.returncode == 0 and _envelope_succeeded(fb_envelope, fb_status):
            new_cid = self._validate_resolved_session_id(
                _extract_envelope_conversation_id(fb_envelope)
                or _extract_structured_conversation_id(fb_result.stderr)
            )
            return WakeResult(
                outcome=WakeOutcome.ACCEPTED,
                accepted=True,
                resolved_session_id=new_cid,
                diagnostic_code="project_fallback_ok",
                harness_version=self._version_str,
            )

        return WakeResult(
            outcome=WakeOutcome.REJECTED,
            retryable=False,
            diagnostic_code="fallback_failed",
            harness_version=self._version_str,
            message=_format_failure_diag(fb_err, fb_result.stderr, fb_result.stdout, "")[:300],
        )

    async def wake(
        self,
        frame: DeliveryDispatchFrame,
        prompt_text: str,
        policy: BridgePolicy,
        *,
        timeout_sec: int,
    ) -> WakeResult:
        binary, session_id, input_err = self._validate_wake_inputs(frame)
        if input_err is not None:
            return input_err

        fallback = frame.target.fallback_target or {}
        on_closed = str(fallback.get("on_closed", "notify_only"))
        allow_proj_fb = on_closed == "project_fallback" and policy.allow_project_fallback

        # Desktop App conversations live in ~/.gemini/antigravity/conversations/, which `agy` CLI
        # cannot directly resume. Queue them in local session_inbox for PreInvocation hook pickup.
        store = self._session_store_probe(session_id)
        if store == "app" and not allow_proj_fb:
            return WakeResult(
                outcome=WakeOutcome.QUEUED,
                accepted=True,
                diagnostic_code="queued_for_hook_pickup",
                harness_version=self._version_str,
                message="Queued in local session inbox for Antigravity Desktop hook pickup",
            )

        primary_result, is_missing, diag_msg = await self._run_primary_resume(
            binary,
            session_id,
            prompt_text,
            timeout_sec,
        )
        if primary_result is not None:
            return primary_result

        if allow_proj_fb:
            return await self._run_project_fallback(
                binary,
                prompt_text,
                fallback,
                policy,
                timeout_sec,
            )

        if on_closed == "notify_only" and is_missing:
            return WakeResult(
                outcome=WakeOutcome.QUEUED,
                accepted=True,
                diagnostic_code="queued_for_hook_pickup",
                harness_version=self._version_str,
                message="Queued in local session inbox after conversation was not found in agy CLI",
            )

        return WakeResult(
            outcome=WakeOutcome.REJECTED,
            retryable=False,
            diagnostic_code="exit_nonzero",
            harness_version=self._version_str,
            message=diag_msg[:300],
        )
