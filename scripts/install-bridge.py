#!/usr/bin/env python3
"""Cross-platform installer wrapper for the local-artifacts push bridge service."""

from __future__ import annotations

import argparse
import json
import sys

from local_artifacts.deploy_manager import install_bridge


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install, start, or remove the OS-native local-artifacts push bridge service."
    )
    parser.add_argument("--start", action="store_true", help="Start the bridge service after installing.")
    parser.add_argument("--dry-run", action="store_true", help="Show planned actions without modifying the system.")
    parser.add_argument("--uninstall", action="store_true", help="Remove the installed bridge service.")
    parser.add_argument("--config", default=None, help="Optional path to client config.toml.")
    parser.add_argument("--json", action="store_true", help="Print structured JSON output.")
    args = parser.parse_args(argv)

    result = install_bridge(
        start=args.start,
        dry_run=args.dry_run,
        uninstall=args.uninstall,
        client_config_path=args.config,
    )

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = "OK" if result.get("ok") else "FAILED"
        print(f"[{status}] platform={result.get('platform')} service={result.get('service_path')}")
        for action in result.get("actions", []):
            print(f"  - {action}")
        for warning in result.get("warnings", []):
            print(f"  ! Warning: {warning}", file=sys.stderr)
        if result.get("started"):
            print("  - Bridge service started.")
        if result.get("error"):
            print(f"Error: {result['error']}", file=sys.stderr)

    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
