"""N6 (review 3): the simulator refuses what /v1 refuses, and malformed input is a 4xx, never a 500."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select, update

from keyladder.db.models import Project, VirtualKey
from tests.integration.harness import Harness

HI = {"model": "auto", "messages": [{"role": "user", "content": "x"}]}


async def _pid(h: Harness) -> str:
    async with h.maker() as db:
        return (await db.execute(select(Project.id).where(Project.slug == "app"))).scalar_one()


async def test_simulator_reflects_revoked_and_expired_keys(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    token, kid = await h.create_key("app", name="soon-revoked")
    assert (await admin.post("/admin/api/simulate", json={"key_id": kid, "model": "auto"})).json()[
        "would_try"
    ]
    async with h.maker() as db:
        await db.execute(update(VirtualKey).where(VirtualKey.id == kid).values(revoked_at=h.clock.now()))
        await db.commit()
    out = (await admin.post("/admin/api/simulate", json={"key_id": kid, "model": "auto"})).json()
    assert out["error"]["code"] == "invalid_api_key" and out["error"]["reason"] == "revoked"
    assert not out.get("would_try")
    assert (await h.chat(token, HI)).status_code == 401
    _, kid2 = await h.create_key("app", name="expiring", expires_at=h.clock.now() + timedelta(minutes=1))
    h.clock.advance(timedelta(minutes=2))
    out = (await admin.post("/admin/api/simulate", json={"key_id": kid2, "model": "auto"})).json()
    assert out["error"]["code"] == "invalid_api_key" and out["error"]["reason"] == "expired"


async def test_simulator_reflects_disabled_project_and_kill_switch(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    pid = await _pid(h)
    _, kid = await h.create_key("app", name="k2")
    await h.set_settings(kill_switch=True)
    out = (await admin.post("/admin/api/simulate", json={"project_id": pid, "model": "auto"})).json()
    assert out["error"]["code"] == "kill_switch_active" and not out.get("would_try")
    await h.set_settings(kill_switch=False)
    async with h.maker() as db:
        await db.execute(update(Project).where(Project.id == pid).values(enabled=False))
        await db.commit()
    for body in ({"project_id": pid, "model": "auto"}, {"key_id": kid, "model": "auto"}):
        out = (await admin.post("/admin/api/simulate", json=body)).json()
        assert out["error"]["code"] in ("project_disabled", "invalid_api_key"), out
        assert not out.get("would_try")


async def test_simulator_project_mode_never_assumes_reserve(ladder: Harness) -> None:
    h = ladder
    await h.apply({"projects": [{"slug": "app", "name": "App", "may_use_reserve": True}]})
    admin = await h.admin()
    out = (
        await admin.post("/admin/api/simulate", json={"project_id": await _pid(h), "model": "auto"})
    ).json()
    assert out["principal"]["may_use_reserve"] is False  # the reserve needs the key flag too (as in /v1)


async def test_simulator_rejects_badly_typed_input(ladder: Harness) -> None:
    h = ladder
    admin = await h.admin()
    pid = await _pid(h)
    for flags in (
        {"estimated_input_tokens": "lots"},
        {"estimated_input_tokens": 10**30},
        {"tools": "yes please"},
        {"no_such_flag": True},
    ):
        r = await admin.post(
            "/admin/api/simulate", json={"project_id": pid, "model": "auto", "requirements": flags}
        )
        assert r.status_code in (400, 422), (flags, r.status_code, r.text)
    r = await admin.post(
        "/admin/api/simulate",
        json={"project_id": pid, "model": "auto", "overrides": {"max_attempts": "many"}},
    )
    assert r.status_code in (400, 422)
    r = await admin.post(
        "/admin/api/simulate", json={"project_id": pid, "model": "auto", "requirements": {"tools": True}}
    )
    assert r.status_code == 200 and r.json()["would_try"][0] == "nvidia/mock-tools via NVIDIA"
