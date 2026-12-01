"""Data plane (``/v1``): OpenAI- and Anthropic-compatible inference endpoints.

Authentication is a virtual key only (``Authorization: Bearer kl-…``; ``/v1/messages`` also accepts
``x-api-key``). Session cookies are never consulted here, and virtual keys are refused on ``/admin``.
See docs/api.md for headers and error codes.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from keyladder.api.deps import get_ctx
from keyladder.routing.config import builtin_routes
from keyladder.services.inference import service_for
from keyladder.services.inference_runtime import authenticate, check_endpoint
from keyladder.services.snapshot import build_snapshot

router = APIRouter(tags=["v1"])


@router.post("/chat/completions")
async def chat_completions(request: Request) -> Response:
    """OpenAI Chat Completions (streaming and non-streaming)."""
    return await service_for(request).handle(request, "chat")


@router.post("/messages")
async def messages(request: Request) -> Response:
    """Anthropic Messages (``anthropic-version`` header accepted; any value)."""
    return await service_for(request).handle(request, "messages")


@router.post("/embeddings")
async def embeddings(request: Request) -> Response:
    """OpenAI embeddings, routed only to deployments with the ``embeddings`` capability."""
    return await service_for(request).handle(request, "embeddings")


@router.get("/models")
async def list_models(request: Request) -> Response:
    """Routes and models this key may use, in the OpenAI list shape with a ``keyladder`` metadata field."""
    ctx = get_ctx(request)
    now = ctx.clock.now()
    async with ctx.sessionmaker() as db:
        principal = await authenticate(db, request, now, allow_x_api_key=True)
        check_endpoint(principal, "models")
        bundle = await build_snapshot(db, now)
    snap = bundle.snapshot
    data: list[dict[str, Any]] = []
    routes = builtin_routes()
    routes.update(snap.routes)
    for name in sorted(routes):
        if name in bundle.disabled_routes:
            continue
        if principal.allowed_routes is not None and name not in principal.allowed_routes:
            continue
        cfg = routes[name]
        info = bundle.routes.get(name)
        data.append(
            {
                "id": name,
                "object": "model",
                "created": 0,
                "owned_by": "keyladder",
                "keyladder": {
                    "type": "route",
                    "builtin": info is None,
                    "strategy": cfg.strategy,
                    "description": cfg.description,
                    "free_only": cfg.filters.free_only,
                },
            }
        )
    # Concrete models: a key restricted to routes (allowed_routes set, no allowed_models) cannot pin models.
    if principal.allowed_routes is None or principal.allowed_models is not None:
        seen: dict[str, dict[str, Any]] = {}
        for d in snap.deployments:
            c, m = d.credential, d.model
            if not (c.enabled and m.enabled):
                continue
            if c.allowed_project_ids is not None and principal.project_id not in c.allowed_project_ids:
                continue
            allowed = principal.allowed_models
            if allowed is not None and m.model_id not in allowed and m.qualified_id not in allowed:
                continue
            entry = seen.get(m.qualified_id)
            if entry is None:
                seen[m.qualified_id] = {
                    "id": m.qualified_id,
                    "object": "model",
                    "created": 0,
                    "owned_by": m.provider_slug,
                    "keyladder": {
                        "type": "model",
                        "provider": m.provider_slug,
                        "model_id": m.model_id,
                        "context_window": m.context_window,
                        "max_output_tokens": m.max_output_tokens,
                        "free_tier": m.free_tier,
                        "capabilities": {k.value: v.value for k, v in m.capabilities.items()},
                        "credentials": 1,
                    },
                }
            else:
                entry["keyladder"]["credentials"] += 1
        data.extend(seen[k] for k in sorted(seen))
    return JSONResponse({"object": "list", "data": data})
