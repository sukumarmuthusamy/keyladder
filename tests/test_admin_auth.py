"""Control-plane authentication and browser-facing defences."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from keyladder.clock import FakeClock
from keyladder.security.sessions import cookie_name
from tests.conftest import ORIGIN, OWNER, PASSWORD, Admin, SetupCapture, do_setup
from tests.helpers import run_db

PUBLIC_ADMIN = {
    ("GET", "/admin/api/session"),
    ("GET", "/admin/api/setup/status"),
    ("POST", "/admin/api/setup"),
    ("POST", "/admin/api/login"),
}


@contextmanager
def _second_client(app: FastAPI) -> Iterator[TestClient]:
    """Another browser against the already-running app (no second lifespan)."""
    yield TestClient(app, base_url=ORIGIN)


def login(client: TestClient, username: str = OWNER, password: str = PASSWORD, origin: str = ORIGIN):  # type: ignore[no-untyped-def]
    return client.post(
        "/admin/api/login", json={"username": username, "password": password}, headers={"origin": origin}
    )


class TestSetup:
    def test_setup_token_flow(
        self, client: TestClient, setup_capture: SetupCapture, caplog: pytest.LogCaptureFixture
    ) -> None:
        assert client.get("/admin/api/setup/status").json() == {"needs_setup": True}
        session = client.get("/admin/api/session").json()
        assert session["authenticated"] is False and session["needs_setup"] is True
        url = setup_capture.urls[-1]
        assert url.startswith("http://127.0.0.1:8787/setup?token=kls_")
        response = do_setup(client, setup_capture.token)
        assert response.status_code == 201
        body = response.json()
        assert body["authenticated"] and body["username"] == OWNER and body["csrf_token"]
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert client.get("/admin/api/setup/status").json() == {"needs_setup": False}
        # One-time: the token is consumed.
        again = do_setup(client, setup_capture.token, username="other")
        assert again.status_code == 401 and again.json()["error"]["code"] == "setup_token_invalid"

    def test_setup_url_is_logged(self, settings, clock: FakeClock, caplog: pytest.LogCaptureFixture) -> None:  # type: ignore[no-untyped-def]
        from keyladder.app import create_app

        caplog.set_level(logging.WARNING, logger="keyladder.setup")
        with TestClient(create_app(settings, clock=clock), base_url=ORIGIN):
            pass
        assert "Open this one-time link" in caplog.text and "/setup?token=kls_" in caplog.text

    def test_wrong_token_and_password_policy(self, client: TestClient, setup_capture: SetupCapture) -> None:
        bad = do_setup(client, "kls_not-the-token")
        assert bad.status_code == 401
        weak = do_setup(client, setup_capture.token, password="short")
        assert weak.status_code == 400 and weak.json()["error"]["code"] == "weak_password"
        # A failed attempt does not consume the token.
        assert do_setup(client, setup_capture.token).status_code == 201

    def test_setup_requires_same_origin(self, client: TestClient, setup_capture: SetupCapture) -> None:
        response = client.post(
            "/admin/api/setup",
            json={"token": setup_capture.token, "username": OWNER, "password": PASSWORD},
            headers={"origin": "http://evil.example"},
        )
        assert response.status_code == 403 and response.json()["error"]["code"] == "origin_rejected"

    def test_setup_token_expires(
        self, client: TestClient, setup_capture: SetupCapture, clock: FakeClock
    ) -> None:
        clock.advance(timedelta(hours=25))
        assert do_setup(client, setup_capture.token).status_code == 401


class TestLogin:
    def test_login_logout(self, admin: Admin) -> None:
        client = admin.client
        logout = admin.post("/admin/api/logout")
        assert logout.status_code == 200
        assert client.get("/admin/api/me").status_code == 401
        response = login(client)
        assert response.status_code == 200 and response.json()["csrf_token"]
        token = response.json()["csrf_token"]
        assert client.get("/admin/api/me", headers={"x-csrf-token": token}).json()["username"] == OWNER

    def test_generic_errors(self, admin: Admin) -> None:
        wrong_password = login(admin.client, password="wrong password here")
        unknown_user = login(admin.client, username="nobody")
        assert wrong_password.status_code == unknown_user.status_code == 401
        assert wrong_password.json()["error"]["message"] == unknown_user.json()["error"]["message"]
        assert wrong_password.json()["error"]["message"] == "invalid username or password"

    def test_throttle(self, admin: Admin, clock: FakeClock) -> None:
        for _ in range(5):
            assert login(admin.client, password="wrong password here").status_code == 401
        throttled = login(admin.client)  # even the right password is refused while throttled
        assert throttled.status_code == 429
        assert throttled.json()["error"]["code"] == "login_throttled"
        assert int(throttled.headers["retry-after"]) >= 1
        clock.advance(2)
        assert login(admin.client).status_code == 200

    def test_login_requires_origin(self, admin: Admin) -> None:
        response = admin.client.post("/admin/api/login", json={"username": OWNER, "password": PASSWORD})
        assert response.status_code == 403

    def test_failed_login_audited_without_password(self, admin: Admin) -> None:
        login(admin.client, password="hunter2-wrong-password")
        events = admin.get("/admin/api/audit", params={"action": "owner.login_failed"}).json()["items"]
        assert events and "hunter2" not in str(events)


class TestSessions:
    def test_idle_expiry(self, admin: Admin, clock: FakeClock) -> None:
        clock.advance(timedelta(minutes=59))
        assert admin.get("/admin/api/me").status_code == 200  # touches last_seen
        clock.advance(timedelta(minutes=59))
        assert admin.get("/admin/api/me").status_code == 200
        clock.advance(timedelta(minutes=61))
        response = admin.get("/admin/api/me")
        assert response.status_code == 401 and response.json()["error"]["code"] == "session_expired"

    def test_absolute_expiry(self, admin: Admin, clock: FakeClock) -> None:
        for _ in range(13):
            clock.advance(timedelta(minutes=55))
            assert admin.get("/admin/api/me").status_code == 200
        clock.advance(timedelta(minutes=55))  # > 12 h since login despite activity
        assert admin.get("/admin/api/me").status_code == 401

    def test_list_and_revoke(self, admin: Admin, app: FastAPI) -> None:
        with _second_client(app) as other:
            other_token = login(other).json()["csrf_token"]
            assert other.get("/admin/api/me", headers={"x-csrf-token": other_token}).status_code == 200
            sessions = admin.get("/admin/api/sessions").json()
            assert len(sessions) == 2 and sum(s["current"] for s in sessions) == 1
            other_id = next(s["id"] for s in sessions if not s["current"])
            assert admin.delete(f"/admin/api/sessions/{other_id}").status_code == 200
            assert other.get("/admin/api/me", headers={"x-csrf-token": other_token}).status_code == 401
            assert admin.delete(f"/admin/api/sessions/{other_id}").status_code == 404

    def test_password_change_revokes_other_sessions(self, admin: Admin, app: FastAPI) -> None:
        with _second_client(app) as other:
            other_token = login(other).json()["csrf_token"]
            response = admin.post(
                "/admin/api/me/password",
                json={"current_password": PASSWORD, "new_password": "an even better passphrase"},
            )
            assert response.status_code == 200
            assert other.get("/admin/api/me", headers={"x-csrf-token": other_token}).status_code == 401
            assert admin.get("/admin/api/me").status_code == 200
            assert login(other, password="an even better passphrase").status_code == 200

    def test_reset_owner_token(self, admin: Admin, app: FastAPI) -> None:
        from keyladder.db.tx import write_tx
        from keyladder.services import owner as owner_svc

        ctx = app.state.ctx

        async def issue(maker) -> str:  # type: ignore[no-untyped-def]
            async with maker() as db, write_tx(db):
                return await owner_svc.issue_setup_token(
                    db, purpose="reset", clock=ctx.clock, ttl=timedelta(hours=1)
                )

        token = run_db(ctx.settings, issue)
        with _second_client(app) as fresh:
            response = do_setup(fresh, token, username="newowner", password="brand new passphrase")
            assert response.status_code == 201
        assert admin.get("/admin/api/me").status_code == 401  # old sessions revoked
        assert login(admin.client, username="newowner", password="brand new passphrase").status_code == 200


class TestCsrfAndOrigin:
    def test_csrf_required(self, admin: Admin) -> None:
        body = {"slug": "p1", "name": "P1"}
        missing = admin.client.post("/admin/api/projects", json=body, headers={"origin": ORIGIN})
        assert missing.status_code == 403 and missing.json()["error"]["code"] == "csrf_failed"
        wrong = admin.client.post(
            "/admin/api/projects", json=body, headers={"origin": ORIGIN, "x-csrf-token": "x"}
        )
        assert wrong.status_code == 403
        assert admin.post("/admin/api/projects", json=body).status_code == 201

    @pytest.mark.parametrize(
        "origin", ["http://evil.example", "http://localhost:9999", "https://localhost", "null"]
    )
    def test_wrong_origin_rejected(self, admin: Admin, origin: str) -> None:
        response = admin.post(
            "/admin/api/projects", json={"slug": "p2", "name": "P2"}, headers={"origin": origin}
        )
        assert response.status_code == 403 and response.json()["error"]["code"] == "origin_rejected"

    def test_missing_origin_rejected_but_referer_accepted(self, admin: Admin) -> None:
        headers = {"x-csrf-token": admin.csrf}
        assert (
            admin.client.post(
                "/admin/api/projects", json={"slug": "p3", "name": "P"}, headers=headers
            ).status_code
            == 403
        )
        headers["referer"] = f"{ORIGIN}/projects"
        assert (
            admin.client.post(
                "/admin/api/projects", json={"slug": "p3", "name": "P"}, headers=headers
            ).status_code
            == 201
        )

    def test_get_requires_request_token(self, admin: Admin) -> None:
        response = admin.client.get("/admin/api/projects")  # cookie only
        assert response.status_code == 401 and response.json()["error"]["code"] == "authentication_required"
        assert admin.get("/admin/api/projects").status_code == 200

    def test_trusted_origin(self, data_dir, clock: FakeClock, setup_capture: SetupCapture) -> None:  # type: ignore[no-untyped-def]
        from keyladder.app import create_app
        from tests.conftest import make_settings

        settings = make_settings(
            data_dir, trusted_origins="https://gw.example.com", allowed_hosts="localhost"
        )
        with TestClient(create_app(settings, clock=clock), base_url=ORIGIN) as client:
            response = client.post(
                "/admin/api/setup",
                json={"token": setup_capture.token, "username": OWNER, "password": PASSWORD},
                headers={"origin": "https://gw.example.com"},
            )
            assert response.status_code == 201


class TestHostHeader:
    @pytest.mark.parametrize("host", ["evil.example", "localhost.evil.example", "127.0.0.2", "localhost:bad"])
    def test_rejected(self, client: TestClient, host: str) -> None:
        response = client.get("/health/live", headers={"host": host})
        assert response.status_code == 400 and response.json()["error"]["code"] == "invalid_host"

    @pytest.mark.parametrize("host", ["localhost", "localhost:8787", "127.0.0.1:8787", "[::1]:8787"])
    def test_allowed(self, client: TestClient, host: str) -> None:
        assert client.get("/health/live", headers={"host": host}).status_code == 200


class TestAdminSurface:
    def _routes(self, app: FastAPI) -> list[tuple[str, str]]:
        out = []
        for path, operations in app.openapi()["paths"].items():
            if not path.startswith("/admin/api"):
                continue
            concrete = re.sub(r"\{[^}]+\}", "x", path)
            out.extend((method.upper(), concrete) for method in operations)
        return out

    def test_every_admin_route_requires_auth(self, client: TestClient, app: FastAPI) -> None:
        routes = self._routes(app)
        assert len(routes) > 50
        for method, path in routes:
            if (method, path) in PUBLIC_ADMIN:
                continue
            response = client.request(method, path, headers={"origin": ORIGIN}, json={})
            assert response.status_code == 401, (method, path, response.status_code)
            assert response.json()["error"]["code"] == "authentication_required"

    def test_unknown_admin_path_requires_auth_then_404(self, admin: Admin, app: FastAPI) -> None:
        with _second_client(app) as anon:
            assert anon.get("/admin/api/does-not-exist").status_code == 401
        assert admin.get("/admin/api/does-not-exist").status_code == 404

    def test_virtual_key_rejected_on_admin(self, admin: Admin, app: FastAPI) -> None:
        project = admin.post("/admin/api/projects", json={"slug": "vk", "name": "VK"}).json()
        token = admin.post("/admin/api/keys", json={"name": "k", "project_id": project["id"]}).json()["token"]
        with _second_client(app) as anon:
            for headers in ({"authorization": f"Bearer {token}"}, {"x-api-key": token}):
                response = anon.get("/admin/api/projects", headers=headers)
                assert response.status_code == 401
                assert response.json()["error"]["code"] == "api_key_not_allowed"
        # Even alongside a valid session cookie, an API key header is refused.
        assert (
            admin.get("/admin/api/projects", headers={"authorization": f"Bearer {token}"}).status_code == 401
        )

    def test_forged_cookie(self, client: TestClient) -> None:
        client.cookies.set(cookie_name(8787), "forged-session-token")
        response = client.get("/admin/api/me")
        assert response.status_code == 401 and response.json()["error"]["code"] == "session_expired"
