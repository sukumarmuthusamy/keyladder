"""Real credential tester: an owner-triggered, minimal check through the provider adapter.

It calls ``adapter.check_credential`` (a model listing or the profile's key-info endpoint; never an
inference call, so it costs nothing). Network failures are reported as such, distinct from a rejected key.
The admin endpoint records the result (``last_validated_at`` / ``last_validation_result``), quarantines the
credential on ``auth_failed``/``permission_denied`` and clears quarantine on success. Secrets are never
logged; the detail text is scrubbed of the exact secret by the endpoint and by the adapter.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from keyladder.catalog.egress import EgressError
from keyladder.providers.base import ErrorClass
from keyladder.services.credentials import CredentialTestInput, CredentialTestResult
from keyladder.services.snapshot import check_dispatch_url, resolve_provider_for

if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger("keyladder.credential_tester")

CHECK_TIMEOUT_S = 30.0
_NETWORK = {
    ErrorClass.CONNECT_ERROR,
    ErrorClass.CONNECT_TIMEOUT,
    ErrorClass.READ_TIMEOUT,
    ErrorClass.UPSTREAM_UNAVAILABLE,
}


class AdapterCredentialTester:
    def __init__(self, app: FastAPI) -> None:
        self._app = app

    async def test(self, request: CredentialTestInput) -> CredentialTestResult:
        from keyladder.services.inference_runtime import GatewayRuntime

        ctx = getattr(self._app.state, "ctx", None)
        runtime = getattr(self._app.state, "gateway", None)
        if ctx is None or not isinstance(runtime, GatewayRuntime):
            return CredentialTestResult("not_available", "the gateway is starting; try again")
        async with ctx.sessionmaker() as db:
            provider = await resolve_provider_for(db, request.provider_slug)
        if provider is None:
            return CredentialTestResult(
                "not_available", f"no adapter profile for provider {request.provider_slug}"
            )
        try:
            check_dispatch_url(provider, resolve=runtime.resolve_dns)
        except EgressError as exc:
            return CredentialTestResult(
                "failed",
                f"base URL refused by egress policy: {exc.reason}",
                "egress_refused",
                None,
                ctx.clock.now(),
            )
        adapter = runtime.adapter(provider)
        t0 = time.monotonic()
        try:
            check = await asyncio.wait_for(
                adapter.check_credential(secret=request.secret, base_url=provider.base_url),
                CHECK_TIMEOUT_S,
            )
        except TimeoutError:
            return CredentialTestResult(
                "failed",
                f"network error: no answer from {provider.slug} within {CHECK_TIMEOUT_S:.0f}s",
                ErrorClass.CONNECT_TIMEOUT.value,
                int((time.monotonic() - t0) * 1000),
                ctx.clock.now(),
            )
        except Exception as exc:  # the network/adapter failing is a result, not a server error
            log.warning("credential check raised %s", type(exc).__name__)
            return CredentialTestResult(
                "failed",
                f"network error while contacting {provider.slug}: {type(exc).__name__}",
                ErrorClass.CONNECT_ERROR.value,
                int((time.monotonic() - t0) * 1000),
                ctx.clock.now(),
            )
        latency = int((time.monotonic() - t0) * 1000)
        if check.ok:
            listed = f" ({check.model_count} models listed)" if check.model_count is not None else ""
            return CredentialTestResult(
                "ok", f"credential accepted by {provider.slug}{listed}", None, latency, ctx.clock.now()
            )
        ec = check.error_class
        if ec in _NETWORK:
            detail = f"network/provider error, the key was not verified: {check.safe_message or ec}"
        else:
            detail = check.safe_message or (ec.value if ec else "credential check failed")
        return CredentialTestResult("failed", detail, ec.value if ec else None, latency, ctx.clock.now())
