"""Tests for local session_inbox, pure-stdlib hook runner, deferred pickup, and wait CLI."""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from local_artifacts.bridge.dispatcher import DeliveryDispatcher
from local_artifacts.bridge.state_store import BridgeStateStore
from local_artifacts.core.config import BridgePolicy
from local_artifacts.core.constants import Harness, WakeOutcome
from local_artifacts.core.models import WakeResult
from local_artifacts.core.protocol import (
    DeliveryDispatchFrame,
    DispatchArtifactInfo,
    DispatchEventInfo,
    DispatchTargetInfo,
)
from local_artifacts.inbox_sync import (
    claim_pending_inbox_events,
    format_inbox_injection,
    mark_event_acked_local,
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
    created_at_ms: int = 1_760_000_000_000,
) -> DeliveryDispatchFrame:
    return DeliveryDispatchFrame(
        delivery_id=delivery_id,
        lease_id="lse_1",
        attempt=1,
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

    # Codex receives hookSpecificOutput.additionalContext
    cx_proc = _run_hook_subprocess("codex", db_path, json.dumps({"session_id": "codex-thread"}))
    assert cx_proc.returncode == 0
    cx_out = json.loads(cx_proc.stdout)
    assert cx_out["hookSpecificOutput"]["hook_event_name"] == "UserPromptSubmit"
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
