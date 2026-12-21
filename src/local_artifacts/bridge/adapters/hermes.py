"""Hermes CLI wake adapter using a 0600 temp query file."""

from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile

from local_artifacts.bridge.adapters.base import (
    BaseWakeAdapter,
    is_profile_allowed,
    resolve_allowed_cwd,
)
from local_artifacts.core.config import BridgePolicy
from local_artifacts.core.constants import Harness, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import DeliveryDispatchFrame

_INPUT_REQUIRED_MARKER = "Input required; detached without cancelling"
_PAUSED_TURN_MARKER = "paused behind a turn"
# Match ONLY exact structured runtime diagnostic stderr lines, never arbitrary model stdout.
_SESSION_LINEAGE_RE = re.compile(r"^session_id:\s+([A-Za-z0-9._:-]{4,128})\s*$")


def _extract_stderr_session_tip(stderr: str) -> str | None:
    tip: str | None = None
    for line in stderr.splitlines():
        match = _SESSION_LINEAGE_RE.match(line.strip())
        if match:
            tip = match.group(1)
    return tip


def _write_secure_query_file(prompt_text: str) -> str:
    fd, path = tempfile.mkstemp(prefix="la_hermes_", suffix=".prompt")
    try:
        if sys.platform != "win32":
            os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(prompt_text)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def _build_hermes_argv(
    binary: str,
    *,
    profile: str,
    session_id: str | None,
    query_file: str,
) -> list[str]:
    argv = [binary]
    if profile not in ("", "default"):
        argv.extend(["-p", profile])
    argv.append("chat")
    if session_id is not None:
        argv.extend(["--resume", session_id])
    argv.extend(["-Q", "--query-file", query_file])
    return argv


class HermesWakeAdapter(BaseWakeAdapter):
    """Wakes Hermes sessions via `hermes [-p profile] chat --resume <id> -Q --query-file <tmp>`."""

    harness = Harness.HERMES
    # Disallow .cmd/.bat shims on Windows so argv tokens (session_id/profile/temp path)
    # are never passed through cmd.exe /c.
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
                message="Hermes CLI binary not found",
            )

        shim_err = self._reject_batch_shim(binary)
        if shim_err is not None:
            return shim_err

        session_id, sid_err = self._validate_arg(frame.target.session_id, field_name="session_id")
        if sid_err is not None:
            return sid_err

        profile, prof_err = self._validate_arg(
            (frame.target.profile or "default").strip() or "default",
            field_name="profile",
        )
        if prof_err is not None:
            return prof_err
        if not is_profile_allowed(profile, policy):
            return WakeResult(
                outcome=WakeOutcome.REJECTED,
                retryable=False,
                diagnostic_code="profile_not_allowed",
                harness_version=self._version_str,
                message="Hermes profile rejected by local policy",
            )

        query_file = _write_secure_query_file(prompt_text)
        try:
            argv = _build_hermes_argv(
                binary,
                profile=profile,
                session_id=session_id,
                query_file=query_file,
            )
            try:
                result = await self._exec(argv, timeout_sec=timeout_sec)
            except FileNotFoundError:
                return WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=True,
                    diagnostic_code="binary_not_found",
                    harness_version=self._version_str,
                    message="Hermes CLI executable disappeared",
                )

            if result.timed_out:
                return WakeResult(
                    outcome=WakeOutcome.UNKNOWN,
                    retryable=False,
                    diagnostic_code="timeout",
                    harness_version=self._version_str,
                    message=f"Hermes wake timed out after {timeout_sec}s",
                )

            stderr_text = result.stderr or ""
            rotated_tip = self._validate_resolved_session_id(
                _extract_stderr_session_tip(stderr_text)
            )

            if _INPUT_REQUIRED_MARKER in stderr_text:
                return WakeResult(
                    outcome=WakeOutcome.INPUT_REQUIRED,
                    accepted=True,
                    resolved_session_id=rotated_tip,
                    diagnostic_code="input_required",
                    harness_version=self._version_str,
                    message="Hermes detached awaiting user approval",
                )

            if result.returncode == 0:
                return WakeResult(
                    outcome=WakeOutcome.ACCEPTED,
                    accepted=True,
                    resolved_session_id=rotated_tip,
                    diagnostic_code="ok",
                    harness_version=self._version_str,
                )

            if _PAUSED_TURN_MARKER in stderr_text.lower():
                return WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=True,
                    diagnostic_code="paused_behind_turn",
                    harness_version=self._version_str,
                    message="Hermes session paused behind an active turn",
                )

            fallback = frame.target.fallback_target or {}
            on_closed = str(fallback.get("on_closed", "notify_only"))
            if on_closed == "new_session_fallback" and policy.allow_new_session_fallback:
                fb_profile, fb_prof_err = self._validate_arg(
                    str(fallback.get("profile", "")).strip() or profile,
                    field_name="profile",
                )
                if fb_prof_err is not None:
                    return fb_prof_err
                if not is_profile_allowed(fb_profile, policy):
                    return WakeResult(
                        outcome=WakeOutcome.REJECTED,
                        retryable=False,
                        diagnostic_code="profile_not_allowed",
                        harness_version=self._version_str,
                        message="Hermes fallback profile rejected by local policy",
                    )
                fb_cwd = str(fallback.get("cwd", "")).strip()
                resolved_fb_cwd: str | None = None
                if fb_cwd or policy.allowed_cwds:
                    resolved_fb_cwd = resolve_allowed_cwd(fb_cwd, policy)
                    if resolved_fb_cwd is None:
                        return WakeResult(
                            outcome=WakeOutcome.REJECTED,
                            retryable=False,
                            diagnostic_code="cwd_not_allowed",
                            harness_version=self._version_str,
                            message="Hermes fallback cwd rejected by local policy",
                        )

                fb_argv = _build_hermes_argv(
                    binary,
                    profile=fb_profile,
                    session_id=None,
                    query_file=query_file,
                )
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
                        message="Hermes CLI executable disappeared during fallback",
                    )

                if fb_result.timed_out:
                    return WakeResult(
                        outcome=WakeOutcome.UNKNOWN,
                        retryable=False,
                        diagnostic_code="timeout",
                        harness_version=self._version_str,
                        message=f"Hermes new_session_fallback timed out after {timeout_sec}s",
                    )

                fb_stderr = fb_result.stderr or ""
                fb_tip = self._validate_resolved_session_id(
                    _extract_stderr_session_tip(fb_stderr)
                )
                if _INPUT_REQUIRED_MARKER in fb_stderr:
                    return WakeResult(
                        outcome=WakeOutcome.INPUT_REQUIRED,
                        accepted=True,
                        resolved_session_id=fb_tip,
                        diagnostic_code="input_required",
                        harness_version=self._version_str,
                    )
                if fb_result.returncode == 0:
                    return WakeResult(
                        outcome=WakeOutcome.ACCEPTED,
                        accepted=True,
                        resolved_session_id=fb_tip,
                        diagnostic_code="new_session_fallback_ok",
                        harness_version=self._version_str,
                    )
                if _PAUSED_TURN_MARKER in fb_stderr.lower():
                    return WakeResult(
                        outcome=WakeOutcome.REJECTED,
                        retryable=True,
                        diagnostic_code="paused_behind_turn",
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
        finally:
            with contextlib.suppress(OSError):
                os.unlink(query_file)
