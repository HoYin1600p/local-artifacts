"""Fast, pure-stdlib lifecycle hook runner for Antigravity, Hermes, and Codex.

Reads the harness hook JSON payload from stdin, checks the local ``bridge_state.db``
``session_inbox`` table for pending submissions targeting the exact active session ID,
atomically marks any claimed events as injected, and writes the harness-native JSON
context injection response to stdout. Always fails open with exit code 0.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from local_artifacts.inbox_sync import claim_pending_inbox_events, format_inbox_injection

SUPPORTED_HOOK_HARNESSES = ("antigravity", "hermes", "codex")
_MAX_STDIN_CHARS = 1_048_576


def _emit_empty(harness: str) -> None:
    if harness in ("antigravity", "codex"):
        sys.stdout.write("{}\n")
        sys.stdout.flush()


def _extract_session_id(harness: str, payload: dict[str, Any]) -> str:
    if harness == "antigravity":
        # Strictly use conversationId (never rootConversationId) so subagents never steal parent events.
        raw = payload.get("conversationId")
        return raw.strip() if isinstance(raw, str) else ""
    raw = payload.get("session_id")
    return raw.strip() if isinstance(raw, str) else ""


def _build_harness_response(harness: str, text: str) -> dict[str, Any]:
    if harness == "antigravity":
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": text,
                        "metadata": {"source": "local-artifacts"},
                    }
                }
            ]
        }
    if harness == "hermes":
        return {"context": text}
    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": text,
        }
    }


def _read_stdin_json() -> dict[str, Any] | None:
    try:
        raw = sys.stdin.read(_MAX_STDIN_CHARS + 1)
    except (OSError, ValueError):
        return None
    if not raw or len(raw) > _MAX_STDIN_CHARS or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``local-artifacts-hook <antigravity|hermes|codex>``."""
    harness = ""
    try:
        parser = argparse.ArgumentParser(
            prog="local-artifacts-hook",
            description="Inject pending local-artifacts inbox events into harness lifecycle hooks.",
        )
        parser.add_argument("harness", choices=SUPPORTED_HOOK_HARNESSES)
        parser.add_argument("--db", type=Path, default=None, help="Optional bridge_state.db override.")
        parser.add_argument("--limit", type=int, default=5, help="Max events to claim per turn.")
        args, _unknown = parser.parse_known_args(list(argv) if argv is not None else None)
        harness = str(args.harness)

        payload = _read_stdin_json()
        if payload is None:
            _emit_empty(harness)
            return 0

        session_id = _extract_session_id(harness, payload)
        if not session_id:
            _emit_empty(harness)
            return 0

        events, remaining = claim_pending_inbox_events(
            harness,
            session_id,
            db_path=args.db,
            limit=args.limit,
        )
        if not events:
            _emit_empty(harness)
            return 0

        text = format_inbox_injection(events, remaining)
        if not text:
            _emit_empty(harness)
            return 0

        response = _build_harness_response(harness, text)
        sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0
    except (Exception, SystemExit):  # noqa: BLE001 - lifecycle hooks must always fail open
        if harness:
            with contextlib.suppress(OSError, ValueError):
                _emit_empty(harness)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
