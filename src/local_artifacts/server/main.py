"""CLI entry point for local-artifacts-server."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from typing import Any

from local_artifacts.core.config import ServerConfig
from local_artifacts.server.app import create_app
from local_artifacts.server.db import ArtifactDatabase


async def _run_backup(config: ServerConfig, dest_path: Path) -> Path:
    db = ArtifactDatabase(config.db_path, sqlite_synchronous=config.sqlite_synchronous)
    await db.open()
    try:
        return await db.backup_database(dest_path)
    finally:
        await db.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-artifacts-server",
        description="Run the local-artifacts server (single-worker SQLite WAL).",
    )
    parser.add_argument("--host", default=None, help="Override bind host.")
    parser.add_argument("--port", type=int, default=None, help="Override bind port.")
    parser.add_argument(
        "--allow-proxy-bind",
        action="store_true",
        help="Allow binding to a non-loopback host behind a reverse proxy.",
    )
    parser.add_argument(
        "--backup",
        type=Path,
        default=None,
        help="Perform a consistent online SQLite backup to the given path and exit.",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=["debug", "info", "warning", "error", "critical"],
        help="Logging level.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    overrides: dict[str, Any] = {}
    if args.host is not None:
        overrides["bind_host"] = args.host
    if args.port is not None:
        overrides["bind_port"] = args.port
    if args.allow_proxy_bind:
        overrides["allow_proxy_bind"] = True

    config = ServerConfig.from_env(overrides=overrides or None)

    if args.backup is not None:
        target = asyncio.run(_run_backup(config, args.backup))
        print(f"Backup written to {target}")
        return 0

    config.validate_startup()

    import uvicorn

    app = create_app(config)
    # Enforce single worker because SQLite WAL writer lock and in-memory WS hub are process-local.
    uvicorn.run(
        app,
        host=config.bind_host,
        port=config.bind_port,
        workers=1,
        log_level=args.log_level,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
