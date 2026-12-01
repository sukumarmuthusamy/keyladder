"""Response models for the routing decision objects (final review F11).

They describe what ``services.traces.plan_to_dict`` / ``requirements_to_dict`` / the executor's notes and
``services.simulate.simulate`` produce, so the trace ``decision`` and ``POST /admin/api/simulate`` are typed
in OpenAPI and the dashboard's types are generated instead of hand-written.

The models are lenient on purpose: traces are stored history, so an older trace may lack a field or carry
one that no longer exists. Every field is optional, unknown fields are kept (``extra="allow"``), and the
endpoints serialise with ``response_model_exclude_unset``, so a field that was absent stays absent rather
than turning into ``null``.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


class PlanError(Loose):
    code: str | None = None
    message: str | None = None


class PlanCandidate(Loose):
    position: int
    deployment_id: str
    label: str
    provider: str
    model: str
    credential: str
    target_index: int | None = None
    paid: bool | None = None
    estimated_max_cost_micro_usd: int | None = None
    probe: bool | None = None
    rank_reasons: list[str] | None = None


class PlanRejection(Loose):
    deployment_id: str
    label: str
    provider: str
    model: str
    credential: str
    target_index: int | None = None
    reasons: list[str]


class Plan(Loose):
    requested_model: str | None = None
    resolution: str | None = None
    route: str | None = None
    strategy: str | None = None
    max_attempts: int | None = None
    deadline_ms: int | None = None
    retry_uncertain: bool | None = None
    error: PlanError | None = None
    notes: list[str] | None = None
    candidates: list[PlanCandidate] | None = None
    rejected: list[PlanRejection] | None = None
    explain: list[str] | None = None


class Requirements(Loose):
    tools: bool | None = None
    tool_choice_required: bool | None = None
    tool_choice_specific: str | None = None
    parallel_tool_calls: bool | None = None
    json_object: bool | None = None
    json_schema: bool | None = None
    json_schema_strict: bool | None = None
    streaming: bool | None = None
    vision: bool | None = None
    reasoning: bool | None = None
    embeddings: bool | None = None
    assistant_prefill: bool | None = None
    estimated_input_tokens: int | None = None
    requested_max_output: int | None = None
    required_capabilities: list[str] | None = None


class DecisionAttempt(Loose):
    """One attempt as the executor recorded it (``services.traces.AttemptRecord``)."""

    ordinal: int
    deployment_id: str | None = None
    provider_slug: str | None = None
    model_id: str | None = None
    upstream_model: str | None = None
    credential_id: str | None = None
    credential_name: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    outcome: str
    error_class: str | None = None
    http_status: int | None = None
    latency_ms: int | None = None
    retry_after_s: float | None = None
    committed_stream: bool | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    usage_confidence: str | None = None
    ledger_entry_id: str | None = None
    #: reserved | pending_settlement | settled | released | uncertain
    ledger_state: str | None = None
    message: str | None = None
    adjustments: list[str] | None = None


class AdmissionDenial(Loose):
    limit_id: str | None = None
    limit_name: str | None = None
    metric: str | None = None
    scope_type: str | None = None
    scope_id: str | None = None
    used: int | None = None
    requested: int | None = None
    cap: int | None = None
    reserve: int | None = None
    resets_at: str | None = None
    failing_limits: list[str] | None = None


class DecisionDenial(AdmissionDenial):
    """``admission_denials`` entry: a candidate refused by a Keyladder limit (no upstream call)."""

    deployment_id: str | None = None
    label: str | None = None
    reason: str | None = None


class DecisionSkip(Loose):
    """``skipped`` entry: a candidate not dispatched (egress refused, secret unavailable, probe busy...)."""

    deployment_id: str | None = None
    label: str | None = None
    reason: str | None = None


class Decision(Loose):
    """``RequestTrace.decision``: how the request was routed."""

    source: str | None = None
    actor: str | None = None
    translation: dict[str, Any] | None = None
    overrides: dict[str, Any] | None = None
    snapshot_notes: list[str] | None = None
    plan: Plan | None = None
    attempts: list[DecisionAttempt] | None = None
    admission_denials: list[DecisionDenial] | None = None
    skipped: list[DecisionSkip] | None = None
    error_message: str | None = None


class AdmissionCheck(Loose):
    limit_id: str
    name: str
    metric: str
    used: int
    requested: int
    cap: int
    reserve: int
    ok: bool


class CandidateAdmission(Loose):
    position: int
    deployment_id: str
    label: str
    admitted: bool
    uses_reserve: bool
    limits: list[AdmissionCheck]
    denial: AdmissionDenial | None = None


class SimulatePrincipal(Loose):
    project_id: str | None = None
    key_id: str | None = None
    may_use_reserve: bool | None = None
    allowed_routes: list[str] | None = None
    allowed_models: list[str] | None = None


class SimulateError(Loose):
    code: str
    message: str
    http_status: int | None = None
    reason: str | None = None


class SimulateResult(Loose):
    """``POST /admin/api/simulate``: the plan the router would build, and what admission would say."""

    model: str
    principal: SimulatePrincipal | None = None
    requirements: Requirements | None = None
    overrides: dict[str, Any] | None = None
    snapshot_notes: list[str] | None = None
    plan: Plan | None = None
    admission: list[CandidateAdmission] | None = None
    would_try: list[str] | None = None
    explanation: list[str] | None = None
    error: SimulateError | None = None
    #: true when the request carried a ``route_config`` override (an unpublished draft was simulated)
    route_config_override: bool | None = None


__all__ = [
    "AdmissionCheck",
    "AdmissionDenial",
    "CandidateAdmission",
    "Decision",
    "DecisionAttempt",
    "DecisionDenial",
    "DecisionSkip",
    "Plan",
    "PlanCandidate",
    "PlanError",
    "PlanRejection",
    "Requirements",
    "SimulateError",
    "SimulatePrincipal",
    "SimulateResult",
]
