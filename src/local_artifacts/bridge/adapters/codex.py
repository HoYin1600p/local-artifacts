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
        binary, session_id, input_err = self._prepare_wake_inputs(frame, "Codex")
        if input_err is not None:
            return input_err

        argv = [
            binary,
            "queue",
            "--thread",
            session_id,
            "--message",
            prompt_text,
            "--resume",
        ]
        result, exec_err = await self._exec_checked(
            argv,
            timeout_sec=timeout_sec,
            label="Codex wake",
        )
        if exec_err is not None:
            return exec_err
        if result is None:
            return self._rejected("exec_failed", "Codex subprocess returned no result")

        if result.returncode == 0:
            # Critical gate: exit 0 with stderr resume warning MUST return QUEUED (accepted=True)
            # and NEVER auto-run `codex exec`.
            if _has_resume_warning(result.stderr):
                return self._accepted(
                    WakeOutcome.QUEUED,
                    "queued_resume_warning",
                    "Codex queued message; resume warning reported on stderr",
                )
            return self._accepted()

        fallback = frame.target.fallback_target or {}
        on_closed = str(fallback.get("on_closed", "notify_only"))
        if on_closed == "exec_fallback" and policy.allow_unattended_exec:
            fb_cwd = str(fallback.get("cwd", "")).strip()
            resolved_fb_cwd = resolve_allowed_cwd(fb_cwd, policy)
            if resolved_fb_cwd is None:
                return self._rejected(
                    "cwd_not_allowed",
                    "Codex exec_fallback cwd rejected by local policy",
                )

            fb_argv = [binary, "exec", "--cd", resolved_fb_cwd, "--", prompt_text]
            fb_result, fb_err = await self._exec_checked(
                fb_argv,
                cwd=resolved_fb_cwd,
                timeout_sec=timeout_sec,
                label="Codex exec_fallback",
            )
            if fb_err is not None:
                return fb_err
            if fb_result is None:
                return self._rejected("exec_failed", "Codex fallback subprocess returned no result")

            if fb_result.returncode == 0:
                return self._accepted(WakeOutcome.ACCEPTED, "exec_fallback_ok")

            return self._rejected(
                "fallback_failed",
                (fb_result.stderr or fb_result.stdout or "")[:300],
            )

        return self._rejected(
            "exit_nonzero",
            (result.stderr or result.stdout or "")[:300],
        )
