"""Regression tests for review findings: secrets, egress, headers, bounded bodies, catalog strictness."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import httpx
import pytest

from keyladder.catalog.egress import EgressError, validate_base_url
from keyladder.catalog.registry import CatalogError, get_profile, load_profiles
from keyladder.protocol.anthropic_messages import anthropic_to_internal, parse_messages_request
from keyladder.protocol.openai_chat import EmbeddingsRequest, SystemMessage
from keyladder.providers import base as pbase
from keyladder.providers.base import AuthScheme, EmbeddingsAdapterRequest, ErrorClass, UpstreamError
from keyladder.providers.http import EgressGuard
from keyladder.providers.openai_compat import OpenAICompatAdapter

from .helpers import RecordingStream, areq, chat_req, profile, transport

SECRET = "sk-live-0123456789abcdefSECRET"
OK = {
    "id": "x",
    "model": "m",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
}


# ---------------------------------------------------------------- H2: secrets never in repr


def test_h2_request_reprs_hide_secret() -> None:
    a = areq(secret=SECRET)
    e = EmbeddingsAdapterRequest(
        request=EmbeddingsRequest(model="e", input="x"),
        upstream_model="e",
        secret=SECRET,
        base_url="https://u",
    )
    for obj in (a, e):
        assert SECRET not in repr(obj) and SECRET not in str(obj)
    assert a.secret is not None and a.secret.reveal() == SECRET  # type: ignore[union-attr]  # still usable


def test_h2_meta_no_secretish_field_has_repr() -> None:
    for name in dir(pbase):
        cls = getattr(pbase, name)
        if isinstance(cls, type) and dataclasses.is_dataclass(cls):
            for f in dataclasses.fields(cls):
                if any(
                    w in f.name.lower() for w in ("secret", "token", "api_key", "password")
                ) and f.type in ("str | None", "str"):
                    assert f.repr is False, f"{name}.{f.name} is shown in repr"


# ---------------------------------------------------------------- H7: connect-time egress guard


@pytest.mark.parametrize(
    ("base_url", "addrs", "allow_local"),
    [
        ("https://evil.example/v1", ["169.254.169.254"], False),
        ("https://evil.example/v1", ["169.254.169.254"], True),  # metadata refused even when local
        ("https://evil.example/v1", ["10.0.0.5"], False),
        ("https://rebind.example/v1", ["93.184.215.14", "127.0.0.1"], False),
        ("https://2130706433/v1", ["127.0.0.1"], False),
        ("https://[fe80::1]/v1", [], True),
        ("http://api.example.com/v1", ["93.184.215.14"], True),  # L4: cleartext to a public host
    ],
)
async def test_h7_adapter_refuses_before_any_send(base_url: str, addrs: list[str], allow_local: bool) -> None:
    sent: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        sent.append(r)
        return httpx.Response(200, json=OK)

    guard = EgressGuard(resolver=lambda h, p: addrs)
    async with transport(handler) as client:
        ad = OpenAICompatAdapter(profile(), client, egress=guard)
        with pytest.raises(UpstreamError) as ei:
            await ad.chat(areq(base_url=base_url, allow_local=allow_local, secret=SECRET))
        assert ei.value.error_class is ErrorClass.CONNECT_ERROR and ei.value.provider_code == "egress_refused"
        assert ei.value.request_sent is False
        with pytest.raises(UpstreamError):
            async with ad.chat_stream(
                areq(chat_req(stream=True), base_url=base_url, allow_local=allow_local)
            ):
                pass
        bad = await ad.check_credential(secret=SECRET, base_url=base_url, allow_local=allow_local)
        assert not bad.ok and bad.error_class is ErrorClass.CONNECT_ERROR
    assert sent == []


async def test_h7_local_endpoint_allowed_only_when_marked() -> None:
    guard = EgressGuard(resolver=lambda h, p: ["192.168.1.20"])
    async with transport(lambda r: httpx.Response(200, json=OK)) as client:
        ad = OpenAICompatAdapter(profile(), client, egress=guard)
        res = await ad.chat(areq(base_url="http://llm.lan:8000/v1", allow_local=True))
        assert res.response.choices[0].message.content == "ok"
        with pytest.raises(UpstreamError):
            await ad.chat(areq(base_url="http://llm.lan:8000/v1"))
        local_profile = dataclasses.replace(profile(), is_local=True)
        assert await OpenAICompatAdapter(local_profile, client, egress=guard).chat(
            areq(base_url="http://llm.lan:8000/v1")
        )


def test_l4_http_requires_every_address_local() -> None:
    with pytest.raises(EgressError) as ei:
        validate_base_url(
            "http://api.openai.com/v1", allow_local=True, resolver=lambda h, p: ["93.184.215.14"]
        )
    assert ei.value.reason == "https_required"
    with pytest.raises(EgressError):
        validate_base_url("http://api.example.com", allow_local=True, resolve=False)
    assert validate_base_url("http://127.0.0.1:11434/v1", allow_local=True).is_local


def test_h7_bundled_profiles_validated_at_load(tmp_path: Path) -> None:
    src = Path(__file__).parents[2] / "src" / "keyladder" / "catalog" / "providers.yaml"
    text = src.read_text().replace(
        "base_url: https://api.groq.com/openai/v1", "base_url: http://169.254.169.254/v1"
    )
    f = tmp_path / "p.yaml"
    f.write_text(text)
    with pytest.raises(CatalogError, match="egress"):
        load_profiles(f)


# ---------------------------------------------------------------- M12: header shadowing


async def test_m12_custom_auth_header_cannot_be_shadowed_and_billing_headers_dropped() -> None:
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=OK)

    p = profile(
        auth=AuthScheme(kind="header", header_name="X-Custom-Key", prefix=""),
        extra_headers={"x-custom-key": "FROM-PROFILE"},
    )
    extra = {
        "x-custom-key": "ATTACKER",
        "OpenAI-Organization": "org-other",
        "OpenAI-Project": "proj_other",
        "X-Forwarded-For": "1.2.3.4",
        "x-request-id": "rid-1",
    }
    async with transport(handler) as client:
        await OpenAICompatAdapter(p, client).chat(areq(extra_headers=extra, secret="REAL"))
        allowed = profile(allowed_caller_headers=frozenset({"openai-project"}))
        await OpenAICompatAdapter(allowed, client).chat(areq(extra_headers=extra))
    h = seen[0].headers
    assert h.get_list("x-custom-key") == ["REAL"]
    assert "openai-organization" not in h and "openai-project" not in h and "x-forwarded-for" not in h
    assert h["x-request-id"] == "rid-1"
    assert seen[1].headers["openai-project"] == "proj_other" and "openai-organization" not in seen[1].headers
    assert seen[1].headers.get_list("authorization") == [f"Bearer {areq().secret.reveal()}"]  # type: ignore[union-attr]


# ---------------------------------------------------------------- M10: enforced max output sent


async def test_m10_enforced_max_output_is_sent_when_client_sets_none() -> None:
    seen: list[dict] = []  # type: ignore[type-arg]

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(json.loads(r.content))
        return httpx.Response(200, json=OK)

    async with transport(handler) as client:
        ad = OpenAICompatAdapter(profile(rename_params={"max_tokens": "max_completion_tokens"}), client)
        res = await ad.chat(areq(max_output_tokens=8192))
        await ad.chat(areq(chat_req(max_tokens=50), max_output_tokens=8192))
    assert seen[0]["max_completion_tokens"] == 8192 and "enforced_max_tokens:8192" in res.adjustments
    assert seen[1]["max_completion_tokens"] == 50  # the client's own limit wins


# ---------------------------------------------------------------- M13: bounded auxiliary bodies


class Endless(httpx.AsyncByteStream):
    """'Endless' 1 MiB chunks, bounded at 64 MiB so a regression fails cleanly instead of OOM."""

    def __init__(self) -> None:
        self.closed = False
        self.yielded = 0

    async def __aiter__(self):  # type: ignore[no-untyped-def,override]
        while self.yielded < 64:
            self.yielded += 1
            yield b"x" * (1024 * 1024)

    async def aclose(self) -> None:
        self.closed = True


async def test_m13_endless_models_body_is_capped_and_closed() -> None:
    streams: list[Endless] = []

    def handler(r: httpx.Request) -> httpx.Response:
        s = Endless()
        streams.append(s)
        return httpx.Response(200, stream=s)

    async with transport(handler) as client:
        with pytest.raises(UpstreamError) as ei:
            await OpenAICompatAdapter(profile(), client).list_models(
                secret="s", base_url="https://upstream.test/v1"
            )
    assert ei.value.error_class is ErrorClass.MALFORMED_RESPONSE and streams[0].closed
    assert streams[0].yielded <= 10  # stopped right after the 8 MiB cap, not after reading everything


async def test_m13_embeddings_body_is_bounded() -> None:
    rec: list[RecordingStream] = []

    def handler(r: httpx.Request) -> httpx.Response:
        s = RecordingStream([b"{" * 10])
        rec.append(s)
        return httpx.Response(200, stream=s)

    er = EmbeddingsAdapterRequest(
        request=EmbeddingsRequest(model="e", input="x"),
        upstream_model="e",
        secret="s",
        base_url="https://upstream.test/v1",
    )
    async with transport(handler) as client:
        with pytest.raises(UpstreamError):
            await OpenAICompatAdapter(profile(supports_embeddings=True), client).embeddings(er)
    assert rec[0].closed


# ---------------------------------------------------------------- M15: quirk typos fail loudly


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            "reject_params: [presence_penalty, frequency_penalty, logprobs, top_logprobs]",
            "reject_params: [presence_penality, frequency_penalty, logprobs, top_logprobs]",
        ),
        ("drop_params: [seed, metadata]", "drop_params: [seeed, metadata]"),
        (
            "rename_params: {max_tokens: max_completion_tokens}",
            "rename_params: {max_tokens: max_complete_tokens}",
        ),
        (
            "passthrough_params: [top_k]\n      supports_stream_usage: true\n      supports_embeddings: false",  # noqa: E501
            "passthrough_params: [topk]\n      supports_stream_usage: true\n      supports_embeddings: false",
        ),
        ("quota_reset_tz: America/Los_Angeles", "quota_reset_tz: Mars/Olympus"),
    ],
)
def test_m15_quirk_typos_raise(tmp_path: Path, old: str, new: str) -> None:
    src = (Path(__file__).parents[2] / "src" / "keyladder" / "catalog" / "providers.yaml").read_text()
    assert old in src
    f = tmp_path / "p.yaml"
    f.write_text(src.replace(old, new, 1))
    with pytest.raises(CatalogError):
        load_profiles(f)


# ---------------------------------------------------------------- L14: system blocks become a string


def test_l14_system_blocks_joined_into_string() -> None:
    req = parse_messages_request(
        {
            "model": "c",
            "max_tokens": 5,
            "system": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
            "messages": [{"role": "user", "content": "x"}],
        }
    )
    sysmsg = anthropic_to_internal(req)[0].messages[0]
    assert isinstance(sysmsg, SystemMessage) and sysmsg.content == "a\n\nb"


def test_openrouter_profile_carries_error_rules() -> None:
    assert {r.error_class for r in get_profile("openrouter").quirks.error_rules} == {
        ErrorClass.CONTENT_FILTERED,
        ErrorClass.INVALID_REQUEST,
    }
