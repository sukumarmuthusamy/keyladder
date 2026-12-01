/** Small domain helpers shared by pages (pure; tested in domain.test.ts). */
import type { Credential, Project } from '@/api/types';
import type { HealthStatus } from '@/components/ui/StatusPill';
import { formatRelative } from './format';

export interface CredentialHealth {
  status: HealthStatus;
  detail?: string;
}

/** Credential-level health as the router sees it. Deployment-level circuits are not exposed by the API. */
export function credentialHealth(c: Credential, now: Date = new Date()): CredentialHealth {
  if (!c.enabled) return { status: 'disabled' };
  if (c.expires_at && new Date(c.expires_at) <= now) return { status: 'expired' };
  if (c.health_state === 'quarantined') return { status: 'quarantined' };
  if (c.cooldown_until && new Date(c.cooldown_until) > now) {
    return {
      status: 'cooldown',
      detail: `ends ${formatRelative(new Date(c.cooldown_until), now)}`,
    };
  }
  if (c.health_state === 'healthy') return { status: 'healthy' };
  if (c.health_state === 'degraded') return { status: 'degraded' };
  return { status: 'unknown' };
}

/** Demo mode seeds clearly labelled DEMO objects (services/demo.py). */
export function hasDemoData(
  credentials: Credential[] | undefined,
  projects: Project[] | undefined,
): boolean {
  return Boolean(
    credentials?.some((c) => c.name.startsWith('DEMO-')) ||
    projects?.some((p) => p.slug === 'demo' && p.name.startsWith('DEMO')),
  );
}

/** Integer micro-USD → "$0.0012" (never rounds a non-zero amount to $0). */
export function formatMicroUsd(micro: number | null | undefined): string {
  if (micro === null || micro === undefined) return '—';
  if (micro === 0) return '$0';
  const usd = micro / 1_000_000;
  if (usd >= 1) return '$' + usd.toFixed(2);
  if (usd >= 0.01) return '$' + usd.toFixed(4);
  return '$' + usd.toPrecision(2);
}

/** Price stored as micro-USD per million tokens → "$0.15 / 1M". */
export function formatPricePerMtok(micro: number | null | undefined): string {
  if (micro === null || micro === undefined) return '—';
  return '$' + (micro / 1_000_000).toFixed(micro % 10_000 === 0 ? 2 : 4) + ' / 1M';
}

/** Human text for router reason codes (docs/routing.md). Unknown codes are shown as-is. */
const REASONS: Record<string, string> = {
  kill_switch: 'Kill switch engaged',
  override_provider_pin: 'Request pinned a different provider',
  provider_denied: 'Route excludes this provider',
  model_not_allowed_for_key: 'Key/project may not use this model',
  credential_project_denied: 'Credential not allowed for this project',
  provider_not_configured: 'Provider not configured (base URL variable missing)',
  credential_disabled: 'Credential disabled',
  credential_expired: 'Credential expired',
  credential_model_denied: 'Credential not assigned this model',
  credential_quarantined: 'Credential quarantined (auth failed)',
  model_disabled: 'Model disabled',
  model_retired: 'Model retired',
  deployment_disabled: 'Model not found upstream; disabled until re-validated',
  context_window_exceeded: 'Prompt + output exceed the context window',
  max_output_exceeded: 'Requested output above the model maximum',
  free_only: 'Free-only route excludes paid deployments',
  quality_below_floor: 'Below the route’s minimum quality tier',
  paid_disabled: 'Paid usage is off (gateway setting)',
  credential_paid_not_allowed: 'Credential not opted in to paid usage',
  price_unknown: 'Paid model with no known price',
  paid_fallback_not_allowed: 'Free candidates exist; route forbids paid fallback',
  model_fallback_disabled: 'Model fallback disabled',
  circuit_open: 'Circuit open after repeated failures',
  circuit_half_open_busy: 'Circuit probe already in flight',
  cooldown: 'In cooldown (rate limit or quota)',
  limit_exhausted: 'A Keyladder limit is exhausted',
  cost_ceiling_exceeded: 'Estimated cost above the route or key cost ceiling',
};

export function reasonText(code: string): string {
  const [base, arg] = code.split(':', 2);
  if (base === 'missing_capability')
    return 'Model does not support ' + (arg ?? 'a required capability');
  if (base === 'capability_unknown')
    return 'Support for ' + (arg ?? 'a required capability') + ' is unknown';
  return REASONS[code] ?? code;
}

/** Plan/route error codes → explanation. */
export function planErrorText(code: string): string {
  switch (code) {
    case 'model_not_found':
      return 'No route or model has this name.';
    case 'model_not_served':
      return 'The model is known, but no enabled credential serves it.';
    case 'route_not_allowed_for_key':
      return 'This key or project may not use this route.';
    case 'kill_switch':
    case 'kill_switch_active':
      return 'The kill switch is engaged: every request is refused.';
    case 'no_eligible_candidates':
      return 'Every candidate was rejected (reasons below).';
    case 'quota_exhausted':
      return 'Every candidate would be denied by a Keyladder limit.';
    default:
      return code;
  }
}

/** Next priority for a new credential: after the last rung. */
export function nextPriority(credentials: Credential[] | undefined): number {
  return (credentials ?? []).reduce((m, c) => Math.max(m, c.priority), 0) + 1;
}

/** Limit metric → unit label for meters. */
export function metricUnit(metric: string): string {
  switch (metric) {
    case 'requests':
      return 'requests';
    case 'input_tokens':
      return 'input tokens';
    case 'output_tokens':
      return 'output tokens';
    case 'total_tokens':
      return 'tokens';
    case 'cost_micro_usd':
      return 'µUSD';
    case 'concurrent':
      return 'in flight';
    default:
      return metric;
  }
}

/** Ladder order: priority, then name, then id (stable). */
export function sortLadder(credentials: Credential[]): Credential[] {
  return [...credentials].sort(
    (a, b) => a.priority - b.priority || a.name.localeCompare(b.name) || a.id.localeCompare(b.id),
  );
}
