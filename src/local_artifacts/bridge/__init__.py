"""Zero-LLM push bridge daemon, local ledger, and harness wake adapters."""

from __future__ import annotations

from typing import Any

from local_artifacts.bridge.discovery import BinaryDiscovery, is_batch_shim
from local_artifacts.bridge.prompt_builder import build_wake_prompt

# PEP 562 lazy exports via __getattr__ keep [mcp]-only installs free of optional bridge deps.
# pylint: disable=undefined-all-variable
__all__ = [
    "BinaryDiscovery",
    "BridgeDaemonClient",
    "BridgeHttpFallback",
    "BridgeStateStore",
    "DeliveryDispatcher",
    "LedgerEntry",
    "PendingAckEntry",
    "build_wake_prompt",
    "is_batch_shim",
]


def __getattr__(name: str) -> Any:
    if name in {"BridgeStateStore", "LedgerEntry", "PendingAckEntry"}:
        from local_artifacts.bridge import state_store  # noqa: PLC0415

        return getattr(state_store, name)
    if name == "BridgeDaemonClient":
        from local_artifacts.bridge.ws_client import BridgeDaemonClient  # noqa: PLC0415

        return BridgeDaemonClient
    if name == "DeliveryDispatcher":
        from local_artifacts.bridge.dispatcher import DeliveryDispatcher  # noqa: PLC0415

        return DeliveryDispatcher
    if name == "BridgeHttpFallback":
        from local_artifacts.bridge.http_fallback import BridgeHttpFallback  # noqa: PLC0415

        return BridgeHttpFallback
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
