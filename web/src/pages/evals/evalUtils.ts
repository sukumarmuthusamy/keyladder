import type { EvalScenario } from '@/api/types';
import type { EvalGate, OverheadValue } from '@/api/untyped';

export const CATEGORY_ORDER = [
  'protocol',
  'capability',
  'reliability',
  'policy',
  'spending',
  'security',
  'agent',
  'operations',
];

export function groupByCategory(items: EvalScenario[]): [string, EvalScenario[]][] {
  const m = new Map<string, EvalScenario[]>();
  for (const s of items) m.set(s.category, [...(m.get(s.category) ?? []), s]);
  return [...m.entries()].sort(
    ([a], [b]) =>
      ((CATEGORY_ORDER.indexOf(a) + 100) % 100) - ((CATEGORY_ORDER.indexOf(b) + 100) % 100) ||
      a.localeCompare(b),
  );
}

/**
 * Selection → `scenario_ids`. Whole categories are sent as the category name (the API accepts ids, id
 * prefixes or categories); otherwise individual ids. Slow scenarios are excluded unless includeSlow.
 */
export function selectionToIds(
  items: EvalScenario[],
  selected: Set<string>,
  includeSlow: boolean,
): string[] {
  const out: string[] = [];
  for (const [cat, list] of groupByCategory(items)) {
    const eligible = list.filter((s) => includeSlow || !s.slow);
    const chosen = eligible.filter((s) => selected.has(s.id));
    if (!chosen.length) continue;
    const wholeCategory =
      chosen.length === eligible.length && (includeSlow || list.every((s) => !s.slow));
    if (wholeCategory) out.push(cat);
    else out.push(...chosen.map((s) => s.id));
  }
  return out;
}

/** Client-side load estimate (requests × concurrency × passes), mirroring the server's cap of 2000. */
export function estimatedLoad(items: EvalScenario[], ids: Set<string>, passes: number): number {
  return (
    items
      .filter((s) => ids.has(s.id))
      .reduce((n, s) => n + s.requests * Math.max(1, s.max_concurrency), 0) * passes
  );
}

const ms = (v: number | undefined) => (v === undefined ? '?' : `${Math.round(v * 10) / 10} ms`);

export function isOverhead(v: EvalGate['value']): v is OverheadValue {
  return typeof v === 'object' && v !== null;
}

/** Text for a gate's measured value. `not_measured` never becomes a number. */
export function gateValueText(g: EvalGate): string {
  if (g.status === 'not_measured') return 'Not measured';
  if (isOverhead(g.value)) {
    return g.value.measured === false
      ? 'Not measured'
      : `p50 ${ms(g.value.p50_ms)} · p95 ${ms(g.value.p95_ms)}`;
  }
  if (typeof g.value === 'number') {
    if (g.unit === '%') return `${Math.round(g.value * 100) / 100}%`;
    if (g.unit === 'violations') return `${g.value} violation${g.value === 1 ? '' : 's'}`;
    return String(g.value);
  }
  if (typeof g.value === 'string') return g.value;
  if (g.total !== undefined) return `${g.passed ?? 0} / ${g.total}`;
  return '—';
}

export function formatJson(v: unknown): string {
  if (v === undefined) return '—';
  if (typeof v === 'string') return v;
  return JSON.stringify(v, null, 2);
}
