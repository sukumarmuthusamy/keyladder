"""Regression tests for the final pre-release review (findings F2-F9)."""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from keyladder.clock import FakeClock
from keyladder.db.models import AppSetting, Credential
from keyladder.db.tx import write_tx
from keyladder.runtime import open_runtime
from keyladder.services.env_import import RECORD_KEY, import_env_credentials, note_credential_deleted
from tests.conftest import make_settings
from tests.integration.harness import harness

LEAKED = "gsk_FAKE_leaked_key_0123456789abcdef"


# --------------------------------------------------------------------------- F3: env credential import


class TestEnvImportDeletionSticks:
    async def test_deleted_env_credential_stays_deleted_after_restart(
        self,
        tmp_path: Path,
        setup_capture: object,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Ported from final-repro/tests/test_f_env_import_resurrects.py."""
        monkeypatch.setenv("KEYLADDER_CREDENTIAL__GROQ__PERSONAL", LEAKED)
        async with harness(tmp_path) as h:
            async with h.maker() as db:
                cred = (await db.execute(select(Credential))).scalar_one()
            admin = await h.admin()
            r = await admin.delete(f"/admin/api/credentials/{cred.id}")
            assert r.status_code == 200
        caplog.set_level(logging.WARNING, logger="keyladder.env_import")
        async with harness(tmp_path) as h2, h2.maker() as db:  # restart: same data dir, env var still set
            rows = (await db.execute(select(Credential))).scalars().all()
            assert rows == [], "deleted credential was re-imported on restart"
        assert "KEYLADDER_CREDENTIAL__GROQ__PERSONAL" in caplog.text
        assert "deleted by the owner" in caplog.text
        assert LEAKED not in caplog.text

    async def test_import_can_be_turned_off(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("KEYLADDER_CREDENTIAL__GROQ__PERSONAL", LEAKED)
        monkeypatch.setenv("KEYLADDER_CREDENTIAL_IMPORT", "false")
        async with harness(tmp_path) as h, h.maker() as db:
            assert (await db.execute(select(Credential))).scalars().all() == []

    async def test_create_app_parameter_overrides_the_setting(
        self, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keyladder.app import create_app

        monkeypatch.setenv("KEYLADDER_CREDENTIAL__GROQ__PERSONAL", LEAKED)
        for flag, expected in ((False, 0), (None, 1)):
            app = create_app(make_settings(data_dir), clock=FakeClock(), import_env_credentials=flag)
            app.state.background_tasks = []
            async with app.router.lifespan_context(app), app.state.ctx.sessionmaker() as db:
                assert len((await db.execute(select(Credential))).scalars().all()) == expected

    async def test_adopted_credential_delete_also_sticks(self, data_dir: Path, clock: FakeClock) -> None:
        """A credential that existed before the variable (or before this fix) is adopted on the next start,
        so deleting it afterwards sticks too. Re-adding it by hand clears the deletion record."""
        from keyladder.services import credentials as creds

        rt = await open_runtime(make_settings(data_dir), clock)
        env = {"KEYLADDER_CREDENTIAL__GROQ__PERSONAL": LEAKED}
        try:
            async with rt.sessionmaker() as db, write_tx(db):
                row = creds.new_credential(
                    rt.master_key, provider_slug="groq", name="personal", secret=LEAKED, clock=clock
                )
                await creds.add_credential(db, row)
            first = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ=env
            )
            assert [r.outcome for r in first] == ["unchanged"]
            async with rt.sessionmaker() as db, write_tx(db):
                stored = (await db.execute(select(Credential))).scalar_one()
                assert await note_credential_deleted(db, stored, clock=clock)
                await db.delete(stored)
            again = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ=env
            )
            assert [r.outcome for r in again] == ["deleted"]
            async with rt.sessionmaker() as db:
                assert (await db.execute(select(Credential))).scalars().all() == []
                record = await db.get(AppSetting, RECORD_KEY)
                assert record is not None and record.value["deleted"] == ["groq/personal"]
            async with rt.sessionmaker() as db, write_tx(db):  # the owner adds it again by hand
                await creds.add_credential(
                    db,
                    creds.new_credential(
                        rt.master_key, provider_slug="groq", name="personal", secret=LEAKED, clock=clock
                    ),
                )
            third = await import_env_credentials(
                rt.sessionmaker, rt.master_key, clock=clock, allow_update=False, environ=env
            )
            assert [r.outcome for r in third] == ["unchanged"]
            async with rt.sessionmaker() as db:
                record = await db.get(AppSetting, RECORD_KEY)
                assert record is not None and record.value["deleted"] == []
        finally:
            await rt.close()

    async def test_deleting_a_dashboard_credential_records_nothing(
        self, data_dir: Path, clock: FakeClock
    ) -> None:
        from keyladder.services import credentials as creds

        rt = await open_runtime(make_settings(data_dir), clock)
        try:
            async with rt.sessionmaker() as db, write_tx(db):
                row = creds.new_credential(
                    rt.master_key, provider_slug="groq", name="manual", secret=LEAKED, clock=clock
                )
                await creds.add_credential(db, row)
                assert not await note_credential_deleted(db, row, clock=clock)
                assert await db.get(AppSetting, RECORD_KEY) is None
        finally:
            await rt.close()


# --------------------------------------------------------------------------- F2: output bound sent upstream


def _completion(tokens: int) -> dict[str, object]:
    return {
        "id": "x",
        "object": "chat.completion",
        "created": 1,
        "model": "mock-text",
        "choices": [
            {"index": 0, "message": {"role": "assistant", "content": "long"}, "finish_reason": "stop"}
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": tokens, "total_tokens": tokens + 5},
    }


def _limit(metric: str, cap: int) -> dict[str, object]:
    return {
        "name": f"cap-{metric}",
        "scope_type": "project",
        "scope": "app",
        "metric": metric,
        "window_kind": "day",
        "cap": cap,
    }


class TestOutputBoundSentUpstream:
    @pytest.mark.parametrize("metric", ["output_tokens", "total_tokens", "cost_micro_usd"])
    async def test_free_deployment_gets_the_reserved_bound(
        self, tmp_path: Path, setup_capture: object, metric: str
    ) -> None:
        """Ported from final-repro/tests/test_f_token_cap_overshoot.py: with an output-counting limit the
        upstream is told the reserved bound, so a compliant upstream cannot overshoot the cap."""
        from tests.integration.conftest import ladder_doc

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            await h.apply({"limits": [_limit(metric, 1_000_000)]})
            token, _ = await h.create_key("app")
            h.queue("gemini", "mock-text", {"status": 200, "json": _completion(10)})
            r = await h.chat(token, {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 200
            sent = [q["body"].get("max_tokens") for q in h.upstream_requests("gemini")]
            rows = await h.ledger()
            assert sent == [rows[0].reserved_output_tokens] == [4096]

    async def test_request_limit_only_leaves_free_requests_unbounded(
        self, tmp_path: Path, setup_capture: object
    ) -> None:
        from tests.integration.conftest import ladder_doc

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            await h.apply({"limits": [_limit("requests", 100)]})
            token, _ = await h.create_key("app")
            r = await h.chat(token, {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 200
            assert [q["body"].get("max_tokens") for q in h.upstream_requests("gemini")] == [None]

    @pytest.mark.parametrize("stream", [False, True])
    async def test_own_lower_max_tokens_is_kept(
        self, tmp_path: Path, setup_capture: object, stream: bool
    ) -> None:
        from tests.integration.conftest import ladder_doc

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            await h.apply({"limits": [_limit("output_tokens", 6000)]})
            token, _ = await h.create_key("app")
            body: dict[str, object] = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
            r = await h.chat(token, {**body, "max_tokens": 100, "stream": stream})
            assert r.status_code == 200
            r = await h.chat(token, {**body, "stream": stream})
            assert r.status_code == 200
            sent = [q["body"].get("max_tokens") for q in h.upstream_requests("gemini")]
            sent_mct = [q["body"].get("max_completion_tokens") for q in h.upstream_requests("gemini")]
            assert [a or b for a, b in zip(sent, sent_mct, strict=True)] == [100, 4096]


# --------------------------------------------------------------------------- F4: rotation while running

HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


class TestRotationWhileRunning:
    async def test_running_server_refuses_with_a_clear_error(
        self, tmp_path: Path, setup_capture: object
    ) -> None:
        """Ported from final-repro/tests/test_f_rotation_while_running.py: after a rotation behind its back,
        the running server answers 503 master_key_rotated, and never wraps a new secret with the old key."""
        from keyladder.db.models import MasterKeyState
        from keyladder.security.crypto import MasterKey
        from keyladder.services.key_rotation import rewrap_all
        from tests.integration.conftest import ladder_doc

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            token, _ = await h.create_key("app")
            assert (await h.chat(token, HI)).status_code == 200
            admin = await h.admin()
            new = MasterKey.generate()
            await rewrap_all(h.maker, h.ctx.master_key, new, clock=h.clock)  # what the CLI does
            r = await h.chat(token, HI)
            assert r.status_code == 503 and r.json()["error"]["code"] == "master_key_rotated"
            assert "restart Keyladder" in r.json()["error"]["message"]
            resp = await admin.post(
                "/admin/api/credentials",
                json={
                    "provider_slug": "groq",
                    "name": "after",
                    "secret": "gsk_FAKE_after_rotation_0123456789",
                },
            )
            assert resp.status_code == 503 and resp.json()["error"]["code"] == "master_key_rotated"
            async with h.maker() as db:
                state = await db.get(MasterKeyState, 1)
                kek_ids = set((await db.execute(select(Credential.kek_id))).scalars())
                names = set((await db.execute(select(Credential.name))).scalars())
            assert state is not None and state.kek_id == new.kek_id
            assert kek_ids == {new.kek_id} and "after" not in names

    async def test_secret_replacement_is_refused_too(self, tmp_path: Path, setup_capture: object) -> None:
        from keyladder.security.crypto import MasterKey
        from keyladder.services.key_rotation import rewrap_all
        from tests.integration.conftest import ladder_doc

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            admin = await h.admin()
            cred_id = await h.credential_id("groq", "Groq")
            await rewrap_all(h.maker, h.ctx.master_key, MasterKey.generate(), clock=h.clock)
            resp = await admin.client.put(
                f"/admin/api/credentials/{cred_id}/secret",
                json={"secret": "gsk_FAKE_rotated_0123456789"},
                headers=admin._headers(),
            )
            assert resp.status_code == 503 and resp.json()["error"]["code"] == "master_key_rotated"

    async def test_flush_guard_refuses_a_stale_wrap_in_the_writing_transaction(
        self, data_dir: Path, clock: FakeClock
    ) -> None:
        from keyladder.security.crypto import MasterKey
        from keyladder.security.key_guard import MasterKeyRotatedError, ensure_master_key_current
        from keyladder.services import credentials as creds

        rt = await open_runtime(make_settings(data_dir), clock)
        try:
            stale = MasterKey.generate()
            async with rt.sessionmaker() as db:
                await ensure_master_key_current(db, rt.master_key)  # the real key passes
                with pytest.raises(MasterKeyRotatedError):
                    await ensure_master_key_current(db, stale)
            row = creds.new_credential(stale, provider_slug="groq", name="stale", secret=LEAKED, clock=clock)
            with pytest.raises(MasterKeyRotatedError):
                async with rt.sessionmaker() as db, write_tx(db):
                    await creds.add_credential(db, row)
            async with rt.sessionmaker() as db:
                assert (await db.execute(select(Credential))).scalars().all() == []
        finally:
            await rt.close()

    @pytest.mark.skipif(sys.platform == "win32", reason="data-dir lock needs fcntl")
    async def test_cli_refuses_while_a_server_holds_the_data_dir(
        self, data_dir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from typer.testing import CliRunner

        from keyladder.app import create_app
        from keyladder.cli import app as cli
        from keyladder.security.server_lock import server_running

        monkeypatch.setenv("KEYLADDER_DATA_DIR", str(data_dir))
        server = create_app(make_settings(data_dir), clock=FakeClock())
        server.state.background_tasks = []
        async with server.router.lifespan_context(server):
            assert server_running(data_dir) is True
            result = CliRunner().invoke(cli, ["rotate-master-key"])
            assert result.exit_code == 2 and "server is running" in result.output
        assert server_running(data_dir) is False
        result = await asyncio.to_thread(CliRunner().invoke, cli, ["rotate-master-key"])  # own event loop
        assert result.exit_code == 0, result.output
        assert "rotated" in result.output


# --------------------------------------------------------------------------- F6: stalled stream readers


def _scope(token: str) -> dict[str, object]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "query_string": b"",
        "root_path": "",
        "server": ("127.0.0.1", 8787),
        "client": ("127.0.0.1", 5555),
        "headers": [
            (b"host", b"localhost"),
            (b"content-type", b"application/json"),
            (b"authorization", f"Bearer {token}".encode()),
        ],
    }


class _StallingClient:
    """A raw ASGI client that keeps the connection open and runs ``on_body`` for every body message (the
    stalled variant never returns from the first one: the TCP window is full)."""

    def __init__(self, body: dict[str, object], *, stall: bool) -> None:
        import json

        self.msgs = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]
        self.never = asyncio.Event()
        self.stall = stall
        self.bodies: list[dict[str, object]] = []
        self.on_body: object = None

    async def receive(self) -> dict[str, object]:
        if self.msgs:
            return self.msgs.pop(0)
        await self.never.wait()  # the connection stays open, no disconnect
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, object]) -> None:
        if message["type"] == "http.response.body":
            self.bodies.append(message)
            if callable(self.on_body):
                await self.on_body(len(self.bodies))  # type: ignore[misc]
            if self.stall:
                await self.never.wait()


STREAM = {"model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi " * 50}]}


class TestStalledStreamReader:
    @pytest.mark.parametrize("route", ["deadline", "no-deadline"])
    async def test_stalled_reader_ends_cancelled_before_the_slot_is_freed(
        self, tmp_path: Path, setup_capture: object, route: str
    ) -> None:
        """Ported from final-repro/tests/test_f_stalled_stream_lease.py. Under the old code the stalled
        write blocked forever; the reconciler then made the row uncertain (freeing the concurrent slot)
        while the upstream stream was still open."""
        from keyladder.quota.usage import usage_for
        from keyladder.quota.windows import TimeWindow
        from keyladder.services.reconciler import reconcile_once
        from tests.integration.conftest import ladder_doc

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            deadline = 600 if route == "deadline" else None
            await h.apply({"routes": [{"name": "r", "config": {"version": 1, "deadline_ms": deadline}}]})
            h.app.state.gateway.client_stall_timeout_s = 0.3
            token, _ = await h.create_key("app")
            client = _StallingClient({**STREAM, "model": "r"}, stall=True)
            task = asyncio.create_task(h.app(_scope(token), client.receive, client.send))
            await asyncio.wait_for(task, 10)  # the stalled write is abandoned: the response ends
            await h.drain()
            row = (await h.ledger())[0]
            assert row.state == "uncertain" and row.note == "cancelled by client"  # closed, not leaked
            trace = (await h.traces())[0]
            assert trace.status == "cancelled"
            assert "client_write_stalled" in trace.decision["attempts"][0]["adjustments"]
            # the reconciler has nothing left to free: the slot was released after the upstream closed
            h.clock.advance(timedelta(minutes=30))
            report = await reconcile_once(h.maker, h.clock)
            assert report.uncertain == 0
            async with h.maker() as db:
                conc, _ = await usage_for(
                    db,
                    scope_type="credential",
                    scope_id=row.credential_id,
                    metric="concurrent",
                    window=TimeWindow(None, None),
                )
            assert conc.effective == 0

    async def test_progressing_stream_without_deadline_renews_its_lease(
        self, tmp_path: Path, setup_capture: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keyladder.services import inference
        from keyladder.services.reconciler import reconcile_once
        from tests.integration.conftest import ladder_doc

        monkeypatch.setattr(inference, "LEASE_RENEW_EVERY", timedelta(minutes=5))
        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            await h.apply({"routes": [{"name": "r", "config": {"version": 1, "deadline_ms": None}}]})
            token, _ = await h.create_key("app")
            client = _StallingClient({**STREAM, "model": "r"}, stall=False)
            states: list[str] = []

            async def on_body(n: int) -> None:
                # The client reads, slowly: 6 minutes between chunks, 15-minute default lease. Without
                # renewal the third reconciler pass (18 minutes in) would make the live attempt uncertain.
                if n <= 4:
                    h.clock.advance(timedelta(minutes=6))
                    await reconcile_once(h.maker, h.clock)
                    states.append((await h.ledger())[0].state)

            client.on_body = on_body
            await asyncio.wait_for(h.app(_scope(token), client.receive, client.send), 10)
            await h.drain()
            assert len(client.bodies) > 4
            assert states == ["reserved"] * 4
            assert (await h.ledger())[0].state == "settled"


# --------------------------------------------------------------------------- F7: playground settlement


async def test_playground_never_drops_a_queued_settlement(
    tmp_path: Path, setup_capture: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A playground request succeeds upstream, then something that is not a GatewayError raises before the
    trace is written. The queued settlement must still be written (it used to stay reserved)."""
    from keyladder.services import inference
    from tests.integration.conftest import ladder_doc

    async with harness(tmp_path) as h:
        await h.apply(ladder_doc())
        admin = await h.admin()
        async with h.maker() as db:
            from keyladder.db.models import Project

            project_id = (await db.execute(select(Project.id).where(Project.slug == "app"))).scalar_one()

        def boom(body: object, secret: str) -> object:
            raise RuntimeError("serialisation bug")

        monkeypatch.setattr(inference, "scrub_body", boom)
        with pytest.raises(RuntimeError):
            r = await admin.post(
                "/admin/api/playground",
                json={
                    "project_id": project_id,
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
            assert r.status_code == 500  # if the transport converts the exception instead of raising it
            raise RuntimeError("converted")
        await h.drain()
        rows = await h.ledger()
        assert [r.state for r in rows] == ["settled"]
        trace = (await h.traces())[0]
        assert trace.status == "error" and trace.decision.get("source") == "playground"


# --------------------------------------------------------------------------- F8: settlement edge cases


class TestSettlementEdgeCases:
    async def test_ambiguous_commit_is_not_counted_twice(
        self, tmp_path: Path, setup_capture: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The combined settlement + trace transaction commits, but the commit acknowledgement is lost (the
        caller sees an error). The separate retry must not add a ledger_settle_lost adjustment."""
        import contextlib

        from keyladder.services import traces
        from tests.integration.conftest import ladder_doc

        real = traces.write_tx
        calls = {"n": 0}

        @contextlib.asynccontextmanager
        async def flaky(db):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            first = calls["n"] == 1
            async with real(db) as s:
                yield s
            if first:
                raise OSError("connection lost while acknowledging COMMIT")

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            token, _ = await h.create_key("app")
            monkeypatch.setattr(traces, "write_tx", flaky)
            r = await h.chat(token, HI)
            assert r.status_code == 200
            await h.drain()
            rows = await h.ledger()
            assert [(e.kind, e.state) for e in rows] == [("attempt", "settled")]
            trace = (await h.traces())[0]
            attempt = trace.decision["attempts"][0]
            assert attempt["ledger_state"] == "settled"
            assert "ledger_settle_lost" not in attempt["adjustments"]

    async def test_trace_says_pending_when_the_settlement_never_committed(
        self, tmp_path: Path, setup_capture: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from keyladder.quota import admission
        from tests.integration.conftest import ladder_doc

        async def broken_settle(*args: object, **kwargs: object) -> bool:
            raise admission.AdmissionUnavailable("OperationalError")

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            token, _ = await h.create_key("app")
            monkeypatch.setattr(admission, "settle", broken_settle)
            r = await h.chat(token, HI)
            assert r.status_code == 200
            await h.drain()
            rows = await h.ledger()
            assert [e.state for e in rows] == ["reserved"]  # left for the reconciler
            attempt = (await h.traces())[0].decision["attempts"][0]
            assert attempt["ledger_state"] == "pending_settlement"

    async def test_a_genuinely_lost_lease_still_gets_one_adjustment(
        self, tmp_path: Path, setup_capture: object, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The re-read must not hide a real settle-lost case: the reconciler released the row."""
        from sqlalchemy import update

        from keyladder.db.models import UsageEntry
        from keyladder.services import inference
        from tests.integration.conftest import ladder_doc

        original = inference.Executor.on_success

        async def release_first(self, att, *args, **kwargs):  # type: ignore[no-untyped-def]
            async with h.maker() as db, write_tx(db):  # what the reconciler does after a lost lease
                await db.execute(
                    update(UsageEntry)
                    .where(UsageEntry.id == att.reservation.entry_id)
                    .values(state="released")
                )
            return await original(self, att, *args, **kwargs)

        async with harness(tmp_path) as h:
            await h.apply(ladder_doc())
            token, _ = await h.create_key("app")
            monkeypatch.setattr(inference.Executor, "on_success", release_first)
            assert (await h.chat(token, HI)).status_code == 200
            await h.drain()
            rows = await h.ledger()
            assert sorted((e.kind, e.state) for e in rows) == [
                ("adjustment", "settled"),
                ("attempt", "released"),
            ]


# --------------------------------------------------------------------------- F9: ledger write boundary


def _ledger_write_offenders(root: Path) -> list[str]:
    import ast
    import re

    raw_sql = re.compile(r"\b(update|insert\s+into|delete\s+from)\s+usage_entries\b", re.IGNORECASE)
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("quota/", "db/migrations/")):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                first = node.args[0] if node.args else None
                if (
                    name in ("insert", "update", "delete")
                    and isinstance(first, ast.Name)
                    and first.id == "UsageEntry"
                ):
                    offenders.append(f"{rel}:{node.lineno} {name}(UsageEntry)")
                if name == "UsageEntry":
                    offenders.append(f"{rel}:{node.lineno} UsageEntry(...)")
            elif (
                isinstance(node, ast.Constant) and isinstance(node.value, str) and raw_sql.search(node.value)
            ):
                offenders.append(f"{rel}:{node.lineno} raw SQL")
    return offenders


def test_only_quota_writes_the_usage_ledger() -> None:
    """``usage_entries`` rows are inserted, updated and deleted only by ``keyladder.quota`` (CONTRIBUTING,
    docs/architecture.md, docs/data-model.md): ``insert/update/delete(UsageEntry)``, the ``UsageEntry(...)``
    constructor and raw SQL writing ``usage_entries`` appear nowhere else in the package."""
    import keyladder

    assert _ledger_write_offenders(Path(keyladder.__file__).parent) == []


def test_boundary_check_sees_a_violation(tmp_path: Path) -> None:
    """Control: the same rules flag writes outside quota/ and accept them inside it."""
    (tmp_path / "services").mkdir()
    (tmp_path / "quota").mkdir()
    bad = (
        "stmt = update(UsageEntry).values(state='released')\n"
        "row = UsageEntry(id='x')\n"
        "q = 'DELETE FROM usage_entries'\n"
    )
    (tmp_path / "services" / "bad.py").write_text(bad)
    (tmp_path / "quota" / "ok.py").write_text(bad)
    found = _ledger_write_offenders(tmp_path)
    assert sorted(f.split()[1] for f in found) == ["UsageEntry(...)", "raw", "update(UsageEntry)"]
    assert all(f.startswith("services/bad.py") for f in found)


# --------------------------------------------------------------------------- F5: deadlock retry


class _PgError(Exception):
    sqlstate = "40P01"


async def test_health_writes_retry_a_postgres_deadlock() -> None:
    from sqlalchemy.exc import DBAPIError

    from keyladder.db.tx import is_deadlock
    from keyladder.services.health_store import _retrying

    deadlock = DBAPIError("UPDATE credentials ...", None, _PgError("deadlock detected"))
    assert is_deadlock(deadlock)
    other = DBAPIError("UPDATE credentials ...", None, Exception("connection reset"))
    assert not is_deadlock(other)
    calls = {"n": 0}

    async def flaky() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise deadlock
        return "written"

    assert await _retrying(flaky) == "written" and calls["n"] == 2

    async def broken() -> str:
        raise other

    with pytest.raises(DBAPIError):
        await _retrying(broken)


# --------------------------------------------------------------------------- F11: typed decision objects


async def test_simulate_and_trace_decision_are_typed_and_keep_their_shape(
    tmp_path: Path, setup_capture: object
) -> None:
    from keyladder.app import create_app
    from tests.integration.conftest import ladder_doc

    schema = create_app(make_settings(tmp_path / "s"), clock=FakeClock()).openapi()
    components = schema["components"]["schemas"]
    ok = schema["paths"]["/admin/api/simulate"]["post"]["responses"]["200"]
    assert ok["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/SimulateResult"}
    assert {"plan", "admission", "would_try", "error"} <= set(components["SimulateResult"]["properties"])
    decision = components["TraceDetail"]["properties"]["decision"]
    assert {"$ref": "#/components/schemas/Decision"} in decision["anyOf"]
    assert "ledger_state" in components["DecisionAttempt"]["properties"]

    async with harness(tmp_path) as h:
        await h.apply(ladder_doc())
        token, _ = await h.create_key("app")
        r = await h.chat(token, HI)
        assert r.status_code == 200
        admin = await h.admin()
        trace_id = (await h.traces())[0].id
        detail = (await admin.get(f"/admin/api/traces/{trace_id}")).json()
        async with h.maker() as db:
            from keyladder.db.models import RequestTrace

            stored = (await db.get(RequestTrace, trace_id)).decision  # type: ignore[union-attr]
        assert detail["decision"] == stored  # same keys, nothing added as null, nothing dropped
        assert {"retention_until", "requirements", "attempts", "status"} <= set(detail)
        async with h.maker() as db:
            from keyladder.db.models import Project

            project_id = (await db.execute(select(Project.id).where(Project.slug == "app"))).scalar_one()
        body = {"model": "auto", "project_id": project_id}
        sim = (await admin.post("/admin/api/simulate", json=body)).json()
        assert "plan" in sim and "admission" in sim and sim["model"] == "auto"
