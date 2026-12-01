"""Admin resources: CRUD, validation, audit, and the guarantee that secrets never leave the vault."""

from __future__ import annotations

import io
import json
import logging
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from keyladder.clock import FakeClock
from keyladder.db.models import RequestAttempt, RequestTrace
from keyladder.db.tx import write_tx
from keyladder.security.virtual_keys import KeyCheck, authenticate_virtual_key
from keyladder.services.credentials import (
    CredentialTestInput,
    CredentialTestResult,
    UnavailableCredentialTester,
)
from keyladder.settings import Settings
from tests.conftest import ORIGIN, Admin, SetupCapture, do_setup
from tests.helpers import add_usage, run_db

SECRET = "sk-proj-TOPSECRET-abcdefghijklmnop0123456789"
SECRET2 = "gsk_ANOTHERSECRETabcdefghijklmnop"


def make_project(admin: Admin, slug: str = "app") -> dict[str, Any]:
    response = admin.post("/admin/api/projects", json={"slug": slug, "name": slug.title()})
    assert response.status_code == 201, response.text
    return response.json()  # type: ignore[no-any-return]


def make_credential(
    admin: Admin, name: str = "main", provider: str = "openai", secret: str = SECRET, **kw: Any
) -> dict[str, Any]:
    response = admin.post(
        "/admin/api/credentials", json={"provider_slug": provider, "name": name, "secret": secret, **kw}
    )
    assert response.status_code == 201, response.text
    return response.json()  # type: ignore[no-any-return]


def audit_actions(admin: Admin) -> list[str]:
    return [e["action"] for e in admin.get("/admin/api/audit", params={"limit": 200}).json()["items"]]


class TestProjects:
    def test_crud(self, admin: Admin) -> None:
        project = make_project(admin)
        assert admin.post("/admin/api/projects", json={"slug": "app", "name": "x"}).status_code == 409
        assert admin.post("/admin/api/projects", json={"slug": "Bad Slug", "name": "x"}).status_code == 400
        patched = admin.patch(
            f"/admin/api/projects/{project['id']}", json={"allowed_routes": ["auto"], "may_use_reserve": True}
        )
        assert patched.json()["allowed_routes"] == ["auto"] and patched.json()["may_use_reserve"] is True
        listing = admin.get("/admin/api/projects").json()
        assert listing["total"] == 1 and listing["items"][0]["slug"] == "app"
        assert admin.get("/admin/api/projects/NOPE").status_code == 404
        assert admin.delete(f"/admin/api/projects/{project['id']}").status_code == 200
        assert {"project.create", "project.update", "project.delete"} <= set(audit_actions(admin))

    def test_delete_refused_with_active_keys(self, admin: Admin) -> None:
        project = make_project(admin)
        key = admin.post("/admin/api/keys", json={"name": "k", "project_id": project["id"]}).json()["key"]
        assert admin.delete(f"/admin/api/projects/{project['id']}").status_code == 409
        admin.post(f"/admin/api/keys/{key['id']}/revoke")
        assert admin.delete(f"/admin/api/projects/{project['id']}").status_code == 200

    def test_unknown_fields_rejected(self, admin: Admin) -> None:
        response = admin.post("/admin/api/projects", json={"slug": "a", "name": "A", "is_admin": True})
        assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_request"


class TestCredentials:
    def test_create_never_returns_secret(self, admin: Admin) -> None:
        cred = make_credential(admin)
        text = json.dumps(cred)
        assert SECRET not in text and SECRET[:-4] not in text
        assert cred["secret_hint"] == SECRET[-4:] and cred["secret_version"] == 1
        assert not ({"secret", "secret_ciphertext", "wrapped_dek", "secret_nonce"} & set(cred))
        assert (
            admin.post(
                "/admin/api/credentials", json={"provider_slug": "openai", "name": "main", "secret": "x" * 20}
            ).status_code
            == 409
        )
        unknown = admin.post(
            "/admin/api/credentials", json={"provider_slug": "nope", "name": "x", "secret": "x" * 20}
        )
        assert unknown.status_code == 400

    def test_update_rotate_toggle_delete(self, admin: Admin) -> None:
        project = make_project(admin)
        cred = make_credential(admin)
        cid = cred["id"]
        patched = admin.patch(
            f"/admin/api/credentials/{cid}",
            json={"priority": 5, "allowed_project_ids": [project["id"]], "paid_allowed": True},
        )
        assert patched.status_code == 200
        assert patched.json()["priority"] == 5 and patched.json()["allowed_project_ids"] == [project["id"]]
        assert (
            admin.patch(f"/admin/api/credentials/{cid}", json={"allowed_project_ids": ["NOPE"]}).status_code
            == 400
        )
        rotated = admin.put(f"/admin/api/credentials/{cid}/secret", json={"secret": SECRET2}).json()
        assert rotated["secret_version"] == 2 and rotated["secret_fingerprint"] != cred["secret_fingerprint"]
        assert SECRET2 not in json.dumps(rotated)
        assert admin.post(f"/admin/api/credentials/{cid}/disable").json()["enabled"] is False
        assert admin.post(f"/admin/api/credentials/{cid}/enable").json()["enabled"] is True
        assert admin.delete(f"/admin/api/credentials/{cid}").status_code == 200
        assert admin.get(f"/admin/api/credentials/{cid}").status_code == 404
        actions = set(audit_actions(admin))
        assert {
            "credential.create",
            "credential.update",
            "credential.rotate_secret",
            "credential.disable",
            "credential.enable",
            "credential.delete",
        } <= actions

    def test_reorder_is_atomic(self, admin: Admin) -> None:
        a, b = make_credential(admin, "a"), make_credential(admin, "b")
        result = admin.post(
            "/admin/api/credentials/reorder",
            json={"items": [{"id": a["id"], "priority": 20}, {"id": b["id"], "priority": 10}]},
        )
        assert [c["name"] for c in result.json()] == ["b", "a"]
        bad = admin.post(
            "/admin/api/credentials/reorder",
            json={"items": [{"id": a["id"], "priority": 1}, {"id": "NOPE", "priority": 2}]},
        )
        assert bad.status_code == 400
        assert admin.get(f"/admin/api/credentials/{a['id']}").json()["priority"] == 20

    def test_bulk_import(self, admin: Admin) -> None:
        make_credential(admin, "existing")
        text = "\n".join(
            [
                "# comment",
                f"openai:one={SECRET}",
                f"groq:two='{SECRET2}'",
                f"openai:existing={SECRET}",
                f"openai:one={SECRET}",
                "nope:three=sk-whatever-1234567890",
                "garbage line with sk-proj-LEAKYLEAKY1234567890",
            ]
        )
        dry = admin.post("/admin/api/credentials/import", json={"text": text, "dry_run": True}).json()
        assert dry["created"] == 0 and [r["status"] for r in dry["results"]].count("would_create") == 2
        result = admin.post("/admin/api/credentials/import", json={"text": text})
        body = result.json()
        assert [r["status"] for r in body["results"]] == [
            "created",
            "created",
            "exists",
            "duplicate",
            "invalid",
            "invalid",
        ]
        assert body["created"] == 2
        raw = result.text
        for secret in (SECRET, SECRET2, "LEAKYLEAKY"):
            assert secret not in raw

    def test_tester_default_and_injected(self, admin: Admin, app: FastAPI) -> None:
        cred = make_credential(admin)
        # The app's default is the real (network) tester; this test pins the "unavailable" fallback.
        app.state.ctx.credential_tester = UnavailableCredentialTester()
        default = admin.post(f"/admin/api/credentials/{cred['id']}/test", json={}).json()
        assert default["status"] == "not_available" and default["credential"]["last_validated_at"] is None

        seen: list[CredentialTestInput] = []

        class Tester:
            async def test(self, request: CredentialTestInput) -> CredentialTestResult:
                seen.append(request)
                return CredentialTestResult(
                    "failed", f"upstream rejected key {request.secret}", "auth_failed", 12
                )

        app.state.ctx.credential_tester = Tester()
        result = admin.post(f"/admin/api/credentials/{cred['id']}/test", json={}).json()
        assert seen and seen[0].secret == SECRET  # the tester gets the decrypted secret...
        assert result["status"] == "failed" and SECRET not in json.dumps(result)  # ...the client never does
        assert result["credential"]["last_validation_result"] == "failed"
        # auth failures quarantine the credential until it is re-validated
        assert result["credential"]["health_state"] == "quarantined"


class TestPools:
    def test_pool_membership(self, admin: Admin) -> None:
        pool = admin.post("/admin/api/pools", json={"name": "openai-org", "provider_slug": "openai"}).json()
        a, b = make_credential(admin, "a"), make_credential(admin, "b")
        groq = make_credential(admin, "g", provider="groq", secret=SECRET2)
        attached = admin.post(
            f"/admin/api/pools/{pool['id']}/credentials", json={"credential_ids": [a["id"], b["id"]]}
        )
        assert sorted(attached.json()["pool"]["credential_ids"]) == sorted([a["id"], b["id"]])
        wrong = admin.post(
            f"/admin/api/pools/{pool['id']}/credentials", json={"credential_ids": [groq["id"]]}
        )
        assert wrong.status_code == 400
        assert admin.delete(f"/admin/api/pools/{pool['id']}/credentials/{a['id']}").status_code == 200
        assert admin.get(f"/admin/api/credentials/{a['id']}").json()["pool_id"] is None
        assert admin.delete(f"/admin/api/pools/{pool['id']}").status_code == 200
        assert admin.get(f"/admin/api/credentials/{b['id']}").json()["pool_id"] is None


class TestModels:
    def test_models_and_assignments(self, admin: Admin) -> None:
        model = admin.post(
            "/admin/api/models",
            json={"provider_slug": "openai", "model_id": "gpt-test", "context_window": 1000},
        ).json()
        assert model["origin"] == "manual"
        patched = admin.patch(
            f"/admin/api/models/{model['id']}",
            json={
                "quality_tier": 4,
                "overrides": {
                    "context_window": 2000,
                    "pricing": {
                        "input_micro_usd_per_mtok": 100,
                        "output_micro_usd_per_mtok": 200,
                        "source": "owner invoice",
                    },
                    "capabilities": {"tools": {"state": "verified", "source": "manual test"}},
                },
            },
        ).json()
        assert patched["effective"]["context_window"] == 2000 and patched["catalog"]["context_window"] == 1000
        assert patched["effective"]["pricing"]["source"] == "owner invoice"
        assert patched["effective"]["capabilities"]["tools"]["state"] == "verified"
        no_source = admin.patch(
            f"/admin/api/models/{model['id']}",
            json={"overrides": {"pricing": {"input_micro_usd_per_mtok": 1, "output_micro_usd_per_mtok": 1}}},
        )
        assert no_source.status_code == 400
        cleared = admin.patch(
            f"/admin/api/models/{model['id']}", json={"overrides": {"context_window": None}}
        ).json()
        assert cleared["effective"]["context_window"] == 1000
        listing = admin.get("/admin/api/models", params={"q": "GPT-T"}).json()
        assert listing["total"] == 1
        cred = make_credential(admin)
        other = admin.post(
            "/admin/api/models", json={"provider_slug": "openai", "model_id": "gpt-two"}
        ).json()
        assigned = admin.put(
            f"/admin/api/credentials/{cred['id']}/models",
            json={"items": [{"model_id": other["id"], "rank": 0}, {"model_id": model["id"], "rank": 1}]},
        ).json()
        assert [a["upstream_model_id"] for a in assigned] == ["gpt-two", "gpt-test"]
        groq_model = admin.post(
            "/admin/api/models", json={"provider_slug": "groq", "model_id": "llama"}
        ).json()
        mismatch = admin.put(
            f"/admin/api/credentials/{cred['id']}/models", json={"items": [{"model_id": groq_model["id"]}]}
        )
        assert mismatch.status_code == 400
        assert admin.delete(f"/admin/api/models/{model['id']}").status_code == 200
        assert len(admin.get(f"/admin/api/credentials/{cred['id']}/models").json()) == 1


class TestRoutes:
    def test_versions_and_rollback(self, admin: Admin) -> None:
        route = admin.post(
            "/admin/api/routes", json={"name": "coder", "config": {"strategy": "priority"}}
        ).json()
        assert route["current_version"]["version"] == 1
        same = admin.patch(
            f"/admin/api/routes/{route['id']}", json={"config": {"strategy": "priority"}}
        ).json()
        assert same["current_version"]["version"] == 1  # unchanged config: no new version
        v2 = admin.patch(
            f"/admin/api/routes/{route['id']}", json={"config": {"strategy": "latency"}, "comment": "faster"}
        ).json()
        assert (
            v2["current_version"]["version"] == 2 and v2["current_version"]["config"]["strategy"] == "latency"
        )
        versions = admin.get(f"/admin/api/routes/{route['id']}/versions").json()
        assert [v["version"] for v in versions] == [2, 1]
        back = admin.post(f"/admin/api/routes/{route['id']}/rollback", json={"version": 1}).json()
        assert back["current_version"]["version"] == 1
        assert len(admin.get(f"/admin/api/routes/{route['id']}/versions").json()) == 2
        assert admin.post(f"/admin/api/routes/{route['id']}/rollback", json={"version": 9}).status_code == 404
        invalid = admin.post("/admin/api/routes", json={"name": "bad", "config": {"strategy": "nope"}})
        assert invalid.status_code == 400 and "nope" not in invalid.json()["error"]["message"]
        assert {"route.create", "route.update", "route.rollback"} <= set(audit_actions(admin))


class TestKeys:
    def test_lifecycle(self, admin: Admin, settings: Settings, clock: FakeClock) -> None:
        project = make_project(admin)
        created = admin.post("/admin/api/keys", json={"name": "ci", "project_id": project["id"]})
        assert created.status_code == 201 and created.headers["cache-control"] == "no-store"
        token, key = created.json()["token"], created.json()["key"]
        assert token.startswith(f"kl-{key['public_id']}-") and key["masked_token"].endswith("********")
        listing = admin.get("/admin/api/keys").text
        assert token not in listing and token[-20:] not in listing

        async def check(maker, t: str) -> KeyCheck:  # type: ignore[no-untyped-def]
            async with maker() as db:
                return (await authenticate_virtual_key(db, t, clock.now())).status

        assert run_db(settings, lambda m: check(m, token)) == KeyCheck.ok
        assert (
            run_db(settings, lambda m: check(m, token[:-1] + ("A" if token[-1] != "A" else "B")))
            == KeyCheck.unknown
        )
        rotated = admin.post(f"/admin/api/keys/{key['id']}/rotate", json={"grace_seconds": 60}).json()
        new_token = rotated["token"]
        assert new_token != token and rotated["key"]["public_id"] == key["public_id"]
        assert run_db(settings, lambda m: check(m, token)) == KeyCheck.ok  # grace period
        assert run_db(settings, lambda m: check(m, new_token)) == KeyCheck.ok
        clock.advance(timedelta(seconds=61))
        assert run_db(settings, lambda m: check(m, token)) == KeyCheck.unknown
        admin.post(f"/admin/api/keys/{key['id']}/revoke")
        assert run_db(settings, lambda m: check(m, new_token)) == KeyCheck.revoked
        assert admin.post(f"/admin/api/keys/{key['id']}/rotate", json={}).status_code == 409

    def test_expiry_and_disabled_project(self, admin: Admin, settings: Settings, clock: FakeClock) -> None:
        project = make_project(admin)
        soon = (clock.now() + timedelta(minutes=5)).isoformat()
        token = admin.post(
            "/admin/api/keys", json={"name": "t", "project_id": project["id"], "expires_at": soon}
        ).json()["token"]

        async def check(maker) -> KeyCheck:  # type: ignore[no-untyped-def]
            async with maker() as db:
                return (await authenticate_virtual_key(db, token, clock.now())).status

        admin.patch(f"/admin/api/projects/{project['id']}", json={"enabled": False})
        assert run_db(settings, check) == KeyCheck.project_disabled
        clock.advance(timedelta(minutes=6))
        assert run_db(settings, check) == KeyCheck.expired
        past = admin.post(
            "/admin/api/keys",
            json={"name": "p", "project_id": project["id"], "expires_at": "2000-01-01T00:00:00Z"},
        )
        assert past.status_code == 400


class TestLimits:
    def base(self, **kw: Any) -> dict[str, Any]:
        return {
            "name": "daily",
            "scope_type": "gateway",
            "metric": "requests",
            "window_kind": "day",
            "cap": 100,
            **kw,
        }

    @pytest.mark.parametrize(
        "overrides",
        [
            {"reserve": 101},
            {"reserve": -1},
            {"cap": -5},
            {"timezone": "Not/AZone"},
            {"window_kind": "rolling"},
            {"window_seconds": 60},
            {"metric": "concurrent"},
            {"reset_offset_minutes": 1440},
            {"scope_type": "project", "scope_id": "NOPE"},
            {"scope_type": "project"},
            {"scope_id": "x"},
            {"scope_type": "provider", "scope_id": "nope"},
            {"metric": "bananas"},
        ],
    )
    def test_validation(self, admin: Admin, overrides: dict[str, Any]) -> None:
        response = admin.post("/admin/api/limits", json=self.base(**overrides))
        assert response.status_code == 400, overrides

    def test_crud_and_status(self, admin: Admin, settings: Settings, clock: FakeClock) -> None:
        project = make_project(admin)
        created = admin.post(
            "/admin/api/limits",
            json=self.base(
                scope_type="project",
                scope_id=project["id"],
                reserve=20,
                timezone="America/New_York",
                reset_offset_minutes=60,
            ),
        )
        assert created.status_code == 201, created.text
        lim = created.json()
        assert admin.patch(f"/admin/api/limits/{lim['id']}", json={"reserve": 200}).status_code == 400
        assert admin.patch(f"/admin/api/limits/{lim['id']}", json={"cap": 50}).json()["cap"] == 50
        provider_limit = admin.post(
            "/admin/api/limits",
            json=self.base(
                name="groq-rpm",
                scope_type="provider",
                scope_id="groq",
                window_kind="rolling",
                window_seconds=60,
                cap=30,
            ),
        )
        assert provider_limit.status_code == 201
        concurrent = admin.post(
            "/admin/api/limits", json=self.base(name="conc", metric="concurrent", window_kind="none", cap=2)
        )
        assert concurrent.status_code == 201

        async def ledger(maker) -> None:  # type: ignore[no-untyped-def]
            pid = project["id"]
            await add_usage(
                maker, clock, project_id=pid, state="settled", settled_requests=10, reserved_requests=12
            )
            await add_usage(maker, clock, project_id=pid, state="reserved", reserved_requests=5)
            await add_usage(maker, clock, project_id=pid, state="uncertain", reserved_requests=7)
            await add_usage(maker, clock, project_id=pid, state="released", reserved_requests=100)
            await add_usage(
                maker,
                clock,
                project_id=pid,
                state="settled",
                settled_requests=99,
                created_at=clock.now() - timedelta(days=3),
            )
            await add_usage(maker, clock, provider_slug="groq", state="settled", settled_requests=4)

        run_db(settings, ledger)
        statuses = {s["name"]: s for s in admin.get("/admin/api/usage/limits").json()}
        daily = statuses["daily"]
        assert daily["used"] == {"settled": 10, "reserved": 5, "uncertain": 7, "effective": 22}
        assert daily["remaining_normal"] == 50 - 20 - 22 and daily["remaining_including_reserve"] == 28
        assert daily["state"] == "ok" and daily["next_reset"] == daily["window_end"]
        assert daily["window_start"] < clock.now().isoformat().replace("+00:00", "Z") < daily["window_end"]
        groq = statuses["groq-rpm"]
        assert (
            groq["used"]["effective"] == 4 and groq["window_end"] is None and groq["next_reset"] is not None
        )
        assert statuses["conc"]["used"]["reserved"] == 1  # one in-flight reservation gateway-wide
        summary = admin.get("/admin/api/usage/summary", params={"group_by": "project"}).json()
        by_project = {g["key"]: g["by_state"] for g in summary["groups"]}
        states = by_project[project["id"]]
        assert states["settled"]["requests"] == 109 and states["reserved"]["requests"] == 5
        assert states["uncertain"]["requests"] == 7 and states["released"]["requests"] == 100
        since = (clock.now() - timedelta(days=1)).isoformat()
        windowed = admin.get(
            "/admin/api/usage/summary", params={"group_by": "project", "since": since}
        ).json()
        assert {g["key"]: g["by_state"] for g in windowed["groups"]}[project["id"]]["settled"][
            "requests"
        ] == 10
        assert (
            admin.get("/admin/api/usage/summary", params={"since": "2026-01-01T00:00:00"}).status_code == 400
        )
        assert admin.delete(f"/admin/api/limits/{lim['id']}").status_code == 200


class TestSettings:
    def test_paid_usage_requires_confirmation(self, admin: Admin) -> None:
        values = admin.get("/admin/api/settings").json()["values"]
        assert values["paid_usage_enabled"] is False and values["kill_switch"] is False
        refused = admin.patch("/admin/api/settings", json={"values": {"paid_usage_enabled": True}})
        assert refused.status_code == 400
        ok = admin.patch(
            "/admin/api/settings", json={"values": {"paid_usage_enabled": True}, "confirm_paid_usage": True}
        )
        assert ok.json()["values"]["paid_usage_enabled"] is True
        assert "settings.paid_usage" in audit_actions(admin)
        assert (
            admin.patch("/admin/api/settings", json={"values": {"trace_retention_days": 0}}).status_code
            == 400
        )
        assert admin.patch("/admin/api/settings", json={"values": {"nope": 1}}).status_code == 400
        assert admin.patch("/admin/api/settings", json={"values": {"kill_switch": "yes"}}).status_code == 400


class TestAuditAndTraces:
    def test_audit_pagination_and_filters(self, admin: Admin) -> None:
        for i in range(5):
            make_project(admin, f"p{i}")
        first = admin.get("/admin/api/audit", params={"limit": 2, "action": "project."}).json()
        assert len(first["items"]) == 2 and first["next_cursor"]
        second = admin.get(
            "/admin/api/audit", params={"limit": 2, "action": "project.", "cursor": first["next_cursor"]}
        ).json()
        assert {e["id"] for e in first["items"]}.isdisjoint({e["id"] for e in second["items"]})
        event = first["items"][0]
        assert (
            event["actor"] == "owner:owner"
            and event["request_id"].startswith("req_")
            and event["source_ip_hash"]
        )

    def test_traces(self, admin: Admin, settings: Settings, clock: FakeClock) -> None:
        async def insert(maker) -> None:  # type: ignore[no-untyped-def]
            async with maker() as db, write_tx(db):
                for i, status in enumerate(["success", "error", "success"]):
                    rid = f"req_01TRACE{i:018d}"
                    db.add(
                        RequestTrace(
                            id=rid,
                            created_at=clock.now(),
                            endpoint="chat.completions",
                            status=status,
                            provider_slug="groq",
                            stream=False,
                            decision={"candidates": []},
                        )
                    )
                    await db.flush()
                    db.add(
                        RequestAttempt(
                            id=f"A{i:025d}", request_id=rid, ordinal=0, started_at=clock.now(), outcome=status
                        )
                    )

        run_db(settings, insert)
        listing = admin.get("/admin/api/traces", params={"status": "success"}).json()
        assert len(listing["items"]) == 2
        detail = admin.get(f"/admin/api/traces/{listing['items'][0]['id']}").json()
        assert detail["decision"] == {"candidates": []} and len(detail["attempts"]) == 1
        assert admin.get("/admin/api/traces/req_nope").status_code == 404


class TestConfigAndBackup:
    def test_export_import_round_trip(self, admin: Admin) -> None:
        project = make_project(admin)
        cred = make_credential(admin)
        pool = admin.post("/admin/api/pools", json={"name": "org", "provider_slug": "openai"}).json()
        admin.post(f"/admin/api/pools/{pool['id']}/credentials", json={"credential_ids": [cred["id"]]})
        admin.patch(f"/admin/api/credentials/{cred['id']}", json={"allowed_project_ids": [project["id"]]})
        admin.post("/admin/api/routes", json={"name": "coder", "config": {"strategy": "cost"}})
        admin.post(
            "/admin/api/limits",
            json={
                "name": "app-day",
                "scope_type": "project",
                "scope_id": project["id"],
                "metric": "requests",
                "window_kind": "day",
                "cap": 10,
            },
        )
        exported = admin.get("/admin/api/config/export")
        assert exported.status_code == 200 and SECRET not in exported.text
        assert "scope: app" in exported.text and "pool: org" in exported.text
        result = admin.post("/admin/api/config/import", json={"yaml": exported.text, "dry_run": False}).json()
        assert result["changed"] is False, result  # idempotent
        edited = exported.text.replace("cap: 10", "cap: 20")
        dry = admin.post("/admin/api/config/import", json={"yaml": edited}).json()
        assert dry["dry_run"] and any(
            c["action"] == "update" and c["kind"] == "limit" for c in dry["changes"]
        )
        lim = admin.get("/admin/api/limits").json()["items"][0]
        assert lim["cap"] == 10  # dry run wrote nothing
        with_secret = admin.post(
            "/admin/api/config/import",
            json={"yaml": "credentials:\n- {provider: openai, name: x, secret: '${X}'}\n"},
        )
        assert with_secret.status_code == 400
        bad = admin.post("/admin/api/config/import", json={"yaml": "projects: [1, 2"})
        assert bad.status_code == 400

    def test_backup_download(self, admin: Admin, tmp_path: Path) -> None:
        make_credential(admin)
        response = admin.post("/admin/api/backup")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/octet-stream"
        assert ".klbak" in response.headers["content-disposition"]
        assert SECRET.encode() not in response.content and b"manifest.json" not in response.content
        from keyladder.services.backup import decrypt_archive

        downloaded = tmp_path / "download.klbak"
        downloaded.write_bytes(response.content)
        inner = decrypt_archive(downloaded, admin.client.app.state.ctx.master_key)  # type: ignore[attr-defined]
        with zipfile.ZipFile(io.BytesIO(inner)) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            assert manifest["tables"]["credentials"]["rows"] == 1
            assert SECRET.encode() not in b"".join(archive.read(n) for n in archive.namelist())
        assert "backup.create" in audit_actions(admin)


def test_secrets_never_leak_anywhere(
    client: TestClient, setup_capture: SetupCapture, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """Drive every secret-handling endpoint, then scan responses, logs and the database files."""
    caplog.set_level(logging.DEBUG)
    response = do_setup(client, setup_capture.token)
    admin = Admin(client, response.json()["csrf_token"])
    bodies: list[str] = []

    def keep(r: Any) -> Any:
        bodies.append(r.text + json.dumps(dict(r.headers)))
        return r

    cred = keep(
        admin.post("/admin/api/credentials", json={"provider_slug": "openai", "name": "a", "secret": SECRET})
    ).json()
    keep(admin.put(f"/admin/api/credentials/{cred['id']}/secret", json={"secret": SECRET2}))
    keep(admin.post("/admin/api/credentials/import", json={"text": f"openai:b={SECRET}\nbroken {SECRET2}"}))
    keep(
        admin.post("/admin/api/credentials", json={"provider_slug": "openai", "name": "a", "secret": SECRET})
    )  # 409
    keep(
        admin.post(
            "/admin/api/credentials", json={"provider_slug": "openai", "name": "bad name!", "secret": SECRET}
        )
    )  # 400
    keep(
        admin.post(
            "/admin/api/credentials",
            json={"provider_slug": "openai", "name": "c", "secret": SECRET, "extra": 1},
        )
    )
    for path in (
        "/admin/api/credentials",
        f"/admin/api/credentials/{cred['id']}",
        "/admin/api/audit?limit=200",
        "/admin/api/config/export",
        "/admin/api/providers",
    ):
        keep(admin.get(path))
    for body in bodies:
        assert SECRET not in body and SECRET2 not in body
    assert SECRET not in caplog.text and SECRET2 not in caplog.text
    data_dir = Path(settings.data_dir)
    for file in data_dir.glob("keyladder.db*"):
        content = file.read_bytes()
        assert SECRET.encode() not in content and SECRET2.encode() not in content, file


def test_owner_cannot_read_ciphertext_columns(admin: Admin, settings: Settings) -> None:
    from keyladder.db.models import Credential

    make_credential(admin)

    async def fetch(maker) -> bytes:  # type: ignore[no-untyped-def]
        async with maker() as db:
            return (await db.execute(select(Credential.secret_ciphertext))).scalar_one()  # type: ignore[no-any-return]

    ciphertext = run_db(settings, fetch)
    listing = admin.get("/admin/api/credentials").text
    assert ciphertext.hex() not in listing
    import base64

    assert base64.b64encode(ciphertext).decode() not in listing


_ = ORIGIN
