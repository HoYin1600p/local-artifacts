"""Tests for local session_inbox, pure-stdlib hook runner, deferred pickup, and wait CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from local_artifacts.bridge.dispatcher import DeliveryDispatcher
from local_artifacts.bridge.state_store import BridgeStateStore
from local_artifacts.core.config import BridgePolicy, ClientConfig
from local_artifacts.core.constants import Harness, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import (
    DeliveryDispatchFrame,
    DispatchArtifactInfo,
    DispatchEventInfo,
    DispatchTargetInfo,
)
from local_artifacts.hook_runner import _MAX_STDIN_CHARS
from local_artifacts.inbox_sync import (
    _PENDING_PROBE_SQL,
    _PENDING_SELECT_SQL,
    claim_pending_inbox_events,
    format_inbox_injection,
    mark_event_acked_local,
    resolve_default_bridge_db_path,
)
from local_artifacts.mcp_client.cli import main as cli_main


def _make_frame(
    harness: Harness,
    *,
    delivery_id: str = "dlv_1",
    event_id: str = "evt_1",
    artifact_id: str = "art_1",
    session_id: str = "sess_1",
    on_closed: str = "notify_only",
    attempt: int = 1,
    confirm_generation: int = 0,
    created_at_ms: int = 1_760_000_000_000,
) -> DeliveryDispatchFrame:
    return DeliveryDispatchFrame(
        delivery_id=delivery_id,
        lease_id="lse_1",
        attempt=attempt,
        confirm_generation=confirm_generation,
        lease_expires_at_ms=created_at_ms + 90_000,
        lease_deadline_at_ms=created_at_ms + 600_000,
        artifact=DispatchArtifactInfo(
            artifact_id=artifact_id,
            title="Mobile Demo",
            url=f"https://example.test/a/{artifact_id}",
            version=1,
        ),
        target=DispatchTargetInfo(
            binding_id="bnd_1",
            binding_revision=1,
            harness=harness,
            session_id=session_id,
            profile="default",
            fallback_target={"on_closed": on_closed},
        ),
        event=DispatchEventInfo(
            event_id=event_id,
            seq=1,
            event_type="user_submit",
            action="submit",
            payload={"ok": True},
            state_snapshot={"ok": True},
            state_revision=1,
            created_at_ms=created_at_ms,
        ),
    )


def _run_hook_subprocess(harness: str, db_path: Path, payload: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "local_artifacts.hook_runner", harness, "--db", str(db_path)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )


def test_hook_runner_uses_pure_stdlib_only() -> None:
    code = (
        "import sys, local_artifacts.hook_runner; "
        "heavy = [m for m in ('pydantic', 'httpx', 'fastapi', 'uvicorn', 'aiosqlite', 'websockets') if m in sys.modules]; "
        "assert not heavy, f'Unexpected heavy imports: {heavy}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr


async def test_state_store_session_inbox_lifecycle_and_prune(tmp_path: Path) -> None:
    db_path = tmp_path / "bridge_state.db"
    store = BridgeStateStore(db_path)
    await store.open()
    try:
        now_ms = int(time.time() * 1000)
        old_consumed_ms = now_ms - (35 * 86_400_000)
        f1 = _make_frame(Harness.ANTIGRAVITY, event_id="evt_pending", session_id="app-1", created_at_ms=now_ms)
        f2 = _make_frame(Harness.ANTIGRAVITY, event_id="evt_direct", session_id="cli-1", created_at_ms=now_ms)
        f3 = _make_frame(Harness.CODEX, event_id="evt_old", session_id="codex-1", created_at_ms=old_consumed_ms)

        await store.upsert_inbox_event(f1, "<artifact_event>pending</artifact_event>", delivered_directly=False)
        await store.upsert_inbox_event(f2, "<artifact_event>direct</artifact_event>", delivered_directly=True)
        await store.upsert_inbox_event(f3, "<artifact_event>old</artifact_event>", delivered_directly=True)

        # Claiming pending inbox for cli-1 returns nothing (already delivered directly)
        cli_events, cli_rem = claim_pending_inbox_events("antigravity", "cli-1", db_path=db_path)
        assert cli_events == [] and cli_rem == 0

        # Claiming pending inbox for app-1 returns evt_pending once
        app_events, app_rem = claim_pending_inbox_events("antigravity", "app-1", db_path=db_path)
        assert [e["event_id"] for e in app_events] == ["evt_pending"]
        assert app_rem == 0

        # Second claim is empty (atomic dedup)
        again, again_rem = claim_pending_inbox_events("antigravity", "app-1", db_path=db_path)
        assert again == [] and again_rem == 0

        # set_inbox_pending resets unacked row so hook can pick it up again
        await store.set_inbox_pending("evt_pending")
        # mark_event_acked_local prevents any further injection
        assert mark_event_acked_local("evt_pending", db_path=db_path) is True
        after_ack, _ = claim_pending_inbox_events("antigravity", "app-1", db_path=db_path)
        assert after_ack == []

        # prune_inbox drops old consumed row while keeping fresh rows
        pruned = await store.prune_inbox(retention_days=30)
        assert pruned == 1
    finally:
        await store.close()


def test_format_inbox_injection_respects_utf8_budget() -> None:
    events = [
        {
            "event_id": f"evt_{i}",
            "artifact_id": "art_1",
            "delivery_id": f"dlv_{i}",
            "artifact_version": 1,
            "prompt_text": f"<artifact_event>{'x' * 500}</artifact_event>",
        }
        for i in range(5)
    ]
    text = format_inbox_injection(events, remaining=2, max_utf8_bytes=1600)
    assert len(text.encode("utf-8")) <= 1600
    assert 'list_artifacts(workflow_status="pending_agent")' in text


async def test_hook_runner_all_harnesses_subagent_isolation_and_fail_open(tmp_path: Path) -> None:
    db_path = tmp_path / "bridge_state.db"

    # Missing DB fails open with valid empty output
    missing_ag = _run_hook_subprocess("antigravity", db_path, json.dumps({"conversationId": "c1"}))
    assert missing_ag.returncode == 0 and json.loads(missing_ag.stdout) == {}
    missing_hm = _run_hook_subprocess("hermes", db_path, json.dumps({"session_id": "h1"}))
    assert missing_hm.returncode == 0 and missing_hm.stdout == ""
    missing_cx = _run_hook_subprocess("codex", db_path, json.dumps({"session_id": "x1"}))
    assert missing_cx.returncode == 0 and json.loads(missing_cx.stdout) == {}

    # Malformed stdin fails open
    bad_cx = _run_hook_subprocess("codex", db_path, "{not-json")
    assert bad_cx.returncode == 0 and json.loads(bad_cx.stdout) == {}

    store = BridgeStateStore(db_path)
    await store.open()
    try:
        await store.upsert_inbox_event(
            _make_frame(Harness.ANTIGRAVITY, event_id="evt_ag", session_id="parent-conv"),
            "<artifact_event>ag payload</artifact_event>",
            delivered_directly=False,
        )
        await store.upsert_inbox_event(
            _make_frame(Harness.HERMES, event_id="evt_hm", session_id="hermes-sess"),
            "<artifact_event>hm payload</artifact_event>",
            delivered_directly=False,
        )
        await store.upsert_inbox_event(
            _make_frame(Harness.CODEX, event_id="evt_cx", session_id="codex-thread"),
            "<artifact_event>cx payload</artifact_event>",
            delivered_directly=False,
        )
    finally:
        await store.close()

    # Subagent must NOT steal parent-conv's event via rootConversationId
    sub_proc = _run_hook_subprocess(
        "antigravity",
        db_path,
        json.dumps({"conversationId": "child-subagent", "rootConversationId": "parent-conv"}),
    )
    assert sub_proc.returncode == 0 and json.loads(sub_proc.stdout) == {}

    # Parent conversation receives injectSteps systemMessage once
    ag_proc = _run_hook_subprocess(
        "antigravity",
        db_path,
        json.dumps({"conversationId": "parent-conv", "rootConversationId": "parent-conv"}),
    )
    assert ag_proc.returncode == 0
    ag_out = json.loads(ag_proc.stdout)
    msg = ag_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "<artifact_event>ag payload</artifact_event>" in msg
    assert ag_out["injectSteps"][0]["systemMessage"]["metadata"] == {"source": "local-artifacts"}

    # Second invocation is empty (no double-injection)
    ag_proc2 = _run_hook_subprocess("antigravity", db_path, json.dumps({"conversationId": "parent-conv"}))
    assert ag_proc2.returncode == 0 and json.loads(ag_proc2.stdout) == {}

    # Hermes receives {"context": ...}
    hm_proc = _run_hook_subprocess("hermes", db_path, json.dumps({"session_id": "hermes-sess"}))
    assert hm_proc.returncode == 0
    hm_out = json.loads(hm_proc.stdout)
    assert "<artifact_event>hm payload</artifact_event>" in hm_out["context"]

    # Codex receives hookSpecificOutput.additionalContext with hookEventName
    cx_proc = _run_hook_subprocess("codex", db_path, json.dumps({"session_id": "codex-thread"}))
    assert cx_proc.returncode == 0
    cx_out = json.loads(cx_proc.stdout)
    assert cx_out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "<artifact_event>cx payload</artifact_event>" in cx_out["hookSpecificOutput"]["additionalContext"]


async def test_dispatcher_inbox_routing_and_warning_log(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    db_path = tmp_path / "bridge_state.db"
    store = BridgeStateStore(db_path)
    await store.open()
    acks: list[dict[str, Any]] = []
    nacks: list[dict[str, Any]] = []

    class _FakeAdapter:
        def __init__(self, result: WakeResult) -> None:
            self._result = result

        def probe_binary(self) -> str | None:
            return "C:/fake/bin.exe"

        async def wake(self, *args: Any, **kwargs: Any) -> WakeResult:
            return self._result

    async def _send_ack(delivery_id: str, lease_id: str, **kwargs: Any) -> bool:
        acks.append({"delivery_id": delivery_id, **kwargs})
        return True

    async def _send_nack(delivery_id: str, lease_id: str, **kwargs: Any) -> bool:
        nacks.append({"delivery_id": delivery_id, **kwargs})
        return True

    async def _send_hb(delivery_id: str, lease_id: str) -> bool:
        return True

    async def _reconcile(event_id: str) -> tuple[bool, dict[str, Any] | None, str]:
        return False, None, ""

    dispatcher = DeliveryDispatcher(
        state_store=store,
        adapters={
            Harness.ANTIGRAVITY: _FakeAdapter(
                WakeResult(
                    outcome=WakeOutcome.QUEUED,
                    accepted=True,
                    diagnostic_code="queued_for_hook_pickup",
                )
            ),
            Harness.HERMES: _FakeAdapter(
                WakeResult(
                    outcome=WakeOutcome.ACCEPTED,
                    accepted=True,
                    diagnostic_code="ok",
                )
            ),
            Harness.CODEX: _FakeAdapter(
                WakeResult(
                    outcome=WakeOutcome.REJECTED,
                    retryable=False,
                    diagnostic_code="exit_nonzero",
                    message="thread locked stderr detail",
                )
            ),
        },
        policy=BridgePolicy(),
        send_ack=_send_ack,
        send_nack=_send_nack,
        send_heartbeat=_send_hb,
        reconcile_event=_reconcile,
    )

    try:
        caplog.set_level(logging.WARNING, logger="local_artifacts.bridge.dispatcher")
        await dispatcher.dispatch(_make_frame(Harness.ANTIGRAVITY, delivery_id="d1", event_id="e1", session_id="app-1"))
        await dispatcher.dispatch(_make_frame(Harness.HERMES, delivery_id="d2", event_id="e2", session_id="hm-1"))
        await dispatcher.dispatch(_make_frame(Harness.CODEX, delivery_id="d3", event_id="e3", session_id="cx-1"))

        # Desktop QUEUED -> pending in inbox
        ev_ag, _ = claim_pending_inbox_events("antigravity", "app-1", db_path=db_path)
        assert [e["event_id"] for e in ev_ag] == ["e1"]
        assert acks[0]["outcome"] == WakeOutcome.QUEUED

        # Direct Hermes ACCEPTED -> NOT pending in inbox (no double-injection)
        ev_hm, _ = claim_pending_inbox_events("hermes", "hm-1", db_path=db_path)
        assert ev_hm == []

        # Rejected Codex with notify_only -> reset to pending so hook picks it up + WARNING logged
        ev_cx, _ = claim_pending_inbox_events("codex", "cx-1", db_path=db_path)
        assert [e["event_id"] for e in ev_cx] == ["e3"]
        assert nacks[0]["error"] == "exit_nonzero"
        assert any("thread locked stderr detail" in r.message for r in caplog.records)
    finally:
        await store.close()


async def test_cli_wait_wakes_on_arrival_and_times_out(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "bridge_state.db"
    store = BridgeStateStore(db_path)
    await store.open()
    try:
        # Timeout returns 124 cleanly
        rc_to = cli_main(
            [
                "wait",
                "--harness",
                "antigravity",
                "--session-id",
                "sess-wait",
                "--timeout",
                "0.15",
                "--interval",
                "0.05",
                "--db",
                str(db_path),
                "--json",
            ]
        )
        assert rc_to == 124
        out_to = json.loads(capsys.readouterr().out)
        assert out_to["timeout"] is True

        # Arrival in background wakes wait promptly with exit 0
        def _insert_soon() -> None:
            async def _go() -> None:
                await asyncio.sleep(0.15)
                s = BridgeStateStore(db_path)
                await s.open()
                try:
                    await s.upsert_inbox_event(
                        _make_frame(Harness.ANTIGRAVITY, event_id="evt_wait_ok", session_id="sess-wait", artifact_id="art_w"),
                        "<artifact_event>woke</artifact_event>",
                        delivered_directly=False,
                    )
                finally:
                    await s.close()

            asyncio.run(_go())

        t = threading.Thread(target=_insert_soon)
        t.start()
        t0 = time.monotonic()
        rc_ok = cli_main(
            [
                "wait",
                "--artifact",
                "art_w",
                "--harness",
                "antigravity",
                "--session-id",
                "sess-wait",
                "--timeout",
                "3.0",
                "--interval",
                "0.05",
                "--db",
                str(db_path),
                "--json",
            ]
        )
        elapsed = time.monotonic() - t0
        t.join(timeout=3.0)
        assert rc_ok == 0
        assert elapsed < 1.5
        out_ok = json.loads(capsys.readouterr().out)
        assert out_ok["ok"] is True
        assert out_ok["events"][0]["event_id"] == "evt_wait_ok"
    finally:
        await store.close()


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_resolve_default_bridge_db_path_matches_client_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    for var in (
        "LOCAL_ARTIFACTS_CONFIG_DIR",
        "LOCAL_ARTIFACTS_STATE_DIR",
        "LOCAL_ARTIFACTS_CONFIG",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(sys, "platform", platform)

    if platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    elif platform == "linux":
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_cfg"))
        monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg_state"))

    assert resolve_default_bridge_db_path() == ClientConfig.load().bridge_db_path

    # LOCAL_ARTIFACTS_CONFIG_DIR affects config path everywhere and state_dir on win32
    cfg_dir = tmp_path / "custom_cfg"
    monkeypatch.setenv("LOCAL_ARTIFACTS_CONFIG_DIR", str(cfg_dir))
    assert resolve_default_bridge_db_path() == ClientConfig.load().bridge_db_path

    # LOCAL_ARTIFACTS_STATE_DIR always beats config.toml even when config_path is passed
    cfg_file = tmp_path / "explicit.toml"
    toml_state = tmp_path / "from_toml"
    env_state = tmp_path / "from_env"
    cfg_file.write_text(f'state_dir = "{toml_state.as_posix()}"\n', encoding="utf-8")
    assert resolve_default_bridge_db_path(cfg_file) == ClientConfig.load(cfg_file).bridge_db_path

    monkeypatch.setenv("LOCAL_ARTIFACTS_STATE_DIR", str(env_state))
    assert resolve_default_bridge_db_path(cfg_file) == ClientConfig.load(cfg_file).bridge_db_path
    assert resolve_default_bridge_db_path(cfg_file) == env_state / "bridge_state.db"


async def test_budget_truncation_never_drops_overflow_or_renders_zero_events(tmp_path: Path) -> None:
    # Direct format_inbox_injection edge case: idx == 0 between (budget - footer) and budget
    two_events = [
        {
            "event_id": "evt_0",
            "artifact_id": "art_1",
            "delivery_id": "dlv_0",
            "artifact_version": 1,
            "prompt_text": f"<artifact_event>{'a' * 340}</artifact_event>",
        },
        {
            "event_id": "evt_1",
            "artifact_id": "art_1",
            "delivery_id": "dlv_1",
            "artifact_version": 1,
            "prompt_text": f"<artifact_event>{'b' * 340}</artifact_event>",
        },
    ]
    rendered = format_inbox_injection(two_events, remaining=0, max_utf8_bytes=800)
    assert len(rendered.encode("utf-8")) <= 800
    assert "evt_0" in rendered
    assert 'list_artifacts(workflow_status="pending_agent")' in rendered

    # Claiming near byte budget only marks fitting leading rows injected; overflow stays pending
    db_path = tmp_path / "bridge_state.db"
    store = BridgeStateStore(db_path)
    await store.open()
    try:
        base_ms = 1_760_000_000_000
        for i in range(3):
            await store.upsert_inbox_event(
                _make_frame(
                    Harness.CODEX,
                    delivery_id=f"dlv_{i}",
                    event_id=f"evt_{i}",
                    session_id="budget-sess",
                    created_at_ms=base_ms + i,
                ),
                f'<artifact_event event_id="evt_{i}">{chr(97 + i) * 300}</artifact_event>',
                delivered_directly=False,
            )

        first_batch, rem1 = claim_pending_inbox_events(
            "codex",
            "budget-sess",
            db_path=db_path,
            limit=5,
            max_utf8_bytes=1200,
        )
        assert len(first_batch) == 2
        assert rem1 == 1
        text1 = format_inbox_injection(first_batch, rem1, max_utf8_bytes=1200)
        assert len(text1.encode("utf-8")) <= 1200
        assert 'event_id="evt_0"' in text1
        assert 'event_id="evt_1"' in text1
        assert 'event_id="evt_2"' not in text1

        # Remaining rows are still pending and delivered on subsequent claims
        seen = {e["event_id"] for e in first_batch}
        while len(seen) < 3:
            nxt, _ = claim_pending_inbox_events(
                "codex",
                "budget-sess",
                db_path=db_path,
                limit=5,
                max_utf8_bytes=1200,
            )
            assert nxt
            seen.update(e["event_id"] for e in nxt)
        assert seen == {"evt_0", "evt_1", "evt_2"}
    finally:
        await store.close()


async def test_hook_runner_bad_cli_args_and_oversized_stdin_fail_open(tmp_path: Path) -> None:
    db_path = tmp_path / "bridge_state.db"
    store = BridgeStateStore(db_path)
    await store.open()
    try:
        await store.upsert_inbox_event(
            _make_frame(Harness.CODEX, event_id="evt_big", session_id="cx-big"),
            "<artifact_event>payload</artifact_event>",
            delivered_directly=False,
        )
    finally:
        await store.close()

    # Unknown flag is tolerated via parse_known_args and exits 0
    unknown_proc = subprocess.run(
        [sys.executable, "-m", "local_artifacts.hook_runner", "codex", "--db", str(db_path), "--unknown-flag"],
        input=json.dumps({"session_id": "none"}),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert unknown_proc.returncode == 0
    assert json.loads(unknown_proc.stdout) == {}

    # Invalid harness / bad flag value exits 0 (SystemExit caught)
    bad_harness = subprocess.run(
        [sys.executable, "-m", "local_artifacts.hook_runner", "not-a-harness"],
        input="{}",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad_harness.returncode == 0

    bad_limit = subprocess.run(
        [sys.executable, "-m", "local_artifacts.hook_runner", "codex", "--limit", "not-an-int"],
        input="{}",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert bad_limit.returncode == 0

    # Oversized stdin fails open with empty response and leaves event unclaimed
    oversized = json.dumps({"session_id": "cx-big", "pad": "x" * (_MAX_STDIN_CHARS + 32)})
    big_proc = _run_hook_subprocess("codex", db_path, oversized)
    assert big_proc.returncode == 0
    assert json.loads(big_proc.stdout) == {}
    remaining_events, _ = claim_pending_inbox_events("codex", "cx-big", db_path=db_path)
    assert [e["event_id"] for e in remaining_events] == ["evt_big"]


async def test_dispatcher_inject_source_provenance_retries_and_hook_dedup(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "bridge_state.db"
    store = BridgeStateStore(db_path)
    await store.open()
    wake_calls: dict[str, int] = {}
    outcomes: dict[str, list[WakeResult]] = {}
    acks: list[dict[str, Any]] = []
    nacks: list[dict[str, Any]] = []

    class _ScriptedAdapter:
        def probe_binary(self) -> str | None:
            return "C:/fake/bin.exe"

        async def wake(self, frame: DeliveryDispatchFrame, *args: Any, **kwargs: Any) -> WakeResult:
            key = frame.event.event_id
            wake_calls[key] = wake_calls.get(key, 0) + 1
            queue = outcomes.get(key, [])
            return queue.pop(0) if queue else WakeResult(outcome=WakeOutcome.ACCEPTED, accepted=True)

    async def _send_ack(delivery_id: str, lease_id: str, **kwargs: Any) -> bool:
        acks.append({"delivery_id": delivery_id, **kwargs})
        return True

    async def _send_nack(delivery_id: str, lease_id: str, **kwargs: Any) -> bool:
        nacks.append({"delivery_id": delivery_id, **kwargs})
        return True

    async def _send_hb(delivery_id: str, lease_id: str) -> bool:
        return True

    async def _reconcile(event_id: str) -> tuple[bool, dict[str, Any] | None, str]:
        return False, None, ""

    dispatcher = DeliveryDispatcher(
        state_store=store,
        adapters={Harness.HERMES: _ScriptedAdapter(), Harness.CODEX: _ScriptedAdapter()},
        policy=BridgePolicy(),
        send_ack=_send_ack,
        send_nack=_send_nack,
        send_heartbeat=_send_hb,
        reconcile_event=_reconcile,
    )

    try:
        # (a) Retryable rejection resets row to pending so hooks pick it up in busy sessions;
        #     if no hook claims it before retry, Attempt 2 still wakes normally.
        outcomes["evt_r1"] = [
            WakeResult(outcome=WakeOutcome.REJECTED, retryable=True, diagnostic_code="paused_behind_turn"),
            WakeResult(outcome=WakeOutcome.ACCEPTED, accepted=True, diagnostic_code="ok"),
        ]
        await dispatcher.dispatch(
            _make_frame(Harness.HERMES, delivery_id="dlv_r1", event_id="evt_r1", session_id="hm-r", attempt=1)
        )
        assert wake_calls["evt_r1"] == 1
        assert nacks[0]["retryable"] is True
        await dispatcher.dispatch(
            _make_frame(Harness.HERMES, delivery_id="dlv_r2", event_id="evt_r1", session_id="hm-r", attempt=2)
        )
        assert wake_calls["evt_r1"] == 2
        assert acks[-1]["delivery_id"] == "dlv_r2"
        assert acks[-1]["outcome"] == WakeOutcome.ACCEPTED

        # (a2) Retryable rejection -> hook claims while busy -> Attempt 2 skips wake with ACK(QUEUED)
        outcomes["evt_r_hook"] = [
            WakeResult(outcome=WakeOutcome.REJECTED, retryable=True, diagnostic_code="paused_behind_turn"),
        ]
        await dispatcher.dispatch(
            _make_frame(Harness.HERMES, delivery_id="dlv_rh1", event_id="evt_r_hook", session_id="hm-rh", attempt=1)
        )
        assert wake_calls["evt_r_hook"] == 1
        hook_ev, _ = claim_pending_inbox_events("hermes", "hm-rh", db_path=db_path)
        assert [e["event_id"] for e in hook_ev] == ["evt_r_hook"]
        assert hook_ev[0]["inject_source"] == "hook"
        await dispatcher.dispatch(
            _make_frame(Harness.HERMES, delivery_id="dlv_rh2", event_id="evt_r_hook", session_id="hm-rh", attempt=2)
        )
        assert wake_calls["evt_r_hook"] == 1
        assert acks[-1]["delivery_id"] == "dlv_rh2"
        assert acks[-1]["outcome"] == WakeOutcome.QUEUED

        # (b) Real hook claim (inject_source='hook') skips wake on both attempt=1 and attempt=2
        for attempt_num, dlv_id, evt_id in ((1, "dlv_h1", "evt_h1"), (2, "dlv_h2", "evt_h2")):
            f_hook = _make_frame(Harness.CODEX, delivery_id=dlv_id, event_id=evt_id, session_id="cx-h")
            await store.upsert_inbox_event(f_hook, f"<artifact_event>{evt_id}</artifact_event>", delivered_directly=False)
            claimed, _ = claim_pending_inbox_events("codex", "cx-h", db_path=db_path)
            assert [e["event_id"] for e in claimed] == [evt_id]
            assert claimed[0]["inject_source"] == "hook"

            await dispatcher.dispatch(
                _make_frame(
                    Harness.CODEX,
                    delivery_id=f"{dlv_id}_d",
                    event_id=evt_id,
                    session_id="cx-h",
                    attempt=attempt_num,
                )
            )
            assert wake_calls.get(evt_id, 0) == 0
            assert acks[-1]["outcome"] == WakeOutcome.QUEUED

        # (c) UNKNOWN -> user-confirmed replay (confirm_generation=1) actually wakes again
        outcomes["evt_u1"] = [
            WakeResult(outcome=WakeOutcome.UNKNOWN, retryable=False, diagnostic_code="timeout"),
            WakeResult(outcome=WakeOutcome.ACCEPTED, accepted=True, diagnostic_code="ok"),
        ]
        await dispatcher.dispatch(
            _make_frame(
                Harness.HERMES,
                delivery_id="dlv_u1",
                event_id="evt_u1",
                session_id="hm-u",
                attempt=1,
                confirm_generation=0,
            )
        )
        assert wake_calls["evt_u1"] == 1
        assert nacks[-1]["uncertain"] is True

        await dispatcher.dispatch(
            _make_frame(
                Harness.HERMES,
                delivery_id="dlv_u1",
                event_id="evt_u1",
                session_id="hm-u",
                attempt=2,
                confirm_generation=1,
            )
        )
        assert wake_calls["evt_u1"] == 2
        assert acks[-1]["outcome"] == WakeOutcome.ACCEPTED

        # (d) Guarded set_inbox_pending never clobbers a hook claim with a mismatched timestamp
        f_guard = _make_frame(Harness.CODEX, delivery_id="dlv_g", event_id="evt_g", session_id="cx-g")
        _, _, _, tentative_ts = await store.upsert_inbox_event(f_guard, "p", delivered_directly=False)
        assert tentative_ts is None
        claimed_g, _ = claim_pending_inbox_events("codex", "cx-g", db_path=db_path)
        assert [e["event_id"] for e in claimed_g] == ["evt_g"]
        wrong_ts = int(claimed_g[0]["injected_at_ms"]) - 12345
        await store.set_inbox_pending("evt_g", expected_injected_at_ms=wrong_ts)
        still_claimed, _ = claim_pending_inbox_events("codex", "cx-g", db_path=db_path)
        assert still_claimed == []
    finally:
        await store.close()


async def test_state_store_migrates_legacy_session_inbox_without_inject_source(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_bridge.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE session_inbox (
                event_id TEXT PRIMARY KEY,
                delivery_id TEXT NOT NULL,
                artifact_id TEXT NOT NULL,
                artifact_title TEXT NOT NULL DEFAULT '',
                artifact_url TEXT NOT NULL DEFAULT '',
                artifact_version INTEGER NOT NULL DEFAULT 1,
                harness TEXT NOT NULL,
                session_id TEXT NOT NULL,
                event_type TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL DEFAULT '',
                prompt_text TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                injected_at_ms INTEGER,
                acked_at_ms INTEGER
            );
            INSERT INTO session_inbox VALUES (
                'evt_legacy', 'dlv_l', 'art_l', 'Legacy', 'https://example.test/a/art_l',
                1, 'codex', 'cx-legacy', 'user_submit', 'submit', 'old prompt', 1760000000000, NULL, NULL
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = BridgeStateStore(db_path)
    await store.open()
    try:
        events, rem = claim_pending_inbox_events("codex", "cx-legacy", db_path=db_path)
        assert [e["event_id"] for e in events] == ["evt_legacy"]
        assert events[0]["inject_source"] == "hook"
        assert rem == 0
    finally:
        await store.close()

    check_conn = sqlite3.connect(str(db_path))
    try:
        cols = {row[1] for row in check_conn.execute("PRAGMA table_info(session_inbox)").fetchall()}
        assert "inject_source" in cols
        versions = {row[0] for row in check_conn.execute("SELECT version FROM schema_migrations").fetchall()}
        assert 3 in versions
    finally:
        check_conn.close()


async def test_inbox_sync_query_plan_uses_covering_index(tmp_path: Path) -> None:
    db_path = tmp_path / "bridge_state.db"
    store = BridgeStateStore(db_path)
    await store.open()
    await store.close()

    conn = sqlite3.connect(str(db_path))
    try:
        probe_plan = " | ".join(
            str(r[3])
            for r in conn.execute(
                f"EXPLAIN QUERY PLAN {_PENDING_PROBE_SQL[(True, True, False)]}",
                ("antigravity", "sess-1"),
            ).fetchall()
        )
        select_plan = " | ".join(
            str(r[3])
            for r in conn.execute(
                f"EXPLAIN QUERY PLAN {_PENDING_SELECT_SQL[(True, True, False)]}",
                ("antigravity", "sess-1", 5),
            ).fetchall()
        )
        assert "COVERING INDEX idx_session_inbox_pending" in probe_plan
        assert "idx_session_inbox_pending" in select_plan
    finally:
        conn.close()
