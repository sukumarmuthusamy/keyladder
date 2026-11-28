import { GitCompare, Play, Trash2 } from 'lucide-react';
import { useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router';
import { isApiError } from '@/api/client';
import { deleteEvalRun, startEvalRun } from '@/api/endpoints';
import { isRunActive, qk, useApiMutation, useEvalRuns, useEvalScenarios } from '@/api/queries';
import type { EvalRun, EvalRunCreate } from '@/api/types';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { DataTable } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { IconButton } from '@/components/ui/IconButton';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { LoadingBlock } from '@/components/ui/Skeleton';
import { formatShort } from '@/lib/format';
import styles from '../pages.module.css';
import e from './evals.module.css';
import { RunProgress } from './RunProgress';
import { RunStatus, SyntheticNotice, Verdict } from './evalUi';
import { estimatedLoad, groupByCategory, selectionToIds } from './evalUtils';

const LOAD_CAP = 2000;

export default function EvalsPage() {
  const runs = useEvalRuns();
  const [compare, setCompare] = useState<string[]>([]);
  const [del, setDel] = useState<EvalRun | null>(null);
  const navigate = useNavigate();
  const active = runs.data?.items.find((r) => isRunActive(r.status));
  const remove = useApiMutation((r: EvalRun) => deleteEvalRun(r.id), {
    invalidate: [qk.evalsAll],
    success: 'Run deleted',
    errorToast: false,
  });

  return (
    <>
      <PageHeader
        title="Eval Lab"
        description="Run the versioned scenario suite against this gateway’s routing engine and compare runs."
      />
      <div className={styles.stack}>
        <SyntheticNotice />
        {active ? (
          <Panel
            title="Run in progress"
            description="Only one run at a time; it uses the server’s CPU while it runs."
          >
            <RunProgress run={active} />
            <p>
              <Link to={`/evals/runs/${active.id}`}>Open run details</Link>
            </p>
          </Panel>
        ) : null}
        <StartRun disabled={Boolean(active)} />
        <Panel
          title="Run history"
          description="Select two finished runs to compare them."
          actions={
            <Button
              size="sm"
              iconStart={<GitCompare size={14} />}
              disabled={compare.length !== 2}
              onClick={() =>
                void navigate(`/evals/compare?a=${compare[0] ?? ''}&b=${compare[1] ?? ''}`)
              }
            >
              Compare selected ({compare.length}/2)
            </Button>
          }
          padding="flush"
        >
          <DataTable<EvalRun>
            caption="Eval runs"
            hideCaption
            status={runs.isPending ? 'loading' : runs.isError ? 'error' : 'ready'}
            error={runs.error}
            onRetry={() => void runs.refetch()}
            rows={runs.data?.items}
            getRowId={(r) => r.id}
            empty={
              <EmptyState
                compact
                level={3}
                title="No runs yet"
                action={<p>Pick scenarios above and start a run.</p>}
              />
            }
            columns={[
              {
                id: 'cmp',
                header: <span className="sr-only">Compare</span>,
                headerText: 'Compare',
                width: '40px',
                cell: (r) =>
                  r.verdict ? (
                    <Checkbox
                      label={
                        <span className="sr-only">Select run {r.label || r.id} for comparison</span>
                      }
                      checked={compare.includes(r.id)}
                      disabled={!compare.includes(r.id) && compare.length >= 2}
                      onChange={(ev) =>
                        setCompare(
                          ev.target.checked
                            ? [...compare, r.id]
                            : compare.filter((x) => x !== r.id),
                        )
                      }
                    />
                  ) : null,
              },
              {
                id: 'run',
                header: 'Run',
                rowHeader: true,
                cell: (r) => (
                  <Link to={`/evals/runs/${r.id}`}>
                    {r.label || formatShort(r.created_at)}
                    <span className="sr-only"> — run {r.id}</span>
                  </Link>
                ),
              },
              { id: 'status', header: 'Status', cell: (r) => <RunStatus status={r.status} /> },
              { id: 'verdict', header: 'Verdict', cell: (r) => <Verdict value={r.verdict} /> },
              {
                id: 'scen',
                header: 'Scenarios pass / fail',
                align: 'end',
                cell: (r) =>
                  r.scenarios
                    ? `${r.scenarios.pass ?? 0} / ${(r.scenarios.fail ?? 0) + (r.scenarios.error ?? 0)}`
                    : `${r.progress.done} / ${r.progress.total}`,
              },
              {
                id: 'opts',
                header: 'Options',
                hideWhenCollapsed: true,
                cell: (r) => (
                  <span className={styles.chips}>
                    {r.include_slow ? <Badge>slow</Badge> : null}
                    {r.check_reproducibility ? <Badge>reproducibility</Badge> : null}
                    {r.compare_policy ? <Badge tone="violet">vs {r.compare_policy}</Badge> : null}
                  </span>
                ),
              },
              {
                id: 'when',
                header: 'Started',
                hideWhenCollapsed: true,
                cell: (r) => formatShort(r.created_at),
              },
              {
                id: 'del',
                header: <span className="sr-only">Delete</span>,
                headerText: 'Delete',
                align: 'end',
                cell: (r) =>
                  isRunActive(r.status) ? null : (
                    <IconButton
                      size="sm"
                      label={`Delete run ${r.label || r.id}`}
                      icon={<Trash2 />}
                      onClick={() => setDel(r)}
                    />
                  ),
              },
            ]}
          />
        </Panel>
      </div>
      <ConfirmDialog
        open={del !== null}
        onOpenChange={(o) => {
          if (!o) setDel(null);
        }}
        title="Delete this run?"
        description="Its stored report is deleted. The deletion is audited."
        confirmLabel="Delete run"
        destructive
        onConfirm={async () => {
          if (del) {
            await remove.mutateAsync(del);
            setCompare((c) => c.filter((x) => x !== del.id));
          }
        }}
      />
    </>
  );
}

function StartRun({ disabled }: { disabled: boolean }) {
  const scenarios = useEvalScenarios();
  const navigate = useNavigate();
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [includeSlow, setIncludeSlow] = useState(false);
  const [repro, setRepro] = useState(false);
  const [label, setLabel] = useState('');
  const items = useMemo(() => scenarios.data?.items ?? [], [scenarios.data]);
  const groups = useMemo(() => groupByCategory(items), [items]);
  const eligible = (id: string) => includeSlow || !items.find((s) => s.id === id)?.slow;
  const effective = new Set([...selected].filter(eligible));
  const passes = 1 + (repro ? 1 : 0);
  const load = estimatedLoad(items, effective, passes);
  const start = useApiMutation((b: EvalRunCreate) => startEvalRun(b), {
    invalidate: [qk.evalRuns],
    success: 'Run started',
    errorToast: false,
  });

  if (scenarios.isPending) return <LoadingBlock label="Loading scenarios" />;
  if (scenarios.isError)
    return (
      <ErrorState
        error={scenarios.error}
        title="Could not load scenarios"
        onRetry={() => void scenarios.refetch()}
      />
    );
  if (!scenarios.data.available) {
    return (
      <Panel>
        <EmptyState
          title="No scenario suite found"
          description="This installation has no evals/scenarios directory (for example a wheel install). Run Keyladder from a source checkout to use the Eval Lab."
          action={
            <p>
              The CLI equivalent is <code>keyladder eval run</code>.
            </p>
          }
        />
      </Panel>
    );
  }

  const toggle = (ids: string[], on: boolean) => {
    const next = new Set(selected);
    for (const id of ids) {
      if (on) next.add(id);
      else next.delete(id);
    }
    setSelected(next);
  };

  return (
    <Panel
      title="Start a run"
      description={`${items.length} scenarios in suite “${scenarios.data.suite}”. Pick whole categories or single scenarios.`}
      actions={
        <span className={styles.row}>
          <Button
            size="sm"
            onClick={() => setSelected(new Set(items.filter((s) => !s.slow).map((s) => s.id)))}
          >
            All fast
          </Button>
          <Button size="sm" variant="ghost" onClick={() => setSelected(new Set())}>
            Clear
          </Button>
        </span>
      }
    >
      <form
        className={styles.form}
        noValidate
        onSubmit={(ev) => {
          ev.preventDefault();
          start.mutate(
            {
              scenario_ids: selectionToIds(items, selected, includeSlow),
              include_slow: includeSlow,
              check_reproducibility: repro,
              label: label.trim(),
            },
            { onSuccess: (run) => void navigate(`/evals/runs/${run.id}`) },
          );
        }}
      >
        <div className={e.categories}>
          {groups.map(([cat, list]) => {
            const ids = list.filter((s) => includeSlow || !s.slow).map((s) => s.id);
            const chosen = ids.filter((id) => selected.has(id)).length;
            return (
              <fieldset key={cat} className={styles.fieldset}>
                <legend>
                  <Checkbox
                    label={`${cat} (${list.length})`}
                    checked={chosen > 0 && chosen === ids.length}
                    indeterminate={chosen > 0 && chosen < ids.length}
                    disabled={!ids.length}
                    onChange={(ev) => toggle(ids, ev.target.checked)}
                  />
                </legend>
                <ul className={e.scenarioList}>
                  {list.map((s) => (
                    <li key={s.id}>
                      <Checkbox
                        label={
                          <>
                            {s.title} {s.slow ? <Badge tone="warning">slow</Badge> : null}
                          </>
                        }
                        description={`${s.id} · ${s.requests} request${s.requests === 1 ? '' : 's'}`}
                        checked={selected.has(s.id) && eligible(s.id)}
                        disabled={s.slow && !includeSlow}
                        onChange={(ev) => toggle([s.id], ev.target.checked)}
                      />
                    </li>
                  ))}
                </ul>
              </fieldset>
            );
          })}
        </div>
        <div className={styles.formRow}>
          <Checkbox
            label="Include slow scenarios"
            description="Scenarios that wait for real timeouts or cooldowns."
            checked={includeSlow}
            onChange={(ev) => setIncludeSlow(ev.target.checked)}
          />
          <Checkbox
            label="Check reproducibility"
            description="Replays every scenario once more and compares route fingerprints (adds a pass)."
            checked={repro}
            onChange={(ev) => setRepro(ev.target.checked)}
          />
          <FormField label="Label" help="Optional; shown in history and comparisons.">
            <Input value={label} maxLength={200} onChange={(ev) => setLabel(ev.target.value)} />
          </FormField>
        </div>
        {start.error ? (
          <ErrorState
            error={start.error}
            title={
              isApiError(start.error) && start.error.status === 409
                ? 'Another run is already active'
                : 'The run was not started'
            }
            compact
          />
        ) : null}
        <div className={styles.between}>
          <p className={styles.muted} aria-live="polite">
            {effective.size} scenario{effective.size === 1 ? '' : 's'} selected · about {load}{' '}
            client requests
            {load > LOAD_CAP ? ` — over the ${LOAD_CAP} limit per run` : ''}
          </p>
          <Button
            type="submit"
            variant="primary"
            iconStart={<Play size={15} />}
            pending={start.isPending}
            disabled={disabled || effective.size === 0 || load > LOAD_CAP}
          >
            {disabled ? 'A run is active' : 'Start run'}
          </Button>
        </div>
      </form>
    </Panel>
  );
}
