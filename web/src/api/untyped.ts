import type { components } from './schema.gen';

type Schemas = components['schemas'];

/**
 * The simulator result and the trace `decision`/`requirements` now have backend response models
 * (keyladder.api.admin.decision_models), so their types are generated: these are aliases kept for the
 * existing imports. Every field is still optional when reading (stored traces are history), and the
 * renderers never assume presence.
 */
export type PlanCandidate = Schemas['PlanCandidate'];
export type PlanRejection = Schemas['PlanRejection'];
export type Plan = Schemas['Plan'];
export type Requirements = Schemas['Requirements'];
export type DecisionAttempt = Schemas['DecisionAttempt'];
export type AdmissionDenial = Schemas['AdmissionDenial'];
/** `skipped` entries: candidate not dispatched (egress refused, secret unavailable, probe busy…). */
export type DecisionSkip = Schemas['DecisionSkip'];
/** `admission_denials` entries: candidate refused by a Keyladder limit (no upstream call). */
export type DecisionDenial = Schemas['DecisionDenial'];
export type Decision = Schemas['Decision'];
export type AdmissionCheck = Schemas['AdmissionCheck'];
export type CandidateAdmission = Schemas['CandidateAdmission'];
export type SimulateResult = Schemas['SimulateResult'];

/**
 * Shapes for responses the backend still declares as free-form objects in OpenAPI (`dict[str, Any]`):
 * settings values, route config, usage amounts, effective models and the eval report.
 */

/** GET /admin/api/settings → values. */
export interface SettingsValues {
  paid_usage_enabled?: boolean;
  kill_switch?: boolean;
  content_capture?: boolean;
  content_capture_retention_hours?: number;
  trace_retention_days?: number;
  audit_retention_days?: number;
  unknown_capability_policy?: string;
  [k: string]: unknown;
}

/** Route config v1 (docs/routing.md). Stored normalized by the server; validated server-side. */
export interface RouteTarget {
  provider?: string | null;
  model?: string | null;
  credentials?: string[] | null;
  weight?: number | null;
}

export interface RouteConfig {
  version?: number;
  description?: string;
  strategy?: string;
  targets?: RouteTarget[];
  filters?: {
    free_only?: boolean;
    min_quality_tier?: number | null;
    providers_allow?: string[] | null;
    providers_deny?: string[] | null;
    /** capabilities every candidate must have (the `reasoning` and `exact` presets use this) */
    require_capabilities?: string[];
  };
  max_attempts?: number;
  deadline_ms?: number | null;
  allow_model_fallback?: boolean;
  allow_paid_fallback?: boolean;
  unknown_capability?: 'reject' | 'allow' | null;
  retry_uncertain?: boolean;
  stream_first_byte_timeout_ms?: number | null;
  /** per-request cost ceiling (estimated maximum cost, micro-USD); paid candidates above it are rejected */
  max_cost_micro_usd?: number | null;
  [k: string]: unknown;
}

/** usage/summary by_state → state → amounts. */
export type StateAmounts = Partial<
  Record<'requests' | 'input_tokens' | 'output_tokens' | 'cost_micro', number>
>;

/** ModelOut.effective (services.models.effective_model): catalog values with owner overrides applied. */
export interface CapabilityValue {
  state: 'verified' | 'documented' | 'inferred' | 'unknown' | 'unsupported';
  source?: string;
  checked_at?: string | null;
}
export interface ModelPricing {
  input_micro_usd_per_mtok: number;
  output_micro_usd_per_mtok: number;
  source?: string;
  checked_at?: string | null;
}
export interface EffectiveModel {
  display_name?: string | null;
  context_window?: number | null;
  max_output_tokens?: number | null;
  free_tier?: boolean | null;
  lifecycle?: string | null;
  pricing?: ModelPricing | null;
  capabilities?: Record<string, CapabilityValue | undefined>;
}

// ── Eval Lab (free-form parts of RunDetail / compare; shapes from the eval report schema) ─────────

export interface EvalProgressResult {
  id: string;
  version?: number;
  verdict: 'pass' | 'fail' | 'error' | 'skipped';
  failed_checks?: number;
}

export interface OverheadValue {
  measured?: boolean;
  label?: string;
  definition?: string;
  count?: number;
  p50_ms?: number;
  p95_ms?: number;
  max_ms?: number;
  mean_ms?: number;
  stdev_ms?: number;
  note?: string;
}

export interface EvalGate {
  key: string;
  definition?: string;
  target?: string;
  status: 'pass' | 'fail' | 'recorded' | 'not_measured';
  value?: number | string | OverheadValue | null;
  unit?: string;
  passed?: number;
  total?: number;
  failing?: string[];
  reason?: string;
}

export interface EvalCheck {
  id: string;
  passed: boolean;
  expected?: unknown;
  actual?: unknown;
  reason?: string | null;
  gate?: string | null;
}

export interface EvalScenarioResult {
  id: string;
  version?: number;
  category?: string;
  title?: string;
  tags?: string[];
  slow?: boolean;
  verdict: 'pass' | 'fail' | 'error' | 'skipped';
  checks?: EvalCheck[];
  checks_total?: number;
  checks_failed?: number;
  route_fingerprint?: string;
  stats?: Record<string, number>;
  notes?: string[];
  error?: string | null;
  timing?: {
    duration_ms?: number;
    calls?: {
      request?: string;
      wall_ms?: number;
      upstream_ms?: number;
      overhead_ms?: number;
      concurrent?: boolean;
    }[];
  };
}

export interface EvalReport {
  report_version?: number;
  synthetic?: boolean;
  notice?: string;
  timing_label?: string;
  generated_at?: string;
  environment?: Record<string, unknown>;
  suite?: {
    label?: string;
    config_hash?: string;
    scenario_count?: number;
    variant?: string | null;
    duration_ms?: number;
  };
  summary?: {
    verdict?: string;
    scenarios?: Record<string, number>;
    checks?: Record<string, number>;
    by_category?: Record<string, Record<string, number>>;
  };
  gates?: EvalGate[];
  reproducibility?: {
    measured: boolean;
    compared?: number;
    identical?: number;
    mismatches?: unknown[];
    rate?: number;
  };
  scenarios?: EvalScenarioResult[];
}

export interface EvalCompare {
  a: { label?: string; config_hash?: string | null; verdict?: string | null };
  b: { label?: string; config_hash?: string | null; verdict?: string | null };
  metrics: { label: string; a: number | string | null; b: number | string | null }[];
  verdict: string;
  scenarios: {
    id: string;
    a: { verdict?: string; failed_checks?: string[]; fingerprint?: string | null };
    b: { verdict?: string; failed_checks?: string[]; fingerprint?: string | null };
    changed_checks?: string[];
    same_route?: boolean;
  }[];
  synthetic?: boolean;
}
