"""Antigravity (`agy`) CLI wake adapter."""

from __future__ import annotations

import json
import re
from typing import Any

from local_artifacts.bridge.adapters.base import (
    BaseWakeAdapter,
    is_project_allowed,
    resolve_allowed_cwd,
)
from local_artifacts.core.config import BridgePolicy
from local_artifacts.core.constants import Harness, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import DeliveryDispatchFrame

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{4,128}$")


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


class AntigravityWakeAdapter(BaseWakeAdapter):
    """Wakes Antigravity conversations via `agy --conversation <id> -p <prompt>`."""

    harness = Harness.ANTIGRAVITY
    allow_batch_shim_with_query_file = False

    async def wake(
        self,
        frame: DeliveryDispatchFrame,
        prompt_text: str,
        policy: BridgePolicy,
        *,
        timeout_sec: int,
    ) -> WakeResult:
        binary = self.probe_binary()
        if not binary:
            return WakeResult(
                outcome=WakeOutcome.REJECTED,
                retryable=True,
                diagnostic_code="binary_not_found",
                harness_version=self._version_str,
                message="Antigravity CLI binary not found",
            )

        shim_err = self._reject_batch_shim(binary)
        if shim_err is not None:
            return shim_err

        session_id, id_err = self._validate_arg(frame.target.session_id, field_name="session_id")
        if id_err is not None:
            return id_err

        argv = [binary, "--conversation", session_id, "-p", prompt_text]
        try:
            result = await self._exec(argv, timeout_sec=timeout_sec)
        except FileNotFoundError:
            return WakeResult(
                outcome=WakeOutcome.REJECTED,
                retryable=True,
                diagnostic_code="binary_not_found",
                harness_version=self._version_str,
                message="Antigravity CLI executable disappeared",
            )

        if result.timed_out:
            return WakeResult(
                outcome=WakeOutcome.UNKNOWN,
                retryable=False,
                diagnostic_code="timeout",
                harness_version=self._version_str,
                message=f"Antigravity wake timed out after {timeout_sec}s",
            )

        if result.returncode == 0:
            return WakeResult(
                outcome=WakeOutcome.ACCEPTED,
                accepted=True,
                diagnostic_code="ok",
                harness_version=self._version_str,
            )

        fallback = frame.target.fallback_target or {}
        on_closed = str(fallback.get("on_closed", "notify_only"))
        if on_closed == "project_fallback" and policy.allow_project_fallback:
            project_id, proj_err = self._validate_arg(
                str(fallback.get("project_id", "")).strip(),
                field_name="project_id",
            )
            if proj_err is not None:
                return proj_err
            fb_cwd = str(fallback.get("cwd", "")).strip()
            if not is_project_allowed(project_id, policy):
                return WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=False,
                    diagnostic_code="project_not_allowed",
                    harness_version=self._version_str,
                    message="Antigravity project_fallback rejected by local policy",
                )
            resolved_fb_cwd: str | None = None
            if fb_cwd or policy.allowed_cwds:
                resolved_fb_cwd = resolve_allowed_cwd(fb_cwd, policy)
                if resolved_fb_cwd is None:
                    return WakeResult(
                        outcome=WakeOutcome.REJECTED,
                        retryable=False,
                        diagnostic_code="cwd_not_allowed",
                        harness_version=self._version_str,
                        message="Antigravity fallback cwd rejected by local policy",
                    )

            fb_argv = [binary, "--project", project_id, "-p", prompt_text]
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

            if fb_result.returncode == 0:
                new_cid = self._validate_resolved_session_id(
                    _extract_structured_conversation_id(fb_result.stderr)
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
                message=(fb_result.stderr or fb_result.stdout or "")[:300],
            )

        return WakeResult(
            outcome=WakeOutcome.REJECTED,
            retryable=False,
            diagnostic_code="exit_nonzero",
            harness_version=self._version_str,
            message=(result.stderr or result.stdout or "")[:300],
        )
