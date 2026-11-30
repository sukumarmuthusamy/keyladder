"""Classification of error bodies captured live on 2026-11-30 (fixtures/provider_errors/live/)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from keyladder.providers.base import ErrorClass, UpstreamError, fallback_action
from keyladder.providers.openai_compat import OpenAICompatAdapter, classify_openai_error, extract_error_info

LIVE = Path(__file__).parent / "fixtures" / "provider_errors" / "live"


def fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((LIVE / name).read_text())
    return data


def _classify(name: str, upstream_model: str | None = None) -> UpstreamError:
    fx = fixture(name)
    body = json.dumps(fx["body"]).encode()
    return classify_openai_error(
        fx["status"], body, httpx.Headers(fx["headers"]), upstream_model=upstream_model
    )


CASES = [
    ("gemini_404_not_available_to_new_users.json", ErrorClass.MODEL_NOT_FOUND),
    ("gemini_503_high_demand.json", ErrorClass.UPSTREAM_UNAVAILABLE),
    ("huggingface_402_prepaid_credits_required.json", ErrorClass.QUOTA_EXHAUSTED),
    ("cerebras_401_wrong_api_key.json", ErrorClass.AUTH_FAILED),
    ("groq_404_decommissioned_model.json", ErrorClass.MODEL_NOT_FOUND),
]


def test_every_live_fixture_is_covered() -> None:
    assert {p.name for p in LIVE.glob("*.json")} == {name for name, _ in CASES}


@pytest.mark.parametrize(("name", "expected"), CASES)
def test_live_bodies_classify(name: str, expected: ErrorClass) -> None:
    assert _classify(name).error_class is expected  # without the model id: the wording alone decides


def test_gemini_list_wrapper_is_parsed() -> None:
    fx = fixture("gemini_404_not_available_to_new_users.json")
    assert isinstance(fx["body"], list)
    info = extract_error_info(fx["body"], json.dumps(fx["body"]).encode())
    assert "no longer available to new users" in info.message
    assert {"404", "not_found"} <= info.codes


def test_gemini_high_demand_is_retryable_elsewhere() -> None:
    e = _classify("gemini_503_high_demand.json")
    assert e.error_class is ErrorClass.UPSTREAM_UNAVAILABLE
    decision = fallback_action(e.error_class, committed_stream=False, retry_uncertain=False)
    assert decision.fallback and decision.trips_circuit and not decision.disable_deployment


@pytest.mark.parametrize(("name", "expected"), CASES)
async def test_live_bodies_through_the_adapter(name: str, expected: ErrorClass) -> None:
    """The same bodies, as HTTP responses to a real adapter chat call (mock transport)."""
    from tests.dataplane.test_openai_compat_adapter import areq, profile, transport

    fx = fixture(name)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(fx["status"], content=json.dumps(fx["body"]).encode(), headers=fx["headers"])

    async with transport(handler) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).chat(areq())
    assert ei.value.error_class is expected
    assert ei.value.http_status == fx["status"]
