"""Admission under real concurrency (asyncio.gather) on SQLite and, when KEYLADDER_TEST_PG_URL is set,
PostgreSQL. Assertions are against the DB ledger and the mock upstream's request log."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from tests.integration.harness import CAPS_TEXT, Harness, model_doc


def doc(
    limits: list[dict[str, Any]], *, max_concurrency: int | None = None, slow: bool = False
) -> dict[str, Any]:
    model = "mock-slow-300" if slow else "mock-text"
    cred: dict[str, Any] = {
        "provider": "gemini",
        "name": "Gemini-Primary",
        "secret": "${SECRET_GEMINI_PRIMARY}",
        "priority": 1,
        "models": [{"model": model, "rank": 0}],
    }
    if max_concurrency is not None:
        cred["max_concurrency"] = max_concurrency
    return {
        "projects": [{"slug": "app", "name": "App"}],
        "models": [model_doc("gemini", model, CAPS_TEXT)],
        "credentials": [cred],
        "limits": limits,
    }


def _limit(name: str, scope_type: str, scope: str | None, cap: int, **kw: Any) -> dict[str, Any]:
    return {
        "name": name,
        "scope_type": scope_type,
        "scope": scope,
        "metric": kw.pop("metric", "requests"),
        "window_kind": kw.pop("window_kind", "day"),
        "cap": cap,
        **kw,
    }


async def _blast(h: Harness, token: str, n: int, model: str = "gemini/mock-text") -> list[Any]:
    body = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
    return list(await asyncio.gather(*(h.chat(token, body) for _ in range(n))))


async def test_100_concurrent_requests_against_a_10_request_limit(hb: Harness) -> None:
    h = hb
    await h.apply(doc([_limit("ten", "provider", "gemini", 10)]))
    token, _ = await h.create_key("app")
    t0 = time.monotonic()
    responses = await _blast(h, token, 100)
    elapsed = time.monotonic() - t0
    codes = [r.status_code for r in responses]
    assert codes.count(200) == 10, codes
    assert codes.count(429) == 90
    assert {r.json()["error"]["code"] for r in responses if r.status_code == 429} == {"quota_exhausted"}
    assert all("retry-after" in r.headers for r in responses if r.status_code == 429)
    assert len(h.upstream_requests("gemini")) == 10  # denied requests never reached the upstream
    rows = await h.ledger()
    assert len(rows) == 10 and {r.state for r in rows} == {"settled"}
    assert sum(r.settled_requests for r in rows) == 10
    traces = await h.traces()
    assert len(traces) == 100
    assert sum(t.status == "success" for t in traces) == 10
    print(f"[{h.keys['backend']}] 100 concurrent vs cap 10: 10 x 200, 90 x 429 in {elapsed:.2f}s")


class BlockingUpstream:
    """Holds every admitted request inside the upstream until the test releases them, so "in flight" is
    deterministic (no timing assumption) and records the maximum number of concurrent upstream calls."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.active = 0
        self.max_active = 0
        self.arrived = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response | None:
        if request.url.host != "generativelanguage.googleapis.com":
            return None
        self.arrived += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await self.release.wait()
        finally:
            self.active -= 1
        body = {
            "id": "chatcmpl-held",
            "object": "chat.completion",
            "created": 1,
            "model": "mock-text",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
        return httpx.Response(200, json=body)


async def _held_blast(h: Harness, token: str, n: int) -> tuple[list[Any], BlockingUpstream]:
    """Fire ``n`` concurrent requests; release the upstream only once every request was either admitted
    (it is waiting upstream) or answered (denied), then collect all responses."""
    upstream = BlockingUpstream()
    h.router.override = upstream
    body = {"model": "gemini/mock-text", "messages": [{"role": "user", "content": "hi"}]}
    tasks = [asyncio.create_task(h.chat(token, body)) for _ in range(n)]
    deadline = time.monotonic() + 30
    while upstream.arrived + sum(t.done() for t in tasks) < n:
        assert time.monotonic() < deadline, "requests neither admitted nor denied"
        await asyncio.sleep(0.01)
    upstream.release.set()
    responses = list(await asyncio.gather(*tasks))
    h.router.override = None
    return responses, upstream


async def test_concurrent_in_flight_cap_with_held_upstream(hb: Harness) -> None:
    h = hb
    await h.apply(
        doc(
            [
                _limit(
                    "inflight",
                    "credential",
                    "gemini/Gemini-Primary",
                    5,
                    metric="concurrent",
                    window_kind="none",
                )
            ]
        )
    )
    token, _ = await h.create_key("app")
    responses, upstream = await _held_blast(h, token, 20)
    codes = [r.status_code for r in responses]
    assert codes.count(200) == 5 and codes.count(429) == 15, codes
    assert upstream.arrived == 5 and upstream.max_active == 5
    denied = [r.json()["error"] for r in responses if r.status_code == 429]
    assert all("inflight" in e["message"] and e["code"] == "quota_exhausted" for e in denied)
    rows = await h.ledger()
    assert len(rows) == 5 and all(r.state == "settled" for r in rows)  # nothing left reserved
    # capacity is free again once the held requests finished
    again, upstream = await _held_blast(h, token, 3)
    assert [r.status_code for r in again] == [200, 200, 200] and upstream.max_active == 3


async def test_concurrency_slots_free_as_requests_finish(hb: Harness) -> None:
    """With a real (slow) upstream, more than ``cap`` requests may succeed overall, but never more than
    ``cap`` are in flight at once."""
    h = hb
    await h.apply(
        doc(
            [
                _limit(
                    "inflight",
                    "credential",
                    "gemini/Gemini-Primary",
                    3,
                    metric="concurrent",
                    window_kind="none",
                )
            ]
        )
    )
    token, _ = await h.create_key("app")
    upstream = BlockingUpstream()
    upstream.release.set()  # do not hold: requests finish on their own
    h.router.override = upstream
    responses = await _blast(h, token, 30)
    assert upstream.max_active <= 3
    assert sum(r.status_code == 200 for r in responses) == upstream.arrived


async def test_credential_max_concurrency_is_an_implicit_limit(hb: Harness) -> None:
    h = hb
    await h.apply(doc([], max_concurrency=3))
    token, _ = await h.create_key("app")
    responses, upstream = await _held_blast(h, token, 12)
    codes = [r.status_code for r in responses]
    assert codes.count(200) == 3 and codes.count(429) == 9
    assert upstream.arrived == 3 and upstream.max_active == 3


async def test_concurrent_key_project_credential_limits_all_or_nothing(hb: Harness) -> None:
    h = hb
    await h.apply(doc([]))
    token, key_id = await h.create_key("app")
    from keyladder.db.models import VirtualKey

    async with h.maker() as db:
        public_id = (await db.get(VirtualKey, key_id)).public_id  # type: ignore[union-attr]
    await h.apply(
        {
            "limits": [
                _limit("key-30", "key", public_id, 30),
                _limit("project-20", "project", "app", 20),
                _limit("cred-25", "credential", "gemini/Gemini-Primary", 25),
            ]
        }
    )
    responses = await _blast(h, token, 50)
    codes = [r.status_code for r in responses]
    assert codes.count(200) == 20 and codes.count(429) == 30
    rows = await h.ledger()
    assert len(rows) == 20 and all(r.key_id == key_id and r.state == "settled" for r in rows)
    assert len(h.upstream_requests("gemini")) == 20
