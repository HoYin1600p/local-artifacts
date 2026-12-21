"""Codex CLI wake adapter (`codex queue --thread ... --resume`)."""

from __future__ import annotations

import re

from local_artifacts.bridge.adapters.base import BaseWakeAdapter, resolve_allowed_cwd
from local_artifacts.core.config import BridgePolicy
from local_artifacts.core.constants import Harness, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import DeliveryDispatchFrame

_RESUME_WARNING_RE = re.compile(
    r"(?:"
    r"daemon\s+(?:is\s+)?unavailable|"
    r"failed\s+to\s+resume|"
    r"could\s+not\s+resume|"
    r"unable\s+to\s+resume|"
    r"resume\s+warning|"
    r"app[-\s]?server\s+(?:is\s+)?unavailable|"
    r"not\s+currently\s+running|"
    r"queued\s+for\s+later|"
    r"will\s+resume\s+when|"
    r"warning:.*resume"
    r")",
    re.IGNORECASE,
)


def _has_resume_warning(stderr: str) -> bool:
    return bool(stderr and _RESUME_WARNING_RE.search(stderr))


class CodexWakeAdapter(BaseWakeAdapter):
    """Wakes Codex threads via `codex queue --thread <id> --message <prompt> --resume`."""

    harness = Harness.CODEX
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
                message="Codex CLI binary not found",
            )

        shim_err = self._reject_batch_shim(binary)
        if shim_err is not None:
            return shim_err

        session_id, sid_err = self._validate_arg(frame.target.session_id, field_name="session_id")
        if sid_err is not None:
            return sid_err

        argv = [
            binary,
            "queue",
            "--thread",
            session_id,
            "--message",
            prompt_text,
            "--resume",
        ]
        try:
            result = await self._exec(argv, timeout_sec=timeout_sec)
        except FileNotFoundError:
            return WakeResult(
                outcome=WakeOutcome.REJECTED,
                retryable=True,
                diagnostic_code="binary_not_found",
                harness_version=self._version_str,
                message="Codex CLI executable disappeared",
            )

        if result.timed_out:
            return WakeResult(
                outcome=WakeOutcome.UNKNOWN,
                retryable=False,
                diagnostic_code="timeout",
                harness_version=self._version_str,
                message=f"Codex wake timed out after {timeout_sec}s",
            )

        if result.returncode == 0:
            # Critical gate: exit 0 with stderr resume warning MUST return QUEUED (accepted=True)
            # and NEVER auto-run `codex exec`.
            if _has_resume_warning(result.stderr):
                return WakeResult(
                    outcome=WakeOutcome.QUEUED,
                    accepted=True,
                    diagnostic_code="queued_resume_warning",
                    harness_version=self._version_str,
                    message="Codex queued message; resume warning reported on stderr",
                )
            return WakeResult(
                outcome=WakeOutcome.ACCEPTED,
                accepted=True,
                diagnostic_code="ok",
                harness_version=self._version_str,
            )

        fallback = frame.target.fallback_target or {}
        on_closed = str(fallback.get("on_closed", "notify_only"))
        if on_closed == "exec_fallback" and policy.allow_unattended_exec:
            fb_cwd = str(fallback.get("cwd", "")).strip()
            resolved_fb_cwd = resolve_allowed_cwd(fb_cwd, policy)
            if resolved_fb_cwd is None:
                return WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=False,
                    diagnostic_code="cwd_not_allowed",
                    harness_version=self._version_str,
                    message="Codex exec_fallback cwd rejected by local policy",
                )

            fb_argv = [binary, "exec", "--cd", resolved_fb_cwd, "--", prompt_text]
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
                    message="Codex CLI executable disappeared during fallback",
                )

            if fb_result.timed_out:
                return WakeResult(
                    outcome=WakeOutcome.UNKNOWN,
                    retryable=False,
                    diagnostic_code="timeout",
                    harness_version=self._version_str,
                    message=f"Codex exec_fallback timed out after {timeout_sec}s",
                )

            if fb_result.returncode == 0:
                return WakeResult(
                    outcome=WakeOutcome.ACCEPTED,
                    accepted=True,
                    diagnostic_code="exec_fallback_ok",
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
