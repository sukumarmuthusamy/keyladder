"""Central exception handlers: everything becomes a GatewayError envelope; no stack traces leak."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError, OperationalError
from starlette.exceptions import HTTPException as StarletteHTTPException

from keyladder.errors import ErrorCode, GatewayError, envelope_for_path, internal_error

log = logging.getLogger("keyladder.errors")

_STATUS_CODES = {
    400: ErrorCode.invalid_request,
    401: ErrorCode.authentication_required,
    403: ErrorCode.permission_denied,
    404: ErrorCode.not_found,
    405: ErrorCode.method_not_allowed,
    413: ErrorCode.request_too_large,
}


def request_id(request: Request) -> str | None:
    value = getattr(request.state, "request_id", None)
    return value if isinstance(value, str) else None


def render(request: Request, error: GatewayError) -> JSONResponse:
    body = error.body(envelope_for_path(request.url.path), request_id(request))
    return JSONResponse(body, status_code=error.http_status, headers=error.headers())


def _validation_details(exc: RequestValidationError) -> list[dict[str, Any]]:
    # Only location + message: never echo the submitted input (it may contain secrets).
    details = []
    for err in exc.errors()[:20]:
        loc = [str(p) for p in err.get("loc", ()) if p != "body"]
        details.append({"loc": ".".join(loc), "msg": str(err.get("msg", "invalid value"))[:200]})
    return details


def install_exception_handlers(app: FastAPI) -> None:
    @app.exception_handler(GatewayError)
    async def _gateway(request: Request, exc: GatewayError) -> JSONResponse:
        return render(request, exc)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = _validation_details(exc)
        first = details[0] if details else {"loc": "", "msg": "invalid request"}
        message = f"{first['loc']}: {first['msg']}" if first["loc"] else first["msg"]
        error = GatewayError(
            ErrorCode.invalid_request, message, 400, param=first["loc"] or None, details=details
        )
        return render(request, error)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _STATUS_CODES.get(exc.status_code, ErrorCode.invalid_request)
        status = exc.status_code if 400 <= exc.status_code <= 599 else 500
        message = {404: "not found", 405: "method not allowed"}.get(exc.status_code, "request failed")
        return render(request, GatewayError(code, message, status))

    @app.exception_handler(IntegrityError)
    async def _integrity(request: Request, exc: IntegrityError) -> JSONResponse:
        log.info("integrity error: %s", type(exc.orig).__name__, extra={"request_id": request_id(request)})
        return render(request, GatewayError(ErrorCode.conflict, "conflicts with an existing resource", 409))

    @app.exception_handler(OperationalError)
    async def _operational(request: Request, exc: OperationalError) -> JSONResponse:
        log.error("database error: %s", type(exc.orig).__name__, extra={"request_id": request_id(request)})
        error = GatewayError(
            ErrorCode.service_unavailable, "database unavailable", 503, retryable=True, retry_after=1
        )
        return render(request, error)

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.error(
            "unhandled error on %s %s",
            request.method,
            request.url.path,
            exc_info=exc,
            extra={"request_id": request_id(request)},
        )
        return render(request, internal_error())
