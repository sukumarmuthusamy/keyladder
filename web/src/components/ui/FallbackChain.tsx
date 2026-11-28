import {
  ArrowRight,
  CircleCheck,
  CircleDashed,
  CircleSlash,
  CircleX,
  CornerDownRight,
  Filter,
} from 'lucide-react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { formatDuration } from '@/lib/format';
import styles from './FallbackChain.module.css';

/**
 * - succeeded: served the request
 * - failed: attempted, failed, fell through to the next candidate
 * - rejected: filtered out before any attempt (reason chips say why)
 * - skipped: not reached (an earlier step succeeded, or attempt cap / deadline hit)
 * - pending: in flight / would be tried next (simulator)
 */
export type ChainStepStatus = 'succeeded' | 'failed' | 'rejected' | 'skipped' | 'pending';

export interface ChainReason {
  /** Stable reason code, e.g. "cooldown", "context_too_small". */
  code: string;
  /** Human text; defaults to the code. */
  label?: string;
}

export interface ChainStep {
  id: string;
  /** e.g. credential name */
  label: ReactNode;
  /** e.g. "gemini-2.5-flash · priority 2" */
  sublabel?: ReactNode;
  status: ChainStepStatus;
  reasons?: ChainReason[];
  durationMs?: number;
}

const STATUS: Record<ChainStepStatus, { label: string; icon: ReactNode }> = {
  succeeded: { label: 'Succeeded', icon: <CircleCheck /> },
  failed: { label: 'Failed, fell through', icon: <CircleX /> },
  rejected: { label: 'Rejected', icon: <Filter /> },
  skipped: { label: 'Not reached', icon: <CircleSlash /> },
  pending: { label: 'Pending', icon: <CircleDashed /> },
};

export interface FallbackChainProps {
  /** Accessible name, e.g. "Candidates for route auto". */
  label: string;
  steps: ChainStep[];
  orientation?: 'horizontal' | 'vertical';
  className?: string;
}

/** Ordered candidate list with per-step outcome and rejection reasons. Order = try order. */
export function FallbackChain({
  label,
  steps,
  orientation = 'vertical',
  className,
}: FallbackChainProps) {
  const Connector = orientation === 'horizontal' ? ArrowRight : CornerDownRight;
  const list = (
    <ol className={cx(styles.chain, styles[orientation])} aria-label={label}>
      {steps.map((s, i) => {
        const meta = STATUS[s.status];
        return (
          <li key={s.id} className={cx(styles.step, styles[s.status])}>
            {i > 0 ? <Connector className={styles.connector} size={14} aria-hidden="true" /> : null}
            <div className={styles.card}>
              <div className={styles.top}>
                <span className={styles.index} aria-hidden="true">
                  {i + 1}
                </span>
                <span className={styles.status}>
                  <span className={styles.statusIcon} aria-hidden="true">
                    {meta.icon}
                  </span>
                  {meta.label}
                </span>
                {s.durationMs !== undefined ? (
                  <span className={styles.duration}>{formatDuration(s.durationMs)}</span>
                ) : null}
              </div>
              <div className={styles.label}>
                <span className="sr-only">Step {i + 1}: </span>
                {s.label}
              </div>
              {s.sublabel ? <div className={styles.sublabel}>{s.sublabel}</div> : null}
              {s.reasons && s.reasons.length > 0 ? (
                <ul className={styles.reasons} aria-label="Reasons">
                  {s.reasons.map((r) => (
                    <li key={r.code} className={styles.reason} title={r.code}>
                      {r.label ?? r.code}
                    </li>
                  ))}
                </ul>
              ) : null}
            </div>
          </li>
        );
      })}
    </ol>
  );
  if (orientation === 'horizontal') {
    return (
      <div
        className={cx(styles.scroller, className)}
        // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- horizontally scrollable region must be keyboard-scrollable
        tabIndex={0}
        role="group"
        aria-label={`${label} (scrollable)`}
      >
        {list}
      </div>
    );
  }
  return <div className={className}>{list}</div>;
}
