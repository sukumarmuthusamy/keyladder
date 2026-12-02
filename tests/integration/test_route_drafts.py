"""Route drafts and publishing (fresh-eyes review M1, ADR 0010), the draft dry run in the simulator, and
the ``x-keyladder-route-version`` response header (n4)."""

from __future__ import annotations

from typing import Any

import httpx

from keyladder.db import config_version as cv
from tests.integration.harness import AsyncAdmin, Harness

HI = {"messages": [{"role": "user", "content": "x"}]}
GEMINI = {"targets": [{"provider": "gemini"}]}
GROQ = {"targets": [{"provider": "groq"}]}


async def _put(admin: AsyncAdmin, path: str, body: Any) -> httpx.Response:
    return await admin.client.put(path, json=body, headers=admin._headers())


async def _config_version(h: Harness) -> int:
    async with h.maker() as db:
        return await cv.current_version(db)


async def _served_by(h: Harness, model: str) -> tuple[str, str | None]:
    r = await h.chat(h.keys["app"], {**HI, "model": model})
    assert r.status_code == 200, r.text
    return r.headers["x-keyladder-provider"], r.headers.get("x-keyladder-route-version")


async def _project_id(admin: AsyncAdmin) -> str:
    items = (await admin.get("/admin/api/projects")).json()["items"]
    return str(next(p["id"] for p in items if p["slug"] == "app"))


async def test_draft_never_affects_traffic_and_publish_makes_it_current(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    route = (await admin.post("/admin/api/routes", json={"name": "coder", "config": GEMINI})).json()
    rid = route["id"]
    assert route["current_version"]["version"] == 1 and route["draft"] is None
    assert await _served_by(h, "coder") == ("gemini", "1")

    before = await _config_version(h)
    saved = await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": GROQ, "comment": "try groq"})
    assert saved.status_code == 200, saved.text
    draft = saved.json()["draft"]
    assert draft["config"] == GROQ and draft["comment"] == "try groq" and draft["base_version"] == 1
    assert draft["validation"] == {"ok": True, "error": None} and draft["stale"] is False
    assert saved.json()["current_version"]["version"] == 1
    # saving a draft changes neither traffic nor the routing configuration version
    assert await _config_version(h) == before
    assert await _served_by(h, "coder") == ("gemini", "1")

    # the simulator dry-runs the unsaved draft; without the override it shows the published config
    pid = await _project_id(admin)
    sim = (
        await admin.post(
            "/admin/api/simulate", json={"project_id": pid, "model": "coder", "route_config": GROQ}
        )
    ).json()
    assert sim["route_config_override"] is True and sim["would_try"][0].startswith("groq/")
    sim = (await admin.post("/admin/api/simulate", json={"project_id": pid, "model": "coder"})).json()
    assert sim["would_try"][0].startswith("gemini/") and "route_config_override" not in sim

    # publishing requires a comment
    assert (await admin.post(f"/admin/api/routes/{rid}/publish", json={})).status_code == 400
    assert (await admin.post(f"/admin/api/routes/{rid}/publish", json={"comment": ""})).status_code == 400
    pub = await admin.post(f"/admin/api/routes/{rid}/publish", json={"comment": "move coder to groq"})
    assert pub.status_code == 200, pub.text
    assert pub.json()["current_version"]["version"] == 2 and pub.json()["draft"] is None
    assert pub.json()["current_version"]["comment"] == "move coder to groq"
    assert await _config_version(h) > before  # the publish bumps the configuration version
    assert await _served_by(h, "coder") == ("groq", "2")

    # rollback keeps working
    back = await admin.post(f"/admin/api/routes/{rid}/rollback", json={"version": 1})
    assert back.status_code == 200 and back.json()["current_version"]["version"] == 1
    assert await _served_by(h, "coder") == ("gemini", "1")
    actions = [e["action"] for e in (await admin.get("/admin/api/audit")).json()["items"]]
    assert {"route.draft.save", "route.publish", "route.rollback"} <= set(actions)


async def test_publish_refuses_invalid_and_unroutable_drafts(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    rid = (await admin.post("/admin/api/routes", json={"name": "coder", "config": GEMINI})).json()["id"]
    publish = f"/admin/api/routes/{rid}/publish"
    assert (await admin.post(publish, json={"comment": "nothing to publish"})).status_code == 409

    # a draft may be saved before it is schema-valid, but it cannot be published
    bad = await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": {"strategy": "nope"}})
    assert bad.status_code == 200 and bad.json()["draft"]["validation"]["ok"] is False
    r = await admin.post(publish, json={"comment": "bad"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_request"
    not_object = await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": []})
    assert not_object.status_code == 400

    # a valid draft that routes nothing fails the synthetic checks, and every check says why
    await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": {"targets": [{"provider": "nowhere"}]}})
    r = await admin.post(publish, json={"comment": "typo"})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "publish_checks_failed" and err["retryable"] is False
    assert [c["name"] for c in err["details"]] == ["chat", "tools", "strict_json", "stream"]
    assert all(not c["ok"] and "match no deployment" in c["message"] for c in err["details"])
    gemini_tools = {"targets": [{"provider": "gemini"}], "filters": {"require_capabilities": ["tools"]}}
    await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": gemini_tools})
    r = await admin.post(publish, json={"comment": "tools only"})
    assert r.status_code == 422
    assert "2x missing_capability:tools" in r.json()["error"]["details"][0]["message"]
    route = (await admin.get(f"/admin/api/routes/{rid}")).json()
    assert route["current_version"]["version"] == 1 and route["draft"]["config"] == gemini_tools
    assert await _served_by(h, "coder") == ("gemini", "1")

    # every check is required: three passing checks are not enough
    nvidia = {"targets": [{"provider": "nvidia"}]}
    await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": nvidia})
    report = (await admin.post(f"/admin/api/routes/{rid}/draft/check", json={})).json()
    assert report["valid"] and not report["ok"]
    assert "strict_json" in report["message"] and "waive" in report["message"]
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["chat"]["ok"] and by_name["tools"]["ok"] and by_name["stream"]["ok"]
    assert not by_name["strict_json"]["ok"] and not by_name["strict_json"]["waived"]
    assert by_name["strict_json"]["reasons"] == {
        "missing_capability:json_schema": 1,  # nvidia/mock-text: unsupported
        "capability_unknown:json_schema": 1,  # nvidia/mock-tools: not stated
    }
    r = await admin.post(publish, json={"comment": "nvidia"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "publish_checks_failed"

    # a route that is narrow on purpose waives the check it cannot pass, by name
    waived = await admin.post(f"/admin/api/routes/{rid}/draft/check", json={"waive": ["strict_json"]})
    assert waived.json()["ok"] and "waived: strict_json" in waived.json()["message"]
    assert {c["name"]: c["waived"] for c in waived.json()["checks"]}["strict_json"] is True
    # waiving everything, or a check that does not exist, is refused
    everything = {"comment": "x", "waive": ["chat", "tools", "strict_json", "stream"]}
    assert (await admin.post(publish, json=everything)).status_code == 400
    assert (await admin.post(publish, json={"comment": "x", "waive": ["nope"]})).status_code == 400
    # waivers never rescue a draft that routes nothing
    r = await admin.post(f"/admin/api/routes/{rid}/draft/check", json={"waive": ["tools", "strict_json"]})
    assert r.json()["ok"]  # nvidia still serves chat and stream
    pub = await admin.post(publish, json={"comment": "nvidia: no JSON schema", "waive": ["strict_json"]})
    assert pub.status_code == 200, pub.text
    audit = (await admin.get("/admin/api/audit?action=route.publish")).json()
    entries = audit["items"] if isinstance(audit, dict) else audit
    assert any(e["details"].get("waived") == ["strict_json"] for e in entries)

    # identical to the published config: nothing to publish
    await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": nvidia})
    assert (await admin.post(publish, json={"comment": "same"})).status_code == 409
    discarded = await admin.delete(f"/admin/api/routes/{rid}/draft")
    assert discarded.status_code == 200 and discarded.json()["draft"] is None


async def test_publish_checks_ignore_transient_state_and_the_kill_switch(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    rid = (await admin.post("/admin/api/routes", json={"name": "coder", "config": GEMINI})).json()["id"]
    await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": {"targets": [{"provider": "groq"}]}})
    await h.set_credential("groq", "Groq", cooldown_until=h.clock.now().replace(year=2099))
    await h.set_settings(kill_switch=True)
    report = (await admin.post(f"/admin/api/routes/{rid}/draft/check", json={})).json()
    chat = report["checks"][0]
    assert report["ok"] and chat["ok"] and not chat["eligible"] and chat["deferred"]
    assert "unavailable right now" in chat["message"]


async def test_simulate_route_config_override_is_validated(ladder: Harness) -> None:
    admin = await ladder.admin()
    pid = await _project_id(admin)
    bad = await admin.post(
        "/admin/api/simulate",
        json={"project_id": pid, "model": "coder", "route_config": {"strategy": "nope"}},
    )
    assert bad.status_code == 400 and bad.json()["error"]["param"] == "route_config"
    default = await admin.post(
        "/admin/api/simulate", json={"project_id": pid, "model": "default", "route_config": GROQ}
    )
    assert default.status_code == 400
    # a brand-new route name can be dry-run before it exists
    new = (
        await admin.post(
            "/admin/api/simulate", json={"project_id": pid, "model": "brand-new", "route_config": GROQ}
        )
    ).json()
    assert new["would_try"] and all(w.startswith("groq/") for w in new["would_try"])


async def test_apply_still_publishes_directly_and_marks_a_draft_stale(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    await h.apply({"routes": [{"name": "coder", "config": GEMINI}]})
    rid = next(
        r["id"] for r in (await admin.get("/admin/api/routes")).json()["items"] if r["name"] == "coder"
    )
    await _put(admin, f"/admin/api/routes/{rid}/draft", {"config": GROQ})
    await h.apply({"routes": [{"name": "coder", "config": {"targets": [{"provider": "nvidia"}]}}]})
    route = (await admin.get(f"/admin/api/routes/{rid}")).json()
    assert route["current_version"]["version"] == 2  # apply published directly
    assert route["draft"]["config"] == GROQ and route["draft"]["stale"] is True
    assert await _served_by(h, "coder") == ("nvidia", "2")


async def test_route_version_header_for_presets_and_pins(ladder: Harness) -> None:
    h = ladder
    r = await h.chat(h.keys["app"], {**HI, "model": "auto"})
    assert r.headers["x-keyladder-route-version"] == "builtin"
    r = await h.chat(h.keys["app"], {**HI, "model": "gemini/mock-text"})
    assert r.status_code == 200 and "x-keyladder-route-version" not in r.headers
