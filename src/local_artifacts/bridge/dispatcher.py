"""Per-binding FIFO delivery dispatcher with lease heartbeat and replay reconciliation."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from local_artifacts.bridge.discovery import is_batch_shim
from local_artifacts.bridge.prompt_builder import build_wake_prompt
from local_artifacts.bridge.state_store import BridgeStateStore, LedgerEntry
from local_artifacts.core.config import BridgePolicy
from local_artifacts.core.constants import (
    DEFAULT_LEASE_HEARTBEAT_INTERVAL_MS,
    DEFAULT_MAX_IN_FLIGHT,
    Harness,
    LedgerState,
    WakeOutcome,
)
from local_artifacts.core.contracts import WakeAdapter
from local_artifacts.core.protocol import DeliveryDispatchFrame

logger = logging.getLogger(__name__)

SendAckFn = Callable[..., Awaitable[bool]]
SendNackFn = Callable[..., Awaitable[bool]]
SendHeartbeatFn = Callable[[str, str], Awaitable[bool]]
ReconcileEventFn = Callable[[str], Awaitable[tuple[bool, dict[str, Any] | None, str]]]


@dataclass
class _ActiveLease:
    delivery_id: str
    lease_id: str
    lost: asyncio.Event = field(default_factory=asyncio.Event)
    heartbeat_task: asyncio.Task[None] | None = None


class DeliveryDispatcher:
    """Dispatches WS deliveries with strict per-binding FIFO and global concurrency caps."""

    def __init__(
        self,
        *,
        state_store: BridgeStateStore,
        adapters: Mapping[Harness, WakeAdapter],
        policy: BridgePolicy,
        send_ack: SendAckFn,
        send_nack: SendNackFn,
        send_heartbeat: SendHeartbeatFn,
        reconcile_event: ReconcileEventFn,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        wake_timeout_sec: int = 540,
        heartbeat_interval_sec: float = DEFAULT_LEASE_HEARTBEAT_INTERVAL_MS / 1000.0,
    ) -> None:
        self._state = state_store
        self._adapters = dict(adapters)
        self._policy = policy
        self._send_ack = send_ack
        self._send_nack = send_nack
        self._send_heartbeat = send_heartbeat
        self._reconcile_event = reconcile_event
        self._sem = asyncio.Semaphore(max(1, max_in_flight))
        self._wake_timeout_sec = wake_timeout_sec
        self._heartbeat_interval_sec = max(0.01, float(heartbeat_interval_sec))

        self._binding_locks: dict[str, asyncio.Lock] = {}
        self._binding_lock_refs: dict[str, int] = {}
        self._active_leases: dict[tuple[str, str], _ActiveLease] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def active_lease_count(self) -> int:
        return len(self._active_leases)

    @staticmethod
    def _is_usable_binary(adapter: WakeAdapter) -> bool:
        path = adapter.probe_binary()
        if path is None:
            return False
        return not is_batch_shim(path)

    def available_harnesses(self) -> list[Harness]:
        return [h for h, adapter in self._adapters.items() if self._is_usable_binary(adapter)]

    def adapter_availability(self) -> dict[str, bool]:
        return {h.value: self._is_usable_binary(adapter) for h, adapter in self._adapters.items()}

    def _acquire_binding_lock(self, binding_id: str) -> asyncio.Lock:
        lock = self._binding_locks.get(binding_id)
        if lock is None:
            lock = asyncio.Lock()
            self._binding_locks[binding_id] = lock
            self._binding_lock_refs[binding_id] = 0
        self._binding_lock_refs[binding_id] = self._binding_lock_refs.get(binding_id, 0) + 1
        return lock

    def _release_binding_lock(self, binding_id: str) -> None:
        refs = self._binding_lock_refs.get(binding_id, 0) - 1
        if refs <= 0:
            self._binding_lock_refs.pop(binding_id, None)
            self._binding_locks.pop(binding_id, None)
        else:
            self._binding_lock_refs[binding_id] = refs

    def handle_lease_lost(self, delivery_id: str, lease_id: str) -> None:
        """Stop lease heartbeat immediately when server reports ``delivery.lease_lost``."""
        active = self._active_leases.get((delivery_id, lease_id))
        if active is None:
            return
        active.lost.set()
        if active.heartbeat_task is not None and not active.heartbeat_task.done():
            active.heartbeat_task.cancel()
        logger.warning("Lease lost for delivery_id=%s lease_id=%s", delivery_id, lease_id)

    def submit_dispatch(self, frame: DeliveryDispatchFrame) -> asyncio.Task[None]:
        """Schedule dispatch handling in the background and track the task."""
        task = asyncio.create_task(self.dispatch(frame))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def wait_idle(self) -> None:
        while self._tasks:
            pending = list(self._tasks)
            await asyncio.gather(*pending, return_exceptions=True)

    async def shutdown(self) -> None:
        for active in list(self._active_leases.values()):
            active.lost.set()
            if active.heartbeat_task is not None and not active.heartbeat_task.done():
                active.heartbeat_task.cancel()
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def _send_ack_or_enqueue(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        outcome: WakeOutcome = WakeOutcome.ACCEPTED,
        resolved_session_id: str | None = None,
        expected_binding_revision: int | None = None,
    ) -> None:
        ok = False
        try:
            ok = await self._send_ack(
                delivery_id,
                lease_id,
                outcome=outcome,
                resolved_session_id=resolved_session_id,
                expected_binding_revision=expected_binding_revision,
            )
        except Exception as exc:  # noqa: BLE001 - user/transport callback boundary
            logger.warning("ACK send failed for delivery_id=%s: %s", delivery_id, type(exc).__name__)
        if not ok:
            await self._state.enqueue_pending_ack(
                delivery_id,
                lease_id,
                outcome=outcome,
                resolved_session_id=resolved_session_id,
                expected_binding_revision=expected_binding_revision,
            )

    async def _send_nack_or_enqueue(
        self,
        delivery_id: str,
        lease_id: str,
        *,
        retryable: bool,
        uncertain: bool,
        error: str,
    ) -> None:
        ok = False
        try:
            ok = await self._send_nack(
                delivery_id,
                lease_id,
                retryable=retryable,
                uncertain=uncertain,
                error=error,
            )
        except Exception as exc:  # noqa: BLE001 - user/transport callback boundary
            logger.warning("NACK send failed for delivery_id=%s: %s", delivery_id, type(exc).__name__)
        if not ok:
            await self._state.enqueue_pending_nack(
                delivery_id,
                lease_id,
                retryable=retryable,
                uncertain=uncertain,
                error=error,
            )

    async def _heartbeat_loop(self, active: _ActiveLease) -> None:
        try:
            while not active.lost.is_set():
                try:
                    await asyncio.wait_for(
                        active.lost.wait(),
                        timeout=self._heartbeat_interval_sec,
                    )
                    break
                except TimeoutError:
                    pass
                if active.lost.is_set():
                    break
                try:
                    alive = await self._send_heartbeat(active.delivery_id, active.lease_id)
                except Exception:  # noqa: BLE001 - treat unexpected transient callback error as retryable
                    logger.warning(
                        "Unexpected error in heartbeat loop for delivery_id=%s lease_id=%s",
                        active.delivery_id,
                        active.lease_id,
                        exc_info=True,
                    )
                    alive = True
                if not alive:
                    active.lost.set()
                    break
        except asyncio.CancelledError:
            return

    async def dispatch(self, frame: DeliveryDispatchFrame) -> None:
        """Process a single ``delivery.dispatch`` frame with FIFO ordering and crash safety."""
        delivery_id = frame.delivery_id
        lease_id = frame.lease_id

        # Start lease heartbeat immediately upon receipt so frames waiting behind an active
        # turn on the same binding do not lose their lease while queued locally.
        lease_key = (delivery_id, lease_id)
        active = _ActiveLease(delivery_id=delivery_id, lease_id=lease_id)
        self._active_leases[lease_key] = active
        hb_task = asyncio.create_task(self._heartbeat_loop(active))
        active.heartbeat_task = hb_task

        binding_lock = self._acquire_binding_lock(frame.target.binding_id)
        try:
            async with binding_lock:
                if active.lost.is_set():
                    logger.info("Skipping dispatch for delivery_id=%s; lease lost while queued", delivery_id)
                    return
                async with self._sem:
                    if active.lost.is_set():
                        logger.info("Skipping dispatch for delivery_id=%s; lease lost waiting for slot", delivery_id)
                        return
                    await self._dispatch_locked(frame)
        finally:
            self._release_binding_lock(frame.target.binding_id)
            active.lost.set()
            if not hb_task.done():
                hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)
            if self._active_leases.get(lease_key) is active:
                self._active_leases.pop(lease_key, None)

    async def _handle_replayed_delivery(
        self,
        frame: DeliveryDispatchFrame,
        existing: LedgerEntry,
    ) -> bool:
        delivery_id = frame.delivery_id
        lease_id = frame.lease_id

        # Replay of already-accepted or completed delivery -> do NOT re-invoke, re-send ACK!
        if existing.state in {LedgerState.ACCEPTED, LedgerState.COMPLETED}:
            logger.info("Replayed delivery_id=%s already in state=%s; re-ACKing", delivery_id, existing.state.value)
            await self._send_ack_or_enqueue(
                delivery_id,
                lease_id,
                outcome=existing.outcome or WakeOutcome.ACCEPTED,
                resolved_session_id=existing.resolved_session_id,
                expected_binding_revision=existing.expected_binding_revision,
            )
            return True

        # Replay of invoking/unknown delivery -> reconcile with server first!
        if existing.state in {LedgerState.INVOKING, LedgerState.UNKNOWN}:
            acked, _, rec_err = await self._reconcile_event(frame.event.event_id)
            if acked:
                logger.info("Reconciled delivery_id=%s as already acked by agent", delivery_id)
                await self._state.mark_inbox_acked(frame.event.event_id)
                await self._state.mark_completed(
                    delivery_id,
                    lease_id=lease_id,
                    outcome=WakeOutcome.COMPLETED,
                )
                await self._send_ack_or_enqueue(
                    delivery_id,
                    lease_id,
                    outcome=WakeOutcome.COMPLETED,
                )
                return True

            user_confirmed = frame.confirm_generation > existing.last_confirm_generation
            if not user_confirmed and not self._policy.auto_retry_uncertain:
                err_msg = rec_err or "previous_invocation_uncertain"
                logger.warning(
                    "Marking replayed delivery_id=%s unknown (confirm_gen=%d <= %d, auto_retry_uncertain=False)",
                    delivery_id,
                    frame.confirm_generation,
                    existing.last_confirm_generation,
                )
                await self._state.mark_unknown(delivery_id, lease_id=lease_id, error=err_msg)
                await self._send_nack_or_enqueue(
                    delivery_id,
                    lease_id,
                    retryable=False,
                    uncertain=True,
                    error=err_msg,
                )
                return True

        return False

    async def _dispatch_locked(self, frame: DeliveryDispatchFrame) -> None:
        delivery_id = frame.delivery_id
        lease_id = frame.lease_id

        existing = await self._state.record_received(frame)
        if await self._handle_replayed_delivery(frame, existing):
            return

        adapter = self._adapters.get(frame.target.harness)
        if adapter is None:
            await self._state.mark_failed(
                delivery_id,
                lease_id=lease_id,
                error="adapter_unavailable",
            )
            await self._send_nack_or_enqueue(
                delivery_id,
                lease_id,
                retryable=False,
                uncertain=False,
                error=f"adapter_unavailable:{frame.target.harness.value}",
            )
            return

        try:
            # CRITICAL GATE: persist `invoking` (and confirm_generation) BEFORE spawning any child!
            await self._state.mark_invoking(
                delivery_id,
                lease_id=lease_id,
                attempt=frame.attempt,
                confirm_generation=frame.confirm_generation,
            )

            prompt = build_wake_prompt(frame)
            # Persist in local session_inbox BEFORE invoking the adapter. Mark injected_at_ms
            # tentatively so a concurrent CLI wake does not double-inject via its own hook;
            # clear back to pending (guarded by tentative_ts) if queued or permanently rejected.
            prev_injected_at_ms, prev_acked_at_ms, prev_inject_source, tentative_ts = (
                await self._state.upsert_inbox_event(frame, prompt, delivered_directly=True)
            )
            if prev_acked_at_ms is not None:
                logger.info(
                    "Skipping wake for delivery_id=%s; event_id=%s already acked locally",
                    delivery_id,
                    frame.event.event_id,
                )
                await self._state.mark_completed(
                    delivery_id,
                    lease_id=lease_id,
                    outcome=WakeOutcome.COMPLETED,
                )
                await self._send_ack_or_enqueue(
                    delivery_id,
                    lease_id,
                    outcome=WakeOutcome.COMPLETED,
                )
                return
            if prev_inject_source == "hook":
                logger.info(
                    "Skipping wake for delivery_id=%s (attempt=%d); event_id=%s already claimed by hook",
                    delivery_id,
                    frame.attempt,
                    frame.event.event_id,
                )
                await self._state.mark_accepted(
                    delivery_id,
                    lease_id=lease_id,
                    outcome=WakeOutcome.QUEUED,
                )
                await self._send_ack_or_enqueue(
                    delivery_id,
                    lease_id,
                    outcome=WakeOutcome.QUEUED,
                )
                return
            reset_expected_ts = (
                tentative_ts
                if tentative_ts is not None
                else (prev_injected_at_ms if prev_inject_source == "direct" else None)
            )
            result = await adapter.wake(
                frame,
                prompt,
                self._policy,
                timeout_sec=self._wake_timeout_sec,
            )
        except asyncio.CancelledError:
            await self._state.mark_unknown(
                delivery_id,
                lease_id=lease_id,
                error="dispatcher_cancelled",
            )
            raise
        except Exception as exc:
            err_msg = f"adapter_exception:{type(exc).__name__}"
            logger.exception("Unexpected error waking delivery_id=%s", delivery_id)
            await self._state.mark_unknown(delivery_id, lease_id=lease_id, error=err_msg)
            await self._send_nack_or_enqueue(
                delivery_id,
                lease_id,
                retryable=False,
                uncertain=True,
                error=err_msg,
            )
            return

        if result.accepted:
            if result.diagnostic_code == "queued_for_hook_pickup":
                if reset_expected_ts is not None:
                    await self._state.set_inbox_pending(
                        frame.event.event_id,
                        expected_injected_at_ms=reset_expected_ts,
                    )
                logger.info(
                    "Queued delivery_id=%s (harness=%s) in local session_inbox for hook pickup",
                    delivery_id,
                    frame.target.harness.value,
                )
            expected_rev = (
                frame.target.binding_revision if result.resolved_session_id else None
            )
            if result.outcome == WakeOutcome.COMPLETED:
                await self._state.mark_completed(
                    delivery_id,
                    lease_id=lease_id,
                    outcome=result.outcome,
                    resolved_session_id=result.resolved_session_id,
                    expected_binding_revision=expected_rev,
                )
            else:
                await self._state.mark_accepted(
                    delivery_id,
                    lease_id=lease_id,
                    outcome=result.outcome,
                    resolved_session_id=result.resolved_session_id,
                    expected_binding_revision=expected_rev,
                )
            await self._send_ack_or_enqueue(
                delivery_id,
                lease_id,
                outcome=result.outcome,
                resolved_session_id=result.resolved_session_id,
                expected_binding_revision=expected_rev,
            )
        elif result.outcome == WakeOutcome.UNKNOWN:
            snippet = " ".join((result.message or "").split())[:240]
            logger.warning(
                "Wake outcome unknown for delivery_id=%s harness=%s code=%s retryable=%s detail=%s",
                delivery_id,
                frame.target.harness.value,
                result.diagnostic_code or "unknown",
                result.retryable,
                snippet,
            )
            err_msg = result.diagnostic_code or result.message or "wake_outcome_unknown"
            await self._state.mark_unknown(delivery_id, lease_id=lease_id, error=err_msg)
            await self._send_nack_or_enqueue(
                delivery_id,
                lease_id,
                retryable=False,
                uncertain=True,
                error=err_msg,
            )
        else:
            snippet = " ".join((result.message or "").split())[:240]
            logger.warning(
                "Wake rejected for delivery_id=%s harness=%s code=%s retryable=%s detail=%s",
                delivery_id,
                frame.target.harness.value,
                result.diagnostic_code or "wake_rejected",
                result.retryable,
                snippet,
            )
            on_closed = str((frame.target.fallback_target or {}).get("on_closed", "notify_only"))
            if (
                on_closed == "notify_only"
                and reset_expected_ts is not None
                and result.diagnostic_code
                not in {
                    "invalid_session_id",
                    "invalid_profile",
                    "invalid_project_id",
                    "batch_shim_unsafe",
                }
            ):
                await self._state.set_inbox_pending(
                    frame.event.event_id,
                    expected_injected_at_ms=reset_expected_ts,
                )
            err_msg = result.diagnostic_code or result.message or "wake_rejected"
            await self._state.mark_failed(delivery_id, lease_id=lease_id, error=err_msg)
            await self._send_nack_or_enqueue(
                delivery_id,
                lease_id,
                retryable=result.retryable,
                uncertain=False,
                error=err_msg,
            )
