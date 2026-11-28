import { CircleHelp } from 'lucide-react';
import { useMemo, useState } from 'react';
import { Link } from 'react-router';
import { reconcileLedger, resolveLedgerEntry } from '@/api/endpoints';
import { useNameLookups } from '@/api/lookups';
import { qk, useApiMutation, usePools, useProviders, useUncertain, useUsage } from '@/api/queries';
import type { LedgerEntry, ResolveIn, UsageGroup } from '@/api/types';
import type { StateAmounts } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { DataTable } from '@/components/ui/DataTable';
import { Dialog } from '@/components/ui/Dialog';
import { EmptyState } from '@/components/ui/EmptyState';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { formatMicroUsd } from '@/lib/domain';
import { formatShort } from '@/lib/format';
import styles from '../pages.module.css';

const GROUPS = [
  { value: '', label: 'Everything' },
  { value: 'project', label: 'Project' },
  { value: 'key', label: 'Key' },
  { value: 'provider', label: 'Provider' },
  { value: 'credential', label: 'Credential' },
  { value: 'pool', label: 'Pool' },
  { value: 'model', label: 'Model' },
];
const WINDOWS = [
  { value: 'today', label: 'Today' },
  { value: '24h', label: 'Last 24 hours' },
  { value: '7d', label: 'Last 7 days' },
  { value: 'month', label: 'This month' },
  { value: 'all', label: 'All time' },
];

function sinceFor(w: string): string | undefined {
  const d = new Date();
  if (w === 'today') d.setHours(0, 0, 0, 0);
  else if (w === '24h') d.setTime(d.getTime() - 86_400_000);
  else if (w === '7d') d.setTime(d.getTime() - 7 * 86_400_000);
  else if (w === 'month') {
    d.setDate(1);
    d.setHours(0, 0, 0, 0);
  } else return undefined;
  return d.toISOString();
}

const amounts = (g: UsageGroup, state: string): StateAmounts =>
  (g.by_state as Record<string, StateAmounts | undefined>)[state] ?? {};

export default function UsagePage() {
  const [groupBy, setGroupBy] = useState('');
  const [win, setWin] = useState('today');
  const since = useMemo(() => sinceFor(win), [win]);
  const query = { ...(groupBy ? { group_by: groupBy } : {}), ...(since ? { since } : {}) };
  const usage = useUsage(query);
  const names = useNameLookups();
  const pools = usePools();
  const providers = useProviders();
  const label = (key: string | null): string => {
    if (key === null) return groupBy ? '(none)' : 'All traffic';
    switch (groupBy) {
      case 'project':
        return names.project(key);
      case 'key':
        return names.key(key);
      case 'credential':
        return names.credential(key);
      case 'model':
        return names.model(key);
      case 'pool':
        return pools.data?.items.find((p) => p.id === key)?.name ?? key;
      case 'provider':
        return providers.data?.items.find((p) => p.slug === key)?.display_name ?? key;
      default:
        return key;
    }
  };

  return (
    <>
      <PageHeader
        title="Usage"
        description="The ledger, kept honest: settled (provider-reported or estimated after the fact), reserved (in flight) and uncertain (may have been billed) are never added together silently."
      />
      <div className={styles.stack}>
        <Panel>
          <div className={styles.toolbar}>
            <FormField label="Group by">
              <Select
                value={groupBy}
                onChange={(e) => setGroupBy(e.target.value)}
                options={GROUPS}
              />
            </FormField>
            <FormField label="Window">
              <Select value={win} onChange={(e) => setWin(e.target.value)} options={WINDOWS} />
            </FormField>
          </div>
        </Panel>
        <Panel padding="flush">
          <DataTable<UsageGroup>
            caption="Usage by state"
            hideCaption
            status={usage.isPending ? 'loading' : usage.isError ? 'error' : 'ready'}
            error={usage.error}
            onRetry={() => void usage.refetch()}
            rows={usage.data?.groups}
            getRowId={(g) => g.key ?? '∅'}
            empty={
              <EmptyState
                compact
                level={2}
                title="No usage in this window"
                action={<Link to="/traces">See traces</Link>}
              />
            }
            columns={[
              {
                id: 'group',
                header: GROUPS.find((g) => g.value === groupBy)?.label ?? 'Group',
                rowHeader: true,
                cell: (g) => label(g.key),
                sortValue: (g) => label(g.key),
              },
              {
                id: 'req',
                header: 'Requests settled',
                align: 'end',
                sortValue: (g) => amounts(g, 'settled').requests ?? 0,
                cell: (g) => amounts(g, 'settled').requests ?? 0,
              },
              {
                id: 'tok',
                header: 'Tokens in / out (settled)',
                align: 'end',
                cell: (g) =>
                  `${amounts(g, 'settled').input_tokens ?? 0} / ${amounts(g, 'settled').output_tokens ?? 0}`,
              },
              {
                id: 'cost',
                header: 'Cost settled',
                align: 'end',
                cell: (g) => formatMicroUsd(amounts(g, 'settled').cost_micro ?? 0),
              },
              {
                id: 'reserved',
                header: 'In flight (reserved)',
                align: 'end',
                cell: (g) => {
                  const a = amounts(g, 'reserved');
                  return a.requests ? (
                    <Badge tone="info">
                      {a.requests} req · ≤ {formatMicroUsd(a.cost_micro ?? 0)}
                    </Badge>
                  ) : (
                    '0'
                  );
                },
              },
              {
                id: 'uncertain',
                header: 'Uncertain',
                align: 'end',
                cell: (g) => {
                  const a = amounts(g, 'uncertain');
                  return a.requests ? (
                    <Badge tone="warning" icon={<CircleHelp />}>
                      {a.requests} req · ≤ {formatMicroUsd(a.cost_micro ?? 0)}
                    </Badge>
                  ) : (
                    '0'
                  );
                },
              },
              {
                id: 'released',
                header: 'Released',
                align: 'end',
                hideWhenCollapsed: true,
                cell: (g) => amounts(g, 'released').requests ?? 0,
              },
            ]}
          />
        </Panel>
        <UncertainRows />
      </div>
    </>
  );
}

function UncertainRows() {
  const rows = useUncertain();
  const names = useNameLookups();
  const [resolve, setResolve] = useState<LedgerEntry | null>(null);
  const reconcile = useApiMutation(() => reconcileLedger(), {
    invalidate: [qk.uncertain, qk.usageAll, qk.limitStatus],
    success: (r) =>
      `Reconciler ran: ${
        Object.entries(r)
          .map(([k, v]) => `${k} ${v}`)
          .join(', ') || 'nothing to do'
      }`,
  });
  return (
    <Panel
      title="Uncertain ledger rows"
      description="Attempts the provider may have processed and billed (timeouts, disconnects). They count toward limits until you settle or release them using the provider’s own usage page."
      actions={
        <Button size="sm" pending={reconcile.isPending} onClick={() => reconcile.mutate(undefined)}>
          Run reconciler now
        </Button>
      }
      padding="flush"
    >
      <DataTable<LedgerEntry>
        caption="Uncertain rows"
        hideCaption
        status={rows.isPending ? 'loading' : rows.isError ? 'error' : 'ready'}
        error={rows.error}
        onRetry={() => void rows.refetch()}
        rows={rows.data}
        getRowId={(e) => e.id}
        empty={
          <EmptyState
            compact
            level={3}
            title="No uncertain rows"
            description="Every attempt has a known outcome."
            action={<span>Nothing to resolve.</span>}
          />
        }
        columns={[
          {
            id: 'when',
            header: 'Created',
            rowHeader: true,
            cell: (e) => formatShort(e.created_at),
          },
          {
            id: 'req',
            header: 'Request',
            cell: (e) =>
              e.request_id ? (
                <Link to={`/traces/${e.request_id}`}>{e.request_id.slice(-10)}</Link>
              ) : (
                '—'
              ),
          },
          {
            id: 'cred',
            header: 'Credential',
            cell: (e) => `${e.provider_slug ?? '?'} · ${names.credential(e.credential_id)}`,
          },
          {
            id: 'amount',
            header: 'Counted (reserved)',
            align: 'end',
            cell: (e) =>
              `${e.reserved_requests} req · ${e.reserved_input_tokens}/${e.reserved_output_tokens} tok · ${formatMicroUsd(e.reserved_cost_micro)}`,
          },
          {
            id: 'actions',
            header: <span className="sr-only">Actions</span>,
            headerText: 'Actions',
            align: 'end',
            cell: (e) => (
              <Button size="sm" onClick={() => setResolve(e)}>
                Resolve…
              </Button>
            ),
          },
        ]}
      />
      <ResolveDialog entry={resolve} onClose={() => setResolve(null)} />
    </Panel>
  );
}

function ResolveDialog({ entry, onClose }: { entry: LedgerEntry | null; onClose: () => void }) {
  return (
    <Dialog
      open={entry !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title="Resolve uncertain attempt"
      description="Settle with the amounts the provider reports, or release it if the provider did not bill it. The resolution is audited."
    >
      {entry ? <ResolveForm entry={entry} onDone={onClose} /> : null}
    </Dialog>
  );
}

function ResolveForm({ entry, onDone }: { entry: LedgerEntry; onDone: () => void }) {
  const [action, setAction] = useState<'settle' | 'release'>('settle');
  const [inTok, setInTok] = useState(String(entry.reserved_input_tokens));
  const [outTok, setOutTok] = useState('0');
  const [cost, setCost] = useState('0');
  const [note, setNote] = useState('');
  const m = useApiMutation((b: ResolveIn) => resolveLedgerEntry(entry.id, b), {
    invalidate: [qk.uncertain, qk.usageAll, qk.limitStatus],
    success: (_d, b) => (b.action === 'settle' ? 'Settled' : 'Released'),
    errorToast: false,
  });
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        m.mutate(
          action === 'settle'
            ? {
                action,
                requests: 1,
                input_tokens: Number(inTok) || 0,
                output_tokens: Number(outTok) || 0,
                cost_micro: Number(cost) || 0,
                note,
              }
            : { action, note },
          { onSuccess: onDone },
        );
      }}
    >
      <FormField label="Outcome">
        <Select
          value={action}
          onChange={(e) => setAction(e.target.value as 'settle' | 'release')}
          options={[
            { value: 'settle', label: 'The provider billed it — settle with these amounts' },
            { value: 'release', label: 'The provider did not bill it — release' },
          ]}
        />
      </FormField>
      {action === 'settle' ? (
        <div className={styles.formRow}>
          <FormField label="Input tokens">
            <Input type="number" min={0} value={inTok} onChange={(e) => setInTok(e.target.value)} />
          </FormField>
          <FormField label="Output tokens">
            <Input
              type="number"
              min={0}
              value={outTok}
              onChange={(e) => setOutTok(e.target.value)}
            />
          </FormField>
          <FormField label="Cost (µUSD)">
            <Input type="number" min={0} value={cost} onChange={(e) => setCost(e.target.value)} />
          </FormField>
        </div>
      ) : null}
      <FormField label="Note" help="e.g. “checked provider usage page”.">
        <Input value={note} onChange={(e) => setNote(e.target.value)} />
      </FormField>
      {m.error ? <ErrorState error={m.error} compact /> : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onDone}>
          Cancel
        </Button>
        <Button type="submit" variant="primary" pending={m.isPending}>
          {action === 'settle' ? 'Settle' : 'Release'}
        </Button>
      </div>
    </form>
  );
}
