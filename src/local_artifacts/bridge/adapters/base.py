"""Shared safe subprocess execution and local policy enforcement for wake adapters."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from local_artifacts.bridge.discovery import (
    RESTRICTED_ENV_KEYS,
    BinaryDiscovery,
    is_batch_shim,
    sanitized_child_env,
)

__all__ = [
    "RESTRICTED_ENV_KEYS",
    "BaseWakeAdapter",
    "SubprocessResult",
    "SubprocessRunner",
    "is_cwd_allowed",
    "is_profile_allowed",
    "is_project_allowed",
    "resolve_allowed_cwd",
    "run_bounded_subprocess",
    "sanitized_child_env",
]
from local_artifacts.core.config import BridgePolicy
from local_artifacts.core.constants import (
    MAX_SUBPROCESS_OUTPUT_BYTES,
    Harness,
    WakeOutcome,
)
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import DeliveryDispatchFrame
from local_artifacts.core.security import validate_safe_identifier

_TERMINATE_GRACE_SEC = 2.0


@dataclass(frozen=True)
class SubprocessResult:
    """Bounded result from ``run_bounded_subprocess``."""

    returncode: int
    stdout: str
    stderr: str
    stdout_truncated: bool = False
    stderr_truncated: bool = False
    timed_out: bool = False


def resolve_allowed_cwd(cwd: str, policy: BridgePolicy) -> str | None:
    """Validate and return canonical path for ``cwd`` if absolute and inside ``policy.allowed_cwds``."""
    raw = (cwd or "").strip()
    if not raw or not policy.allowed_cwds:
        return None
    raw_path = Path(raw)
    if not raw_path.is_absolute():
        return None
    try:
        target = raw_path.resolve(strict=False)
    except (OSError, ValueError):
        return None
    for allowed in policy.allowed_cwds:
        allowed_raw = (allowed or "").strip()
        if not allowed_raw:
            continue
        try:
            root = Path(allowed_raw).expanduser().resolve(strict=False)
            if target.is_relative_to(root):
                return str(target)
        except (OSError, ValueError):
            continue
    return None


def is_cwd_allowed(cwd: str, policy: BridgePolicy) -> bool:
    """Verify ``cwd`` is absolute and resolves inside one of ``policy.allowed_cwds``."""
    return resolve_allowed_cwd(cwd, policy) is not None


def is_profile_allowed(profile: str, policy: BridgePolicy) -> bool:
    """Verify ``profile`` is explicitly listed in ``policy.allowed_profiles``."""
    normalized = (profile or "default").strip() or "default"
    return normalized in set(policy.allowed_profiles)


def is_project_allowed(project_id: str, policy: BridgePolicy) -> bool:
    """Verify ``project_id`` is explicitly listed in ``policy.allowed_projects``."""
    normalized = (project_id or "").strip()
    if not normalized:
        return False
    return normalized in set(policy.allowed_projects)


async def _drain_stream(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
) -> tuple[bytes, bool]:
    """Drain ``stream`` completely while storing at most ``max_bytes`` to prevent deadlocks."""
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    stored = 0
    truncated = False
    while True:
        chunk = await stream.read(4096)
        if not chunk:
            break
        remaining = max_bytes - stored
        if remaining > 0:
            if len(chunk) <= remaining:
                chunks.append(chunk)
                stored += len(chunk)
            else:
                chunks.append(chunk[:remaining])
                stored += remaining
                truncated = True
        else:
            truncated = True
    return b"".join(chunks), truncated


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_GRACE_SEC)
    except TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            return
        with contextlib.suppress(TimeoutError, OSError, ProcessLookupError):
            await asyncio.wait_for(proc.wait(), timeout=_TERMINATE_GRACE_SEC)


async def run_bounded_subprocess(
    argv: list[str],
    *,
    cwd: str | None = None,
    timeout_sec: float = 540.0,
    env: Mapping[str, str] | None = None,
    max_output_bytes: int = MAX_SUBPROCESS_OUTPUT_BYTES,
) -> SubprocessResult:
    """Spawn a subprocess with ``create_subprocess_exec`` (never ``shell=True``).

    Drains stdout and stderr concurrently with bounded memory caps, enforces an explicit
    timeout, strips restricted secret env vars, and terminates cleanly on cancellation.
    """
    child_env = sanitized_child_env(env)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd or None,
        env=child_env,
    )

    stdout_task = asyncio.create_task(_drain_stream(proc.stdout, max_output_bytes))
    stderr_task = asyncio.create_task(_drain_stream(proc.stderr, max_output_bytes))

    async def _wait_all() -> tuple[tuple[bytes, bool], tuple[bytes, bool], int]:
        out_res, err_res, rc = await asyncio.gather(stdout_task, stderr_task, proc.wait())
        return out_res, err_res, rc

    try:
        (out_bytes, out_trunc), (err_bytes, err_trunc), returncode = await asyncio.wait_for(
            _wait_all(),
            timeout=timeout_sec,
        )
    except TimeoutError:
        await _terminate_process(proc)
        for task in (stdout_task, stderr_task):
            if not task.done():
                task.cancel()
        out_res = await asyncio.gather(stdout_task, return_exceptions=True)
        err_res = await asyncio.gather(stderr_task, return_exceptions=True)
        out_b, out_t = out_res[0] if isinstance(out_res[0], tuple) else (b"", False)
        err_b, err_t = err_res[0] if isinstance(err_res[0], tuple) else (b"", False)
        return SubprocessResult(
            returncode=-1,
            stdout=out_b.decode("utf-8", errors="replace"),
            stderr=err_b.decode("utf-8", errors="replace"),
            stdout_truncated=out_t,
            stderr_truncated=err_t,
            timed_out=True,
        )
    except asyncio.CancelledError:
        await _terminate_process(proc)
        for task in (stdout_task, stderr_task):
            task.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        raise

    return SubprocessResult(
        returncode=returncode,
        stdout=out_bytes.decode("utf-8", errors="replace"),
        stderr=err_bytes.decode("utf-8", errors="replace"),
        stdout_truncated=out_trunc,
        stderr_truncated=err_trunc,
        timed_out=False,
    )


SubprocessRunner = Callable[..., Any]


class BaseWakeAdapter:
    """Shared base class implementing binary probing, batch-shim checks, and safe execution."""

    harness: Harness
    allow_batch_shim_with_query_file: bool = False

    def __init__(
        self,
        discovery: BinaryDiscovery | None = None,
        *,
        subprocess_runner: SubprocessRunner | None = None,
        version_str: str = "",
    ) -> None:
        self._discovery = discovery or BinaryDiscovery()
        self._runner: SubprocessRunner = subprocess_runner or run_bounded_subprocess
        self._version_str = version_str

    def probe_binary(self) -> str | None:
        return self._discovery.resolve(self.harness)

    def version(self) -> str:
        return self._version_str

    def _rejected(
        self,
        diagnostic_code: str,
        message: str = "",
        *,
        retryable: bool = False,
    ) -> WakeResult:
        return WakeResult(
            outcome=WakeOutcome.REJECTED,
            retryable=retryable,
            diagnostic_code=diagnostic_code,
            harness_version=self._version_str,
            message=message,
        )

    def _accepted(
        self,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
        diagnostic_code: str = "ok",
        message: str = "",
        resolved_session_id: str | None = None,
    ) -> WakeResult:
        return WakeResult(
            outcome=outcome,
            accepted=True,
            resolved_session_id=resolved_session_id,
            diagnostic_code=diagnostic_code,
            harness_version=self._version_str,
            message=message,
        )

    def _prepare_wake_inputs(
        self,
        frame: DeliveryDispatchFrame,
        cli_label: str,
    ) -> tuple[str, str, WakeResult | None]:
        binary = self.probe_binary()
        if not binary:
            return (
                "",
                "",
                self._rejected(
                    "binary_not_found",
                    f"{cli_label} CLI binary not found",
                    retryable=True,
                ),
            )
        shim_err = self._reject_batch_shim(binary)
        if shim_err is not None:
            return "", "", shim_err
        session_id, sid_err = self._validate_arg(frame.target.session_id, field_name="session_id")
        if sid_err is not None:
            return "", "", sid_err
        return binary, session_id, None

    def _validate_arg(
        self,
        value: str,
        *,
        field_name: str,
        allow_empty: bool = False,
    ) -> tuple[str, WakeResult | None]:
        try:
            return (
                validate_safe_identifier(value, field_name=field_name, allow_empty=allow_empty),
                None,
            )
        except ValueError as exc:
            return "", self._rejected(f"invalid_{field_name}", str(exc))

    def _validate_resolved_session_id(self, candidate: str | None) -> str | None:
        if not candidate:
            return None
        try:
            return validate_safe_identifier(
                candidate,
                field_name="resolved_session_id",
                allow_empty=True,
            ) or None
        except ValueError:
            return None

    def _reject_batch_shim(self, binary_path: str) -> WakeResult | None:
        if not self.allow_batch_shim_with_query_file and is_batch_shim(binary_path):
            return self._rejected(
                "batch_shim_unsafe",
                f"Refusing to pass untrusted inline prompt through batch shim {Path(binary_path).name}",
            )
        return None

    async def _exec(
        self,
        argv: list[str],
        *,
        cwd: str | None = None,
        timeout_sec: float = 540.0,
    ) -> SubprocessResult:
        try:
            return await self._runner(argv, cwd=cwd, timeout_sec=timeout_sec)
        except FileNotFoundError:
            # Re-probe once after invalidating cache (e.g. Appx package updated)
            old_bin = argv[0]
            self._discovery.invalidate(self.harness)
            new_bin = self.probe_binary()
            if new_bin and new_bin != old_bin:
                retry_argv = [new_bin, *argv[1:]]
                if not self.allow_batch_shim_with_query_file and is_batch_shim(new_bin):
                    raise
                return await self._runner(retry_argv, cwd=cwd, timeout_sec=timeout_sec)
            raise

    async def _exec_checked(
        self,
        argv: list[str],
        *,
        timeout_sec: float,
        label: str,
        cwd: str | None = None,
    ) -> tuple[SubprocessResult | None, WakeResult | None]:
        try:
            result = await self._exec(argv, cwd=cwd, timeout_sec=timeout_sec)
        except FileNotFoundError:
            return (
                None,
                self._rejected(
                    "binary_not_found",
                    f"{label} CLI executable disappeared",
                    retryable=True,
                ),
            )
        if result.timed_out:
            return (
                None,
                WakeResult(
                    outcome=WakeOutcome.UNKNOWN,
                    retryable=False,
                    diagnostic_code="timeout",
                    harness_version=self._version_str,
                    message=f"{label} timed out after {timeout_sec}s",
                ),
            )
        return result, None

    async def wake(
        self,
        frame: DeliveryDispatchFrame,
        prompt_text: str,
        policy: BridgePolicy,
        *,
        timeout_sec: int,
    ) -> WakeResult:
        raise NotImplementedError
