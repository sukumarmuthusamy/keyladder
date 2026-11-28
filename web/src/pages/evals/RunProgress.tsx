import { CircleStop } from 'lucide-react';
import { cancelEvalRun } from '@/api/endpoints';
import { isRunActive, qk, useApiMutation } from '@/api/queries';
import type { EvalRun } from '@/api/types';
import type { EvalProgressResult } from '@/api/untyped';
import { Button } from '@/components/ui/Button';
import styles from '../pages.module.css';
import e from './evals.module.css';
import { RunStatus, Verdict } from './evalUi';

/** Live progress of a queued/running run (the caller polls), with cancel. */
export function RunProgress({ run }: { run: EvalRun }) {
  const { done, total, passes } = run.progress;
  const results = run.progress.results as unknown as EvalProgressResult[];
  const pct = total ? Math.round((done / total) * 100) : 0;
  const cancel = useApiMutation(() => cancelEvalRun(run.id), {
    invalidate: [qk.evalsAll],
    success: 'Cancelling: no further scenarios will start',
  });
  const active = isRunActive(run.status);
  const replaying = active && total > 0 && done >= total && passes > 1;
  return (
    <div className={styles.stackSm}>
      <div className={styles.between}>
        <span className={styles.row}>
          <RunStatus status={run.status} />
          <span className={styles.muted}>
            {done} of {total} scenarios{passes > 1 ? ` · ${passes} passes` : ''}
            {replaying ? ' · replay/variant pass running' : ''}
          </span>
        </span>
        {active ? (
          <Button
            size="sm"
            iconStart={<CircleStop size={14} />}
            pending={cancel.isPending}
            onClick={() => cancel.mutate(undefined)}
          >
            Cancel run
          </Button>
        ) : null}
      </div>
      <div
        className={e.progress}
        role="progressbar"
        aria-label="Scenarios completed"
        aria-valuemin={0}
        aria-valuemax={total}
        aria-valuenow={done}
        aria-valuetext={`${done} of ${total} scenarios`}
      >
        <span className={e.progressBar} style={{ width: `${pct}%` }} />
      </div>
      {results.length ? (
        <ul className={styles.chips} aria-label="Finished scenarios">
          {results.map((r) => (
            <li key={r.id} className={e.resultChip}>
              <Verdict value={r.verdict} /> <code>{r.id}</code>
            </li>
          ))}
        </ul>
      ) : null}
      {run.error ? <p className={styles.small}>Error: {run.error}</p> : null}
    </div>
  );
}
