import { CircleCheck, CircleSlash, CircleX, LoaderCircle } from 'lucide-react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { formatDuration } from '@/lib/format';
import styles from './Waterfall.module.css';

export type SpanOutcome = 'success' | 'error' | 'cancelled' | 'running';

export interface WaterfallSpan {
  id: string;
  label: ReactNode;
  /** Plain-text label for the accessible summary. */
  name: string;
  /** Offset from the trace start, ms. */
  startMs: number;
  /** null while running. */
  durationMs: number | null;
  outcome: SpanOutcome;
  /** Short detail, e.g. "429 rate_limited". */
  detail?: ReactNode;
}

const OUTCOME: Record<SpanOutcome, { label: string; icon: ReactNode }> = {
  success: { label: 'Succeeded', icon: <CircleCheck /> },
  error: { label: 'Failed', icon: <CircleX /> },
  cancelled: { label: 'Cancelled', icon: <CircleSlash /> },
  running: { label: 'Running', icon: <LoaderCircle /> },
};

export interface WaterfallProps {
  /** Accessible name, e.g. "Attempts for request req_…". */
  label: string;
  spans: WaterfallSpan[];
  /** Total trace duration; defaults to the furthest span end. */
  totalMs?: number;
  className?: string;
}

/** Trace timeline: one row per attempt, bar positioned by start offset and duration. */
export function Waterfall({ label, spans, totalMs, className }: WaterfallProps) {
  const end = Math.max(
    1,
    totalMs ?? Math.max(0, ...spans.map((s) => s.startMs + (s.durationMs ?? 0))),
  );
  const ticks = [0, 0.25, 0.5, 0.75, 1];
  return (
    <div className={cx(styles.waterfall, className)}>
      <div className={styles.axis} aria-hidden="true">
        <span />
        <div className={styles.ticks}>
          {ticks.map((t) => (
            <span key={t} className={styles.tick} style={{ left: `${t * 100}%` }}>
              {formatDuration(end * t)}
            </span>
          ))}
        </div>
        <span />
      </div>
      <ol className={styles.rows} aria-label={label}>
        {spans.map((s, i) => {
          const o = OUTCOME[s.outcome];
          const left = (s.startMs / end) * 100;
          const width =
            s.durationMs === null
              ? Math.max(0, 100 - left)
              : Math.max(0.6, (s.durationMs / end) * 100);
          return (
            <li key={s.id} className={cx(styles.row, styles[s.outcome])}>
              <div className={styles.label}>
                <span className={styles.index} aria-hidden="true">
                  {i + 1}
                </span>
                <span className={styles.icon} aria-hidden="true">
                  {o.icon}
                </span>
                <span className={styles.name}>{s.label}</span>
              </div>
              <div className={styles.track} aria-hidden="true">
                <span
                  className={styles.bar}
                  style={{ left: `${left}%`, width: `${Math.min(width, 100 - left)}%` }}
                />
              </div>
              <div className={styles.numbers}>
                <span className="sr-only">
                  {s.name}: {o.label}, started at +{formatDuration(s.startMs)},{' '}
                </span>
                <span aria-hidden="true" className={styles.offset}>
                  +{formatDuration(s.startMs)}
                </span>
                <span className={styles.duration}>
                  {s.durationMs === null ? 'running' : formatDuration(s.durationMs)}
                </span>
                {s.detail ? <span className={styles.detail}>{s.detail}</span> : null}
              </div>
            </li>
          );
        })}
      </ol>
    </div>
  );
}
