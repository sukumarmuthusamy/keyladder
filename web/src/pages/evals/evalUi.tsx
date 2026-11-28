import {
  CircleCheck,
  CircleDashed,
  CircleSlash,
  CircleX,
  FlaskConical,
  LoaderCircle,
  Ruler,
} from 'lucide-react';
import type { ReactNode } from 'react';
import type { EvalRunStatus } from '@/api/types';
import type { EvalGate } from '@/api/untyped';
import { Badge } from '@/components/ui/Badge';
import type { Tone } from '@/components/ui/Badge';
import { cx } from '@/lib/cx';
import styles from '../pages.module.css';
import e from './evals.module.css';
import { gateValueText, isOverhead } from './evalUtils';

const RUN: Record<EvalRunStatus, { tone: Tone; label: string; icon: ReactNode }> = {
  queued: { tone: 'info', label: 'Queued', icon: <CircleDashed /> },
  running: { tone: 'info', label: 'Running', icon: <LoaderCircle /> },
  passed: { tone: 'success', label: 'Passed', icon: <CircleCheck /> },
  failed: { tone: 'danger', label: 'Failed', icon: <CircleX /> },
  error: { tone: 'danger', label: 'Error', icon: <CircleX /> },
  cancelled: { tone: 'neutral', label: 'Cancelled', icon: <CircleSlash /> },
};

export function RunStatus({ status }: { status: EvalRunStatus }) {
  const s = RUN[status];
  return (
    <Badge tone={s.tone} icon={s.icon} dashed={status === 'queued'}>
      {s.label}
    </Badge>
  );
}

const VERDICT: Record<string, { tone: Tone; label: string; icon: ReactNode }> = {
  pass: { tone: 'success', label: 'pass', icon: <CircleCheck /> },
  fail: { tone: 'danger', label: 'fail', icon: <CircleX /> },
  error: { tone: 'danger', label: 'error', icon: <CircleX /> },
  skipped: { tone: 'neutral', label: 'skipped', icon: <CircleSlash /> },
};

export function Verdict({ value }: { value: string | null | undefined }) {
  if (!value) return <span className={styles.muted}>—</span>;
  const v = VERDICT[value] ?? { tone: 'neutral' as Tone, label: value, icon: null };
  return (
    <Badge tone={v.tone} icon={v.icon}>
      {v.label}
    </Badge>
  );
}

/** Shown on every Eval Lab screen: these numbers come from scripted mocks, not real providers. */
export function SyntheticNotice({ notice }: { notice?: string | undefined }) {
  return (
    <div
      className={cx(styles.callout, styles.calloutWarn, e.notice)}
      role="note"
      aria-label="Synthetic evaluation notice"
    >
      <FlaskConical size={18} aria-hidden="true" />
      <span>
        <strong>Synthetic: scripted mock upstreams, not real providers.</strong>{' '}
        {notice ??
          'The Eval Lab checks Keyladder’s routing, fallback, limits and protocol handling against scripted mock providers. It says nothing about model quality, and no real provider is called.'}
      </span>
    </div>
  );
}

const GATE_TONE: Record<EvalGate['status'], Tone> = {
  pass: 'success',
  fail: 'danger',
  recorded: 'info',
  not_measured: 'neutral',
};
const GATE_LABEL: Record<EvalGate['status'], string> = {
  pass: 'Pass',
  fail: 'Fail',
  recorded: 'Recorded',
  not_measured: 'Not measured',
};

/** One gate. `not_measured` shows its reason and never a 0% / 100% figure. */
export function GateCard({ gate }: { gate: EvalGate }) {
  const timing = isOverhead(gate.value);
  return (
    <article className={cx(e.gate, e[`gate_${gate.status}`])} aria-labelledby={`gate-${gate.key}`}>
      <header className={e.gateHead}>
        <h3 id={`gate-${gate.key}`} className={e.gateTitle}>
          {gate.key.replace(/_/g, ' ')}
        </h3>
        <Badge
          tone={GATE_TONE[gate.status]}
          dashed={gate.status === 'not_measured'}
          icon={timing ? <Ruler /> : undefined}
        >
          {GATE_LABEL[gate.status]}
        </Badge>
      </header>
      {gate.status === 'not_measured' ? (
        <p className={e.gateValueMuted}>{gate.reason ?? 'No data for this gate in this run.'}</p>
      ) : (
        <p className={e.gateValue}>{gateValueText(gate)}</p>
      )}
      {gate.status !== 'not_measured' &&
      gate.total !== undefined &&
      typeof gate.value === 'number' ? (
        <p className={styles.small}>
          {gate.passed ?? 0} of {gate.total} checks
        </p>
      ) : null}
      {gate.target ? <p className={styles.small}>Target: {gate.target}</p> : null}
      {gate.definition ? <p className={styles.small}>{gate.definition}</p> : null}
      {gate.failing?.length ? (
        <details className={e.failing}>
          <summary>{gate.failing.length} failing</summary>
          <ul>
            {gate.failing.map((f) => (
              <li key={f}>
                <code>{f}</code>
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </article>
  );
}
