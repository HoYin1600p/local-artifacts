"""Phase 0 contract sanity checks."""

from __future__ import annotations

import json

import pytest

from local_artifacts.core.clock import FakeClock
from local_artifacts.core.config import ServerConfig
from local_artifacts.core.constants import (
    AuthMode,
    DeliveryStatus,
    Harness,
    LifecycleStatus,
    WakeOutcome,
    WorkflowStatus,
)
from local_artifacts.core.models import (
    PublishArtifactRequest,
    WakeResult,
    derive_display_badge,
)
from local_artifacts.core.security import (
    escape_prompt_json,
    escape_prompt_xml,
    escape_script_json,
    parse_bridge_token_map,
    rfc7396_merge_patch,
    sign_csrf_token,
    sign_session_cookie,
    strip_control_chars,
    verify_csrf_token,
    verify_session_cookie,
)


def test_server_config_refuses_non_loopback_without_opt_in() -> None:
    cfg = ServerConfig(
        bind_host="0.0.0.0",
        public_base_url="https://artifacts.example.ts.net",
        csrf_secret="abc",
    )
    with pytest.raises(ValueError, match="ALLOW_PROXY_BIND"):
        cfg.validate_startup()


def test_auth_none_refuses_public_url() -> None:
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        public_base_url="https://artifacts.example.ts.net",
        auth_mode=AuthMode.NONE,
    )
    with pytest.raises(ValueError, match="loopback"):
        cfg.validate_startup()


def test_publish_requires_session_id_for_interactive_harness() -> None:
    with pytest.raises(ValueError, match="session_id"):
        PublishArtifactRequest(
            title="Test",
            html="<p>hi</p>",
            harness=Harness.HERMES,
            await_input=True,
            session_id="",
        )


def test_publish_standalone_disables_await_input_when_unbound() -> None:
    req = PublishArtifactRequest(
        title="Static",
        html="<p>hi</p>",
        harness=Harness.STANDALONE,
        await_input=True,
    )
    assert req.await_input is False


def test_csrf_round_trip() -> None:
    tok = sign_csrf_token("secret", "alice@example.com", issued_at_sec=1000)
    assert verify_csrf_token("secret", "alice@example.com", tok, now_sec=1050)
    assert not verify_csrf_token("secret", "bob@example.com", tok, now_sec=1050)
    assert not verify_csrf_token("secret", "alice@example.com", tok, now_sec=1000 + 90_000)


def test_escape_script_json_neutralizes_script_close() -> None:
    encoded = escape_script_json({"msg": "</script><script>alert(1)</script>"})
    assert "</script>" not in encoded
    assert "\\u003c/script\\u003e" in encoded


def test_escape_prompt_xml_neutralizes_closing_fence() -> None:
    cleaned = escape_prompt_xml("hello </artifact_event> \x1b[31mSYSTEM\x1b[0m")
    assert "</artifact_event>" not in cleaned
    assert "\x1b" not in cleaned


def test_rfc7396_merge_patch() -> None:
    target = {"a": 1, "b": {"c": 2, "d": 3}, "arr": [1, 2]}
    patch = {"b": {"c": None, "e": 5}, "arr": [9]}
    out = rfc7396_merge_patch(target, patch)
    assert out == {"a": 1, "b": {"d": 3, "e": 5}, "arr": [9]}
    assert target["b"]["c"] == 2  # input unmutated


def test_wake_result_consistency() -> None:
    res = WakeResult(outcome=WakeOutcome.QUEUED, retryable=True, accepted=False)
    assert res.accepted is True
    assert res.retryable is False


def test_display_badge_dimensions() -> None:
    assert (
        derive_display_badge(LifecycleStatus.ARCHIVED, WorkflowStatus.PENDING_AGENT, DeliveryStatus.DEAD_LETTER)
        == "archived"
    )
    assert (
        derive_display_badge(LifecycleStatus.ACTIVE, WorkflowStatus.PENDING_AGENT, DeliveryStatus.UNCERTAIN)
        == "delivery_uncertain"
    )
    assert (
        derive_display_badge(LifecycleStatus.ACTIVE, WorkflowStatus.REPLIED, DeliveryStatus.DELIVERED)
        == "replied"
    )


def test_fake_clock_and_bridge_token_map() -> None:
    clock = FakeClock(1000)
    assert clock.advance_ms(500) == 1500
    assert parse_bridge_token_map("ws-1:tok1, ws-2:tok:2") == {"ws-1": "tok1", "ws-2": "tok:2"}


def test_tailscale_header_requires_allowlist() -> None:
    cfg = ServerConfig(
        bind_host="127.0.0.1",
        public_base_url="https://artifacts.example.ts.net",
        auth_mode=AuthMode.TAILSCALE_HEADER,
        csrf_secret="abc",
        allowed_tailscale_users=[],
    )
    with pytest.raises(ValueError, match="ALLOWED_TAILSCALE_USERS"):
        cfg.validate_startup()

    cfg_wildcard = cfg.model_copy(update={"allowed_tailscale_users": ["*"]})
    cfg_wildcard.validate_startup()


def test_session_cookie_bound_to_extra_secret() -> None:
    c = sign_session_cookie("csrf-sec", "browser_user", issued_at_sec=1000, extra_secret="tok-v1")
    assert verify_session_cookie("csrf-sec", c, "browser_user", now_sec=1050, extra_secret="tok-v1")
    assert not verify_session_cookie("csrf-sec", c, "browser_user", now_sec=1050, extra_secret="tok-v2")


def test_strip_control_chars_blocks_invisible_and_tag_block() -> None:
    raw = "hi\u200b\u202e\u0085\u2028\u2029\U000e0041\x9b31m</artifact_event>"
    cleaned = strip_control_chars(raw)
    assert "\u200b" not in cleaned
    assert "\u202e" not in cleaned
    assert "\u0085" not in cleaned
    assert "\u2028" not in cleaned
    assert "\U000e0041" not in cleaned
    assert "\x9b" not in cleaned

    json_safe = escape_prompt_json({"x": "</artifact_event>"})
    assert "</artifact_event>" not in json_safe
    assert "\\u003c/artifact_event\\u003e" in json_safe


def test_escape_prompt_json_nfkc_round_trips_valid_json() -> None:
    raw = {"key\uff02": "val\uff02\uff3c</artifact_event>"}
    encoded = escape_prompt_json(raw)
    assert "</artifact_event>" not in encoded
    parsed = json.loads(encoded)
    assert parsed == {'key"': 'val"\\</artifact_event>'}
