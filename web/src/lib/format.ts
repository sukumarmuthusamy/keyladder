/** Formatting helpers. Pure functions; pass `now` explicitly for deterministic output. */

const nf = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

export function formatNumber(n: number): string {
  return nf.format(n);
}

/** Compact duration: 850 ms, 1.24 s, 2m 05s, 3h 12m, 2d 4h. */
export function formatDuration(ms: number): string {
  if (!Number.isFinite(ms)) return '—';
  const abs = Math.abs(ms);
  if (abs < 1000) return `${Math.round(ms)} ms`;
  if (abs < 60_000) return `${(ms / 1000).toFixed(abs < 10_000 ? 2 : 1)} s`;
  const totalMin = Math.floor(abs / 60_000);
  if (totalMin < 60) {
    const s = Math.floor((abs % 60_000) / 1000);
    return `${totalMin}m ${String(s).padStart(2, '0')}s`;
  }
  const totalH = Math.floor(totalMin / 60);
  if (totalH < 48) return `${totalH}h ${String(totalMin % 60).padStart(2, '0')}m`;
  return `${Math.floor(totalH / 24)}d ${totalH % 24}h`;
}

/** "in 3h 12m" / "4m ago" relative to now. */
export function formatRelative(target: Date, now: Date = new Date()): string {
  const diff = target.getTime() - now.getTime();
  if (Math.abs(diff) < 1000) return 'now';
  const d = formatDuration(Math.abs(diff));
  return diff > 0 ? `in ${d}` : `${d} ago`;
}

/** Absolute time with zone, e.g. "Nov 26, 14:00 UTC". */
export function formatDateTime(target: Date, timeZone?: string): string {
  return new Intl.DateTimeFormat(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
    timeZoneName: 'short',
    ...(timeZone ? { timeZone } : {}),
  }).format(target);
}

/** ISO timestamp → "4m 00s ago" / "in 2h 10m"; null → fallback. */
export function formatWhen(
  iso: string | null | undefined,
  fallback = 'never',
  now: Date = new Date(),
): string {
  if (!iso) return fallback;
  return formatRelative(new Date(iso), now);
}

/** ISO timestamp → short local date-time ("Nov 27, 14:02"). */
export function formatShort(iso: string | null | undefined): string {
  if (!iso) return '—';
  return new Intl.DateTimeFormat(undefined, {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).format(new Date(iso));
}
