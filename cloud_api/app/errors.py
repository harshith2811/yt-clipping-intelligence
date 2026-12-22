"""Typed API errors. Every failure leaves the API as a structured, fail-closed envelope."""

from __future__ import annotations

from typing import Any, Optional

from pydantic import ValidationError

from ytc_protocol.worker_protocol import ApiErrorCode


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: ApiErrorCode,
        message: str,
        *,
        headers: Optional[dict[str, str]] = None,
        details: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.headers = headers or {}
        self.details = details


def sanitize_validation_errors(exc: ValidationError) -> list[dict[str, Any]]:
    """Strip raw input values (which may contain secrets) from validation errors."""
    return [
        {"loc": [str(part) for part in err.get("loc", ())], "msg": err.get("msg", ""), "type": err.get("type", "")}
        for err in exc.errors(include_url=False, include_input=False, include_context=False)
    ]


def validation_error(exc: ValidationError) -> ApiError:
    return ApiError(422, ApiErrorCode.VALIDATION_FAILED, "Request payload failed validation",
                    details=sanitize_validation_errors(exc))


def unauthenticated(message: str = "Authentication required") -> ApiError:
    return ApiError(401, ApiErrorCode.UNAUTHENTICATED, message, headers={"WWW-Authenticate": "Bearer"})


def forbidden(message: str = "Not permitted") -> ApiError:
    return ApiError(403, ApiErrorCode.FORBIDDEN, message)


def stale_lease(message: str = "Lease fence is stale; another holder owns this job") -> ApiError:
    return ApiError(409, ApiErrorCode.STALE_LEASE, message)


def rate_limited(retry_after: float) -> ApiError:
    seconds = max(1, int(retry_after + 0.999))
    return ApiError(429, ApiErrorCode.RATE_LIMITED, "Too many requests", headers={"Retry-After": str(seconds)})


def quota_exceeded(message: str) -> ApiError:
    return ApiError(429, ApiErrorCode.QUOTA_EXCEEDED, message)


def not_found(message: str = "Resource not found") -> ApiError:
    return ApiError(404, ApiErrorCode.NOT_FOUND, message)
