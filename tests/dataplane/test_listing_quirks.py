"""Provider model-listing quirks: Gemini's ``models/`` id prefix and Cloudflare's non-OpenAI endpoints.

Mock transports only (no network). Shapes follow the owner's live captures of 2026-11-30.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from keyladder.catalog.registry import CatalogError, get_profile, load_profiles
from keyladder.providers.base import ErrorClass, ProfileQuirks, join_profile_path
from keyladder.providers.openai_compat import OpenAICompatAdapter

from .helpers import areq, profile, transport

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
CF_BASE = "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1"


# ---------------------------------------------------------------- id normalisation


def test_listed_model_id_strips_listing_prefix_once() -> None:
    q = ProfileQuirks(model_id_prefix="models/")
    assert q.listed_model_id("models/gemini-2.5-flash") == "gemini-2.5-flash"
    assert q.listed_model_id("gemini-2.5-flash") == "gemini-2.5-flash"  # already normalised
    assert q.listed_model_id(q.listed_model_id("models/gemini-2.5-flash")) == "gemini-2.5-flash"
    assert q.listed_model_id("models/") == "models/"  # never produces an empty id
    assert q.listed_model_id("tunedModels/x") == "tunedModels/x"
    assert ProfileQuirks().listed_model_id("models/x") == "models/x"  # no quirk, no change
    assert ProfileQuirks(model_prefix="p/").listed_model_id("p/x") == "x"  # legacy two-way prefix


def test_bundled_gemini_profile_strips_on_listing_but_not_on_send() -> None:
    q = get_profile("gemini").quirks
    assert q.model_id_prefix == "models/"
    assert q.model_prefix == ""  # requests keep using the bare id
    for slug in ("groq", "openrouter", "nvidia", "huggingface", "cloudflare"):
        assert get_profile(slug).quirks.model_id_prefix == ""


async def test_gemini_listing_ids_are_normalised_and_chat_sends_bare_id() -> None:
    sent: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": [
                        {"id": "models/gemini-2.5-flash", "object": "model", "owned_by": "google"},
                        {"id": "models/gemma-4-31b-it", "object": "model", "display_name": "Gemma 4 31B IT"},
                    ],
                },
            )
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "c1",
                "object": "chat.completion",
                "created": 1,
                "model": "gemini-2.5-flash",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    async with transport(handler) as client:
        ad = OpenAICompatAdapter(get_profile("gemini"), client)
        models = await ad.list_models(secret="s", base_url=GEMINI_BASE)
        assert [m.id for m in models] == ["gemini-2.5-flash", "gemma-4-31b-it"]
        await ad.chat(areq(upstream_model="gemini-2.5-flash", base_url=GEMINI_BASE))
    assert sent[0]["model"] == "gemini-2.5-flash"


# ---------------------------------------------------------------- endpoint paths


def test_join_profile_path() -> None:
    assert join_profile_path("https://x.test/v1", "/models") == "https://x.test/v1/models"
    assert join_profile_path("https://x.test/v1/", "models") == "https://x.test/v1/models"
    assert join_profile_path(CF_BASE, "../models/search?task=Text%20Generation") == (
        "https://api.cloudflare.com/client/v4/accounts/acc123/ai/models/search?task=Text%20Generation"
    )
    assert join_profile_path(CF_BASE, "../../../../user/tokens/verify") == (
        "https://api.cloudflare.com/client/v4/user/tokens/verify"
    )
    for bad in (
        "../" * 7 + "x",  # above the root
        "/a/../b",
        "../a/./b",
        "//evil.test/x",
        "https://evil.test/x",
        "/x#frag",
    ):
        with pytest.raises(ValueError):
            join_profile_path(CF_BASE, bad)


def test_bundled_cloudflare_endpoints() -> None:
    q = get_profile("cloudflare").quirks
    assert q.models_list_field == "result" and q.models_id_field == "name"
    assert q.quota_reset_tz == "UTC"
    assert join_profile_path(CF_BASE, q.credential_check_path).endswith("/client/v4/user/tokens/verify")
    assert q.models_path is not None
    assert "/client/v4/accounts/acc123/ai/models/search?" in join_profile_path(CF_BASE, q.models_path)


def test_loader_rejects_endpoint_path_leaving_the_base(tmp_path: Path) -> None:
    from importlib import resources

    text = resources.files("keyladder.catalog").joinpath("providers.yaml").read_text(encoding="utf-8")
    bad = text.replace("models_path: ../models/search", "models_path: ../../../../../../../../models", 1)
    assert bad != text
    f = tmp_path / "providers.yaml"
    f.write_text(bad, encoding="utf-8")
    with pytest.raises(CatalogError, match="cloudflare: models_path"):
        load_profiles(f)


async def test_cloudflare_credential_check_and_model_search() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/client/v4/user/tokens/verify":
            if request.headers.get("authorization") != "Bearer good":
                return httpx.Response(
                    401, json={"success": False, "errors": [{"code": 1000, "message": "Invalid API Token"}]}
                )
            return httpx.Response(200, json={"success": True, "result": {"id": "t", "status": "active"}})
        if request.url.path == "/client/v4/accounts/acc123/ai/models/search":
            assert request.url.params.get("task") == "Text Generation"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": [
                        {
                            "id": "fd81c856-07a9-4965-9241-a124f369826c",
                            "name": "@cf/openai/gpt-oss-120b",
                            "properties": [
                                {"property_id": "context_window", "value": "128000"},
                                {"property_id": "function_calling", "value": "true"},
                            ],
                        },
                        {"id": "x2", "name": "@cf/zai-org/glm-4.7-flash"},
                        {"id": "no-name"},
                    ],
                    "result_info": {"count": 3},
                },
            )
        return httpx.Response(405, json={"success": False, "errors": [{"message": "GET not supported"}]})

    async with transport(handler) as client:
        ad = OpenAICompatAdapter(get_profile("cloudflare"), client)
        ok = await ad.check_credential(secret="good", base_url=CF_BASE)
        assert ok.ok
        bad = await ad.check_credential(secret="nope", base_url=CF_BASE)
        assert not bad.ok and bad.error_class is ErrorClass.AUTH_FAILED
        models = await ad.list_models(secret="good", base_url=CF_BASE)
    assert [m.id for m in models] == ["@cf/openai/gpt-oss-120b", "@cf/zai-org/glm-4.7-flash"]
    assert models[0].context_window == 128000 and models[1].context_window is None
    assert models[0].display_name is None  # ``name`` is the id here, not a display name
    assert not any(u.endswith("/ai/v1/models") for u in seen)  # the 405 endpoint is never used


async def test_default_listing_fields_unchanged() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": "a", "name": "A"}], "result": [{"name": "zzz"}]})

    async with transport(handler) as client:
        models = await OpenAICompatAdapter(profile(), client).list_models(
            secret="s", base_url="https://upstream.test/v1"
        )
    assert [(m.id, m.display_name) for m in models] == [("a", "A")]
