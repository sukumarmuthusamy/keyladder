import { useInfiniteQuery } from '@tanstack/react-query';
import { ScrollText } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import { exportTraces, listTraces } from '@/api/endpoints';
import { useNameLookups } from '@/api/lookups';
import { useKeys, useProjects, useProviders } from '@/api/queries';
import type { TraceSummary } from '@/api/types';
import { ExportButton } from '@/components/shell/ExportButton';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { DataTable } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { formatMicroUsd } from '@/lib/domain';
import { formatDuration, formatShort } from '@/lib/format';
import styles from '../pages.module.css';
import { Confidence, TraceStatus } from './traceUi';
import ts from './traces.module.css';

interface Filters {
  status: string;
  project_id: string;
  key_id: string;
  provider: string;
  route_name: string;
  since: string;
  until: string;
}

const EMPTY: Filters = {
  status: '',
  project_id: '',
  key_id: '',
  provider: '',
  route_name: '',
  since: '',
  until: '',
};

export default function TracesPage() {
  const [draft, setDraft] = useState<Filters>(EMPTY);
  const [filters, setFilters] = useState<Filters>(EMPTY);
  const projects = useProjects();
  const keys = useKeys({ include_revoked: true });
  const providers = useProviders();
  const names = useNameLookups();

  const query = Object.fromEntries(
    Object.entries({
      ...filters,
      since: filters.since ? new Date(filters.since).toISOString() : '',
      until: filters.until ? new Date(filters.until).toISOString() : '',
    }).filter(([, v]) => v),
  );
  // The export supports the time range, status and project filters.
  const exportQuery = Object.fromEntries(
    Object.entries(query).filter(([k]) => ['since', 'until', 'status', 'project_id'].includes(k)),
  );
  const traces = useInfiniteQuery({
    queryKey: ['traces', 'list', query],
    queryFn: ({ pageParam, signal }) =>
      listTraces({ ...query, limit: 50, cursor: pageParam }, signal),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  const rows = traces.data?.pages.flatMap((p) => p.items);

  return (
    <>
      <PageHeader
        title="Traces"
        description="Every authenticated /v1 request with its routing decision, attempts and usage."
        actions={
          <ExportButton
            label="Export JSONL"
            fallbackName="keyladder-traces.jsonl"
            run={() => exportTraces(exportQuery)}
          />
        }
      />
      <p className={styles.small}>
        Export: one trace per line for the applied time range, status and project filters. Metadata
        only: never prompts, responses, captured content or secrets.
      </p>
      <div className={styles.stack}>
        <Panel>
          <form
            className={styles.toolbar}
            onSubmit={(e) => {
              e.preventDefault();
              setFilters(draft);
            }}
            aria-label="Filter traces"
          >
            <FormField label="Status">
              <Select
                value={draft.status}
                onChange={(e) => setDraft({ ...draft, status: e.target.value })}
                placeholder="Any"
                options={['success', 'error', 'rejected', 'partial', 'cancelled'].map((s) => ({
                  value: s,
                  label: s,
                }))}
              />
            </FormField>
            <FormField label="Project">
              <Select
                value={draft.project_id}
                onChange={(e) => setDraft({ ...draft, project_id: e.target.value })}
                placeholder="Any"
                options={(projects.data?.items ?? []).map((p) => ({ value: p.id, label: p.name }))}
              />
            </FormField>
            <FormField label="Key">
              <Select
                value={draft.key_id}
                onChange={(e) => setDraft({ ...draft, key_id: e.target.value })}
                placeholder="Any"
                options={(keys.data?.items ?? []).map((k) => ({ value: k.id, label: k.name }))}
              />
            </FormField>
            <FormField label="Provider">
              <Select
                value={draft.provider}
                onChange={(e) => setDraft({ ...draft, provider: e.target.value })}
                placeholder="Any"
                options={(providers.data?.items ?? []).map((p) => ({
                  value: p.slug,
                  label: p.display_name,
                }))}
              />
            </FormField>
            <FormField label="Route">
              <Input
                value={draft.route_name}
                onChange={(e) => setDraft({ ...draft, route_name: e.target.value })}
                mono
              />
            </FormField>
            <FormField label="Since">
              <Input
                type="datetime-local"
                value={draft.since}
                onChange={(e) => setDraft({ ...draft, since: e.target.value })}
              />
            </FormField>
            <FormField label="Until">
              <Input
                type="datetime-local"
                value={draft.until}
                onChange={(e) => setDraft({ ...draft, until: e.target.value })}
              />
            </FormField>
            <div className={styles.toolbarEnd}>
              <Button
                onClick={() => {
                  setDraft(EMPTY);
                  setFilters(EMPTY);
                }}
              >
                Reset
              </Button>
              <Button type="submit" variant="primary">
                Apply
              </Button>
            </div>
          </form>
        </Panel>
        <Panel padding="flush">
          <DataTable<TraceSummary>
            caption="Requests"
            hideCaption
            status={traces.isPending ? 'loading' : traces.isError ? 'error' : 'ready'}
            error={traces.error}
            onRetry={() => void traces.refetch()}
            rows={rows}
            getRowId={(r) => r.id}
            empty={
              <EmptyState
                compact
                level={2}
                icon={<ScrollText />}
                title="No requests match"
                description="Send a request with a virtual key, or widen the filters."
                action={<Link to="/playground">How to send a request</Link>}
              />
            }
            columns={[
              {
                id: 'time',
                header: 'Time',
                rowHeader: true,
                cell: (r) => (
                  <Link to={`/traces/${r.id}`} className={ts.nowrap}>
                    {formatShort(r.created_at)}
                    <span className="sr-only"> — trace {r.id}</span>
                  </Link>
                ),
              },
              { id: 'status', header: 'Status', cell: (r) => <TraceStatus status={r.status} /> },
              {
                id: 'route',
                header: 'Requested',
                cell: (r) => {
                  const detail = r.route_name
                    ? `route ${r.route_name}${r.strategy ? ` · ${r.strategy}` : ''}`
                    : (r.error_code ?? '');
                  return (
                    <span className={ts.idCell}>
                      <code title={r.requested_model ?? undefined}>{r.requested_model ?? '—'}</code>
                      {detail ? <span title={detail}>{detail}</span> : null}
                    </span>
                  );
                },
              },
              {
                id: 'served',
                header: 'Served by',
                cell: (r) => {
                  if (!r.provider_slug) return <span className={styles.muted}>—</span>;
                  // The model id first (it is what differs between rows), provider and credential below.
                  const model = names.model(r.model_id);
                  const via = `${r.provider_slug} · ${names.credential(r.credential_id)}`;
                  return (
                    <span className={ts.idCell}>
                      <span title={`${r.provider_slug}/${model}`}>{model}</span>
                      <span title={via}>{via}</span>
                    </span>
                  );
                },
              },
              {
                id: 'attempts',
                header: 'Attempts',
                align: 'end',
                cell: (r) =>
                  r.attempts_count > 1 ? (
                    <Badge tone="warning">{r.attempts_count} · fallback</Badge>
                  ) : (
                    r.attempts_count
                  ),
              },
              {
                id: 'tokens',
                header: 'Tokens in/out',
                align: 'end',
                hideWhenNarrow: true,
                cell: (r) => (
                  <span className={ts.nowrap}>
                    {r.input_tokens === null
                      ? '—'
                      : `${r.input_tokens} / ${r.output_tokens ?? '—'}`}
                  </span>
                ),
              },
              {
                id: 'cost',
                header: 'Cost',
                align: 'end',
                hideWhenCollapsed: true,
                cell: (r) => (
                  <span className={ts.cost}>
                    {formatMicroUsd(r.cost_micro)} <Confidence value={r.cost_confidence} />
                  </span>
                ),
              },
              {
                id: 'ms',
                header: 'Total',
                align: 'end',
                cell: (r) => (
                  <span className={ts.nowrap}>
                    {r.total_ms === null ? '—' : formatDuration(r.total_ms)}
                  </span>
                ),
              },
            ]}
          />
          {traces.hasNextPage ? (
            <div className={styles.pager}>
              <Button
                onClick={() => void traces.fetchNextPage()}
                pending={traces.isFetchingNextPage}
              >
                Load older requests
              </Button>
            </div>
          ) : null}
        </Panel>
      </div>
    </>
  );
}
