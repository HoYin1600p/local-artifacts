"""Security helpers: IDs, hashing, constant-time compare, CSRF HMAC, escaping, RFC 7396."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
import unicodedata
from typing import Any
from urllib.parse import unquote

# C0/C1 control chars (except \t, \n, \r), DEL, bidi/invisible marks, line separators, and Unicode Tag block
_CONTROL_AND_BIDI_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u0085\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff\U000e0000-\U000e007f]"
)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CLOSING_ARTIFACT_TAG_RE = re.compile(r"<\s*/\s*artifact_", re.IGNORECASE)
_OPENING_ARTIFACT_TAG_RE = re.compile(r"<\s*artifact_", re.IGNORECASE)
SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_MEDIA_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._ -]+")
MEDIA_ID_RE = re.compile(r"^med_[0-9a-f]{16,64}$")
ARTIFACT_ID_RE = re.compile(r"^art_[0-9a-f]{16,64}$")


def validate_safe_identifier(value: str, *, field_name: str = "identifier", allow_empty: bool = True) -> str:
    """Validate IDs passed to harness CLIs (blocks leading '-' flags and cmd.exe metacharacters)."""
    cleaned = value.strip()
    if not cleaned:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} must not be empty")
    if not SAFE_IDENTIFIER_RE.fullmatch(cleaned):
        raise ValueError(
            f"Invalid {field_name}: must start with alphanumeric and contain only [A-Za-z0-9._:-] (max 128 chars)"
        )
    return cleaned


def generate_id(prefix: str, nbytes: int = 12) -> str:
    """Return a URL-safe unguessable identifier such as ``art_<hex>``."""
    return f"{prefix}_{secrets.token_hex(nbytes)}"


def generate_token(nbytes: int = 32) -> str:
    """Return a high-entropy URL-safe secret token."""
    return secrets.token_urlsafe(nbytes)


def generate_nonce(nbytes: int = 32) -> str:
    """Return a 256-bit hex nonce."""
    return secrets.token_hex(nbytes)


def sha256_hex(data: str | bytes) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def canonical_json_dumps(value: Any) -> str:
    """Deterministic UTF-8 JSON representation for hashing and SQLite storage."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def request_hash(value: Any) -> str:
    return sha256_hex(canonical_json_dumps(value))


_MAX_EPOCH_DIGITS = 20
_MAX_ISSUED_FUTURE_SKEW_SEC = 60


def _epoch_sec(override: int | None) -> int:
    return int(time.time()) if override is None else int(override)


def _hmac_hex(key: bytes, message: str) -> str:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).hexdigest()


def _split_epoch_token(token: str) -> tuple[int, str] | None:
    if not token or "." not in token:
        return None
    ts_str, _, sig = token.partition(".")
    if not sig or not ts_str.isascii() or not ts_str.isdigit() or len(ts_str) > _MAX_EPOCH_DIGITS:
        return None
    return int(ts_str), sig


def _parse_valid_ttl_ts(token: str, ttl_sec: int, now_sec: int | None) -> int | None:
    parsed = _split_epoch_token(token)
    if parsed is None:
        return None
    ts, _ = parsed
    current = _epoch_sec(now_sec)
    if ts > current + _MAX_ISSUED_FUTURE_SKEW_SEC or current - ts > ttl_sec:
        return None
    return ts


def sign_csrf_token(secret: str, subject: str, *, issued_at_sec: int | None = None) -> str:
    ts = _epoch_sec(issued_at_sec)
    sig = _hmac_hex(secret.encode("utf-8"), f"{subject}:{ts}")
    return f"{ts}.{sig}"


def verify_csrf_token(
    secret: str,
    subject: str,
    token: str,
    *,
    ttl_sec: int = 86_400,
    now_sec: int | None = None,
) -> bool:
    if not secret:
        return False
    ts = _parse_valid_ttl_ts(token, ttl_sec, now_sec)
    if ts is None:
        return False
    expected = sign_csrf_token(secret, subject, issued_at_sec=ts)
    return constant_time_equals(token, expected)


def _derive_session_key(secret: str, extra_secret: str | None = None) -> bytes:
    if not extra_secret:
        return secret.encode("utf-8")
    return hashlib.sha256(f"{secret}:session:{extra_secret}".encode("utf-8")).digest()


def sign_session_cookie(
    secret: str,
    subject: str,
    *,
    issued_at_sec: int | None = None,
    extra_secret: str | None = None,
) -> str:
    ts = _epoch_sec(issued_at_sec)
    key = _derive_session_key(secret, extra_secret)
    sig = _hmac_hex(key, f"browser:{subject}:{ts}")
    return f"{ts}.{sig}"


def verify_session_cookie(
    secret: str,
    cookie_val: str,
    subject: str,
    *,
    ttl_sec: int = 86_400 * 7,
    now_sec: int | None = None,
    extra_secret: str | None = None,
) -> bool:
    if not secret:
        return False
    ts = _parse_valid_ttl_ts(cookie_val, ttl_sec, now_sec)
    if ts is None:
        return False
    expected = sign_session_cookie(secret, subject, issued_at_sec=ts, extra_secret=extra_secret)
    return constant_time_equals(cookie_val, expected)


def _derive_media_key(secret: str, extra_secret: str | None = None) -> bytes:
    extra = extra_secret or ""
    return hashlib.sha256(f"{secret}:media:{extra}".encode("utf-8")).digest()


def media_token_bucket_expiry(
    now_sec: int | None = None,
    ttl_sec: int = 3_600,
    bucket_sec: int = 300,
) -> int:
    """Snap capability expiry to a coarse bucket so repeated renders share browser caches."""
    now = _epoch_sec(now_sec)
    bucket = max(1, int(bucket_sec))
    raw_exp = now + max(60, int(ttl_sec))
    return ((raw_exp + bucket - 1) // bucket) * bucket


def sign_media_token(
    secret: str,
    artifact_id: str,
    *,
    expires_at_sec: int,
    extra_secret: str = "",
) -> str:
    """Sign a domain-separated, per-artifact media capability token (``<exp>.<sig>``)."""
    exp = int(expires_at_sec)
    key = _derive_media_key(secret, extra_secret)
    sig = _hmac_hex(key, f"media:{artifact_id}:{exp}")
    return f"{exp}.{sig}"


def verify_media_token(
    secret: str,
    artifact_id: str,
    token: str,
    *,
    now_sec: int | None = None,
    extra_secret: str = "",
) -> bool:
    """Verify a per-artifact media capability token without accepting expired or cross-artifact tokens."""
    if not secret or not artifact_id:
        return False
    parsed = _split_epoch_token(token)
    if parsed is None:
        return False
    exp, _ = parsed
    current = _epoch_sec(now_sec)
    if current > exp:
        return False
    expected = sign_media_token(secret, artifact_id, expires_at_sec=exp, extra_secret=extra_secret)
    return constant_time_equals(token, expected)


def sanitize_media_filename(raw: str, canonical_ext: str) -> str:
    """Sanitize a user-provided filename to a safe basename ending with ``.<canonical_ext>``."""
    ext = canonical_ext.strip().lstrip(".").lower()
    if not ext or not ext.isalnum():
        raise ValueError(f"Invalid canonical media extension: {canonical_ext!r}")
    decoded = unquote(raw or "")
    cleaned = strip_control_chars(decoded)
    # Strip any directory segments (POSIX or Windows separators)
    basename = cleaned.replace("\\", "/").rsplit("/", 1)[-1].strip()
    basename = _SAFE_MEDIA_FILENAME_CHARS_RE.sub("_", basename).strip(" .")
    stem = basename.rsplit(".", 1)[0].strip(" .") if "." in basename else basename
    stem = stem[:120].strip(" .")
    if not stem:
        stem = "media"
    return f"{stem}.{ext}"


def escape_script_json(value: Any) -> str:
    """Serialize JSON safely for embedding inside an HTML ``<script>`` block."""
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def strip_control_chars(text: str) -> str:
    """NFKC-normalize and strip ANSI escapes, C0/C1 controls, bidi/invisible marks, and tag chars."""
    normalized = unicodedata.normalize("NFKC", text)
    cleaned = _CONTROL_AND_BIDI_RE.sub("", _ANSI_ESCAPE_RE.sub("", normalized))
    return "".join(ch for ch in cleaned if unicodedata.category(ch) not in {"Cf", "Zl", "Zp"})


def escape_prompt_xml(text: str) -> str:
    """Neutralize XML fence breakout sequences inside untrusted wake payload text."""
    cleaned = strip_control_chars(text)
    cleaned = _CLOSING_ARTIFACT_TAG_RE.sub(r"<\\/artifact_", cleaned)
    cleaned = _OPENING_ARTIFACT_TAG_RE.sub("<artifact\\_", cleaned)
    return cleaned


def _sanitize_prompt_value(value: Any) -> Any:
    """Recursively NFKC-normalize and strip control chars on string keys/values before JSON encoding."""
    if isinstance(value, str):
        return strip_control_chars(value)
    if isinstance(value, dict):
        return {
            (_sanitize_prompt_value(k) if isinstance(k, str) else k): _sanitize_prompt_value(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_prompt_value(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_prompt_value(v) for v in value]
    return value


def escape_prompt_json(value: Any) -> str:
    """Serialize JSON safely for embedding inside an ``<artifact_event>`` block."""
    raw = json.dumps(_sanitize_prompt_value(value), ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def rfc7396_merge_patch(target: Any, patch: Any) -> Any:
    """Apply an RFC 7396 JSON Merge Patch without mutating inputs."""
    if not isinstance(patch, dict):
        return patch
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        elif isinstance(value, dict):
            result[key] = rfc7396_merge_patch(result.get(key), value)
        else:
            result[key] = value
    return result


def parse_bridge_token_map(raw: str) -> dict[str, str]:
    """Parse ``client_a:tok_a,client_b:tok_b`` from env into a dict."""
    mapping: dict[str, str] = {}
    for entry in (raw or "").split(","):
        item = entry.strip()
        if not item:
            continue
        client_id, sep, token = item.partition(":")
        client_id = client_id.strip()
        token = token.strip()
        if sep and client_id and token:
            mapping[client_id] = token
    return mapping
