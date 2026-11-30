"""``keyladder live-check``: validate the owner's real credentials, with bounded and explicit cost.

Two modes:

* **Default (no inference, no cost).** For each selected credential: the adapter's credential check (a model
  listing, or the profile's documented key-info endpoint); then the provider's model listing is compared with
  the registry, reporting catalog models missing upstream (model-id drift) and upstream models the registry
  does not know. No completion is ever sent.
* **Probe (``--probe``, opt-in).** Tiny requests through the real adapter path (with the egress checks) to
  establish capabilities: ``chat`` and ``streaming`` (``max_tokens`` 128), ``tools`` (one trivial tool),
  ``json_object``, ``json_schema`` (a one-field schema; these three 256), ``vision`` (64, only with
  ``--include-vision``).

Safety rails (all enforced here, not by the CLI):

* free models only: a model is probed only if its effective ``free_tier`` is true; anything else is refused
  unless ``allow_paid`` **and** the gateway's ``paid_usage_enabled`` **and** the credential's
  ``paid_allowed`` are all set (and then flagged loudly);
* hard caps: ``max_calls`` (default 20, absolute maximum 100) and ``per_provider`` (default 6) calls per run,
  and at least ``min_delay_s`` (default 2 s) between two calls to the same provider;
* the full plan is produced before any call; execution needs explicit confirmation, ``dry_run`` makes none;
* a provider is not called again in this run after its first rate-limit/quota error (the reported Retry-After
  is shown); no probe is ever retried;
* results: ``verified`` on success, ``unsupported`` only when the model answered a plain chat probe but
  rejected the same request with the capability added, with an explicit feature rejection (generation
  failures such as "failed to validate JSON" are inconclusive); anything ambiguous leaves the stored state
  unchanged. ``reprobe`` re-tests verified states and probe-recorded ``unsupported`` ones, never documented
  ones. ``write=False`` records nothing;
* output never contains secrets, prompts or response text: only lengths, finish reasons and error classes.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from keyladder.catalog.egress import EgressError
from keyladder.clock import Clock
from keyladder.db.models import Credential, CredentialModel, ModelEntry
from keyladder.db.tx import write_tx
from keyladder.protocol.openai_chat import ChatCompletionRequest, parse_chat_request
from keyladder.providers.base import AdapterRequest, ErrorClass, ProviderAdapter, UpstreamError
from keyladder.providers.http import EgressGuard
from keyladder.routing.engine import paid_reason
from keyladder.security.crypto import MasterKey, SecretDecryptError
from keyladder.security.redaction import redact_for_storage
from keyladder.services import app_settings
from keyladder.services.audit import Actor, record_audit
from keyladder.services.credentials import decrypt_credential_secret
from keyladder.services.models import effective_model, record_probe_result
from keyladder.services.snapshot import ResolvedProvider, check_dispatch_url, model_snap, resolve_provider_for

DEFAULT_MAX_CALLS = 20
ABSOLUTE_MAX_CALLS = 100
DEFAULT_PER_PROVIDER = 6
DEFAULT_MIN_DELAY_S = 2.0
PROBE_SOURCE = "live_probe"
CALL_TIMEOUT_S = 30.0

Probe = Literal["chat", "streaming", "tools", "json_object", "json_schema", "vision"]
PROBE_ORDER: tuple[Probe, ...] = ("chat", "streaming", "tools", "json_object", "json_schema", "vision")

_PROMPT = "Reply with the single word: ok"
# 1x1 transparent PNG (68 bytes): the smallest possible vision input.
_PIXEL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAA"
    "AABJRU5ErkJggg=="
)
_TOOL = {
    "type": "function",
    "function": {
        "name": "get_time",
        "description": "Returns the current time.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}
_SCHEMA = {
    "name": "probe",
    "strict": True,
    "schema": {
        "type": "object",
        "properties": {"ok": {"type": "boolean"}},
        "required": ["ok"],
        "additionalProperties": False,
    },
}
#: rough input-token estimate per probe (prompt + framing); output is bounded by ``max_tokens``.
_EST_INPUT = {"chat": 20, "streaming": 20, "tools": 60, "json_object": 30, "json_schema": 60, "vision": 110}
#: Output budgets. Reasoning models spend output tokens on hidden reasoning before answering; with tiny
#: budgets they end with ``finish=length`` and no content, and a JSON probe "fails to validate" (live
#: finding on Groq gpt-oss and Cloudflare Gemma), so the budgets leave room for a short reasoning pass.
_MAX_TOKENS = {
    "chat": 128,
    "streaming": 128,
    "tools": 256,
    "json_object": 256,
    "json_schema": 256,
    "vision": 64,
}
#: Only an explicit statement that the feature/parameter is not supported makes a 400/422 "unsupported";
#: generation failures (truncated or invalid JSON, a failed tool call) are inconclusive.
_FEATURE_REJECTION = (
    "not supported",
    "unsupported",
    "does not support",
    "doesn't support",
    "not available for this model",
    "is not enabled for this model",
    "unknown parameter",
    "unrecognized request argument",
    "extra inputs are not permitted",
)
_GENERATION_FAILURE = (
    "failed to validate",
    "failed_generation",
    "tool_use_failed",
    "failed to call a function",
)
_STOP_PROVIDER = {ErrorClass.RATE_LIMITED, ErrorClass.QUOTA_EXHAUSTED}
_STOP_CREDENTIAL = {ErrorClass.AUTH_FAILED, ErrorClass.PERMISSION_DENIED}


class LiveCheckError(ValueError):
    pass


@dataclass(frozen=True)
class LiveCheckOptions:
    credentials: tuple[str, ...] = ()  # "provider/name"
    providers: tuple[str, ...] = ()
    models: tuple[str, ...] = ()  # "provider/model_id" (probe selection)
    probe: bool = False
    include_vision: bool = False
    reprobe: bool = False
    max_calls: int = DEFAULT_MAX_CALLS
    per_provider: int = DEFAULT_PER_PROVIDER
    min_delay_s: float = DEFAULT_MIN_DELAY_S
    allow_paid: bool = False
    dry_run: bool = False
    write: bool = True

    def validate(self) -> None:
        if not 1 <= self.max_calls <= ABSOLUTE_MAX_CALLS:
            raise LiveCheckError(f"max_calls must be between 1 and {ABSOLUTE_MAX_CALLS}")
        if not 1 <= self.per_provider <= self.max_calls:
            raise LiveCheckError("per_provider must be between 1 and max_calls")
        if self.min_delay_s < 0 or self.min_delay_s > 600:
            raise LiveCheckError("min_delay_s must be between 0 and 600 seconds")
        for ref in (*self.credentials, *self.models):
            if "/" not in ref:
                raise LiveCheckError(f"expected provider/name, got {ref!r}")


# --------------------------------------------------------------------------------------------- reports


@dataclass
class CredentialReport:
    credential: str
    provider: str
    status: Literal["ok", "failed", "skipped"]
    detail: str
    error_class: str | None = None
    models_listed: int | None = None
    catalog_present: list[str] = field(default_factory=list)
    catalog_missing: list[str] = field(default_factory=list)
    unknown_upstream: int = 0


@dataclass(frozen=True)
class PlannedProbe:
    credential: str
    provider: str
    model: str
    probe: Probe
    est_input_tokens: int
    max_output_tokens: int
    paid: bool = False


@dataclass
class SkippedProbe:
    credential: str
    model: str
    probe: str
    reason: str


@dataclass
class ProbeOutcome:
    credential: str
    provider: str
    model: str
    probe: str
    result: Literal["verified", "unsupported", "inconclusive", "error", "not_run"]
    detail: str
    error_class: str | None = None
    http_status: int | None = None
    finish_reason: str | None = None
    response_chars: int | None = None
    latency_ms: int | None = None
    retry_after_s: float | None = None
    written: bool = False


@dataclass
class LiveCheckReport:
    credentials: list[CredentialReport] = field(default_factory=list)
    plan: list[PlannedProbe] = field(default_factory=list)
    skipped: list[SkippedProbe] = field(default_factory=list)
    outcomes: list[ProbeOutcome] = field(default_factory=list)
    calls_made: int = 0
    confirmed: bool = False
    dry_run: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        def rows(items: Sequence[Any]) -> list[dict[str, Any]]:
            return [dict(item.__dict__) for item in items]

        return {
            "credentials": rows(self.credentials),
            "plan": rows(self.plan),
            "skipped": rows(self.skipped),
            "outcomes": rows(self.outcomes),
            "calls_made": self.calls_made,
            "planned_calls": len(self.plan),
            "estimated_tokens": {
                "input": sum(p.est_input_tokens for p in self.plan),
                "max_output": sum(p.max_output_tokens for p in self.plan),
            },
            "confirmed": self.confirmed,
            "dry_run": self.dry_run,
            "warnings": self.warnings,
        }


# --------------------------------------------------------------------------------------------- targets


@dataclass
class _Target:
    credential: Credential
    label: str
    secret: str = field(repr=False)
    provider: ResolvedProvider | None
    adapter: ProviderAdapter | None


AdapterFactory = Callable[[ResolvedProvider], ProviderAdapter]
Sleep = Callable[[float], Awaitable[None]]
Confirm = Callable[[LiveCheckReport], Awaitable[bool]]


async def _targets(
    db: AsyncSession, master: MasterKey, options: LiveCheckOptions, adapter_for: AdapterFactory
) -> tuple[list[_Target], list[CredentialReport]]:
    rows = list(
        (
            await db.execute(
                select(Credential).order_by(Credential.provider_slug, Credential.priority, Credential.id)
            )
        ).scalars()
    )
    wanted = set(options.credentials)
    targets: list[_Target] = []
    skipped: list[CredentialReport] = []
    for row in rows:
        label = f"{row.provider_slug}/{row.name}"
        if wanted and label not in wanted:
            continue
        if options.providers and row.provider_slug not in options.providers:
            continue
        if not row.enabled:
            skipped.append(CredentialReport(label, row.provider_slug, "skipped", "credential is disabled"))
            continue
        try:
            secret = decrypt_credential_secret(master, row)
        except SecretDecryptError:
            skipped.append(
                CredentialReport(label, row.provider_slug, "failed", "stored secret cannot be decrypted")
            )
            continue
        provider = await resolve_provider_for(db, row.provider_slug)
        adapter = adapter_for(provider) if provider is not None else None
        targets.append(_Target(row, label, secret, provider, adapter))
    missing = wanted - {t.label for t in targets} - {r.credential for r in skipped}
    for label in sorted(missing):
        skipped.append(CredentialReport(label, label.split("/", 1)[0], "skipped", "no such credential"))
    return targets, skipped


def _safe(text: str | None, secret: str) -> str:
    return redact_for_storage(text or "", limit=200, extra_secrets=[secret]) or ""


async def _check_credential(target: _Target, db_models: list[ModelEntry]) -> CredentialReport:
    """No-inference check: credential check plus model listing (drift)."""
    row = target.credential
    report = CredentialReport(target.label, row.provider_slug, "failed", "")
    provider, adapter = target.provider, target.adapter
    if provider is None or adapter is None:
        report.status, report.detail = "skipped", "no adapter profile for this provider"
        return report
    try:
        check_dispatch_url(provider, resolve=True)
    except EgressError as exc:
        report.detail, report.error_class = (
            f"base URL refused by egress policy: {exc.reason}",
            "egress_refused",
        )
        return report
    try:
        check = await asyncio.wait_for(
            adapter.check_credential(secret=target.secret, base_url=provider.base_url), CALL_TIMEOUT_S
        )
    except (TimeoutError, httpx.HTTPError, UpstreamError) as exc:
        report.detail = f"network error: {type(exc).__name__}"
        report.error_class = ErrorClass.CONNECT_ERROR.value
        return report
    if not check.ok:
        report.detail = _safe(check.safe_message or "credential rejected", target.secret)
        report.error_class = check.error_class.value if check.error_class else None
        return report
    report.status, report.detail = "ok", "credential accepted"
    try:
        listed = await asyncio.wait_for(
            adapter.list_models(secret=target.secret, base_url=provider.base_url), CALL_TIMEOUT_S
        )
    except (TimeoutError, httpx.HTTPError, UpstreamError, NotImplementedError) as exc:
        report.detail = f"credential accepted; model listing unavailable ({type(exc).__name__})"
        return report
    # Compare normalised ids: e.g. Gemini lists ``models/gemini-2.5-flash`` for ``gemini-2.5-flash``.
    upstream = {provider.profile.quirks.listed_model_id(m.id) for m in listed}
    report.models_listed = len(upstream)
    known = {m.model_id for m in db_models}
    report.catalog_present = sorted(m.model_id for m in db_models if m.model_id in upstream)
    # Retired catalog models are expected to be gone upstream: not reported as drift.
    report.catalog_missing = sorted(
        m.model_id
        for m in db_models
        if m.origin == "catalog"
        and effective_model(m).get("lifecycle") != "retired"
        and m.model_id not in upstream
    )
    report.unknown_upstream = len(upstream - known)
    return report


# --------------------------------------------------------------------------------------------- planning


def _source(eff: dict[str, Any], capability: str) -> str | None:
    value = (eff.get("capabilities") or {}).get(capability)
    return str(value.get("source")) if isinstance(value, dict) and value.get("source") else None


def _state(eff: dict[str, Any], capability: str) -> str | None:
    value = (eff.get("capabilities") or {}).get(capability)
    if isinstance(value, dict):
        state = value.get("state")
        return str(state) if state is not None else None
    return str(value) if value is not None else None


async def _candidate_models(
    db: AsyncSession,
    target: _Target,
    db_models: list[ModelEntry],
    report: CredentialReport,
    options: LiveCheckOptions,
) -> list[ModelEntry]:
    by_id = {m.model_id: m for m in db_models}
    if options.models:
        wanted = [
            ref.split("/", 1)[1]
            for ref in options.models
            if ref.split("/", 1)[0] == target.credential.provider_slug
        ]
        return [by_id[m] for m in wanted if m in by_id]
    assigned = list(
        (
            await db.execute(
                select(CredentialModel.model_id)
                .where(
                    CredentialModel.credential_id == target.credential.id, CredentialModel.enabled.is_(True)
                )
                .order_by(CredentialModel.rank)
            )
        ).scalars()
    )
    if assigned:
        rows = {m.id: m for m in db_models}
        models = [rows[i] for i in assigned if i in rows]
    else:
        models = list(db_models)
    if report.models_listed is not None:
        present = set(report.catalog_present)
        models = [m for m in models if m.model_id in present]
    return models


async def build_plan(
    db: AsyncSession,
    targets: list[_Target],
    reports: dict[str, CredentialReport],
    options: LiveCheckOptions,
    report: LiveCheckReport,
) -> None:
    paid_switch = bool(await app_settings.get_setting(db, "paid_usage_enabled"))
    per_provider: dict[str, int] = {}
    probes = [p for p in PROBE_ORDER if p != "vision" or options.include_vision]
    for target in targets:
        cred_report = reports[target.label]
        if cred_report.status != "ok":
            report.skipped.append(
                SkippedProbe(target.label, "*", "*", f"credential check {cred_report.status}")
            )
            continue
        db_models = await _models_for(db, target.credential.provider_slug)
        for model in await _candidate_models(db, target, db_models, cred_report, options):
            eff = effective_model(model)
            if not eff.get("enabled", True) or eff.get("lifecycle") == "retired":
                report.skipped.append(
                    SkippedProbe(target.label, model.model_id, "*", "model disabled or retired")
                )
                continue
            if _state(eff, "chat") == "unsupported":
                report.skipped.append(SkippedProbe(target.label, model.model_id, "*", "not a chat model"))
                continue
            snap = model_snap(model)
            why = paid_reason(snap.free_tier, target.credential.billing, snap.pricing)  # the engine's rule
            paid = why is not None
            if paid:
                allowed = options.allow_paid and paid_switch and target.credential.paid_allowed
                if not allowed:
                    report.skipped.append(
                        SkippedProbe(
                            target.label,
                            model.model_id,
                            "*",
                            f"refused: {why} (needs --allow-paid, paid_usage_enabled and the credential's "
                            "paid_allowed)",
                        )
                    )
                    continue
                report.warnings.append(
                    f"PAID ({why}): {target.credential.provider_slug}/{model.model_id} will be probed"
                )
            for probe in probes:
                state = _state(eff, probe)
                if state == "unsupported" and options.reprobe and _source(eff, probe) == PROBE_SOURCE:
                    state = None  # a probe's own "unsupported" can be re-tested; documented ones cannot
                if state == "unsupported":
                    report.skipped.append(
                        SkippedProbe(target.label, model.model_id, probe, "documented unsupported")
                    )
                    continue
                if state == "verified" and not options.reprobe:
                    report.skipped.append(
                        SkippedProbe(target.label, model.model_id, probe, "already verified")
                    )
                    continue
                slug = target.credential.provider_slug
                if len(report.plan) >= options.max_calls:
                    report.skipped.append(SkippedProbe(target.label, model.model_id, probe, "max-calls cap"))
                    continue
                if per_provider.get(slug, 0) >= options.per_provider:
                    report.skipped.append(
                        SkippedProbe(target.label, model.model_id, probe, "per-provider cap")
                    )
                    continue
                per_provider[slug] = per_provider.get(slug, 0) + 1
                report.plan.append(
                    PlannedProbe(
                        target.label, slug, model.model_id, probe, _EST_INPUT[probe], _MAX_TOKENS[probe], paid
                    )
                )


async def _models_for(db: AsyncSession, provider_slug: str) -> list[ModelEntry]:
    return list(
        (
            await db.execute(
                select(ModelEntry)
                .where(ModelEntry.provider_slug == provider_slug)
                .order_by(ModelEntry.model_id)
            )
        ).scalars()
    )


# --------------------------------------------------------------------------------------------- probes


def probe_request(probe: Probe, upstream_model: str) -> ChatCompletionRequest:
    body: dict[str, Any] = {
        "model": upstream_model,
        "messages": [{"role": "user", "content": _PROMPT}],
        "max_tokens": _MAX_TOKENS[probe],
        "temperature": 0,
    }
    if probe == "streaming":
        body["stream"] = True
    elif probe == "tools":
        body["messages"] = [{"role": "user", "content": "What time is it? Use the tool."}]
        body["tools"] = [_TOOL]
        body["tool_choice"] = "auto"
    elif probe == "json_object":
        body["messages"] = [{"role": "user", "content": 'JSON: {"ok":true}'}]
        body["response_format"] = {"type": "json_object"}
    elif probe == "json_schema":
        body["messages"] = [{"role": "user", "content": "ok=true"}]
        body["response_format"] = {"type": "json_schema", "json_schema": _SCHEMA}
    elif probe == "vision":
        body["messages"] = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What colour is this pixel? One word."},
                    {"type": "image_url", "image_url": {"url": _PIXEL}},
                ],
            }
        ]
    return parse_chat_request(body)


def _judge(probe: Probe, content: str | None, tool_calls: int, finish: str | None) -> tuple[bool, str]:
    """(success, detail) for a probe that got a 2xx answer."""
    if probe in ("chat", "streaming", "vision"):
        ok = bool(content) or finish in ("stop", "length")
        return ok, "answered" if ok else "empty answer"
    if probe == "tools":
        return (tool_calls > 0, "called the tool" if tool_calls else "answered without calling the tool")
    try:
        parsed = json.loads(content or "")
    except ValueError:
        return False, "answer is not valid JSON"
    if not isinstance(parsed, dict):
        return False, "answer is not a JSON object"
    if probe == "json_schema" and not isinstance(parsed.get("ok"), bool):
        return False, "answer does not match the schema"
    return True, "valid JSON"


async def _run_probe(
    adapter: ProviderAdapter, provider: ResolvedProvider, planned: PlannedProbe, secret: str
) -> ProbeOutcome:
    out = ProbeOutcome(planned.credential, planned.provider, planned.model, planned.probe, "error", "")
    request = AdapterRequest(
        request=probe_request(planned.probe, planned.model),
        upstream_model=planned.model,
        secret=secret,
        base_url=provider.base_url,
        deadline=time.monotonic() + CALL_TIMEOUT_S,
        connect_timeout_s=10.0,
        read_timeout_s=CALL_TIMEOUT_S,
        allow_local=provider.is_custom and provider.is_local,
        max_output_tokens=planned.max_output_tokens,
    )
    t0 = time.monotonic()
    try:
        if planned.probe == "streaming":
            chunks = 0
            chars = 0
            async with adapter.chat_stream(request) as stream:
                async for chunk in stream:
                    chunks += 1
                    for part in chunk.choices:
                        chars += len(part.delta.content or "") if part.delta else 0
            summary = stream.summary
            out.finish_reason = summary.finish_reason if summary else None
            out.response_chars = chars
            ok = summary is not None and chunks > 0
            detail = f"{chunks} chunks" if ok else "stream ended without a summary"
        else:
            result = await adapter.chat(request)
            choice = result.response.choices[0]
            content = choice.message.content
            tool_calls = len(choice.message.tool_calls or [])
            out.finish_reason = choice.finish_reason
            out.response_chars = len(content or "")
            out.http_status = result.http_status
            ok, detail = _judge(planned.probe, content, tool_calls, choice.finish_reason)
    except UpstreamError as exc:
        out.latency_ms = int((time.monotonic() - t0) * 1000)
        out.error_class = exc.error_class.value
        out.http_status = exc.http_status
        out.retry_after_s = exc.retry_after_s
        out.detail = _safe(exc.safe_message, secret)
        return out
    except (TimeoutError, httpx.HTTPError) as exc:
        out.latency_ms = int((time.monotonic() - t0) * 1000)
        out.error_class = ErrorClass.CONNECT_ERROR.value
        out.detail = f"network error: {type(exc).__name__}"
        return out
    out.latency_ms = int((time.monotonic() - t0) * 1000)
    out.result = "verified" if ok else "inconclusive"
    out.detail = detail
    return out


# --------------------------------------------------------------------------------------------- run


async def run_live_check(
    maker: async_sessionmaker[AsyncSession],
    master: MasterKey,
    *,
    clock: Clock,
    options: LiveCheckOptions,
    actor: Actor,
    adapter_for: AdapterFactory,
    confirm: Confirm,
    sleep: Sleep = asyncio.sleep,
) -> LiveCheckReport:
    options.validate()
    report = LiveCheckReport(dry_run=options.dry_run)
    async with maker() as db:
        targets, early = await _targets(db, master, options, adapter_for)
        report.credentials.extend(early)
        models_by_provider = {
            t.credential.provider_slug: await _models_for(db, t.credential.provider_slug) for t in targets
        }
        db.expunge_all()  # keep the loaded rows usable after the session closes (read-only use)
    by_label: dict[str, CredentialReport] = {}
    for target in targets:
        cred = await _check_credential(target, models_by_provider[target.credential.provider_slug])
        by_label[target.label] = cred
        report.credentials.append(cred)
    if options.write:
        await _record_checks(maker, targets, by_label, clock=clock, actor=actor)
    if not options.probe:
        return report
    async with maker() as db:
        await build_plan(db, targets, by_label, options, report)
        db.expunge_all()  # keep the loaded rows usable after the session closes (read-only use)
    if not report.plan or options.dry_run:
        return report
    report.confirmed = await confirm(report)
    if not report.confirmed:
        return report
    await _execute(maker, targets, report, options, clock=clock, actor=actor, sleep=sleep)
    return report


async def _execute(
    maker: async_sessionmaker[AsyncSession],
    targets: list[_Target],
    report: LiveCheckReport,
    options: LiveCheckOptions,
    *,
    clock: Clock,
    actor: Actor,
    sleep: Sleep,
) -> None:
    by_label = {t.label: t for t in targets}
    stopped_providers: dict[str, str] = {}
    stopped_credentials: dict[str, str] = {}
    stopped_models: set[tuple[str, str]] = set()
    chat_ok: dict[tuple[str, str], bool] = {}
    last_call: dict[str, float] = {}
    for planned in report.plan:
        target = by_label[planned.credential]
        reason = stopped_providers.get(planned.provider) or stopped_credentials.get(planned.credential)
        if reason is None and (planned.provider, planned.model) in stopped_models:
            reason = "model not found upstream"
        if reason is not None or report.calls_made >= options.max_calls:
            report.outcomes.append(
                ProbeOutcome(
                    planned.credential,
                    planned.provider,
                    planned.model,
                    planned.probe,
                    "not_run",
                    reason or "cap",
                )
            )
            continue
        assert target.adapter is not None and target.provider is not None
        wait = options.min_delay_s - (time.monotonic() - last_call.get(planned.provider, -1e9))
        if wait > 0:
            await sleep(wait)
        last_call[planned.provider] = time.monotonic()
        report.calls_made += 1
        outcome = await _run_probe(target.adapter, target.provider, planned, target.secret)
        key = (planned.provider, planned.model)
        if planned.probe == "chat":
            chat_ok[key] = outcome.result == "verified"
        if outcome.result == "error":
            ec = _error_class(outcome.error_class)
            if ec in _STOP_PROVIDER:
                after = f" (Retry-After {outcome.retry_after_s:.0f}s)" if outcome.retry_after_s else ""
                stopped_providers[planned.provider] = f"provider stopped after {ec.value}{after}"
            elif ec in _STOP_CREDENTIAL:
                stopped_credentials[planned.credential] = f"credential stopped after {ec.value}"
            elif ec is ErrorClass.MODEL_NOT_FOUND:
                stopped_models.add(key)
            elif (
                ec is ErrorClass.INVALID_REQUEST
                and planned.probe != "chat"
                and chat_ok.get(key, False)
                and outcome.http_status in (400, 422)
            ):
                if _is_feature_rejection(outcome.detail):
                    outcome.result = "unsupported"
                    outcome.detail = f"rejected with the {planned.probe} feature: {outcome.detail}"
                else:
                    outcome.result = "inconclusive"
                    outcome.detail = f"generation failed, not a feature rejection: {outcome.detail}"
        report.outcomes.append(outcome)
        if options.write and outcome.result in ("verified", "unsupported"):
            outcome.written = await _write_capability(
                maker, planned, outcome.result, clock=clock, actor=actor
            )


def _is_feature_rejection(detail: str) -> bool:
    text = detail.lower()
    if any(marker in text for marker in _GENERATION_FAILURE):
        return False
    return any(marker in text for marker in _FEATURE_REJECTION)


def _error_class(value: str | None) -> ErrorClass | None:
    try:
        return ErrorClass(value) if value else None
    except ValueError:
        return None


async def _write_capability(
    maker: async_sessionmaker[AsyncSession], planned: PlannedProbe, state: str, *, clock: Clock, actor: Actor
) -> bool:
    async with maker() as db, write_tx(db):
        row = (
            await db.execute(
                select(ModelEntry).where(
                    ModelEntry.provider_slug == planned.provider, ModelEntry.model_id == planned.model
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return False
        await record_probe_result(
            db,
            row,
            planned.probe,
            state,
            source=PROBE_SOURCE,
            checked_at=clock.now(),
            actor=actor,
            clock=clock,
            details={"credential": planned.credential},
        )
        return True


async def _record_checks(
    maker: async_sessionmaker[AsyncSession],
    targets: list[_Target],
    reports: dict[str, CredentialReport],
    *,
    clock: Clock,
    actor: Actor,
) -> None:
    """Store the no-inference check result on the credential, like ``POST /credentials/{id}/test``."""
    now: datetime = clock.now()
    async with maker() as db, write_tx(db):
        for target in targets:
            result = reports[target.label]
            if result.status == "skipped":
                continue
            row = await db.get(Credential, target.credential.id)
            if row is None:
                continue
            row.last_validated_at = now
            row.last_validation_result = result.status
            row.last_validation_detail = result.detail[:500]
            row.last_error_class = result.error_class
            if result.status == "ok":
                row.health_state = "healthy"
            elif result.error_class in (ErrorClass.AUTH_FAILED.value, ErrorClass.PERMISSION_DENIED.value):
                row.health_state = "quarantined"
            await record_audit(
                db,
                actor,
                "credential.live_check",
                "credential",
                row.id,
                clock=clock,
                details={"status": result.status, "error_class": result.error_class},
            )


def runtime_adapter_factory(http: httpx.AsyncClient, egress: EgressGuard | None = None) -> AdapterFactory:
    """Adapters exactly as the gateway builds them (built-in adapters get the connect-time EgressGuard)."""
    from keyladder.services.inference_runtime import GatewayRuntime

    runtime = GatewayRuntime.create(http=http, egress=egress)
    return runtime.adapter


# --------------------------------------------------------------------------------------------- output


def render_plan(report: LiveCheckReport) -> list[str]:
    lines = [f"{'credential':<28} {'model':<34} {'probe':<12} {'est. tokens'}"]
    for p in report.plan:
        flag = "  PAID" if p.paid else ""
        lines.append(
            f"{p.credential:<28} {p.model:<34} {p.probe:<12} "
            f"~{p.est_input_tokens} in / <={p.max_output_tokens} out{flag}"
        )
    total_in = sum(p.est_input_tokens for p in report.plan)
    total_out = sum(p.max_output_tokens for p in report.plan)
    providers = len({p.provider for p in report.plan})
    lines.append(
        f"total: {len(report.plan)} call(s) to {providers} provider(s), ~{total_in} input tokens, "
        f"at most {total_out} output tokens"
    )
    return lines


def render_summary(report: LiveCheckReport) -> list[str]:
    lines = ["credentials:"]
    for c in report.credentials:
        drift = ""
        if c.models_listed is not None:
            drift = (
                f"; {c.models_listed} models upstream, {len(c.catalog_present)} known present, "
                f"{len(c.catalog_missing)} catalog models missing upstream, "
                f"{c.unknown_upstream} not in the registry"
            )
        lines.append(f"  {c.credential:<30} {c.status:<8} {c.detail}{drift}")
        if c.catalog_missing:
            lines.append(f"    missing upstream: {', '.join(c.catalog_missing[:20])}")
    if report.outcomes:
        lines.append("probes:")
        for o in report.outcomes:
            extra = []
            if o.finish_reason:
                extra.append(f"finish={o.finish_reason}")
            if o.response_chars is not None:
                extra.append(f"{o.response_chars} chars")
            if o.error_class:
                extra.append(o.error_class)
            if o.written:
                extra.append("recorded")
            lines.append(
                f"  {o.credential:<28} {o.model:<30} {o.probe:<12} {o.result:<12} "
                f"{o.detail} ({', '.join(extra)})"
            )
        lines.append(f"calls made: {report.calls_made}")
    return lines


__all__ = [
    "ABSOLUTE_MAX_CALLS",
    "LiveCheckError",
    "LiveCheckOptions",
    "LiveCheckReport",
    "build_plan",
    "probe_request",
    "render_plan",
    "render_summary",
    "run_live_check",
    "runtime_adapter_factory",
]


# --------------------------------------------------------------------------------------------- CLI glue

#: Builds the HTTP client used for upstream calls (tests replace it with an in-process mock transport).
HttpFactory = Callable[[], httpx.AsyncClient]


def _default_http() -> httpx.AsyncClient:
    from keyladder.providers.http import make_http_client

    return make_http_client()


http_factory: HttpFactory = _default_http


async def run_cli(
    settings: Any,
    options: LiveCheckOptions,
    *,
    confirm: Confirm,
    sleep: Sleep = asyncio.sleep,
) -> LiveCheckReport:
    """Open the runtime (DB, master key), run the check, close everything."""
    from keyladder.runtime import runtime_scope
    from keyladder.services.audit import CLI

    async with runtime_scope(settings) as rt:
        http = http_factory()
        try:
            return await run_live_check(
                rt.sessionmaker,
                rt.master_key,
                clock=rt.clock,
                options=options,
                actor=CLI,
                adapter_for=runtime_adapter_factory(http),
                confirm=confirm,
                sleep=sleep,
            )
        finally:
            await http.aclose()
