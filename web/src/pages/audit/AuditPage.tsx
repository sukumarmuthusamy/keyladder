import { useInfiniteQuery } from '@tanstack/react-query';
import { FileClock } from 'lucide-react';
import { useState } from 'react';
import { exportAudit, listAudit } from '@/api/endpoints';
import type { AuditEvent } from '@/api/types';
import { ExportButton } from '@/components/shell/ExportButton';
import { PageHeader } from '@/components/shell/PageHeader';
import { Button } from '@/components/ui/Button';
import { DataTable } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { formatShort } from '@/lib/format';
import styles from '../pages.module.css';

const RESOURCES = [
  'credential',
  'provider',
  'pool',
  'model',
  'route',
  'project',
  'virtual_key',
  'limit',
  'settings',
  'owner',
  'session',
  'config',
  'ledger',
];
const EMPTY = { action: '', resource_type: '', actor: '', since: '', until: '' };

function Details({ e }: { e: AuditEvent }) {
  const keys = Object.keys(e.details);
  if (!keys.length) return <span className={styles.muted}>—</span>;
  return (
    <details>
      <summary>
        {keys.slice(0, 3).join(', ')}
        {keys.length > 3 ? '…' : ''}
      </summary>
      <pre className={styles.pre}>{JSON.stringify(e.details, null, 2)}</pre>
    </details>
  );
}

export default function AuditPage() {
  const [draft, setDraft] = useState(EMPTY);
  const [filters, setFilters] = useState(EMPTY);
  const q = Object.fromEntries(
    Object.entries({
      ...filters,
      since: filters.since ? new Date(filters.since).toISOString() : '',
      until: filters.until ? new Date(filters.until).toISOString() : '',
    }).filter(([, v]) => v),
  );
  // The export supports the time range and the action filter.
  const exportQuery = Object.fromEntries(
    Object.entries(q).filter(([k]) => ['since', 'until', 'action'].includes(k)),
  );
  const audit = useInfiniteQuery({
    queryKey: ['audit', 'list', q],
    queryFn: ({ pageParam, signal }) => listAudit({ ...q, limit: 50, cursor: pageParam }, signal),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
  });
  return (
    <>
      <PageHeader
        title="Audit"
        description="Every change to the gateway: who, what, when, from which request. IP addresses are stored only as keyed hashes."
        actions={
          <ExportButton
            label="Export JSONL"
            fallbackName="keyladder-audit.jsonl"
            run={() => exportAudit(exportQuery)}
          />
        }
      />
      <p className={styles.small}>
        Export: one event per line for the applied time range and action filter. Audit details never
        contain secrets.
      </p>
      <div className={styles.stack}>
        <Panel>
          <form
            className={styles.toolbar}
            aria-label="Filter audit events"
            onSubmit={(e) => {
              e.preventDefault();
              setFilters(draft);
            }}
          >
            <FormField label="Action" help="e.g. credential.reorder">
              <Input
                value={draft.action}
                onChange={(e) => setDraft({ ...draft, action: e.target.value })}
                mono
              />
            </FormField>
            <FormField label="Resource">
              <Select
                value={draft.resource_type}
                onChange={(e) => setDraft({ ...draft, resource_type: e.target.value })}
                placeholder="Any"
                options={RESOURCES.map((r) => ({ value: r, label: r }))}
              />
            </FormField>
            <FormField label="Actor" help="e.g. owner:ada, system, cli">
              <Input
                value={draft.actor}
                onChange={(e) => setDraft({ ...draft, actor: e.target.value })}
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
          <DataTable<AuditEvent>
            caption="Audit events"
            hideCaption
            status={audit.isPending ? 'loading' : audit.isError ? 'error' : 'ready'}
            error={audit.error}
            onRetry={() => void audit.refetch()}
            rows={audit.data?.pages.flatMap((p) => p.items)}
            getRowId={(e) => e.id}
            empty={
              <EmptyState
                compact
                level={2}
                icon={<FileClock />}
                title="No events match"
                action={<p>Widen the filters.</p>}
              />
            }
            columns={[
              { id: 'ts', header: 'Time', rowHeader: true, cell: (e) => formatShort(e.ts) },
              { id: 'actor', header: 'Actor', cell: (e) => <code>{e.actor}</code> },
              { id: 'action', header: 'Action', cell: (e) => <code>{e.action}</code> },
              {
                id: 'res',
                header: 'Resource',
                cell: (e) =>
                  `${e.resource_type}${e.resource_id ? ` · ${e.resource_id.slice(-8)}` : ''}`,
              },
              {
                id: 'details',
                header: 'Details',
                hideWhenCollapsed: true,
                cell: (e) => <Details e={e} />,
              },
            ]}
          />
          {audit.hasNextPage ? (
            <div className={styles.pager}>
              <Button onClick={() => void audit.fetchNextPage()} pending={audit.isFetchingNextPage}>
                Load older events
              </Button>
            </div>
          ) : null}
        </Panel>
      </div>
    </>
  );
}
