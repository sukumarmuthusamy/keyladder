import { useQuery } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router';
import { compareEvalRuns } from '@/api/endpoints';
import type { EvalCompare } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { DataTable } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { Panel } from '@/components/ui/Panel';
import { QueryView } from '@/components/ui/QueryView';
import styles from '../pages.module.css';
import { SyntheticNotice, Verdict } from './evalUi';

export default function EvalComparePage() {
  const [params] = useSearchParams();
  const a = params.get('a') ?? '';
  const b = params.get('b') ?? '';
  const cmp = useQuery({
    queryKey: ['evals', 'compare', a, b],
    queryFn: ({ signal }) => compareEvalRuns(a, b, signal),
    enabled: Boolean(a && b),
  });
  return (
    <>
      <PageHeader
        title="Compare eval runs"
        description="What changed between two runs: verdicts, failed checks and routes."
        actions={<Link to="/evals">All runs</Link>}
      />
      <div className={styles.stack}>
        <SyntheticNotice />
        {!a || !b ? (
          <Panel>
            <EmptyState
              title="Pick two runs"
              action={<Link to="/evals">Select two finished runs in the history</Link>}
            />
          </Panel>
        ) : (
          <QueryView
            query={cmp}
            loadingLabel="Comparing runs"
            errorTitle="Could not compare these runs"
          >
            {(c: EvalCompare) => {
              const changed = c.scenarios.filter(
                (s) =>
                  s.a.verdict !== s.b.verdict ||
                  (s.changed_checks?.length ?? 0) > 0 ||
                  s.same_route === false,
              );
              return (
                <>
                  <Panel title="Verdict">
                    <p className={styles.row}>
                      <strong>A</strong> {c.a.label} <Verdict value={c.a.verdict} /> ·{' '}
                      <strong>B</strong> {c.b.label} <Verdict value={c.b.verdict} />
                    </p>
                    <p>{c.verdict}</p>
                  </Panel>
                  <Panel title="Metrics" padding="flush">
                    <DataTable
                      caption="Metrics"
                      hideCaption
                      rows={c.metrics}
                      getRowId={(m) => m.label}
                      empty={null}
                      columns={[
                        { id: 'label', header: 'Metric', rowHeader: true, cell: (m) => m.label },
                        {
                          id: 'a',
                          header: `A: ${c.a.label ?? ''}`,
                          headerText: 'A',
                          align: 'end',
                          cell: (m) => String(m.a ?? '—'),
                        },
                        {
                          id: 'b',
                          header: `B: ${c.b.label ?? ''}`,
                          headerText: 'B',
                          align: 'end',
                          cell: (m) => String(m.b ?? '—'),
                        },
                      ]}
                    />
                  </Panel>
                  <Panel
                    title={`Scenarios that differ (${changed.length} of ${c.scenarios.length})`}
                    padding="flush"
                  >
                    <DataTable
                      caption="Differing scenarios"
                      hideCaption
                      rows={changed}
                      getRowId={(s) => s.id}
                      empty={
                        <EmptyState
                          compact
                          level={3}
                          title="No scenario differs"
                          action={<span>Both runs behaved the same.</span>}
                        />
                      }
                      columns={[
                        {
                          id: 'id',
                          header: 'Scenario',
                          rowHeader: true,
                          cell: (s) => <code>{s.id}</code>,
                        },
                        { id: 'a', header: 'A', cell: (s) => <Verdict value={s.a.verdict} /> },
                        { id: 'b', header: 'B', cell: (s) => <Verdict value={s.b.verdict} /> },
                        {
                          id: 'checks',
                          header: 'Changed checks',
                          cell: (s) => (
                            <span className={styles.chips}>
                              {(s.changed_checks ?? []).map((x) => (
                                <span key={x} className={styles.chip}>
                                  {x}
                                </span>
                              ))}
                            </span>
                          ),
                        },
                        {
                          id: 'route',
                          header: 'Route',
                          cell: (s) =>
                            s.same_route === false ? (
                              <Badge tone="warning">route changed</Badge>
                            ) : (
                              'same'
                            ),
                        },
                      ]}
                    />
                  </Panel>
                </>
              );
            }}
          </QueryView>
        )}
      </div>
    </>
  );
}
