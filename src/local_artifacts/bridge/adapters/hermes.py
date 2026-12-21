"""Hermes CLI wake adapter using a 0600 temp query file."""

from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile

from local_artifacts.bridge.adapters.base import (
    BaseWakeAdapter,
    SubprocessResult,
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

    def _classify_hermes_output(
        self,
        result: SubprocessResult,
        *,
        ok_code: str,
        fail_code: str,
        fallback: bool = False,
    ) -> WakeResult | None:
        # Critical gate: markers and session lineage MUST inspect stderr only, never model stdout.
        stderr_text = result.stderr or ""
        rotated_tip = self._validate_resolved_session_id(_extract_stderr_session_tip(stderr_text))

        if _INPUT_REQUIRED_MARKER in stderr_text:
            return self._accepted(
                WakeOutcome.INPUT_REQUIRED,
                "input_required",
                "" if fallback else "Hermes detached awaiting user approval",
                rotated_tip,
            )

        if result.returncode == 0:
            return self._accepted(WakeOutcome.ACCEPTED, ok_code, "", rotated_tip)

        if _PAUSED_TURN_MARKER in stderr_text.lower():
            return self._rejected(
                "paused_behind_turn",
                "" if fallback else "Hermes session paused behind an active turn",
                retryable=True,
            )

        if fail_code:
            return self._rejected(fail_code, (result.stderr or result.stdout or "")[:300])
        return None

    async def wake(
        self,
        frame: DeliveryDispatchFrame,
        prompt_text: str,
        policy: BridgePolicy,
        *,
        timeout_sec: int,
    ) -> WakeResult:
        binary, session_id, input_err = self._prepare_wake_inputs(frame, "Hermes")
        if input_err is not None:
            return input_err

        profile, prof_err = self._validate_arg(
            (frame.target.profile or "default").strip() or "default",
            field_name="profile",
        )
        if prof_err is not None:
            return prof_err
        if not is_profile_allowed(profile, policy):
            return self._rejected("profile_not_allowed", "Hermes profile rejected by local policy")

        query_file = _write_secure_query_file(prompt_text)
        try:
            argv = _build_hermes_argv(
                binary,
                profile=profile,
                session_id=session_id,
                query_file=query_file,
            )
            result, exec_err = await self._exec_checked(
                argv,
                timeout_sec=timeout_sec,
                label="Hermes wake",
            )
            if exec_err is not None:
                return exec_err
            if result is None:
                return self._rejected("exec_failed", "Hermes subprocess returned no result")

            primary = self._classify_hermes_output(
                result,
                ok_code="ok",
                fail_code="",
                fallback=False,
            )
            if primary is not None:
                return primary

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
                    return self._rejected(
                        "profile_not_allowed",
                        "Hermes fallback profile rejected by local policy",
                    )
                fb_cwd = str(fallback.get("cwd", "")).strip()
                resolved_fb_cwd: str | None = None
                if fb_cwd or policy.allowed_cwds:
                    resolved_fb_cwd = resolve_allowed_cwd(fb_cwd, policy)
                    if resolved_fb_cwd is None:
                        return self._rejected(
                            "cwd_not_allowed",
                            "Hermes fallback cwd rejected by local policy",
                        )

                fb_argv = _build_hermes_argv(
                    binary,
                    profile=fb_profile,
                    session_id=None,
                    query_file=query_file,
                )
                fb_result, fb_err = await self._exec_checked(
                    fb_argv,
                    cwd=resolved_fb_cwd,
                    timeout_sec=timeout_sec,
                    label="Hermes new_session_fallback",
                )
                if fb_err is not None:
                    return fb_err
                if fb_result is None:
                    return self._rejected("exec_failed", "Hermes fallback subprocess returned no result")

                fb_classified = self._classify_hermes_output(
                    fb_result,
                    ok_code="new_session_fallback_ok",
                    fail_code="fallback_failed",
                    fallback=True,
                )
                if fb_classified is not None:
                    return fb_classified
                return self._rejected("fallback_failed", (fb_result.stderr or fb_result.stdout or "")[:300])

            return self._rejected("exit_nonzero", (result.stderr or result.stdout or "")[:300])
        finally:
            with contextlib.suppress(OSError):
                os.unlink(query_file)
