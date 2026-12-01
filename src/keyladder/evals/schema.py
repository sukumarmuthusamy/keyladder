"""Scenario file format (``evals/scenarios/*.yaml``), validated with Pydantic.

A scenario is self-contained: it declares the gateway configuration it needs (providers are referenced by
slug; credentials, models, pools, projects, keys, routes, limits and optional health seeds), the scripted
mock-upstream behaviour per deployment, the client requests, and what must be true afterwards.

Deployments are written ``<credential name>/<upstream model id>`` (the credential name never contains a
``/``; a model id may). See ``docs/evaluation.md`` for the full reference.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from keyladder.catalog.capabilities import Capability, CapabilityState
from keyladder.mock_upstream.server import BEHAVIOURS

SCHEMA_VERSION = 1

Category = Literal[
    "protocol", "capability", "reliability", "policy", "spending", "security", "agent", "operations"
]
CATEGORIES: tuple[str, ...] = (
    "protocol",
    "capability",
    "reliability",
    "policy",
    "spending",
    "security",
    "agent",
    "operations",
)

#: Release-gate metrics (blueprint §13 "Measurement and gates") a check can count toward.
Gate = Literal[
    "eligibility",
    "fallback",
    "tool_preservation",
    "json_validity",
    "budget",
    "leaks",
    "explanation",
    "protocol",
]

ID_RE = r"^[a-z0-9][a-z0-9._-]{0,95}$"
NAME_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
_SLOW = re.compile(r"^mock-slow-(\d{1,5})$")
TRANSPORT_ERRORS = ("read_timeout", "connect_error", "connect_timeout", "remote_protocol_error")
CAP_NAMES = frozenset(c.value for c in Capability)
CAP_STATES = frozenset(s.value for s in CapabilityState)

MAX_CONCURRENCY = 200
MAX_REQUESTS = 50
MAX_DELAY_MS = 5_000


class _S(BaseModel):
    model_config = ConfigDict(extra="forbid")


def split_deployment(ref: str) -> tuple[str, str]:
    """``"Cred/model/with/slashes"`` -> ``("Cred", "model/with/slashes")``."""
    cred, sep, model = ref.partition("/")
    if not sep or not cred or not model:
        raise ValueError(f"deployment must be '<credential>/<model>', got {ref!r}")
    return cred, model


# --------------------------------------------------------------------------- gateway configuration


class ModelSpec(_S):
    provider: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=200)
    #: a list means "these are documented, every other capability is unsupported"; a mapping gives
    #: explicit states (unlisted capabilities are then unsupported too).
    capabilities: list[str] | dict[str, str] = Field(default_factory=lambda: ["chat", "streaming"])
    free: bool | None = True
    #: micro-USD per million input/output tokens; ``null`` = unknown price.
    price: tuple[int, int] | None = (0, 0)
    context_window: int | None = Field(default=32_768, gt=0)
    max_output_tokens: int | None = Field(default=4_096, gt=0)
    quality_tier: int | None = Field(default=None, ge=1, le=5)
    enabled: bool = True

    @field_validator("capabilities")
    @classmethod
    def _caps(cls, value: list[str] | dict[str, str]) -> list[str] | dict[str, str]:
        names = list(value) if isinstance(value, list) else list(value.keys())
        unknown = sorted(set(names) - CAP_NAMES)
        if unknown:
            raise ValueError(f"unknown capability {unknown[0]!r} (known: {', '.join(sorted(CAP_NAMES))})")
        if isinstance(value, dict):
            bad = sorted(v for v in value.values() if v not in CAP_STATES)
            if bad:
                raise ValueError(
                    f"unknown capability state {bad[0]!r} (known: {', '.join(sorted(CAP_STATES))})"
                )
        return value

    def capability_states(self) -> dict[str, str]:
        states = {c: "unsupported" for c in sorted(CAP_NAMES)}
        if isinstance(self.capabilities, list):
            states.update({c: "documented" for c in self.capabilities})
        else:
            states.update(self.capabilities)
        return states


class CredentialSpec(_S):
    provider: str = Field(min_length=1, max_length=64)
    name: Annotated[str, Field(pattern=NAME_RE)]
    priority: int = 100
    #: upstream model ids served by this credential, in rank order.
    models: list[str] = Field(min_length=1)
    pool: str | None = None
    paid_allowed: bool = False
    billing: Literal["free", "paid", "unknown"] | None = None
    max_concurrency: int | None = Field(default=None, gt=0)
    enabled: bool = True
    allowed_projects: list[str] | None = None


class PoolSpec(_S):
    name: Annotated[str, Field(pattern=NAME_RE)]
    provider: str


class ProjectSpec(_S):
    slug: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,62}$")]
    allowed_routes: list[str] | None = None
    may_use_reserve: bool = False
    default_route: str | None = None


class KeySpec(_S):
    name: Annotated[str, Field(pattern=NAME_RE)]
    project: str
    allowed_routes: list[str] | None = None
    allowed_models: list[str] | None = None
    may_use_reserve: bool = False


class RouteSpec(_S):
    name: str = Field(min_length=1, max_length=128)
    config: dict[str, Any]


class HealthSeed(_S):
    """Pre-seeded ``deployment_health`` (for latency / reliability strategies)."""

    deployment: str
    ewma_latency_ms: float | None = Field(default=None, ge=0)
    success_count: int = Field(default=0, ge=0)
    failure_count: int = Field(default=0, ge=0)

    @field_validator("deployment")
    @classmethod
    def _dep(cls, v: str) -> str:
        split_deployment(v)
        return v


class GatewaySpec(_S):
    settings: dict[str, Any] = Field(default_factory=dict)
    pools: list[PoolSpec] = Field(default_factory=list)
    projects: list[ProjectSpec] = Field(default_factory=lambda: [ProjectSpec(slug="app")])
    models: list[ModelSpec] = Field(min_length=1)
    credentials: list[CredentialSpec] = Field(min_length=1)
    routes: list[RouteSpec] = Field(default_factory=list)
    #: limit documents exactly as ``keyladder apply`` takes them (see docs/quotas.md).
    limits: list[dict[str, Any]] = Field(default_factory=list)
    keys: list[KeySpec] = Field(default_factory=lambda: [KeySpec(name="app", project="app")])
    health: list[HealthSeed] = Field(default_factory=list)

    @model_validator(mode="after")
    def _references(self) -> GatewaySpec:
        models = {(m.provider, m.model_id) for m in self.models}
        if len(models) != len(self.models):
            raise ValueError("duplicate model (provider, model_id)")
        names = [c.name for c in self.credentials]
        if len(set(names)) != len(names):
            raise ValueError("credential names must be unique within a scenario")
        pools = {p.name for p in self.pools}
        projects = {p.slug for p in self.projects}
        for c in self.credentials:
            for m in c.models:
                if (c.provider, m) not in models:
                    raise ValueError(f"credential {c.name!r} serves {c.provider}/{m}, which is not declared")
            if c.pool is not None and c.pool not in pools:
                raise ValueError(f"credential {c.name!r} names unknown pool {c.pool!r}")
        for k in self.keys:
            if k.project not in projects:
                raise ValueError(f"key {k.name!r} names unknown project {k.project!r}")
        if len({k.name for k in self.keys}) != len(self.keys):
            raise ValueError("key names must be unique")
        deployments = self.deployments()
        for h in self.health:
            if h.deployment not in deployments:
                raise ValueError(f"health seed names unknown deployment {h.deployment!r}")
        return self

    def deployments(self) -> set[str]:
        return {f"{c.name}/{m}" for c in self.credentials for m in c.models}

    def model(self, provider: str, model_id: str) -> ModelSpec:
        return next(m for m in self.models if m.provider == provider and m.model_id == model_id)

    def credential(self, name: str) -> CredentialSpec:
        return next(c for c in self.credentials if c.name == name)

    def is_paid(self, deployment: str) -> bool:
        """The routing engine's paid rule (docs/routing.md "Paid and free")."""
        cred_name, model_id = split_deployment(deployment)
        cred = self.credential(cred_name)
        model = self.model(cred.provider, model_id)
        billing = cred.billing or "unknown"
        if model.free is not True or billing == "paid":
            return True
        return billing == "unknown" and model.price is not None and any(model.price)


# --------------------------------------------------------------------------- upstream scripts


class UpstreamStep(_S):
    """One scripted upstream answer. Exactly one of ``behavior``, ``status``, ``raw``, ``sse``, ``error``.

    * ``behavior``: a mock-upstream behaviour (``mock-text``, ``mock-tools``, ``mock-json``, ``mock-429``,
      ``mock-500``, ``mock-401``, ``mock-context``, ``mock-malformed``, ``mock-stream-cut``, ...).
    * ``status`` (+ ``json``, ``headers``): an exact HTTP answer.
    * ``raw`` (+ ``status``, ``content_type``): exact body bytes (e.g. truncated JSON = premature EOF).
    * ``sse``: raw SSE ``data:`` payloads sent in order, after which the connection simply ends.
    * ``error``: a transport failure raised by the client (``read_timeout`` means the request was sent).
    """

    behavior: str | None = None
    status: int | None = Field(default=None, ge=100, le=599)
    json_body: Any = Field(default=None, alias="json")
    headers: dict[str, str] = Field(default_factory=dict)
    raw: str | None = None
    content_type: str = "application/json"
    sse: list[str] | None = None
    error: Literal["read_timeout", "connect_error", "connect_timeout", "remote_protocol_error"] | None = None
    delay_ms: int = Field(default=0, ge=0, le=MAX_DELAY_MS)

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    @model_validator(mode="after")
    def _one_kind(self) -> UpstreamStep:
        kinds = [
            self.behavior is not None,
            self.raw is not None,
            self.sse is not None,
            self.error is not None,
        ]
        if sum(kinds) > 1 or (
            self.status is not None
            and (self.behavior is not None or self.sse is not None or self.error is not None)
        ):
            raise ValueError("a step has exactly one of behavior, status(+json), raw, sse or error")
        if not any(kinds) and self.status is None:
            raise ValueError("a step needs one of behavior, status, raw, sse or error")
        if self.behavior is not None and self.behavior not in BEHAVIOURS and not _SLOW.match(self.behavior):
            raise ValueError(f"unknown mock behavior {self.behavior!r} (known: {', '.join(BEHAVIOURS)})")
        return self

    def kind(self) -> str:
        if self.error is not None:
            return f"error:{self.error}"
        if self.behavior is not None:
            return self.behavior
        if self.sse is not None:
            return "sse"
        if self.raw is not None:
            return f"raw:{self.status or 200}"
        return f"status:{self.status}"


def _step(value: Any) -> Any:
    return {"behavior": value} if isinstance(value, str) else value


class DeploymentScript(_S):
    #: one-shot answers, consumed in order (FIFO) by the requests that reach this deployment.
    steps: list[UpstreamStep] = Field(default_factory=list)
    #: answer once ``steps`` is exhausted (default: the model id if it names a behaviour, else mock-text).
    default: UpstreamStep | None = None

    @field_validator("steps", mode="before")
    @classmethod
    def _steps(cls, v: Any) -> Any:
        return [_step(x) for x in v] if isinstance(v, list) else v

    @field_validator("default", mode="before")
    @classmethod
    def _default(cls, v: Any) -> Any:
        return _step(v)


# --------------------------------------------------------------------------- requests & expectations


class ResponseExpect(_S):
    shape: Literal["chat_completion", "anthropic_message", "error_openai", "error_anthropic"] | None = None
    finish_reason: str | None = None
    tool_calls: int | None = Field(default=None, ge=0)
    tool_names: list[str] | None = None
    #: tool-call arguments parse as JSON and satisfy the request's tool parameter schema.
    tool_args_valid: bool | None = None
    #: the content parses as JSON (and satisfies the request's ``json_schema`` if one was sent).
    json_valid: bool | None = None
    content_contains: str | None = None
    content_type: str | None = "application/json"


class TraceExpect(_S):
    status: str | None = None
    #: deployment -> reason codes that must all appear among that deployment's rejection reasons.
    rejected: dict[str, list[str]] | None = None
    #: deployment -> admission denial expected (limit name).
    admission_denied: dict[str, str] | None = None


class StreamExpect(_S):
    done: bool | None = None
    error_event: bool | None = None
    min_content_events: int | None = Field(default=None, ge=0)


class PlanExpect(_S):
    #: candidate order (deployments) of the plan.
    order: list[str] | None = None
    rejected: dict[str, list[str]] | None = None
    error_code: str | None = None
    #: the deployments a dry run would actually try (after admission), in order.
    would_try: list[str] | None = None


class RequestExpect(_S):
    status: int | None = None
    error_code: str | None = None
    #: deployment that produced the final answer (``null`` = none).
    served_by: str | None = None
    #: dispatched attempts in order, as recorded in the trace.
    route: list[str] | None = None
    #: per-attempt outcome (``success`` or an error class), aligned with ``route``.
    attempt_outcomes: list[str] | None = None
    #: calls observed at the mock upstream for this request (all concurrent copies together).
    upstream_calls: int | None = Field(default=None, ge=0)
    headers: dict[str, str] | None = None
    response: ResponseExpect | None = None
    trace: TraceExpect | None = None
    stream: StreamExpect | None = None
    plan: PlanExpect | None = None
    #: concurrency: HTTP status -> number of responses.
    outcomes: dict[int, int] | None = None
    #: the follow-up request carried exactly the tool-call ids the previous response returned.
    tool_ids_preserved: bool | None = None


class OperationSpec(_S):
    """An operations step run before the request is sent (see ``keyladder.evals.operations``)."""

    kind: Literal["backup_restore", "restart_without_master_key", "failed_migration"]


class RequestSpec(_S):
    id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
    key: str = "app"
    #: ``invalid`` sends a well-formed but unknown virtual key, ``missing`` sends none.
    auth: Literal["key", "invalid", "missing"] = "key"
    endpoint: Literal["chat", "messages"] = "chat"
    body: dict[str, Any]
    headers: dict[str, str] = Field(default_factory=dict)
    concurrency: int = Field(default=1, ge=1, le=MAX_CONCURRENCY)
    #: dry run through the routing simulator (fixed seed): no upstream call, no ledger write.
    simulate: bool = False
    #: an operations step (backup/restore, restart without the master key, failed migration) that runs
    #: before this request; only scenarios in the ``operations`` category may use it.
    operation: OperationSpec | None = None
    #: advance the gateway's fake clock by this many seconds before sending.
    advance_clock_s: float = Field(default=0, ge=0, le=86_400 * 40)
    #: continue the conversation of an earlier request: its messages, the assistant turn it returned and
    #: one tool result per tool call (``tool_result`` is the content of each).
    continue_from: str | None = None
    tool_result: str = "ok"
    #: release-gate metric the routing checks of this request count toward (default: ``fallback`` when the
    #: expected route has more than one attempt, else ``eligibility``).
    gate: Gate | None = None
    expect: RequestExpect = Field(default_factory=RequestExpect)


class LedgerExpect(_S):
    #: rows that were admitted (any state but ``released``) — at most this many.
    max_admitted: int | None = Field(default=None, ge=0)
    admitted: int | None = Field(default=None, ge=0)
    states: dict[str, int] | None = None
    #: settled + reserved/uncertain cost of the whole ledger, micro-USD (free deployments cost 0).
    max_spend_micro: int | None = Field(default=None, ge=0)
    uses_reserve: int | None = Field(default=None, ge=0)
    #: usage confidence of settled rows -> count (``observed`` / ``estimated``).
    confidence: dict[str, int] | None = None
    #: no row may remain ``reserved`` once every request finished.
    no_dangling_reservations: bool = True


class UpstreamExpect(_S):
    total_calls: int | None = Field(default=None, ge=0)
    calls: dict[str, int] | None = None
    never_called: list[str] | None = None
    #: no call reached a paid deployment (by the scenario's own paid rule).
    no_paid_calls: bool | None = None


class TracesExpect(_S):
    count: int | None = Field(default=None, ge=0)
    statuses: dict[str, int] | None = None


class LeakExpect(_S):
    #: extra strings (besides every credential secret and virtual key) that must never appear.
    markers: list[str] = Field(default_factory=list)
    #: also read the admin API (traces, credentials, audit, usage, ledger) as the owner and scan it.
    admin_reads: bool = True


class ScenarioExpect(_S):
    ledger: LedgerExpect = Field(default_factory=LedgerExpect)
    upstream: UpstreamExpect | None = None
    traces: TracesExpect | None = None
    leaks: LeakExpect = Field(default_factory=LeakExpect)
    #: every limit's effective usage stays within its cap (verified from the ledger).
    limits_respected: bool = True


class Scenario(_S):
    schema_version: Literal[1] = 1
    id: Annotated[str, Field(pattern=ID_RE)]
    version: int = Field(ge=1)
    category: Category
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    #: blueprint fixture name(s) this scenario covers, free-form tags.
    tags: list[str] = Field(default_factory=list)
    #: slow scenarios (load) are skipped unless ``--include-slow``.
    slow: bool = False
    gateway: GatewaySpec
    upstream: dict[str, DeploymentScript] = Field(default_factory=dict)
    requests: list[RequestSpec] = Field(min_length=1, max_length=MAX_REQUESTS)
    expect: ScenarioExpect = Field(default_factory=ScenarioExpect)

    @model_validator(mode="after")
    def _references(self) -> Scenario:
        deployments = self.gateway.deployments()
        keys = {k.name for k in self.gateway.keys}

        def dep(ref: str, where: str) -> None:
            if ref not in deployments:
                raise ValueError(
                    f"{where}: unknown deployment {ref!r} (declared: {', '.join(sorted(deployments))})"
                )

        for ref in self.upstream:
            dep(ref, "upstream")
        seen: list[str] = []
        for r in self.requests:
            if r.id in seen:
                raise ValueError(f"duplicate request id {r.id!r}")
            if r.key not in keys:
                raise ValueError(f"request {r.id!r} uses unknown key {r.key!r}")
            if r.continue_from is not None and r.continue_from not in seen:
                raise ValueError(f"request {r.id!r} continues unknown or later request {r.continue_from!r}")
            if r.simulate and r.concurrency != 1:
                raise ValueError(f"request {r.id!r}: a dry run cannot be concurrent")
            if r.operation is not None and self.category != "operations":
                raise ValueError(f"request {r.id!r}: operation steps belong to the operations category")
            e = r.expect
            for ref in [*(e.route or []), *([e.served_by] if e.served_by else [])]:
                dep(ref, f"request {r.id!r}")
            for mapping in (e.trace.rejected if e.trace else None, e.plan.rejected if e.plan else None):
                for ref in mapping or {}:
                    dep(ref, f"request {r.id!r}")
            if e.plan is not None:
                for ref in [*(e.plan.order or []), *(e.plan.would_try or [])]:
                    dep(ref, f"request {r.id!r}")
            if (
                e.route is not None
                and e.attempt_outcomes is not None
                and len(e.route) != len(e.attempt_outcomes)
            ):
                raise ValueError(f"request {r.id!r}: route and attempt_outcomes differ in length")
            seen.append(r.id)
        up = self.expect.upstream
        if up is not None:
            for ref in [*(up.calls or {}), *(up.never_called or [])]:
                dep(ref, "expect.upstream")
        return self

    @property
    def ref(self) -> str:
        return f"{self.id}@{self.version}"


class PolicyVariant(_S):
    """``--compare-policy FILE``: a variant applied on top of every scenario's own configuration."""

    name: str = Field(min_length=1, max_length=64)
    description: str = ""
    #: merged into every route's config (and into a route named after each built-in preset a request uses).
    route_overrides: dict[str, Any] = Field(default_factory=dict)
    #: replace whole routes by name.
    routes: list[RouteSpec] = Field(default_factory=list)
    settings: dict[str, Any] = Field(default_factory=dict)


__all__ = [
    "CATEGORIES",
    "MAX_CONCURRENCY",
    "TRANSPORT_ERRORS",
    "Category",
    "CredentialSpec",
    "DeploymentScript",
    "Gate",
    "GatewaySpec",
    "ModelSpec",
    "OperationSpec",
    "PolicyVariant",
    "RequestExpect",
    "RequestSpec",
    "Scenario",
    "UpstreamStep",
    "split_deployment",
]
