"""Shared Phase 0 pytest fixtures for local-artifacts."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import BridgePolicy, ClientConfig, ServerConfig
from local_artifacts.core.constants import AuthMode, Harness, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import DeliveryDispatchFrame


async def wait_until(
    predicate: Callable[[], Any],
    *,
    timeout: float = 5.0,
    interval: float = 0.02,
    description: str = "condition",
) -> None:
    """Async polling helper replacing fragile fixed sleeps in integration tests."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        result = predicate()
        if asyncio.iscoroutine(result):
            result = await result
        if result:
            return
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError(f"Timed out waiting for {description} after {timeout:.2f}s")
        await asyncio.sleep(interval)


class FakeWakeAdapter:
    """Deterministic WakeAdapter double for bridge and integration tests."""

    def __init__(
        self,
        harness: Harness = Harness.HERMES,
        *,
        result: WakeResult | None = None,
        binary: str | None = "/usr/local/bin/mock-harness",
        version_str: str = "1.0.0-mock",
    ) -> None:
        self.harness = harness
        self._result = result or WakeResult(
            outcome=WakeOutcome.ACCEPTED,
            accepted=True,
            harness_version=version_str,
        )
        self._binary = binary
        self._version = version_str
        self.calls: list[tuple[DeliveryDispatchFrame, str, BridgePolicy, int]] = []
        self._hook: Any = None

    def set_result(self, result: WakeResult) -> None:
        self._result = result

    def set_hook(self, hook: Any) -> None:
        self._hook = hook

    def probe_binary(self) -> str | None:
        return self._binary

    def version(self) -> str:
        return self._version

    async def wake(
        self,
        frame: DeliveryDispatchFrame,
        prompt_text: str,
        policy: BridgePolicy,
        *,
        timeout_sec: int,
    ) -> WakeResult:
        self.calls.append((frame, prompt_text, policy, timeout_sec))
        if self._hook is not None:
            res = self._hook(frame, prompt_text, policy, timeout_sec)
            if hasattr(res, "__await__"):
                res = await res
            if isinstance(res, WakeResult):
                return res
        return self._result.model_copy(deep=True)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock(1_760_000_000_000)


@pytest.fixture
def server_config(tmp_path: Path) -> ServerConfig:
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        bind_port=8195,
        public_base_url="https://artifacts.example.ts.net",
        db_path=tmp_path / "artifacts.db",
        sqlite_synchronous="FULL",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        allowed_tailscale_users=["alice@example.com"],
        agent_token="test-agent-token",
        admin_token="test-admin-token",
        browser_token="test-browser-token",
        csrf_secret="test-csrf-secret-hex-0123456789abcdef",
        bridge_tokens={"workstation-1": "test-bridge-token-1"},
        wake_rate_limit_per_min=120,
    )
    cfg.validate_startup()
    return cfg


@pytest.fixture
def client_config(tmp_path: Path) -> ClientConfig:
    state_dir = tmp_path / "client_state"
    state_dir.mkdir(parents=True, exist_ok=True)
    return ClientConfig(
        server_url="https://artifacts.example.ts.net",
        agent_token="test-agent-token",
        bridge_token="test-bridge-token-1",
        client_id="workstation-1",
        state_dir=state_dir,
        policy=BridgePolicy(
            allowed_cwds=[str(tmp_path)],
            allowed_profiles=["default", "work"],
            allowed_projects=["proj-1"],
            allow_new_session_fallback=False,
        ),
    )


@pytest.fixture
def tailscale_headers() -> dict[str, str]:
    return {
        "Tailscale-User-Login": "alice@example.com",
        "Origin": "https://artifacts.example.ts.net",
        "Sec-Fetch-Site": "same-origin",
        "Content-Type": "application/json",
    }


@pytest.fixture
def agent_headers() -> dict[str, str]:
    return {
        "Authorization": "Bearer test-agent-token",
        "Content-Type": "application/json",
    }


@pytest.fixture
def admin_headers() -> dict[str, str]:
    return {
        "Authorization": "Bearer test-admin-token",
        "Content-Type": "application/json",
    }
