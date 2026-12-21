"""Bridge daemon entrypoint: single-instance lock, rotating redacted logs, loopback /health."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import re
import signal
import sys
from collections.abc import Awaitable, Callable, Sequence
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Self

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from local_artifacts.bridge.adapters import (
    AntigravityWakeAdapter,
    CodexWakeAdapter,
    HermesWakeAdapter,
)
from local_artifacts.bridge.discovery import BinaryDiscovery
from local_artifacts.core.config import ClientConfig, default_client_state_dir
from local_artifacts.core.constants import Harness

logger = logging.getLogger(__name__)

_MISSING_BRIDGE_EXTRAS_MSG = (
    "Bridge dependencies are missing. Install with: pip install 'local-artifacts[bridge]'"
)
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUP_COUNT = 3
_MAX_HEALTH_CONNECTIONS = 16
_MAX_HEALTH_HEADERS = 64
_HEALTH_READ_TIMEOUT_SEC = 5.0
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_ARTIFACT_EVENT_RE = re.compile(r"<artifact_event\b.*?</artifact_event>", re.DOTALL | re.IGNORECASE)
_LOOPBACK_HOST_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def _safe_stderr_print(message: str) -> None:
    if sys.stderr is not None:
        with contextlib.suppress(OSError, ValueError):
            print(message, file=sys.stderr)


def _redact_text(text: str, secrets: Sequence[str]) -> str:
    out = _BEARER_RE.sub(r"\1[REDACTED]", text)
    out = _ARTIFACT_EVENT_RE.sub("<artifact_event>[REDACTED]</artifact_event>", out)
    for secret in secrets:
        if secret in out:
            out = out.replace(secret, "[REDACTED]")
    return out


class SecretRedactingFilter(logging.Filter):
    """Redacts bearer tokens, configured secrets, and artifact payload blocks from log messages."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self._secrets = [s for s in secrets if s and len(s) >= 4]

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:  # noqa: BLE001 - never leak unredacted fields on formatting failure
            try:
                raw_msg = _redact_text(str(record.msg), self._secrets)
                raw_args = _redact_text(repr(record.args), self._secrets) if record.args else ""
                record.msg = f"{raw_msg} [format_error args={raw_args}]" if raw_args else raw_msg
                record.args = ()
                return True
            except Exception:  # noqa: BLE001 - drop record if even safe stringification fails
                return False
        redacted = _redact_text(rendered, self._secrets)
        if redacted != rendered:
            record.msg = redacted
            record.args = ()
        return True


class SecretRedactingFormatter(logging.Formatter):
    """Formatter that redacts tokens and artifact payloads including formatted tracebacks."""

    def __init__(self, fmt: str, secrets: Sequence[str] = ()) -> None:
        super().__init__(fmt)
        self._secrets = [s for s in secrets if s and len(s) >= 4]

    def format(self, record: logging.LogRecord) -> str:
        return _redact_text(super().format(record), self._secrets)


def configure_bridge_logging(
    state_dir: Path,
    *,
    secrets: Sequence[str] = (),
    level: int = logging.INFO,
) -> Path:
    """Configure rotating 5 MB x 3 log file at ``state_dir/logs/bridge.log`` with redaction."""
    log_dir = Path(state_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "bridge.log"

    root = logging.getLogger("local_artifacts.bridge")
    root.setLevel(level)
    root.propagate = False

    # Clear existing handlers owned by previous runs in-process
    for handler in list(root.handlers):
        root.removeHandler(handler)
        with contextlib.suppress(OSError, ValueError):
            handler.close()

    handler = RotatingFileHandler(
        log_path,
        maxBytes=_LOG_MAX_BYTES,
        backupCount=_LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setFormatter(
        SecretRedactingFormatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s",
            secrets=secrets,
        )
    )
    handler.addFilter(SecretRedactingFilter(secrets))
    root.addHandler(handler)
    return log_path


class SingleInstanceLock:
    """Cross-platform non-blocking OS file lock preventing duplicate bridge daemons."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._fh: Any = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.lock_path.open("a+b")
        try:
            if sys.platform == "win32":
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise RuntimeError(f"Another bridge instance already holds lock: {self.lock_path}") from exc
        self._fh = fh

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is None:
            return
        try:
            if sys.platform == "win32":
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            logger.debug("Ignoring OSError releasing bridge lock %s", self.lock_path)
        finally:
            with contextlib.suppress(OSError):
                fh.close()

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


_ALLOWED_HEALTH_KEYS = frozenset(
    {
        "ok",
        "connected",
        "last_server_contact_ms",
        "last_lease_heartbeat_ms",
        "last_successful_heartbeat_ms",
        "active_leases",
        "pending_local_acks",
        "uncertain_deliveries",
        "adapter_availability",
        "last_connection_error_code",
    }
)


def _is_loopback_host_header(raw_host: str) -> bool:
    value = raw_host.strip().lower()
    if not value:
        return False
    if value.startswith("["):
        end = value.find("]")
        if end == -1:
            return False
        host = value[1:end]
        rest = value[end + 1 :]
        if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
            return False
        return host in _LOOPBACK_HOST_NAMES
    host, sep, port = value.rpartition(":")
    if sep:
        if not port.isdigit():
            return False
        return host in _LOOPBACK_HOST_NAMES
    return value in _LOOPBACK_HOST_NAMES


def _http_response(status: str, body: bytes) -> bytes:
    return (
        f"HTTP/1.1 {status}\r\n".encode("ascii")
        + b"Content-Type: application/json\r\n"
        + b"Cache-Control: no-store\r\n"
        + f"Content-Length: {len(body)}\r\n".encode("ascii")
        + b"Connection: close\r\n\r\n"
        + body
    )


async def start_health_server(
    port: int,
    snapshot_fn: Callable[[], Awaitable[dict[str, Any]]],
) -> asyncio.AbstractServer:
    """Start minimal loopback-only HTTP health server exposing ``GET /health``."""
    active_conns = 0

    async def _handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal active_conns
        if active_conns >= _MAX_HEALTH_CONNECTIONS:
            with contextlib.suppress(TimeoutError, OSError):
                writer.write(_http_response("503 Service Unavailable", b'{"error":"busy"}'))
                await writer.drain()
            with contextlib.suppress(OSError):
                writer.close()
                await writer.wait_closed()
            return

        active_conns += 1
        try:
            async with asyncio.timeout(_HEALTH_READ_TIMEOUT_SEC):
                request_line = await reader.readline()
                headers: dict[str, str] = {}
                for _ in range(_MAX_HEALTH_HEADERS):
                    line = await reader.readline()
                    if not line or line in (b"\r\n", b"\n"):
                        break
                    decoded = line.decode("latin-1", errors="ignore").strip()
                    name, sep, val = decoded.partition(":")
                    if sep:
                        headers[name.strip().lower()] = val.strip()

            host_header = headers.get("host", "")
            if not _is_loopback_host_header(host_header):
                response = _http_response("400 Bad Request", b'{"error":"invalid_host"}')
            else:
                parts = request_line.decode("ascii", errors="ignore").strip().split()
                method = parts[0].upper() if len(parts) >= 1 else ""
                path = parts[1].split("?", 1)[0] if len(parts) >= 2 else ""

                if method == "GET" and path == "/health":
                    try:
                        raw_snap = await snapshot_fn()
                        sanitized = {k: raw_snap[k] for k in _ALLOWED_HEALTH_KEYS if k in raw_snap}
                        body = json.dumps(sanitized, separators=(",", ":")).encode("utf-8")
                        response = _http_response("200 OK", body)
                    except Exception:  # noqa: BLE001 - return HTTP 500 and log snapshot bugs
                        logger.exception("Health snapshot handler failed")
                        response = _http_response(
                            "500 Internal Server Error",
                            b'{"error":"internal_error"}',
                        )
                else:
                    response = _http_response("404 Not Found", b'{"error":"not_found"}')

            writer.write(response)
            await writer.drain()
        except (TimeoutError, OSError):
            logger.debug("Health client socket closed or timed out")
        finally:
            active_conns -= 1
            with contextlib.suppress(OSError):
                writer.close()
                await writer.wait_closed()

    return await asyncio.start_server(_handle_client, host="127.0.0.1", port=port)


def build_default_adapters(config: ClientConfig) -> dict[Harness, Any]:
    discovery = BinaryDiscovery(config.binaries)
    return {
        Harness.ANTIGRAVITY: AntigravityWakeAdapter(discovery),
        Harness.HERMES: HermesWakeAdapter(discovery),
        Harness.CODEX: CodexWakeAdapter(discovery),
    }


def _import_bridge_runtime() -> tuple[Any, Any]:
    try:
        from local_artifacts.bridge.state_store import BridgeStateStore  # noqa: PLC0415
        from local_artifacts.bridge.ws_client import BridgeDaemonClient  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(_MISSING_BRIDGE_EXTRAS_MSG) from exc
    return BridgeStateStore, BridgeDaemonClient


async def run_daemon(config: ClientConfig) -> None:
    if not config.client_id:
        raise ValueError("client_id is required to run local-artifacts-bridge")
    if not config.bridge_token:
        raise ValueError("bridge_token is required to run local-artifacts-bridge")

    bridge_state_store_cls, bridge_daemon_client_cls = _import_bridge_runtime()

    configure_bridge_logging(
        config.state_dir,
        secrets=(config.bridge_token, config.agent_token),
    )

    lock = SingleInstanceLock(config.state_dir / "bridge.lock")
    lock.acquire()
    state_store = bridge_state_store_cls(config.bridge_db_path)
    health_server: asyncio.AbstractServer | None = None
    client: Any = None

    try:
        await state_store.open()
        adapters = build_default_adapters(config)
        client = bridge_daemon_client_cls(
            config,
            state_store=state_store,
            adapters=adapters,
        )
        health_server = await start_health_server(
            config.bridge_health_port,
            client.health_snapshot,
        )

        loop = asyncio.get_running_loop()

        def _stop() -> None:
            if client is not None:
                client.request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _stop)
            except (NotImplementedError, RuntimeError):
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(_stop))

        logger.info("Bridge daemon started (client_id=%s)", config.client_id)
        await client.run()
    finally:
        if health_server is not None:
            health_server.close()
            with contextlib.suppress(OSError):
                await health_server.wait_closed()
        if client is not None:
            await client.close()
        await state_store.close()
        lock.release()
        logger.info("Bridge daemon stopped")


def _init_fallback_logger() -> None:
    with contextlib.suppress(OSError):
        configure_bridge_logging(default_client_state_dir())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="local-artifacts zero-LLM push bridge daemon")
    parser.add_argument("--config", type=Path, default=None, help="Path to config.toml")
    args = parser.parse_args(argv)

    _init_fallback_logger()

    try:
        _import_bridge_runtime()
        config = ClientConfig.load(args.config)
        asyncio.run(run_daemon(config))
    except KeyboardInterrupt:
        return 0
    except RuntimeError as exc:
        logger.exception("Bridge daemon failed to start")
        _safe_stderr_print(f"error: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - ensure pythonw.exe logs startup crashes
        logger.exception("Unhandled error in bridge daemon")
        _safe_stderr_print(f"error: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
