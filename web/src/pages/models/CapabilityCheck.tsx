import { FlaskConical } from 'lucide-react';
import { useState } from 'react';
import { probeModel } from '@/api/endpoints';
import { qk, useApiMutation } from '@/api/queries';
import type { Model, PlannedProbe, ProbeOut, ProbeOutcome } from '@/api/types';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { DataTable } from '@/components/ui/DataTable';
import { ErrorState } from '@/components/ui/ErrorState';
import styles from '../pages.module.css';

const RESULT_TONE: Record<ProbeOutcome['result'], 'success' | 'danger' | 'warning' | 'neutral'> = {
  verified: 'success',
  unsupported: 'danger',
  inconclusive: 'warning',
  error: 'danger',
  not_run: 'neutral',
};

/**
 * "Check capabilities": the same probes as `keyladder live-check --probe`. First a dry run shows the
 * plan (no inference), then the owner confirms and the results are recorded on the model. Paid targets
 * are refused by the server.
 */
export function CapabilityCheck({ model }: { model: Model }) {
  const [vision, setVision] = useState(false);
  const [reprobe, setReprobe] = useState(false);
  const [plan, setPlan] = useState<ProbeOut | null>(null);
  const [result, setResult] = useState<ProbeOut | null>(null);
  const [confirming, setConfirming] = useState(false);
  const options = { include_vision: vision, reprobe };
  const dry = useApiMutation(() => probeModel(model.id, { ...options, dry_run: true }), {
    errorToast: false,
  });
  const run = useApiMutation(
    () => probeModel(model.id, { ...options, dry_run: false, consent: true }),
    { invalidate: [qk.modelsAll, qk.credentials], errorToast: false },
  );

  async function planCheck() {
    setResult(null);
    setPlan(await dry.mutateAsync(undefined));
  }

  return (
    <div className={styles.stack}>
      <p className={styles.muted}>
        Sends tiny real requests (chat, streaming, tools, JSON object, JSON schema; vision on
        request) through one credential and records what the model actually supports. Free models
        only: a paid target is refused. Planning first checks the credential with a model listing
        (no inference, no cost).
      </p>
      <div className={styles.row}>
        <Checkbox
          label="Include vision"
          checked={vision}
          onChange={(e) => {
            setVision(e.target.checked);
            setPlan(null);
          }}
        />
        <Checkbox
          label="Re-check verified results"
          checked={reprobe}
          onChange={(e) => {
            setReprobe(e.target.checked);
            setPlan(null);
          }}
        />
      </div>
      <div className={styles.row}>
        <Button
          iconStart={<FlaskConical size={15} />}
          pending={dry.isPending}
          pendingLabel="Planning…"
          onClick={() => void planCheck().catch(() => undefined)}
        >
          Check capabilities
        </Button>
      </div>
      {dry.error ? <ErrorState error={dry.error} title="Could not plan the check" compact /> : null}
      {plan && !result ? (
        <PlanView
          plan={plan}
          onRun={() => setConfirming(true)}
          pending={run.isPending}
          error={run.error}
        />
      ) : null}
      {result ? <Results result={result} /> : null}
      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title={`Run ${plan?.planned_calls ?? 0} capability check(s)?`}
        description={`Real requests to ${model.provider_slug} through ${plan?.credential ?? 'the credential'}. They count against that provider’s quota.`}
        consequences={[
          `About ${plan?.estimated_tokens.input ?? 0} input tokens, at most ${plan?.estimated_tokens.max_output ?? 0} output tokens in total`,
          'Results are recorded on the model as verified or unsupported (source: live_probe)',
          'No prompt or response is stored',
        ]}
        confirmLabel="Run checks"
        onConfirm={async () => {
          setResult(await run.mutateAsync(undefined));
        }}
      />
    </div>
  );
}

function PlanView({
  plan,
  onRun,
  pending,
  error,
}: {
  plan: ProbeOut;
  onRun: () => void;
  pending: boolean;
  error: unknown;
}) {
  const cred = plan.credentials[0];
  return (
    <div className={styles.stackSm} role="status">
      <p>
        Plan for <code>{plan.credential}</code>
        {cred ? ` (credential check: ${cred.status}, ${cred.detail})` : ''}.
      </p>
      {plan.warnings.map((w) => (
        <p key={w} className={`${styles.callout} ${styles.calloutWarn}`}>
          {w}
        </p>
      ))}
      <DataTable<PlannedProbe>
        caption="Planned checks"
        density="compact"
        rows={plan.plan}
        getRowId={(p) => p.probe}
        empty={<p className={styles.muted}>Nothing to check: see the reasons below.</p>}
        columns={[
          { id: 'probe', header: 'Check', rowHeader: true, cell: (p) => <code>{p.probe}</code> },
          {
            id: 'tokens',
            header: 'Tokens (est. in / max out)',
            align: 'end',
            cell: (p) => `${p.est_input_tokens} / ${p.max_output_tokens}`,
          },
          {
            id: 'paid',
            header: 'Billing',
            cell: (p) => (p.paid ? <Badge tone="danger">paid</Badge> : 'free'),
          },
        ]}
      />
      {plan.skipped.length ? (
        <ul className={styles.list} aria-label="Not checked">
          {plan.skipped.map((s) => (
            <li key={`${s.probe}-${s.reason}`} className={styles.listItem}>
              <code>{s.probe === '*' ? 'all' : s.probe}</code>
              <span className={styles.muted}>{s.reason}</span>
            </li>
          ))}
        </ul>
      ) : null}
      {error ? <ErrorState error={error} title="The checks did not run" compact /> : null}
      {plan.plan.length ? (
        <div className={styles.formActions}>
          <Button variant="primary" onClick={onRun} pending={pending} pendingLabel="Checking…">
            Run {plan.planned_calls} check(s)…
          </Button>
        </div>
      ) : null}
    </div>
  );
}

function Results({ result }: { result: ProbeOut }) {
  return (
    <div className={styles.stackSm} role="status">
      <p>
        {result.calls_made} request(s) sent through <code>{result.credential}</code>.
      </p>
      <DataTable<ProbeOutcome>
        caption="Capability check results"
        density="compact"
        rows={result.outcomes}
        getRowId={(o) => o.probe}
        empty={<p className={styles.muted}>No check ran.</p>}
        columns={[
          { id: 'probe', header: 'Check', rowHeader: true, cell: (o) => <code>{o.probe}</code> },
          {
            id: 'result',
            header: 'Result',
            cell: (o) => <Badge tone={RESULT_TONE[o.result]}>{o.result}</Badge>,
          },
          { id: 'detail', header: 'Detail', cell: (o) => o.detail },
          {
            id: 'latency',
            header: 'Latency',
            align: 'end',
            cell: (o) =>
              o.latency_ms === null || o.latency_ms === undefined ? '—' : `${o.latency_ms} ms`,
          },
          { id: 'written', header: 'Recorded', cell: (o) => (o.written ? 'yes' : 'no') },
        ]}
      />
    </div>
  );
}
