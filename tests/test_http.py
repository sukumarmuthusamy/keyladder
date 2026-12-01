"""Health, middleware (request id, security headers, body limit), SPA serving, error envelopes, settings."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from keyladder.clock import FakeClock
from keyladder.errors import ErrorCode, GatewayError, envelope_for_path
from keyladder.settings import Settings
from tests.conftest import ORIGIN, Admin, make_settings


class TestHealth:
    def test_endpoints(self, client: TestClient) -> None:
        assert client.get("/health/live").json() == {"status": "ok"}
        assert client.get("/health/ready").json() == {"status": "ok"}
        assert client.get("/version").json()["name"] == "keyladder"

    def test_ready_before_startup(self, app: FastAPI) -> None:
        bare = TestClient(app, base_url=ORIGIN)  # no lifespan
        assert bare.get("/health/ready").status_code == 503
        response = bare.get("/admin/api/session")
        assert response.status_code == 503 and response.json()["error"]["code"] == "service_unavailable"


class TestMiddleware:
    def test_request_id(self, client: TestClient) -> None:
        response = client.get("/health/live")
        assert response.headers["x-request-id"].startswith("req_")
        echoed = client.get("/health/live", headers={"x-request-id": "client-abc-123"})
        assert echoed.headers["x-client-request-id"] == "client-abc-123"
        assert echoed.headers["x-request-id"] != "client-abc-123"
        unsafe = client.get("/health/live", headers={"x-request-id": "<script>alert(1)</script>"})
        assert "x-client-request-id" not in unsafe.headers

    def test_security_headers(self, client: TestClient) -> None:
        headers = client.get("/").headers
        csp = headers["content-security-policy"]
        assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp and "script-src 'self'" in csp
        assert headers["x-content-type-options"] == "nosniff"
        assert headers["referrer-policy"] == "no-referrer"
        assert "camera=()" in headers["permissions-policy"]
        assert "strict-transport-security" not in headers
        assert client.get("/admin/api/session").headers["cache-control"] == "no-store"

    def test_no_cors_on_admin(self, client: TestClient) -> None:
        response = client.options(
            "/admin/api/projects",
            headers={"origin": "http://evil.example", "access-control-request-method": "POST"},
        )
        assert "access-control-allow-origin" not in response.headers

    def test_body_limit_content_length(self, data_dir: Path, clock: FakeClock, setup_capture: object) -> None:
        from keyladder.app import create_app

        settings = make_settings(data_dir, max_body_bytes=2048)
        with TestClient(create_app(settings, clock=clock), base_url=ORIGIN) as client:
            response = client.post(
                "/admin/api/login", content=b"x" * 4096, headers={"content-type": "application/json"}
            )
            assert response.status_code == 413 and response.json()["error"]["code"] == "request_too_large"

            def chunks():  # type: ignore[no-untyped-def]
                for _ in range(8):
                    yield b"x" * 512

            chunked = client.post(
                "/admin/api/login", content=chunks(), headers={"content-type": "application/json"}
            )
            assert chunked.status_code == 413
            small = client.post(
                "/admin/api/login",
                content=b'{"username":"a","password":"b"}',
                headers={"content-type": "application/json", "origin": ORIGIN},
            )
            assert small.status_code == 401

    def test_validation_errors_do_not_echo_input(self, admin: Admin) -> None:
        secret = "sk-proj-SHOULDNOTECHO-1234567890"
        response = admin.post(
            "/admin/api/credentials",
            json={"provider_slug": "openai", "name": "x", "secret": secret, "bogus": secret},
        )
        assert response.status_code == 400 and secret not in response.text
        assert response.json()["error"]["details"]

    def test_unhandled_errors_have_no_stack_trace(
        self, app: FastAPI, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from keyladder.services import owner as owner_svc

        async def explode(db: object) -> bool:
            raise RuntimeError("database password is hunter2-sk-proj-abcdefghijklmnop")

        with TestClient(app, base_url=ORIGIN, raise_server_exceptions=False) as client:
            monkeypatch.setattr(owner_svc, "owner_exists", explode)
            response = client.get("/admin/api/setup/status")
        assert response.status_code == 500
        assert response.json()["error"] == {
            "message": "internal server error",
            "type": "api_error",
            "code": "internal_error",
            "param": None,
            "request_id": response.headers["x-request-id"],
            "retryable": False,
        }
        assert "hunter2" not in response.text and "Traceback" not in response.text


class TestSpa:
    def test_placeholder_when_not_built(
        self, tmp_path: Path, settings: Settings, clock: FakeClock, setup_capture: object
    ) -> None:
        from keyladder.app import create_app

        app = create_app(settings, clock=clock, static_dir=tmp_path / "empty")
        with TestClient(app, base_url=ORIGIN) as client:
            response = client.get("/projects/123")
        assert response.status_code == 200 and "dashboard has not been built" in response.text

    def test_history_fallback_and_assets(
        self, tmp_path: Path, settings: Settings, clock: FakeClock, setup_capture: object
    ) -> None:
        from keyladder.app import create_app

        static = tmp_path / "static"
        (static / "assets").mkdir(parents=True)
        (static / "index.html").write_text("<html>spa</html>")
        (static / "assets" / "app.js").write_text("console.log(1)")
        (tmp_path / "secret.txt").write_text("outside")
        with TestClient(create_app(settings, clock=clock, static_dir=static), base_url=ORIGIN) as client:
            assert client.get("/").text == "<html>spa</html>"
            assert client.get("/setup?token=abc").text == "<html>spa</html>"
            asset = client.get("/assets/app.js")
            assert asset.text == "console.log(1)" and "immutable" in asset.headers["cache-control"]
            assert client.get("/../secret.txt").text != "outside"
            assert client.get("/assets/..%2F..%2Fsecret.txt").text != "outside"
            assert client.get("/v1/unknown").status_code == 404
            assert client.get("/admin/nope").status_code == 404


class TestErrors:
    def test_envelopes(self) -> None:
        error = GatewayError(
            ErrorCode.rate_limited, "slow down", 429, retryable=True, retry_after=2.4, param="model"
        )
        openai = error.openai_body("req_1")["error"]
        assert openai == {
            "message": "slow down",
            "type": "rate_limit_error",
            "code": "rate_limited",
            "param": "model",
            "request_id": "req_1",
            "retryable": True,
        }
        anthropic = error.anthropic_body("req_1")
        assert anthropic == {
            "type": "error",
            "error": {"type": "rate_limit_error", "message": "slow down", "retryable": True},
            "request_id": "req_1",
        }
        assert GatewayError("x_y", "m", 400).openai_body(None)["error"]["retryable"] is False
        assert error.headers() == {"retry-after": "2"}
        assert GatewayError("x_y", "m", 503).anthropic_body(None)["error"]["type"] == "overloaded_error"
        assert GatewayError("x_y", "m", 502).openai_body(None)["error"]["type"] == "api_error"
        assert envelope_for_path("/v1/messages") == "anthropic"
        assert envelope_for_path("/v1/chat/completions") == "openai"

    def test_code_validation(self) -> None:
        with pytest.raises(ValueError):
            GatewayError("Not Snake", "m")
        with pytest.raises(ValueError):
            GatewayError("ok_code", "m", 200)


class TestSettings:
    def test_defaults(self, tmp_path: Path) -> None:
        s = make_settings(tmp_path)
        assert (s.host, s.port, s.allow_remote, s.auto_migrate) == ("127.0.0.1", 8787, False, True)
        assert s.allowed_hosts == ["localhost", "127.0.0.1", "[::1]"]
        assert s.resolved_database_url == f"sqlite+aiosqlite:///{(tmp_path / 'keyladder.db').resolve()}"
        assert s.resolved_master_key_file == tmp_path / "master.key"

    def test_refuses_remote_bind_without_opt_in(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="non-loopback"):
            make_settings(tmp_path, host="0.0.0.0")  # noqa: S104
        assert make_settings(tmp_path, host="0.0.0.0", allow_remote=True).allow_remote  # noqa: S104
        assert make_settings(tmp_path, host="::1").host == "::1"

    def test_env_precedence(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        env_file = tmp_path / ".env"
        env_file.write_text(
            "KEYLADDER_PORT=9000\nKEYLADDER_LOG_LEVEL=debug\nKEYLADDER_ALLOWED_HOSTS=a.test, b.test\n"
        )
        from_file = Settings(_env_file=env_file)  # type: ignore[call-arg]
        assert from_file.port == 9000 and from_file.log_level == "DEBUG"
        assert from_file.allowed_hosts == ["a.test", "b.test"]
        monkeypatch.setenv("KEYLADDER_PORT", "9100")
        assert Settings(_env_file=env_file).port == 9100  # type: ignore[call-arg]

    def test_env_example_parses(self, tmp_path: Path) -> None:
        example = Path(__file__).resolve().parent.parent / ".env.example"
        s = Settings(_env_file=example)  # type: ignore[call-arg]
        assert s.master_key is None and s.master_key_file is None and s.database_url is None
        assert s.trusted_origins == [] and s.port == 8787

    def test_master_key_is_secret(self, tmp_path: Path) -> None:
        s = make_settings(tmp_path, master_key="A" * 43)
        assert "AAAA" not in repr(s)

    def test_invalid_origins(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError):
            make_settings(tmp_path, trusted_origins="gw.example.com")
