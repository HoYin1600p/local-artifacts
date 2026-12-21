"""Session/harness auto-detection from per-turn shell environment variables."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from local_artifacts.core.constants import ErrorCode, Harness
from local_artifacts.core.errors import LocalArtifactsError


@dataclass(frozen=True)
class SessionContext:
    """Resolved harness binding metadata for an artifact publish call."""

    harness: Harness
    session_id: str
    project_id: str = ""
    profile: str = "default"
    cwd: str = ""
    origin_client_id: str = ""
    source: str = "explicit"


def detect_env_session(
    env: Mapping[str, str] | None = None,
) -> tuple[Harness, str, str, str, str, str]:
    """Detect ``(harness, session_id, project_id, profile, cwd, source)`` from env.

    Intentionally never reads or stores harness auth/CSRF secrets.
    """
    environ = os.environ if env is None else env
    cwd = ""
    actual_cwd: Path | None = None
    try:
        actual_cwd = Path.cwd()
        cwd = str(actual_cwd)
    except OSError:
        actual_cwd = None

    env_pwd = (environ.get("PWD") or "").strip()
    if env_pwd:
        if actual_cwd is not None:
            try:
                if os.path.samefile(env_pwd, actual_cwd):
                    cwd = env_pwd
            except (OSError, ValueError):
                pass
        elif not cwd:
            cwd = env_pwd

    ag_session = (environ.get("ANTIGRAVITY_CONVERSATION_ID") or "").strip()
    if ag_session:
        ag_project = (environ.get("ANTIGRAVITY_PROJECT_ID") or "").strip()
        return (Harness.ANTIGRAVITY, ag_session, ag_project, "default", cwd, "env:antigravity")

    hermes_session = (environ.get("HERMES_SESSION_ID") or "").strip()
    if hermes_session:
        hermes_profile = (environ.get("HERMES_SESSION_PROFILE") or "").strip() or "default"
        return (Harness.HERMES, hermes_session, "", hermes_profile, cwd, "env:hermes")

    codex_session = (environ.get("CODEX_THREAD_ID") or "").strip()
    if codex_session:
        return (Harness.CODEX, codex_session, "", "default", cwd, "env:codex")

    return (Harness.STANDALONE, "", "", "default", cwd, "none")


def _parse_harness(raw: Harness | str | None) -> Harness | None:
    if raw is None:
        return None
    if isinstance(raw, Harness):
        return raw
    text = raw.strip().lower()
    if not text:
        return None
    try:
        return Harness(text)
    except ValueError as exc:
        valid = ", ".join(h.value for h in Harness)
        raise LocalArtifactsError(
            ErrorCode.INVALID_REQUEST,
            f"Unknown harness {raw!r}. Expected one of: {valid}.",
        ) from exc


def resolve_session_context(
    *,
    harness: Harness | str | None = None,
    session_id: str | None = None,
    project_id: str | None = None,
    profile: str | None = None,
    cwd: str | None = None,
    origin_client_id: str | None = None,
    await_input: bool = True,
    env: Mapping[str, str] | None = None,
    default_client_id: str = "",
) -> SessionContext:
    """Resolve explicit args over environment detection and reject unwakeable artifacts."""
    explicit_harness = _parse_harness(harness)
    env_harness, env_session, env_project, env_profile, env_cwd, env_source = detect_env_session(
        env=env
    )

    resolved_harness = explicit_harness if explicit_harness is not None else env_harness
    explicit_session = (session_id or "").strip() if session_id is not None else ""

    # Only fall back to env session_id when harness matches env or wasn't overridden.
    if explicit_session:
        resolved_session = explicit_session
        source = "explicit"
    elif explicit_harness is None or explicit_harness == env_harness:
        resolved_session = env_session
        source = env_source if env_session else "none"
    else:
        resolved_session = ""
        source = "none"

    resolved_project = (
        project_id.strip()
        if project_id is not None and project_id.strip()
        else (env_project if resolved_harness == env_harness else "")
    )
    resolved_profile = (
        profile.strip()
        if profile is not None and profile.strip()
        else (env_profile if resolved_harness == env_harness else "default")
    )
    resolved_cwd = cwd.strip() if cwd is not None and cwd.strip() else env_cwd
    resolved_client_id = (
        origin_client_id.strip()
        if origin_client_id is not None and origin_client_id.strip()
        else default_client_id
    )

    # Guard against publishing an unwakeable interactive artifact.
    explicit_standalone = explicit_harness == Harness.STANDALONE
    if await_input and not explicit_standalone and not resolved_session:
        raise LocalArtifactsError(
            ErrorCode.SESSION_UNAVAILABLE,
            (
                "Cannot publish an interactive artifact (await_input=True) without a target "
                "session_id. Pass explicit harness + session_id parameters "
                "(e.g. harness='antigravity'|'hermes'|'codex', session_id='<id>'), "
                "publish via the `local-artifacts publish` CLI from your turn shell where "
                "ANTIGRAVITY_CONVERSATION_ID / HERMES_SESSION_ID / CODEX_THREAD_ID is set, "
                "or pass harness='standalone' with await_input=False for a read-only artifact."
            ),
            details={"harness": resolved_harness.value},
        )

    return SessionContext(
        harness=resolved_harness,
        session_id=resolved_session,
        project_id=resolved_project,
        profile=resolved_profile or "default",
        cwd=resolved_cwd,
        origin_client_id=resolved_client_id,
        source=source,
    )
