"""Half-open probe ownership: an attempt that did not claim the probe must never clear another request's
live claim (which would let a second concurrent probe start)."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select

from keyladder.db.models import DeploymentHealth
from keyladder.providers.base import ErrorClass
from keyladder.routing.snapshot import DeploymentSnap
from keyladder.services import health_store
from keyladder.services.snapshot import build_snapshot
from tests.integration.harness import Harness


async def _primary_deployment(h: Harness) -> DeploymentSnap:
    async with h.maker() as db:
        bundle = await build_snapshot(db, h.clock.now())
    return next(d for d in bundle.snapshot.deployments if d.credential.name == "Gemini-Primary")


async def _open_circuit(h: Harness, dep: DeploymentSnap) -> None:
    for _ in range(3):
        await health_store.record_failure(
            h.maker,
            dep,
            ErrorClass.UPSTREAM_UNAVAILABLE,
            retry_after_s=None,
            rate_limit=None,
            committed_stream=False,
            retry_uncertain=False,
            request_sent=True,
            now=h.clock.now(),
        )
    h.clock.advance(timedelta(seconds=31))  # open window passed: half-open


async def _row(h: Harness, dep: DeploymentSnap) -> DeploymentHealth:
    async with h.maker() as db:
        return (
            await db.execute(
                select(DeploymentHealth).where(
                    DeploymentHealth.credential_id == dep.credential.id,
                    DeploymentHealth.model_id == dep.model.id,
                )
            )
        ).scalar_one()


async def test_non_holder_failure_keeps_the_live_probe_claim(ladder: Harness) -> None:
    h = ladder
    dep = await _primary_deployment(h)
    await _open_circuit(h, dep)
    claimed_at = await health_store.claim_probe(h.maker, dep, h.clock.now())
    assert claimed_at
    # a second claim while the first probe is live must fail
    assert not await health_store.claim_probe(h.maker, dep, h.clock.now())
    # another attempt (planned before the circuit opened) fails without holding the probe
    await health_store.record_failure(
        h.maker,
        dep,
        ErrorClass.RATE_LIMITED,
        retry_after_s=1,
        rate_limit=None,
        committed_stream=False,
        retry_uncertain=False,
        request_sent=True,
        now=h.clock.now(),
        held_probe=False,
    )
    row = await _row(h, dep)
    assert row.state == "half_open" and row.probe_started_at is not None
    assert not await health_store.claim_probe(h.maker, dep, h.clock.now())  # still exactly one probe
    # a non-holder release is refused as well
    await health_store.release_probe_slot(
        h.maker, dep, h.clock.now(), claimed_at=h.clock.now() - timedelta(1)
    )
    assert (await _row(h, dep)).state == "half_open"
    # the holder's own outcome releases it
    await health_store.release_probe_slot(h.maker, dep, h.clock.now(), claimed_at=claimed_at)
    assert (await _row(h, dep)).state == "open"
    assert await health_store.claim_probe(h.maker, dep, h.clock.now())


async def test_holder_failure_releases_its_probe(ladder: Harness) -> None:
    h = ladder
    dep = await _primary_deployment(h)
    await _open_circuit(h, dep)
    assert await health_store.claim_probe(h.maker, dep, h.clock.now())
    await health_store.record_failure(
        h.maker,
        dep,
        ErrorClass.INVALID_REQUEST,
        retry_after_s=None,
        rate_limit=None,
        committed_stream=False,
        retry_uncertain=False,
        request_sent=True,
        now=h.clock.now(),
        held_probe=True,
    )
    row = await _row(h, dep)
    assert row.state == "open" and row.probe_started_at is None  # half-open again for the next request
    assert await health_store.claim_probe(h.maker, dep, h.clock.now())


async def test_probe_request_end_to_end_claims_once(ladder: Harness) -> None:
    h = ladder
    dep = await _primary_deployment(h)
    await _open_circuit(h, dep)
    r = await h.chat(h.keys["app"], {"model": "auto", "messages": [{"role": "user", "content": "hi"}]})
    assert r.headers["x-keyladder-credential"] == "Gemini-Primary"  # the probe succeeded
    row = await _row(h, dep)
    assert row.state == "closed" and row.probe_started_at is None
