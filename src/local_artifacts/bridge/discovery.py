"""Cross-platform harness CLI binary discovery (zero hardcoded personal paths)."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess  # nosec B404
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

from local_artifacts.core.config import HarnessBinaryOverrides
from local_artifacts.core.constants import Harness

RESTRICTED_ENV_KEYS = frozenset(
    {
        "LOCAL_ARTIFACTS_BRIDGE_TOKEN",
        "LOCAL_ARTIFACTS_AGENT_TOKEN",
        "LOCAL_ARTIFACTS_ADMIN_TOKEN",
        "LOCAL_ARTIFACTS_CSRF_SECRET",
        "LOCAL_ARTIFACTS_TOKEN",
        "LOCAL_ARTIFACTS_BROWSER_TOKEN",
        "LOCAL_ARTIFACTS_BRIDGE_TOKENS",
        "LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS",
    }
)

_CODEX_APPX_CACHE_TTL_SEC = 300.0
_WINDOWS_NATIVE_EXE_SUFFIXES = frozenset({".exe", ".com"})
_BATCH_SHIM_SUFFIXES = frozenset({".cmd", ".bat", ".ps1", ".vbs", ".js", ".jse", ".wsf", ".wsh", ".msc"})


def sanitized_child_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment with bridge/server secret tokens stripped."""
    source = os.environ if base_env is None else base_env
    return {k: v for k, v in source.items() if k not in RESTRICTED_ENV_KEYS}


def _looks_like_windows_path(raw: str) -> bool:
    return ("\\" in raw) or (len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha())


def is_batch_shim(path: str | Path | None, *, platform: str | None = None) -> bool:
    """Return True if ``path`` is a batch/script shim or non-native executable on Windows.

    On Windows targets, uses a strict native allowlist (``{".exe", ".com"}``) and rejects
    trailing dots/spaces (e.g. ``codex.cmd.``).
    """
    if not path:
        return False
    raw = str(path)
    name = Path(raw).name
    if not name or name.endswith((".", " ")):
        return True
    suffix = Path(raw).suffix.lower()
    if suffix in _BATCH_SHIM_SUFFIXES:
        return True
    if platform == "win32" or (platform is None and _looks_like_windows_path(raw)):
        return suffix not in _WINDOWS_NATIVE_EXE_SUFFIXES
    return False


def _is_usable_file(path: Path, *, platform: str) -> bool:
    if not path.is_file():
        return False
    if platform == "win32":
        return True
    return os.access(path, os.X_OK)


def _expand_path(raw: str, *, env: Mapping[str, str], home: Path) -> Path:
    expanded = raw
    for key, value in env.items():
        expanded = expanded.replace(f"%{key}%", value)
    expanded = os.path.expandvars(expanded)
    if expanded.startswith("~"):
        expanded = str(home) + expanded[1:]
    return Path(expanded)


def _resolve_windows_powershell_path(env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    system_root = source.get("SystemRoot") or source.get("SYSTEMROOT") or r"C:\Windows"
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate) if candidate.is_file() else None


def _default_codex_appx_probe() -> str | None:
    """Query the installed OpenAI.Codex Appx package path via PowerShell (never list WindowsApps)."""
    powershell = _resolve_windows_powershell_path()
    if powershell is None:
        return None
    cmd = [
        powershell,
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        (
            "(Get-AppxPackage -Name 'OpenAI.Codex' | "
            "Sort-Object Version -Descending | "
            "Select-Object -First 1).InstallLocation"
        ),
    ]
    try:
        # shell=False with fixed argv and sanitized_child_env().
        completed = subprocess.run(  # nosec B603
            cmd,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
            shell=False,
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
            env=sanitized_child_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    location = (completed.stdout or "").strip()
    if not location:
        return None
    candidate = Path(location) / "app" / "resources" / "codex.exe"
    return str(candidate) if candidate.is_file() else None


class BinaryDiscovery:
    """Resolves CLI binaries for Antigravity, Hermes, and Codex across platforms.

    Precedence:
    1. Explicit ``overrides.<harness>`` from config
    2. ``shutil.which`` on PATH
    3. OS-specific standard install locations (including Appx PowerShell lookup for Windows Codex)
    """

    def __init__(
        self,
        overrides: HarnessBinaryOverrides | None = None,
        *,
        platform: str | None = None,
        env: Mapping[str, str] | None = None,
        home: Path | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        appx_probe_fn: Callable[[], str | None] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        self._overrides = overrides or HarnessBinaryOverrides()
        self._platform = platform if platform is not None else sys.platform
        self._env = env if env is not None else os.environ
        self._home = home if home is not None else Path.home()
        self._which = which_fn or shutil.which
        self._appx_probe = appx_probe_fn or _default_codex_appx_probe
        self._monotonic = monotonic_fn or time.monotonic

        self._codex_appx_cached: str | None = None
        self._codex_appx_checked_at: float | None = None

    def invalidate(self, harness: Harness | None = None) -> None:
        """Drop cached discovery results (e.g. after ``FileNotFoundError``)."""
        if harness is None or harness == Harness.CODEX:
            self._codex_appx_cached = None
            self._codex_appx_checked_at = None

    def _override_for(self, harness: Harness) -> str:
        if harness == Harness.ANTIGRAVITY:
            return self._overrides.antigravity.strip()
        if harness == Harness.HERMES:
            return self._overrides.hermes.strip()
        if harness == Harness.CODEX:
            return self._overrides.codex.strip()
        return ""

    def _command_names(self, harness: Harness) -> tuple[str, ...]:
        if harness == Harness.ANTIGRAVITY:
            return ("agy",)
        if harness == Harness.HERMES:
            return ("hermes",)
        if harness == Harness.CODEX:
            return ("codex",)
        return ()

    def _windows_standard_candidates(self, harness: Harness) -> list[Path]:
        local_app_data = Path(
            self._env.get("LOCALAPPDATA") or str(self._home / "AppData" / "Local")
        )
        if harness == Harness.ANTIGRAVITY:
            return [local_app_data / "agy" / "bin" / "agy.exe"]
        if harness == Harness.HERMES:
            return [local_app_data / "hermes" / "bin" / "hermes.exe"]
        return []

    def _posix_standard_candidates(self, harness: Harness) -> list[Path]:
        bin_dirs = [
            self._home / ".local" / "bin",
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            self._home / ".npm-global" / "bin",
            self._home / ".cargo" / "bin",
        ]
        names = self._command_names(harness)
        candidates: list[Path] = []
        for directory in bin_dirs:
            for name in names:
                candidates.append(directory / name)

        if harness == Harness.ANTIGRAVITY:
            candidates.extend(
                [
                    Path("/Applications/Antigravity.app/Contents/MacOS/Antigravity"),
                    Path("/Applications/Antigravity.app/Contents/Resources/app/bin/agy"),
                ]
            )
        elif harness == Harness.HERMES:
            candidates.append(self._home / ".hermes" / "bin" / "hermes")
        return candidates

    def _probe_windows_codex_appx(self) -> str | None:
        now = self._monotonic()
        if (
            self._codex_appx_checked_at is not None
            and (now - self._codex_appx_checked_at) < _CODEX_APPX_CACHE_TTL_SEC
        ):
            return self._codex_appx_cached
        result = self._appx_probe()
        self._codex_appx_cached = result
        self._codex_appx_checked_at = now
        return result

    def resolve(self, harness: Harness) -> str | None:
        """Return the resolved executable path for ``harness``, or ``None`` if unavailable."""
        if harness == Harness.STANDALONE:
            return None

        # 1. Explicit config override
        override = self._override_for(harness)
        if override:
            override_path = _expand_path(override, env=self._env, home=self._home)
            if _is_usable_file(override_path, platform=self._platform):
                return str(override_path)
            return None

        # 2. PATH lookup via shutil.which (on Windows, keep searching if only a shim matched)
        shim_fallback: str | None = None
        for name in self._command_names(harness):
            found = self._which(name)
            if found:
                if self._platform == "win32" and is_batch_shim(found, platform=self._platform):
                    # Prefer a sibling native .exe if present alongside the shim
                    sibling_exe = Path(found).with_suffix(".exe")
                    if _is_usable_file(sibling_exe, platform=self._platform):
                        return str(sibling_exe)
                    if shim_fallback is None:
                        shim_fallback = found
                else:
                    return found

        # 3. OS-specific standard install paths
        if self._platform == "win32":
            if harness == Harness.CODEX:
                appx = self._probe_windows_codex_appx()
                if appx:
                    return appx
                return shim_fallback
            for candidate in self._windows_standard_candidates(harness):
                if _is_usable_file(candidate, platform=self._platform):
                    return str(candidate)
            return shim_fallback

        for candidate in self._posix_standard_candidates(harness):
            if _is_usable_file(candidate, platform=self._platform):
                return str(candidate)
        return shim_fallback

    async def resolve_async(self, harness: Harness) -> str | None:
        """Async wrapper offloading potentially blocking OS probes (e.g. PowerShell Appx)."""
        return await asyncio.to_thread(self.resolve, harness)

    def discover_all(self) -> dict[Harness, str | None]:
        return {
            Harness.ANTIGRAVITY: self.resolve(Harness.ANTIGRAVITY),
            Harness.HERMES: self.resolve(Harness.HERMES),
            Harness.CODEX: self.resolve(Harness.CODEX),
        }

    async def discover_all_async(self) -> dict[Harness, str | None]:
        results = await asyncio.gather(
            self.resolve_async(Harness.ANTIGRAVITY),
            self.resolve_async(Harness.HERMES),
            self.resolve_async(Harness.CODEX),
        )
        return {
            Harness.ANTIGRAVITY: results[0],
            Harness.HERMES: results[1],
            Harness.CODEX: results[2],
        }

    def availability(self) -> dict[str, bool]:
        return {harness.value: (path is not None) for harness, path in self.discover_all().items()}

    async def availability_async(self) -> dict[str, bool]:
        discovered = await self.discover_all_async()
        return {harness.value: (path is not None) for harness, path in discovered.items()}
