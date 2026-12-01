"""Opt-in content capture (review M3): off by default; when on, the scrubbed request messages and response
text are stored per trace with a short retention, purged by the reconciler and by the purge action.

Leak probes: provider key values (the one serving the request and any other stored credential's), the
caller's virtual key and known key shapes put into a prompt never reach the stored content."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select

from keyladder.db.models import AuditEvent, RequestTrace, TraceContent
from keyladder.services.content_capture import MAX_CHARS, ContentCapture
from keyladder.services.reconciler import reconcile_once
from tests.integration.harness import CAPS_EMBED, FAKE_SECRETS, Harness, model_doc

GEMINI_KEY = FAKE_SECRETS["SECRET_GEMINI_PRIMARY"]  # serves the request
GROQ_KEY = FAKE_SECRETS["SECRET_GROQ"]  # another stored credential
FOREIGN_KEY = "sk-ant-api03-someoneelseskey000000000000"  # not stored here: caught by its shape
MARKER = "capture-marker-31337"


def _leaky(token: str) -> dict[str, Any]:
    prompt = f"{MARKER} keys: {GEMINI_KEY} {GROQ_KEY} {FOREIGN_KEY} mine={token} done"
    return {"model": "auto", "messages": [{"role": "user", "content": prompt}]}


async def _contents(h: Harness) -> list[TraceContent]:
    async with h.maker() as db:
        return list((await db.execute(select(TraceContent))).scalars())


def _assert_clean(blob: str, token: str) -> None:
    for secret in (GEMINI_KEY, GROQ_KEY, FOREIGN_KEY, token):
        assert secret not in blob
    assert "[REDACTED]" in blob


async def test_capture_is_off_by_default(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], _leaky(h.keys["app"]))
    assert r.status_code == 200
    assert await _contents(h) == []
    admin = await h.admin()
    settings = (await admin.get("/admin/api/settings")).json()["values"]
    assert settings["content_capture"] is False and settings["content_capture_retention_hours"] == 24


async def test_capture_stores_scrubbed_messages_and_response(ladder: Harness) -> None:
    h = ladder
    token = h.keys["app"]
    await h.set_settings(content_capture=True)
    r = await h.chat(token, _leaky(token))
    assert r.status_code == 200
    (row,) = await _contents(h)
    rid = r.headers["x-request-id"]
    assert row.request_id == rid
    stored = json.dumps(row.request_messages) + (row.response_text or "")
    assert MARKER in json.dumps(row.request_messages)  # the content is there ...
    assert row.response_text is not None and MARKER in row.response_text  # (the mock echoes the prompt)
    _assert_clean(stored, token)  # ... without any secret
    assert row.expires_at - row.created_at == timedelta(hours=24)
    assert row.truncated is False
    # the trace detail shows it; the metadata-only trace itself never contains it
    admin = await h.admin()
    detail = (await admin.get(f"/admin/api/traces/{rid}")).json()
    captured = detail["captured_content"]
    assert captured["request_messages"][0]["role"] == "user"
    assert MARKER in captured["response_text"]
    trace = await h.trace(rid)
    assert MARKER not in json.dumps(trace.decision)
    # exports never carry captured content
    exported = (await admin.get("/admin/api/traces/export")).text
    assert MARKER not in exported and GEMINI_KEY not in exported


async def test_capture_streaming_response_is_scrubbed(ladder: Harness) -> None:
    h = ladder
    token = h.keys["app"]
    await h.set_settings(content_capture=True)
    r = await h.chat(token, {**_leaky(token), "stream": True})
    assert r.status_code == 200 and "[DONE]" in r.text
    await h.drain()
    (row,) = await _contents(h)
    assert row.response_text is not None and MARKER in row.response_text
    _assert_clean(json.dumps(row.request_messages) + row.response_text, token)


async def test_capture_anthropic_messages_includes_system(ladder: Harness) -> None:
    h = ladder
    token = h.keys["app"]
    await h.set_settings(content_capture=True)
    r = await h.client.post(
        "/v1/messages",
        json={
            "model": "auto",
            "max_tokens": 32,
            "system": f"system prompt with {GROQ_KEY}",
            "messages": [{"role": "user", "content": f"{MARKER} {GEMINI_KEY}"}],
        },
        headers={"x-api-key": token},
    )
    assert r.status_code == 200, r.text
    (row,) = await _contents(h)
    assert row.request_messages is not None
    assert row.request_messages[0]["role"] == "system"
    blob = json.dumps(row.request_messages) + (row.response_text or "")
    assert GROQ_KEY not in blob and GEMINI_KEY not in blob and token not in blob and MARKER in blob


async def test_playground_capture_without_virtual_key(ladder: Harness) -> None:
    h = ladder
    await h.set_settings(content_capture=True)
    admin = await h.admin()
    async with h.maker() as db:
        from keyladder.db.models import Project

        pid = (await db.execute(select(Project.id).where(Project.slug == "app"))).scalar_one()
    r = await admin.post(
        "/admin/api/playground",
        json={
            "project_id": pid,
            "model": "auto",
            "messages": [{"role": "user", "content": f"{MARKER} {GROQ_KEY}"}],
        },
    )
    assert r.status_code == 200, r.text
    detail = (await admin.get(f"/admin/api/traces/{r.json()['trace_id']}")).json()
    blob = json.dumps(detail["captured_content"])
    assert MARKER in blob and GROQ_KEY not in blob


async def test_embeddings_are_never_captured(h: Harness) -> None:
    await h.apply(
        {
            "projects": [{"slug": "app", "name": "App"}],
            "models": [model_doc("mock", "mock-embed", CAPS_EMBED, max_output_tokens=1)],
            "credentials": [
                {
                    "provider": "mock",
                    "name": "mock-a",
                    "secret": "${SECRET_MOCK_A}",
                    "models": [{"model": "mock-embed", "rank": 0}],
                }
            ],
        }
    )
    token, _ = await h.create_key("app")
    await h.set_settings(content_capture=True)
    r = await h.client.post(
        "/v1/embeddings",
        json={"model": "auto", "input": MARKER},
        headers={"authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    assert await _contents(h) == []


async def test_rejected_request_keeps_the_scrubbed_request(ladder: Harness) -> None:
    h = ladder
    token = h.keys["app"]
    await h.set_settings(content_capture=True)
    r = await h.chat(token, {**_leaky(token), "model": "no-such-model"})
    assert r.status_code == 404
    (row,) = await _contents(h)
    assert row.response_text is None
    _assert_clean(json.dumps(row.request_messages), token)


async def test_capture_retention_purges_content_but_keeps_the_trace(ladder: Harness) -> None:
    h = ladder
    await h.set_settings(content_capture=True, content_capture_retention_hours=2)
    r = await h.chat(h.keys["app"], _leaky(h.keys["app"]))
    rid = r.headers["x-request-id"]
    (row,) = await _contents(h)
    assert row.expires_at - row.created_at == timedelta(hours=2)
    h.clock.advance(timedelta(hours=1))
    assert (await reconcile_once(h.maker, h.clock)).content_purged == 0
    assert len(await _contents(h)) == 1
    h.clock.advance(timedelta(hours=1, seconds=1))
    report = await reconcile_once(h.maker, h.clock)
    assert report.content_purged == 1 and report.traces_pruned == 0
    assert await _contents(h) == []
    assert (await h.trace(rid)).status == "success"


async def test_default_retention_is_24_hours(ladder: Harness) -> None:
    h = ladder
    await h.set_settings(content_capture=True)
    await h.chat(h.keys["app"], _leaky(h.keys["app"]))
    h.clock.advance(timedelta(hours=23, minutes=59))
    assert (await reconcile_once(h.maker, h.clock)).content_purged == 0
    h.clock.advance(timedelta(minutes=2))
    assert (await reconcile_once(h.maker, h.clock)).content_purged == 1


async def test_deleting_the_trace_deletes_its_content(ladder: Harness) -> None:
    h = ladder
    await h.set_settings(content_capture=True, trace_retention_days=1, content_capture_retention_hours=48)
    await h.chat(h.keys["app"], _leaky(h.keys["app"]))
    h.clock.advance(timedelta(days=1, seconds=1))
    report = await reconcile_once(h.maker, h.clock)
    assert report.traces_pruned == 1
    async with h.maker() as db:
        assert (await db.execute(select(func.count()).select_from(TraceContent))).scalar_one() == 0
        assert (await db.execute(select(func.count()).select_from(RequestTrace))).scalar_one() == 0


async def test_purge_now_deletes_all_content_and_is_audited(ladder: Harness) -> None:
    h = ladder
    await h.set_settings(content_capture=True)
    for _ in range(2):
        await h.chat(h.keys["app"], _leaky(h.keys["app"]))
    admin = await h.admin()
    r = await admin.post("/admin/api/content/purge")
    assert r.status_code == 200 and r.json() == {"purged": 2}
    assert await _contents(h) == []
    assert len(await h.traces()) == 2  # trace metadata stays
    async with h.maker() as db:
        (event,) = (
            (await db.execute(select(AuditEvent).where(AuditEvent.action == "content.purge"))).scalars().all()
        )
    assert event.details == {"purged": 2}
    assert (await h.client.post("/admin/api/content/purge")).status_code in (401, 403)


async def test_retention_setting_is_validated(ladder: Harness) -> None:
    admin = await ladder.admin()
    for bad in (0, 169, "24", True):
        r = await admin.patch(
            "/admin/api/settings", json={"values": {"content_capture_retention_hours": bad}}
        )
        assert r.status_code == 400, bad
    r = await admin.patch("/admin/api/settings", json={"values": {"content_capture_retention_hours": 6}})
    assert r.status_code == 200 and r.json()["values"]["content_capture_retention_hours"] == 6


def test_scrub_happens_before_truncation_and_marks_it() -> None:
    secret = "AIzaUNITTESTsecret0000000000000000000"
    cap = ContentCapture(secrets=[secret], ttl=timedelta(hours=1))
    cap.set_request({"messages": [{"role": "user", "content": "x" * (MAX_CHARS + 10) + secret}]})
    cap.add_response_text(secret + "y" * (MAX_CHARS * 3))
    messages, response, truncated = cap.scrubbed()
    assert truncated is True
    assert messages is not None and messages[0]["role"] == "keyladder"
    assert response is not None and len(response) <= MAX_CHARS and secret not in response
    assert response.startswith("[REDACTED]")


def test_encoded_variants_of_a_secret_are_scrubbed() -> None:
    import base64

    secret = "nvapi-UNITTEST-secret-value-000000000001"
    b64 = base64.b64encode(secret.encode()).decode()
    cap = ContentCapture(secrets=[secret], ttl=timedelta(hours=1))
    cap.set_request({"messages": [{"role": "user", "content": f"b64={b64}"}]})
    messages, _, _ = cap.scrubbed()
    assert b64 not in json.dumps(messages)


def test_captured_content_is_never_backed_up() -> None:
    from keyladder.services import backup

    assert "trace_contents" not in {t.name for t in backup._tables()}
