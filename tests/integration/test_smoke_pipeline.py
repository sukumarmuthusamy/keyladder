"""Basic end-to-end pipeline: auth → plan → admission → adapter → settle → trace."""

from __future__ import annotations

from tests.integration.harness import Harness


async def test_plain_chat_through_gateway(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["choices"][0]["message"]["content"] == "Mock reply to: hi"
    assert body["model"] == "mock-text"
    assert r.headers["x-keyladder-credential"] == "Gemini-Primary"
    assert r.headers["x-keyladder-provider"] == "gemini"
    assert r.headers["x-keyladder-attempts"] == "1"
    rows = await h.ledger()
    assert len(rows) == 1 and rows[0].state == "settled" and rows[0].usage_confidence == "observed"
    trace = await h.trace(r.headers["x-request-id"])
    assert trace.status == "success" and trace.attempts_count == 1
