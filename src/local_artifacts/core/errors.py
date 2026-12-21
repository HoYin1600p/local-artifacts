"""Unified exception type, HTTP status mapping, and JSON error envelope."""

from __future__ import annotations

from typing import Any

from local_artifacts.core.constants import ErrorCode

ERROR_HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.INVALID_REQUEST: 400,
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.FORBIDDEN_CSRF: 403,
    ErrorCode.FORBIDDEN_USER: 403,
    ErrorCode.ARTIFACT_NOT_FOUND: 404,
    ErrorCode.EVENT_NOT_FOUND: 404,
    ErrorCode.DELIVERY_NOT_FOUND: 404,
    ErrorCode.STATE_CONFLICT: 409,
    ErrorCode.VERSION_CONFLICT: 409,
    ErrorCode.IDEMPOTENCY_CONFLICT: 409,
    ErrorCode.ARTIFACT_ARCHIVED: 409,
    ErrorCode.SESSION_UNAVAILABLE: 422,
    ErrorCode.CLIENT_ID_CONFLICT: 409,
    ErrorCode.LEASE_EXPIRED: 409,
    ErrorCode.LEASE_CONFLICT: 409,
    ErrorCode.DELIVERY_UNCERTAIN: 409,
    ErrorCode.STREAM_CURSOR_EXPIRED: 410,
    ErrorCode.PAYLOAD_TOO_LARGE: 413,
    ErrorCode.MEDIA_NOT_FOUND: 404,
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: 415,
    ErrorCode.MEDIA_QUOTA_EXCEEDED: 413,
    ErrorCode.UNSUPPORTED_LIBRARY: 422,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.INTERNAL_ERROR: 500,
}


class LocalArtifactsError(Exception):
    """Domain error carrying a stable machine-readable ErrorCode."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code if status_code is not None else ERROR_HTTP_STATUS.get(code, 500)
        self.details = details or {}

    def to_envelope(self) -> dict[str, Any]:
        return error_envelope(self.code, self.message, self.details)


def error_envelope(
    code: ErrorCode | str,
    message: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    code_str = code.value if isinstance(code, ErrorCode) else str(code)
    return {
        "error": {
            "code": code_str,
            "message": message,
            "details": details or {},
        }
    }
