"""Control-plane API (``/admin/api``): owner session + CSRF + Origin check on every mutation."""

from __future__ import annotations

from fastapi import APIRouter

from keyladder.api.admin import (
    app_settings,
    auth,
    config,
    credentials,
    evals,
    integration,
    keys,
    limits,
    models,
    observability,
    observe,
    pools,
    probes,
    projects,
    providers,
    routes,
)
from keyladder.api.deps import Principal
from keyladder.errors import not_found

ADMIN_PREFIX = "/admin/api"


def build_admin_router() -> APIRouter:
    router = APIRouter(prefix=ADMIN_PREFIX)
    router.include_router(auth.public_router)
    for module in (
        auth,
        projects,
        providers,
        credentials,
        pools,
        models,
        routes,
        keys,
        limits,
        app_settings,
        observability,  # before observe: /traces/export must win over /traces/{request_id}
        observe,
        probes,
        config,
        integration,
        evals,
    ):
        router.include_router(module.router)

    @router.api_route(
        "/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False
    )
    async def _unknown(path: str, _: Principal) -> None:
        # Authenticate before answering so unauthenticated callers cannot probe the API surface.
        raise not_found("resource")

    return router
