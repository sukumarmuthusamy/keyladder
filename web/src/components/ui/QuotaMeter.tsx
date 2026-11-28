import { CircleHelp, Eye, Sigma } from 'lucide-react';
import { useId } from 'react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { formatDateTime, formatNumber, formatRelative } from '@/lib/format';
import { Badge } from './Badge';
import type { Tone } from './Badge';
import styles from './QuotaMeter.module.css';

/**
 * - observed: settled from provider-reported usage.
 * - estimated: includes reservations / estimates (no usage reported yet).
 * - uncertain: includes attempts whose outcome is unknown (counted conservatively).
 */
export type UsageConfidence = 'observed' | 'estimated' | 'uncertain';

const CONFIDENCE: Record<
  UsageConfidence,
  { label: string; tone: Tone; icon: ReactNode; hint: string }
> = {
  observed: {
    label: 'Observed',
    tone: 'neutral',
    icon: <Eye />,
    hint: 'From usage reported by the provider.',
  },
  estimated: {
    label: 'Estimated',
    tone: 'info',
    icon: <Sigma />,
    hint: 'Includes reservations or estimates not yet settled.',
  },
  uncertain: {
    label: 'Uncertain',
    tone: 'warning',
    icon: <CircleHelp />,
    hint: 'Includes attempts with an unknown outcome, counted as used until resolved.',
  },
};

export interface QuotaMeterProps {
  /** e.g. "Requests / day · gemini-free pool" */
  label: ReactNode;
  /** Effective usage in the current window (settled + reserved + uncertain). */
  used: number;
  /** The limit's cap. null = uncapped (meter shows usage only). */
  cap: number | null;
  /** Protected reserve: the last `reserve` units only callers allowed to draw on reserve may use. */
  reserve?: number;
  /** Plural unit, e.g. "requests", "tokens". */
  unit?: string;
  confidence?: UsageConfidence;
  /** Portion of `used` whose outcome is uncertain (drawn hatched inside the used bar). */
  uncertain?: number;
  /** Next window reset; null for windows that never reset (lifetime caps). */
  resetsAt?: Date | null;
  /** IANA zone the window resets in (calendar windows), e.g. "America/Los_Angeles". */
  timeZone?: string;
  now?: Date;
  format?: (n: number) => string;
  className?: string;
}

const pct = (n: number, of: number) => (of <= 0 ? 0 : Math.max(0, Math.min(100, (n / of) * 100)));

export function QuotaMeter({
  label,
  used,
  cap,
  reserve = 0,
  unit = 'requests',
  confidence = 'observed',
  uncertain = 0,
  resetsAt,
  timeZone,
  now,
  format = formatNumber,
  className,
}: QuotaMeterProps) {
  const labelId = useId();
  const conf = CONFIDENCE[confidence];

  if (cap === null) {
    return (
      <div className={cx(styles.meter, className)}>
        <div className={styles.head}>
          <span id={labelId} className={styles.label}>
            {label}
          </span>
          <Badge tone={conf.tone} icon={conf.icon} title={conf.hint}>
            {conf.label}
          </Badge>
        </div>
        <p className={styles.figure}>
          <span className={styles.big}>{format(used)}</span> {unit} used ·{' '}
          <span className={styles.muted}>no cap</span>
        </p>
        <Reset resetsAt={resetsAt} now={now} timeZone={timeZone} />
      </div>
    );
  }

  const r = Math.max(0, Math.min(reserve, cap));
  const normalCap = cap - r;
  const usedNormal = Math.min(used, normalCap);
  const usedReserve = Math.max(0, Math.min(used - normalCap, r));
  const normalLeft = Math.max(0, normalCap - used);
  const reserveLeft = r - usedReserve;
  const over = Math.max(0, used - cap);
  const unc = Math.max(0, Math.min(uncertain, used));

  let state: { tone: Tone; text: string } | null = null;
  if (used >= cap)
    state = { tone: 'danger', text: over > 0 ? `Over cap by ${format(over)}` : 'Cap reached' };
  else if (r > 0 && used >= normalCap) state = { tone: 'warning', text: 'Drawing on reserve' };

  const valueText =
    `${format(used)} of ${format(cap)} ${unit} used. ` +
    `${format(normalLeft)} usable before the reserve` +
    (r > 0 ? `; ${format(reserveLeft)} of ${format(r)} protected reserve left.` : '.') +
    (unc > 0 ? ` ${format(unc)} uncertain.` : '') +
    ` Usage is ${conf.label.toLowerCase()}.`;

  return (
    <div className={cx(styles.meter, className)}>
      <div className={styles.head}>
        <span id={labelId} className={styles.label}>
          {label}
        </span>
        <span className={styles.badges}>
          {state ? <Badge tone={state.tone}>{state.text}</Badge> : null}
          <Badge tone={conf.tone} icon={conf.icon} title={conf.hint}>
            {conf.label}
          </Badge>
        </span>
      </div>

      <p className={styles.figure} aria-hidden="true">
        <span className={styles.big}>{format(used)}</span>
        <span className={styles.muted}>
          {' '}
          / {format(cap)} {unit}
        </span>
      </p>

      <div
        role="meter"
        aria-labelledby={labelId}
        aria-valuemin={0}
        aria-valuemax={cap}
        aria-valuenow={Math.min(used, cap)}
        aria-valuetext={valueText}
        className={styles.track}
      >
        <span className={cx(styles.seg, styles.used)} style={{ width: `${pct(usedNormal, cap)}%` }}>
          {unc > 0 ? (
            <span
              className={styles.uncertain}
              style={{ width: `${pct(Math.min(unc, usedNormal), usedNormal)}%` }}
            />
          ) : null}
        </span>
        <span
          className={cx(styles.seg, styles.free)}
          style={{ width: `${pct(normalLeft, cap)}%` }}
        />
        {r > 0 ? (
          <span className={styles.reserveBand} style={{ width: `${pct(r, cap)}%` }}>
            <span className={styles.reserveUsed} style={{ width: `${pct(usedReserve, r)}%` }} />
          </span>
        ) : null}
      </div>

      <ul className={styles.legend} aria-hidden="true">
        <li>
          <span className={cx(styles.swatch, styles.swUsed)} />
          {format(used)} used
        </li>
        <li>
          <span className={cx(styles.swatch, styles.swFree)} />
          {format(normalLeft)} usable left
        </li>
        {r > 0 ? (
          <li>
            <span className={cx(styles.swatch, styles.swReserve)} />
            {format(r)} protected{usedReserve > 0 ? ` (${format(usedReserve)} drawn)` : ''}
          </li>
        ) : null}
        {unc > 0 ? (
          <li>
            <span className={cx(styles.swatch, styles.swUncertain)} />
            {format(unc)} uncertain
          </li>
        ) : null}
      </ul>
      <Reset resetsAt={resetsAt} now={now} timeZone={timeZone} />
    </div>
  );
}

function Reset({
  resetsAt,
  now,
  timeZone,
}: {
  resetsAt: Date | null | undefined;
  now: Date | undefined;
  timeZone: string | undefined;
}) {
  if (resetsAt === undefined) return null;
  if (resetsAt === null) return <p className={styles.reset}>Does not reset</p>;
  return (
    <p className={styles.reset}>
      Resets {formatRelative(resetsAt, now)} ·{' '}
      <time dateTime={resetsAt.toISOString()}>{formatDateTime(resetsAt, timeZone)}</time>
    </p>
  );
}
