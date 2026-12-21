"""HTTP fallback and reconciliation client helpers for the bridge daemon."""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_LEASE_LOST_HTTP_STATUSES = frozenset({404, 409})
_PERMANENT_ERROR_HTTP_STATUSES = frozenset({400, 422})


class DeliverySendResult(StrEnum):
    """Classified outcome of sending a delivery ACK or NACK over WS or HTTP."""

    OK = "ok"
    LEASE_LOST = "lease_lost"
    PERMANENT_ERROR = "permanent_error"
    TRANSIENT_ERROR = "transient_error"


def is_lease_lost_http_status(status: int) -> bool:
    return status in _LEASE_LOST_HTTP_STATUSES


def is_permanent_http_error(status: int) -> bool:
    return status in _PERMANENT_ERROR_HTTP_STATUSES


async def query_event_ack_status(
    *,
    server_url: str,
    event_id: str,
    agent_token: str = "",
    bridge_token: str = "",
    client_id: str = "",
    http_client: httpx.AsyncClient | None = None,
    timeout_sec: float = 10.0,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Reconcile an event using the bridge-scoped endpoint (fallback to agent endpoint only).

    Uses ``GET /api/v1/bridge/events/{event_id}`` with ``bridge_token`` when available so
    bridges never need ``agent_token``. Falls back to ``GET /api/v1/events/{event_id}`` only
    when ``agent_token`` is explicitly configured without a ``bridge_token``.

    Returns ``(acked_by_agent, event_payload, error_message)``.
    """
    if not server_url:
        return False, None, "reconciliation_server_url_missing"

    if bridge_token:
        url = f"{server_url.rstrip('/')}/api/v1/bridge/events/{event_id}"
        headers = {"Authorization": f"Bearer {bridge_token}"}
        if client_id:
            headers["X-Bridge-Client-Id"] = client_id
    elif agent_token:
        url = f"{server_url.rstrip('/')}/api/v1/events/{event_id}"
        headers = {"Authorization": f"Bearer {agent_token}"}
    else:
        return False, None, "reconciliation_token_missing"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=timeout_sec)
    try:
        resp = await client.get(url, headers=headers, timeout=timeout_sec)
        if resp.status_code != 200:
            return False, None, f"reconcile_http_{resp.status_code}"
        data = resp.json()
        if not isinstance(data, dict):
            return False, None, "reconcile_invalid_payload"
        acked_at = data.get("acked_by_agent_at_ms")
        return acked_at is not None, data, ""
    except (httpx.HTTPError, ValueError) as exc:
        return False, None, f"reconcile_error:{type(exc).__name__}"
    finally:
        if owns_client:
            await client.aclose()


class BridgeHttpFallback:
    """Encapsulates bridge HTTP fallback posts and event reconciliation requests."""

    def __init__(
        self,
        *,
        server_url: str,
        client_id: str,
        bridge_token: str,
        agent_token: str = "",
        timeout_sec: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.server_url = server_url
        self.client_id = client_id
        self.bridge_token = bridge_token
        self.agent_token = agent_token
        self.timeout_sec = timeout_sec
        self._http_client = http_client
        self._owns_http = http_client is None

    def auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.bridge_token}",
            "X-Bridge-Client-Id": self.client_id,
        }

    def ensure_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self.timeout_sec)
        return self._http_client

    async def post_delivery(
        self,
        delivery_id: str,
        action: str,
        body: dict[str, Any],
    ) -> tuple[bool, int, str]:
        """POST a delivery ack/nack/heartbeat action; returns ``(ok, status_code, error_code)``."""
        url = f"{self.server_url.rstrip('/')}/api/v1/bridge/deliveries/{delivery_id}/{action}"
        client = self.ensure_client()
        try:
            resp = await client.post(
                url,
                json=body,
                headers=self.auth_headers(),
                timeout=self.timeout_sec,
            )
            if 200 <= resp.status_code < 300:
                return True, resp.status_code, ""
            return False, resp.status_code, f"http_{action}_{resp.status_code}"
        except httpx.HTTPError as exc:
            return False, 0, f"http_{action}_{type(exc).__name__}"

    async def reconcile_event(self, event_id: str) -> tuple[bool, dict[str, Any] | None, str]:
        return await query_event_ack_status(
            server_url=self.server_url,
            event_id=event_id,
            agent_token=self.agent_token,
            bridge_token=self.bridge_token,
            client_id=self.client_id,
            http_client=self._http_client,
            timeout_sec=self.timeout_sec,
        )

    async def aclose(self) -> None:
        if self._owns_http and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None
