import { ChevronRight, Download } from 'lucide-react';
import { useState } from 'react';
import { Link, useParams } from 'react-router';
import { downloadEvalReport } from '@/api/endpoints';
import { isRunActive, useEvalRun } from '@/api/queries';
import type { EvalReport, EvalScenarioResult } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { CopyButton } from '@/components/ui/CopyButton';
import { DataTable } from '@/components/ui/DataTable';
import { ErrorState } from '@/components/ui/ErrorState';
import { KeyValue } from '@/components/ui/KeyValue';
import { Panel } from '@/components/ui/Panel';
import { QueryView } from '@/components/ui/QueryView';
import { saveBlob } from '@/lib/download';
import { formatDuration, formatShort } from '@/lib/format';
import styles from '../pages.module.css';
import e from './evals.module.css';
import { RunProgress } from './RunProgress';
import { GateCard, RunStatus, SyntheticNotice, Verdict } from './evalUi';
import { formatJson, isOverhead } from './evalUtils';

export default function EvalRunPage() {
  const { id = '' } = useParams();
  const run = useEvalRun(id);
  return (
    <>
      <PageHeader
        title="Eval run"
        description={
          <span className={styles.row}>
            <code>{id}</code> <CopyButton value={id} what="run id" />
          </span>
        }
        actions={<Link to="/evals">All runs</Link>}
      />
      <QueryView query={run} loadingLabel="Loading run" errorTitle="Could not load this run">
        {(r) => {
          const report = (r.report ?? null) as EvalReport | null;
          const gates = report?.gates ?? (r.gates as unknown as EvalReport['gates']) ?? [];
          const verdictGates = gates.filter((g) => !isOverhead(g.value));
          const timingGates = gates.filter((g) => isOverhead(g.value));
          return (
            <div className={styles.stack}>
              <SyntheticNotice notice={report?.notice} />
              <Panel title={r.label || 'Summary'}>
                <div className={styles.stackSm}>
                  {isRunActive(r.status) ? <RunProgress run={r} /> : null}
                  <KeyValue
                    items={[
                      { label: 'Status', value: <RunStatus status={r.status} /> },
                      { label: 'Verdict', value: <Verdict value={r.verdict} /> },
                      {
                        label: 'Scenarios',
                        value: r.scenarios
                          ? `${r.scenarios.pass ?? 0} pass · ${r.scenarios.fail ?? 0} fail · ${r.scenarios.error ?? 0} error · ${r.scenarios.skipped ?? 0} skipped`
                          : `${r.progress.done} of ${r.progress.total} done`,
                      },
                      {
                        label: 'Checks',
                        value: r.checks
                          ? `${(r.checks.total ?? 0) - (r.checks.failed ?? 0)} of ${r.checks.total ?? 0} passed`
                          : '—',
                      },
                      {
                        label: 'Selection',
                        value: <Selection ids={r.scenario_ids} runId={r.id} />,
                      },
                      {
                        label: 'Options',
                        value: [
                          r.include_slow ? 'slow included' : 'fast only',
                          r.check_reproducibility ? 'reproducibility check' : null,
                          r.compare_policy ? `compared with ${r.compare_policy}` : null,
                        ]
                          .filter(Boolean)
                          .join(' · '),
                      },
                      { label: 'Started', value: formatShort(r.created_at) },
                      { label: 'Finished', value: formatShort(r.finished_at) },
                      ...(r.config_hash
                        ? [{ label: 'Config hash', value: r.config_hash, mono: true }]
                        : []),
                      ...(r.error ? [{ label: 'Error', value: r.error }] : []),
                    ]}
                  />
                  {report ? <Downloads runId={r.id} /> : null}
                </div>
              </Panel>

              {verdictGates.length ? (
                <Panel
                  title="Gates"
                  description="Each gate is a release criterion. “Not measured” means this run had no data for it — not a pass."
                >
                  <div className={e.gates}>
                    {verdictGates.map((g) => (
                      <GateCard key={g.key} gate={g} />
                    ))}
                  </div>
                </Panel>
              ) : null}

              {timingGates.length || report?.timing_label ? (
                <Panel
                  title="Timing"
                  description={
                    report?.timing_label ?? 'Gateway overhead; recorded, never part of the verdict.'
                  }
                >
                  <div className={e.gates}>
                    {timingGates.map((g) => (
                      <GateCard key={g.key} gate={g} />
                    ))}
                  </div>
                  {report?.suite?.duration_ms !== undefined ? (
                    <p className={styles.small}>
                      Suite duration {formatDuration(report.suite.duration_ms)}
                    </p>
                  ) : null}
                </Panel>
              ) : null}

              {report?.reproducibility?.measured ? (
                <Panel title="Reproducibility">
                  <p>
                    {report.reproducibility.identical} of {report.reproducibility.compared}{' '}
                    scenarios produced identical routes on replay.
                  </p>
                </Panel>
              ) : null}

              {report?.scenarios?.length ? <ScenarioResults results={report.scenarios} /> : null}
            </div>
          );
        }}
      </QueryView>
    </>
  );
}

function Downloads({ runId }: { runId: string }) {
  const [pending, setPending] = useState<string | null>(null);
  const [error, setError] = useState<unknown>(null);
  async function get(format: 'json' | 'md' | 'html') {
    setPending(format);
    setError(null);
    try {
      const { blob, filename } = await downloadEvalReport(runId, format);
      saveBlob(blob, filename ?? `keyladder-eval-${runId}.${format}`);
    } catch (err) {
      setError(err);
    } finally {
      setPending(null);
    }
  }
  return (
    <div className={styles.stackSm}>
      <div className={styles.row} role="group" aria-label="Download report">
        {(['json', 'md', 'html'] as const).map((f) => (
          <Button
            key={f}
            size="sm"
            iconStart={<Download size={14} />}
            pending={pending === f}
            onClick={() => void get(f)}
          >
            Report .{f}
          </Button>
        ))}
      </div>
      <p className={styles.small}>
        Reports are saved as files; the HTML report is never displayed inside the dashboard.
      </p>
      {error ? <ErrorState error={error} title="Download failed" compact /> : null}
    </div>
  );
}

function ScenarioResults({ results }: { results: EvalScenarioResult[] }) {
  const [open, setOpen] = useState<Set<string>>(
    () => new Set(results.filter((r) => r.verdict !== 'pass').map((r) => r.id)),
  );
  return (
    <Panel
      title="Scenarios"
      description="Expand a scenario to see every check: expected, actual and why it failed."
      padding="flush"
    >
      <ul className={e.scenarios}>
        {results.map((s) => {
          const isOpen = open.has(s.id);
          const panelId = `scn-${s.id.replace(/[^a-z0-9-]/gi, '-')}`;
          return (
            <li key={s.id} className={e.scenario}>
              <button
                type="button"
                className={e.scenarioHead}
                aria-expanded={isOpen}
                aria-controls={panelId}
                onClick={() => {
                  const next = new Set(open);
                  if (isOpen) next.delete(s.id);
                  else next.add(s.id);
                  setOpen(next);
                }}
              >
                <Verdict value={s.verdict} />
                <span className={styles.nameCell}>
                  <span>{s.title ?? s.id}</span>
                  <span>
                    {s.id} · {s.category}
                    {s.slow ? ' · slow' : ''}
                  </span>
                </span>
                <span className={e.scenarioMeta}>
                  {(s.checks_total ?? 0) - (s.checks_failed ?? 0)}/{s.checks_total ?? 0} checks
                  {s.timing?.duration_ms !== undefined
                    ? ` · ${formatDuration(s.timing.duration_ms)}`
                    : ''}
                </span>
              </button>
              {isOpen ? (
                <div id={panelId} className={e.scenarioBody}>
                  {s.error ? (
                    <p className={`${styles.callout} ${styles.calloutDanger}`}>{s.error}</p>
                  ) : null}
                  <DataTable
                    caption={`Checks for ${s.id}`}
                    hideCaption
                    rows={s.checks ?? []}
                    getRowId={(c) => c.id}
                    empty={<p className={styles.muted}>No checks recorded.</p>}
                    columns={[
                      {
                        id: 'ok',
                        header: 'Result',
                        width: '90px',
                        cell: (c) => <Verdict value={c.passed ? 'pass' : 'fail'} />,
                      },
                      {
                        id: 'id',
                        header: 'Check',
                        rowHeader: true,
                        cell: (c) => (
                          <span className={styles.nameCell}>
                            <code>{c.id}</code>
                            {c.gate ? <span>gate: {c.gate}</span> : null}
                          </span>
                        ),
                      },
                      {
                        id: 'exp',
                        header: 'Expected',
                        cell: (c) => <pre className={e.value}>{formatJson(c.expected)}</pre>,
                      },
                      {
                        id: 'act',
                        header: 'Actual',
                        cell: (c) => <pre className={e.value}>{formatJson(c.actual)}</pre>,
                      },
                      { id: 'why', header: 'Reason', cell: (c) => c.reason ?? '' },
                    ]}
                  />
                  {s.notes?.length ? (
                    <ul className={styles.small}>
                      {s.notes.map((n) => (
                        <li key={n}>{n}</li>
                      ))}
                    </ul>
                  ) : null}
                  {s.route_fingerprint ? (
                    <p className={styles.small}>
                      Route fingerprint <Badge>{s.route_fingerprint}</Badge>
                    </p>
                  ) : null}
                </div>
              ) : null}
            </li>
          );
        })}
      </ul>
    </Panel>
  );
}

/** Up to this many selected scenarios are listed inline; more collapse to "N scenarios". */
const INLINE_SELECTION = 3;

/** The run's scenario selection: a count with a disclosure instead of a wall of ids. */
function Selection({ ids, runId }: { ids: string[]; runId: string }) {
  const [open, setOpen] = useState(false);
  if (!ids.length) return <>all scenarios</>;
  if (ids.length <= INLINE_SELECTION) return <span className={styles.mono}>{ids.join(', ')}</span>;
  const listId = `selection-${runId}`;
  return (
    <div className={e.selection}>
      <button
        type="button"
        className={e.disclosure}
        aria-expanded={open}
        aria-controls={listId}
        onClick={() => setOpen(!open)}
      >
        <ChevronRight size={14} aria-hidden="true" className={e.chevron} />
        {ids.length} scenarios
      </button>
      {open ? (
        <ul id={listId} className={e.selectionList} aria-label="Selected scenarios">
          {ids.map((id) => (
            <li key={id}>
              <code>{id}</code>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}
