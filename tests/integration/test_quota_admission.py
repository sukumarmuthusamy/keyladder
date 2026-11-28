"""Admission against the DB ledger: pools, protected reserves, all-or-nothing multi-scope limits."""

from __future__ import annotations

from typing import Any

from tests.integration.harness import CAPS_TEXT, Harness, model_doc

HI = {"model": "gemini/mock-text", "messages": [{"role": "user", "content": "hi"}]}


def pooled_doc(limits: list[dict[str, Any]], *, may_use_reserve: bool = False) -> dict[str, Any]:
    text = [{"model": "mock-text", "rank": 0}]
    return {
        "projects": [
            {"slug": "app", "name": "App"},
            {"slug": "vip", "name": "VIP", "may_use_reserve": may_use_reserve},
        ],
        "pools": [{"name": "gemini-project", "provider": "gemini"}],
        "models": [model_doc("gemini", "mock-text", CAPS_TEXT)],
        "credentials": [
            {
                "provider": "gemini",
                "name": "Gemini-Primary",
                "secret": "${SECRET_GEMINI_PRIMARY}",
                "priority": 1,
                "pool": "gemini-project",
                "models": text,
            },
            {
                "provider": "gemini",
                "name": "Gemini-Secondary",
                "secret": "${SECRET_GEMINI_SECONDARY}",
                "priority": 2,
                "pool": "gemini-project",
                "models": text,
            },
        ],
        "limits": limits,
    }


async def test_shared_pool_daily_cap_is_not_multiplied_by_keys(h: Harness) -> None:
    await h.apply(
        pooled_doc(
            [
                {
                    "name": "pool-daily",
                    "scope_type": "pool",
                    "scope": "gemini-project",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 10,
                }
            ]
        )
    )
    token, _ = await h.create_key("app")
    statuses: list[int] = []
    served: list[str] = []
    for i in range(15):
        if i == 6:  # move traffic to the second credential halfway through
            await h.set_credential("gemini", "Gemini-Primary", enabled=False)
        r = await h.chat(token, HI)
        statuses.append(r.status_code)
        if r.status_code == 200:
            served.append(r.headers["x-keyladder-credential"])
        else:
            body = r.json()["error"]
            assert body["code"] == "quota_exhausted" and "pool-daily" in body["message"]
            assert int(r.headers["retry-after"]) >= 1
    assert statuses.count(200) == 10 and statuses.count(429) == 5
    assert set(served) == {"Gemini-Primary", "Gemini-Secondary"}
    rows = await h.ledger()
    pool_rows = [r for r in rows if r.pool_id is not None and r.state != "released"]
    assert len(pool_rows) == 10  # exactly 10 admitted across both credentials
    assert len(h.upstream_requests("gemini")) == 10


async def test_protected_reserve_20_with_5_reserved(h: Harness) -> None:
    await h.apply(
        pooled_doc(
            [
                {
                    "name": "gemini-daily",
                    "scope_type": "provider",
                    "scope": "gemini",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 20,
                    "reserve": 5,
                }
            ],
            may_use_reserve=True,
        )
    )
    normal, _ = await h.create_key("app", name="normal")
    vip, _ = await h.create_key("vip", name="vip", may_use_reserve=True)
    vip_project_only, _ = await h.create_key("vip", name="vip-no-flag")  # key flag off: no reserve
    ok_normal = sum([(await h.chat(normal, HI)).status_code == 200 for _ in range(20)])
    assert ok_normal == 15
    assert (await h.chat(vip_project_only, HI)).status_code == 429
    ok_vip = sum([(await h.chat(vip, HI)).status_code == 200 for _ in range(10)])
    assert ok_vip == 5
    rows = [r for r in await h.ledger() if r.state == "settled"]
    assert len(rows) == 20  # nobody exceeds the cap
    assert sum(r.uses_reserve for r in rows) == 5
    assert len(h.upstream_requests("gemini")) == 20


async def test_multi_scope_limits_are_all_or_nothing(h: Harness) -> None:
    """key cap 8, project cap 6, credential cap 7: the tightest binds and denied attempts write nothing."""
    await h.apply(pooled_doc([]))
    token, key_id = await h.create_key("app")
    cred = await h.credential_id("gemini", "Gemini-Primary")
    await h.set_credential("gemini", "Gemini-Secondary", enabled=False)
    async with h.maker() as db:
        from keyladder.db.models import VirtualKey

        public_id = (await db.get(VirtualKey, key_id)).public_id  # type: ignore[union-attr]
    del cred
    await h.apply(
        {
            "limits": [
                {
                    "name": "key-cap",
                    "scope_type": "key",
                    "scope": public_id,
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 8,
                },
                {
                    "name": "project-cap",
                    "scope_type": "project",
                    "scope": "app",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 6,
                },
                {
                    "name": "cred-cap",
                    "scope_type": "credential",
                    "scope": "gemini/Gemini-Primary",
                    "metric": "requests",
                    "window_kind": "day",
                    "cap": 7,
                },
            ]
        }
    )
    codes = [(await h.chat(token, HI)).status_code for _ in range(10)]
    assert codes.count(200) == 6 and codes.count(429) == 4
    rows = await h.ledger()
    assert len(rows) == 6  # denials never insert a row
    assert all(r.state == "settled" and r.key_id == key_id for r in rows)
    r = await h.chat(token, HI)
    trace = await h.trace(r.headers["x-request-id"])
    denial = trace.decision["admission_denials"][0]
    assert denial["limit_name"] == "project-cap" and denial["used"] == 6 and denial["cap"] == 6
    assert trace.status == "error" or trace.status == "rejected"


async def test_token_limit_uses_estimate_plus_max_output(h: Harness) -> None:
    await h.apply(
        pooled_doc(
            [
                {
                    "name": "tokens",
                    "scope_type": "provider",
                    "scope": "gemini",
                    "metric": "total_tokens",
                    "window_kind": "minute",
                    "cap": 300,
                }
            ]
        )
    )
    token, _ = await h.create_key("app")
    # estimate(input) + max_tokens (200) must fit; the settled row then counts observed usage only
    r = await h.chat(token, {**HI, "max_tokens": 200})
    assert r.status_code == 200, r.text
    row = (await h.ledger())[0]
    assert row.reserved_output_tokens == 200
    assert row.settled_output_tokens == r.json()["usage"]["completion_tokens"]
    r = await h.chat(token, {**HI, "max_tokens": 290})
    assert r.status_code == 429 and r.json()["error"]["code"] == "quota_exhausted"
