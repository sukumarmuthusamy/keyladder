"""``keyladder live-check`` against the in-process mock upstream only (no network, no real keys)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from keyladder.clock import FakeClock
from keyladder.db.models import AuditEvent, Credential, ModelEntry
from keyladder.db.tx import write_tx
from keyladder.mock_upstream.server import MockConfig, create_app
from keyladder.runtime import open_runtime
from keyladder.services.audit import CLI
from keyladder.services.catalog_sync import sync_catalog
from keyladder.services.live_check import (
    ABSOLUTE_MAX_CALLS,
    LiveCheckError,
    LiveCheckOptions,
    LiveCheckReport,
    render_plan,
    render_summary,
    run_live_check,
    runtime_adapter_factory,
)
from keyladder.settings import Settings
from tests.helpers import add_credential

SECRET = "sk-mock-LIVECHECK-SECRET-0123456789"
PROMPT_FRAGMENT = "Reply with the single word"


@dataclass
class Env:
    rt: Any
    mock: Any
    http: httpx.AsyncClient
    clock: FakeClock
    sleeps: list[float]

    async def run(self, confirm: bool = True, **kw: Any) -> LiveCheckReport:
        asked: list[LiveCheckReport] = []

        async def ask(report: LiveCheckReport) -> bool:
            asked.append(report)
            return confirm

        async def fake_sleep(seconds: float) -> None:
            self.sleeps.append(seconds)

        report = await run_live_check(
            self.rt.sessionmaker,
            self.rt.master_key,
            clock=self.clock,
            options=LiveCheckOptions(**kw),
            actor=CLI,
            adapter_for=runtime_adapter_factory(self.http),
            confirm=ask,
            sleep=fake_sleep,
        )
        report.__dict__["asked"] = len(asked)
        return report

    async def chat_calls(self) -> list[dict[str, Any]]:
        log = (await self.http.get("http://127.0.0.1:8790/_mock/requests")).json()["requests"]
        return [r for r in log if r["path"].endswith("/chat/completions")]

    async def model(self, model_id: str) -> ModelEntry:
        async with self.rt.sessionmaker() as db:
            return (
                await db.execute(
                    select(ModelEntry).where(
                        ModelEntry.provider_slug == "mock", ModelEntry.model_id == model_id
                    )
                )
            ).scalar_one()

    async def set_overrides(self, model_id: str, **overrides: Any) -> None:
        async with self.rt.sessionmaker() as db, write_tx(db):
            row = (
                await db.execute(
                    select(ModelEntry).where(
                        ModelEntry.provider_slug == "mock", ModelEntry.model_id == model_id
                    )
                )
            ).scalar_one()
            row.overrides = {**(row.overrides or {}), **overrides}

    async def scenario(self, model: str, steps: list[dict[str, Any]]) -> None:
        response = await self.http.post(
            "http://127.0.0.1:8790/_mock/scenario", json={"model": model, "steps": steps}
        )
        assert response.status_code == 200, response.text


@pytest.fixture
async def env(settings: Settings, clock: FakeClock) -> AsyncIterator[Env]:
    rt = await open_runtime(settings, clock)
    async with rt.sessionmaker() as db, write_tx(db):
        await sync_catalog(db, clock=clock)
    await add_credential(rt.sessionmaker, rt.master_key, clock, provider="mock", name="main", secret=SECRET)
    mock = create_app(MockConfig(slow_ms=1, retry_after_s=7))
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=mock), base_url="http://127.0.0.1:8790")
    try:
        yield Env(rt, mock, http, clock, [])
    finally:
        await http.aclose()
        await rt.close()


def _all_output(report: LiveCheckReport) -> str:
    return "\n".join(
        [*render_plan(report), *render_summary(report), json.dumps(report.to_json(), default=str)]
    )


class TestDefaultMode:
    async def test_no_inference_and_reports_drift(self, env: Env) -> None:
        now = env.clock.now()
        async with env.rt.sessionmaker() as db, write_tx(db):
            db.add(
                ModelEntry(
                    id="01GONE0000000000000000000A",
                    provider_slug="mock",
                    model_id="mock-retired-upstream",
                    origin="catalog",
                    capabilities={},
                    overrides={},
                    lifecycle="active",
                    created_at=now,
                    updated_at=now,
                )
            )
        report = await env.run()
        assert await env.chat_calls() == []  # never a completion in default mode
        (cred,) = report.credentials
        assert cred.status == "ok" and cred.models_listed and cred.models_listed > 5
        assert "mock-retired-upstream" in cred.catalog_missing
        assert "mock-text" in cred.catalog_present
        assert report.plan == [] and report.calls_made == 0
        async with env.rt.sessionmaker() as db:
            row = (await db.execute(select(Credential))).scalar_one()
            assert row.last_validation_result == "ok" and row.health_state == "healthy"

    async def test_failed_auth_is_reported(self, settings: Settings, clock: FakeClock) -> None:
        rt = await open_runtime(settings, clock)
        try:
            async with rt.sessionmaker() as db, write_tx(db):
                await sync_catalog(db, clock=clock)
            await add_credential(
                rt.sessionmaker, rt.master_key, clock, provider="mock", name="bad", secret="wrong-secret-123"
            )
            mock = create_app(MockConfig(api_key="the-right-key-000"))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mock)) as http:

                async def never(_: LiveCheckReport) -> bool:
                    raise AssertionError("must not ask")

                report = await run_live_check(
                    rt.sessionmaker,
                    rt.master_key,
                    clock=clock,
                    options=LiveCheckOptions(probe=True),
                    actor=CLI,
                    adapter_for=runtime_adapter_factory(http),
                    confirm=never,
                )
            (cred,) = report.credentials
            assert cred.status == "failed" and cred.error_class == "auth_failed"
            assert report.plan == [] and "wrong-secret-123" not in _all_output(report)
        finally:
            await rt.close()


class TestPlan:
    async def test_dry_run_makes_zero_upstream_calls(self, env: Env) -> None:
        report = await env.run(probe=True, dry_run=True, models=("mock/mock-text", "mock/mock-json"))
        assert report.plan and report.calls_made == 0 and report.__dict__["asked"] == 0
        assert await env.chat_calls() == []
        lines = render_plan(report)
        assert lines[-1].startswith(f"total: {len(report.plan)} call(s)")
        assert all(p.max_output_tokens <= 256 for p in report.plan)
        assert {p.probe for p in report.plan if p.model == "mock-text"} == {
            "chat",
            "streaming",
        }  # tools/json unsupported

    async def test_confirmation_is_required(self, env: Env) -> None:
        report = await env.run(confirm=False, probe=True, models=("mock/mock-text",))
        assert report.__dict__["asked"] == 1 and report.confirmed is False
        assert report.calls_made == 0 and await env.chat_calls() == []

    async def test_caps(self, env: Env) -> None:
        report = await env.run(probe=True, dry_run=True, max_calls=3, per_provider=3)
        assert len(report.plan) == 3
        assert any(s.reason == "max-calls cap" for s in report.skipped)
        capped = await env.run(probe=True, dry_run=True, max_calls=10, per_provider=2)
        assert len(capped.plan) == 2 and any(s.reason == "per-provider cap" for s in capped.skipped)
        default = await env.run(probe=True, dry_run=True)
        assert len(default.plan) == 6  # default per-provider cap, below the default total of 20

    def test_option_validation(self) -> None:
        for bad in (
            {"max_calls": ABSOLUTE_MAX_CALLS + 1},
            {"max_calls": 0},
            {"per_provider": 0},
            {"max_calls": 5, "per_provider": 6},
            {"min_delay_s": -1},
            {"credentials": ("nonsense",)},
        ):
            with pytest.raises(LiveCheckError):
                LiveCheckOptions(**bad).validate()  # type: ignore[arg-type]


class TestPaidRefusal:
    async def test_paid_and_unknown_models_are_refused(self, env: Env) -> None:
        await env.set_overrides("mock-text", free_tier=False)
        await env.set_overrides("mock-json", free_tier=None)
        models = ("mock/mock-text", "mock/mock-json")
        report = await env.run(probe=True, dry_run=True, models=models)
        assert report.plan == []
        reasons = {s.model: s.reason for s in report.skipped}
        assert "paid model" in reasons["mock-text"] and "free tier unknown" in reasons["mock-json"]
        # --allow-paid alone is not enough: the gateway switch and the credential opt-in are also required.
        assert (await env.run(probe=True, dry_run=True, models=models, allow_paid=True)).plan == []

    async def test_paid_needs_all_three_switches_and_warns(self, env: Env) -> None:
        from keyladder.services import app_settings

        await env.set_overrides("mock-text", free_tier=False)
        async with env.rt.sessionmaker() as db, write_tx(db):
            await app_settings.set_many(db, {"paid_usage_enabled": True}, clock=env.clock)
            (await db.execute(select(Credential))).scalar_one().paid_allowed = True
        report = await env.run(probe=True, dry_run=True, models=("mock/mock-text",), allow_paid=True)
        assert report.plan and all(p.paid for p in report.plan)
        assert report.warnings and "PAID" in report.warnings[0]
        assert "PAID" in "\n".join(render_plan(report))
        default = await env.run(probe=True, dry_run=True, models=("mock/mock-text",))
        assert default.plan == []  # still refused without --allow-paid


class TestExecution:
    async def test_probes_record_verified_and_respect_delay(self, env: Env) -> None:
        models = ("mock/mock-text", "mock/mock-tools", "mock/mock-json")
        report = await env.run(probe=True, models=models, max_calls=20, per_provider=20)
        results = {(o.model, o.probe): o.result for o in report.outcomes}
        assert results[("mock-text", "chat")] == "verified"
        assert results[("mock-text", "streaming")] == "verified"
        assert results[("mock-tools", "tools")] == "verified"
        assert results[("mock-json", "json_object")] == "verified"
        assert results[("mock-json", "json_schema")] == "verified"
        assert report.calls_made == len(report.plan) == len(await env.chat_calls())
        assert all(o.written for o in report.outcomes if o.result == "verified")
        caps = (await env.model("mock-tools")).overrides["capabilities"]
        assert caps["tools"]["state"] == "verified" and caps["tools"]["source"] == "live_probe"
        assert env.sleeps and all(s <= 2.0 for s in env.sleeps)  # min delay between same-provider calls
        for call in await env.chat_calls():
            assert call["body"]["max_tokens"] <= 256
        async with env.rt.sessionmaker() as db:
            actions = (await db.execute(select(AuditEvent.action))).scalars().all()
        assert "model.capability_probe" in actions

    async def test_no_write_records_nothing(self, env: Env) -> None:
        before = (await env.model("mock-text")).overrides
        report = await env.run(probe=True, write=False, models=("mock/mock-text",))
        assert any(o.result == "verified" for o in report.outcomes)
        assert not any(o.written for o in report.outcomes)
        assert (await env.model("mock-text")).overrides == before

    async def test_stop_at_first_429_and_report_retry_after(self, env: Env) -> None:
        report = await env.run(
            probe=True, models=("mock/mock-429", "mock/mock-text"), max_calls=20, per_provider=20
        )
        first = report.outcomes[0]
        assert first.result == "error" and first.error_class == "rate_limited" and first.retry_after_s == 7
        assert report.calls_made == 1 and len(await env.chat_calls()) == 1
        assert all(o.result == "not_run" and "Retry-After 7s" in o.detail for o in report.outcomes[1:])

    async def test_quota_error_stops_the_provider(self, env: Env) -> None:
        report = await env.run(
            probe=True, models=("mock/mock-quota", "mock/mock-text"), max_calls=20, per_provider=20
        )
        assert report.calls_made == 1 and report.outcomes[0].error_class == "quota_exhausted"

    async def test_unsupported_only_on_a_clear_capability_error(self, env: Env) -> None:
        await env.set_overrides(
            "mock-parallel-tools", capabilities={"tools": {"state": "unknown", "source": "x"}}
        )
        bad_request = {
            "status": 400,
            "json": {"error": {"message": "tools are not supported", "type": "invalid_request_error"}},
        }
        await env.scenario(
            "mock-parallel-tools", [{"behavior": "mock-text"}, {"behavior": "mock-text"}, bad_request]
        )
        report = await env.run(
            probe=True, models=("mock/mock-parallel-tools",), max_calls=20, per_provider=20
        )
        results = {o.probe: o.result for o in report.outcomes}
        assert results["chat"] == "verified" and results["tools"] == "unsupported"
        state = (await env.model("mock-parallel-tools")).overrides["capabilities"]["tools"]["state"]
        assert state == "unsupported"

    async def test_ambiguous_failures_leave_state_unchanged(self, env: Env) -> None:
        before = (await env.model("mock-500")).overrides
        report = await env.run(probe=True, models=("mock/mock-500",), max_calls=20, per_provider=20)
        assert report.outcomes and all(
            o.result in ("error", "not_run", "inconclusive") for o in report.outcomes
        )
        assert (await env.model("mock-500")).overrides == before

    async def test_no_retry(self, env: Env) -> None:
        report = await env.run(probe=True, models=("mock/mock-500",), max_calls=20, per_provider=20)
        assert len(await env.chat_calls()) == report.calls_made == len(report.plan)

    async def test_secret_and_prompt_never_in_output(self, env: Env) -> None:
        report = await env.run(
            probe=True, models=("mock/mock-text", "mock/mock-401"), max_calls=20, per_provider=20
        )
        output = _all_output(report)
        assert SECRET not in output and PROMPT_FRAGMENT not in output and "get_time" not in output
        assert "ok" in output  # status text present; response text itself never is
        for outcome in report.outcomes:
            assert outcome.response_chars is None or isinstance(outcome.response_chars, int)


class TestCli:
    def test_cli_requires_yes_and_supports_json(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        import asyncio

        from typer.testing import CliRunner

        from keyladder.cli import app as cli_app
        from keyladder.services import live_check

        mock = create_app(MockConfig(slow_ms=1))

        async def prepare() -> None:
            rt = await open_runtime(settings, FakeClock())
            try:
                async with rt.sessionmaker() as db, write_tx(db):
                    await sync_catalog(db, clock=rt.clock)
                await add_credential(
                    rt.sessionmaker, rt.master_key, rt.clock, provider="mock", name="main", secret=SECRET
                )
            finally:
                await rt.close()

        asyncio.run(prepare())
        clients: list[httpx.AsyncClient] = []

        def factory() -> httpx.AsyncClient:
            client = httpx.AsyncClient(transport=httpx.ASGITransport(app=mock))
            clients.append(client)
            return client

        monkeypatch.setattr(live_check, "http_factory", factory)
        monkeypatch.setenv("KEYLADDER_DATA_DIR", str(settings.data_dir))
        runner = CliRunner()
        free = runner.invoke(cli_app, ["live-check"])
        assert free.exit_code == 0, free.output
        assert "mock/main" in free.output and SECRET not in free.output
        refused = runner.invoke(
            cli_app, ["live-check", "--probe", "--model", "mock/mock-text", "--delay", "0"], input="n\n"
        )
        assert refused.exit_code == 0 and "not confirmed" in refused.output
        dry = runner.invoke(
            cli_app, ["live-check", "--probe", "--dry-run", "--json", "--model", "mock/mock-text"]
        )
        data = json.loads(
            dry.output[dry.output.index("\n{") + 1 :] if not dry.output.startswith("{") else dry.output
        )
        assert data["dry_run"] is True and data["planned_calls"] == 2 and data["calls_made"] == 0
        done = runner.invoke(
            cli_app, ["live-check", "--probe", "--yes", "--model", "mock/mock-text", "--delay", "0"]
        )
        assert done.exit_code == 0 and "verified" in done.output and "calls made: 2" in done.output
        assert SECRET not in done.output and PROMPT_FRAGMENT not in done.output
        bad = runner.invoke(cli_app, ["live-check", "--max-calls", "500"])
        assert bad.exit_code == 2


class TestBillingPaidRule:
    """live-check uses the routing engine's paid rule (credential billing counts, not only free_tier)."""

    async def _set_billing(self, env: Env, billing: str) -> None:
        async with env.rt.sessionmaker() as db, write_tx(db):
            (await db.execute(select(Credential))).scalar_one().billing = billing

    async def test_billing_paid_key_is_refused_with_switches_off(self, env: Env) -> None:
        """Ported repro: billing=paid credential, paid_allowed off, paid switch off -> no probes at all."""
        await self._set_billing(env, "paid")
        report = await env.run(probe=True, max_calls=20, per_provider=20)
        assert report.plan == [] and report.calls_made == 0
        assert await env.chat_calls() == []
        assert any("billing-enabled credential" in s.reason for s in report.skipped)

    async def test_billing_unknown_with_price_is_refused(self, env: Env) -> None:
        await self._set_billing(env, "unknown")
        priced = {"input_micro_usd_per_mtok": 150, "output_micro_usd_per_mtok": 600, "source": "test"}
        await env.set_overrides("mock-text", pricing=priced)
        report = await env.run(probe=True, dry_run=True, models=("mock/mock-text", "mock/mock-json"))
        reasons = {s.model: s.reason for s in report.skipped if s.probe == "*"}
        assert "billing unknown and the model has a price" in reasons["mock-text"]
        assert {p.model for p in report.plan} == {
            "mock-json"
        }  # zero-priced free model on unknown billing: free

    async def test_billing_free_and_unknown_unpriced_are_probed(self, env: Env) -> None:
        for billing in ("free", "unknown"):
            await self._set_billing(env, billing)
            report = await env.run(probe=True, dry_run=True, models=("mock/mock-text",))
            assert report.plan and not any(p.paid for p in report.plan), billing

    async def test_paid_key_needs_all_three_switches(self, env: Env) -> None:
        from keyladder.services import app_settings

        await self._set_billing(env, "paid")
        async with env.rt.sessionmaker() as db, write_tx(db):
            await app_settings.set_many(db, {"paid_usage_enabled": True}, clock=env.clock)
        assert (
            await env.run(probe=True, dry_run=True, models=("mock/mock-text",), allow_paid=True)
        ).plan == []
        async with env.rt.sessionmaker() as db, write_tx(db):
            (await db.execute(select(Credential))).scalar_one().paid_allowed = True
        report = await env.run(probe=True, dry_run=True, models=("mock/mock-text",), allow_paid=True)
        assert report.plan and all(p.paid for p in report.plan)
        assert any("billing-enabled credential" in w for w in report.warnings)

    def test_engine_and_live_check_share_the_rule(self) -> None:
        from keyladder.catalog.pricing import Pricing
        from keyladder.routing.engine import deployment_is_paid, paid_reason

        price = Pricing(1, 0)
        assert paid_reason(True, "free", price) is None
        assert paid_reason(True, "unknown", None) is None
        assert paid_reason(True, "unknown", Pricing(0, 0)) is None
        assert deployment_is_paid(True, "unknown", price)
        assert deployment_is_paid(True, "paid", None)
        assert deployment_is_paid(None, "free", None) and deployment_is_paid(False, "free", None)


class TestFeatureRejectionClassification:
    """Live finding: a reasoning model truncated at a tiny budget made Groq reply 400 "Failed to validate
    JSON", which was recorded as json_object *unsupported*. Only explicit rejections count."""

    def test_generation_failures_are_not_feature_rejections(self) -> None:
        from keyladder.services.live_check import _is_feature_rejection

        assert not _is_feature_rejection(
            "Failed to validate JSON. Please adjust your prompt. See 'failed_generation' for more details."
        )
        assert not _is_feature_rejection("tool_use_failed: Failed to call a function")
        assert not _is_feature_rejection("HTTP 400")

    def test_explicit_rejections_are(self) -> None:
        from keyladder.services.live_check import _is_feature_rejection

        assert _is_feature_rejection("response_format json_schema is not supported by this model")
        assert _is_feature_rejection("This model does not support tools")
        assert _is_feature_rejection("Unrecognized request argument supplied: tools")


class TestReprobe:
    """``--reprobe`` re-tests an ``unsupported`` state that a probe recorded (it may have been a budget or
    classification artefact), but never a documented one."""

    async def test_reprobe_retests_probe_recorded_unsupported_only(self, env: Env) -> None:
        await env.set_overrides(
            "mock-text",
            capabilities={
                "tools": {
                    "state": "unsupported",
                    "source": "live_probe",
                    "checked_at": "2026-11-30T10:00:00Z",
                },
                "json_object": {"state": "unsupported", "source": "catalog:search_summary"},
            },
        )
        models = ("mock/mock-text",)

        def planned(report: LiveCheckReport) -> set[str]:
            return {p.probe for p in report.plan if p.model == "mock-text"}

        def skipped(report: LiveCheckReport) -> dict[str, str]:
            return {s.probe: s.reason for s in report.skipped if s.model == "mock-text"}

        plain = await env.run(probe=True, dry_run=True, models=models)
        assert "tools" not in planned(plain) and "json_object" not in planned(plain)
        assert skipped(plain)["tools"] == skipped(plain)["json_object"] == "documented unsupported"

        again = await env.run(probe=True, dry_run=True, models=models, reprobe=True)
        assert "tools" in planned(again)  # the probe's own verdict is re-tested
        assert "json_object" not in planned(again)  # documented unsupported: never
        assert skipped(again)["json_object"] == "documented unsupported"
        assert await env.chat_calls() == []  # dry run
