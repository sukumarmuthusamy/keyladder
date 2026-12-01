import { Info } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import { useCredentials, useDeploymentHealth } from '@/api/queries';
import type { Credential, DeploymentHealth } from '@/api/types';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { DataTable } from '@/components/ui/DataTable';
import { Drawer } from '@/components/ui/Drawer';
import { EmptyState } from '@/components/ui/EmptyState';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { KeyValue } from '@/components/ui/KeyValue';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { StatusPill } from '@/components/ui/StatusPill';
import type { HealthStatus } from '@/components/ui/StatusPill';
import { credentialHealth } from '@/lib/domain';
import { formatDuration, formatShort, formatWhen } from '@/lib/format';
import styles from '../pages.module.css';
import { DeploymentLatencyTable } from '../usage/LatencyPanels';

const STATE: Record<DeploymentHealth['state'], { status: HealthStatus; label: string }> = {
  healthy: { status: 'healthy', label: 'Healthy' },
  cooling_down: { status: 'cooldown', label: 'Cooling down' },
  circuit_open: { status: 'open', label: 'Circuit open' },
  half_open: { status: 'degraded', label: 'Half-open (next request probes)' },
  quarantined: { status: 'quarantined', label: 'Quarantined' },
  disabled: { status: 'disabled', label: 'Disabled' },
};

const REASON: Record<string, string> = {
  deployment_cooldown: 'this deployment was rate limited',
  credential_cooldown: 'the credential ran out of quota',
  pool_cooldown: 'the shared pool ran out of quota',
  credential_quarantined: 'the provider rejected the key',
  credential_disabled: 'credential disabled',
  provider_disabled: 'provider disabled',
  provider_not_configured: 'provider not configured (set its base URL variables)',
  model_not_found: 'the provider no longer lists this model',
  awaiting_probe: 'waiting for a probe request',
  probe_in_flight: 'a probe request is in flight',
};

function until(d: DeploymentHealth): string | undefined {
  const t = d.state === 'circuit_open' ? d.opened_until : d.cooldown_until;
  return t ? `until ${formatShort(t)}` : undefined;
}

export default function HealthPage() {
  const health = useDeploymentHealth();
  const credentials = useCredentials();
  const [provider, setProvider] = useState('');
  const [state, setState] = useState('');
  const [open, setOpen] = useState<DeploymentHealth | null>(null);
  const items = (health.data?.items ?? []).filter(
    (d) => (!provider || d.provider_slug === provider) && (!state || d.state === state),
  );

  return (
    <>
      <PageHeader
        title="Health"
        description="Per-deployment state as the router sees it: circuits, cooldowns, quarantine, latency and provider-reported rate limits."
      />
      <div className={styles.stack}>
        {health.isError ? (
          <ErrorState
            error={health.error}
            title="Could not load health"
            onRetry={() => void health.refetch()}
          />
        ) : null}

        {health.data ? (
          <div className={styles.grid2}>
            <Panel title="Providers" padding="flush">
              <DataTable
                caption="Provider health"
                hideCaption
                rows={health.data.providers}
                getRowId={(p) => p.slug}
                empty={
                  <EmptyState
                    compact
                    level={3}
                    title="No providers in use"
                    action={<Link to="/providers">Add a credential</Link>}
                  />
                }
                columns={[
                  {
                    id: 'slug',
                    header: 'Provider',
                    rowHeader: true,
                    cell: (p) => <code>{p.slug}</code>,
                  },
                  {
                    id: 'dep',
                    header: 'Healthy / deployments',
                    align: 'end',
                    cell: (p) => `${p.healthy} / ${p.deployments}`,
                  },
                  {
                    id: 'en',
                    header: 'Enabled',
                    cell: (p) => (p.enabled ? 'yes' : <Badge dashed>disabled</Badge>),
                  },
                  {
                    id: 'cd',
                    header: 'Provider cooldown',
                    cell: (p) => (p.cooldown_until ? formatShort(p.cooldown_until) : '—'),
                  },
                ]}
              />
            </Panel>
            <Panel title="Quota pools" padding="flush">
              <DataTable
                caption="Pool health"
                hideCaption
                rows={health.data.pools}
                getRowId={(p) => p.id}
                empty={
                  <EmptyState
                    compact
                    level={3}
                    title="No pools"
                    action={<Link to="/pools">About pools</Link>}
                  />
                }
                columns={[
                  { id: 'name', header: 'Pool', rowHeader: true, cell: (p) => p.name },
                  { id: 'prov', header: 'Provider', cell: (p) => <code>{p.provider_slug}</code> },
                  {
                    id: 'state',
                    header: 'State',
                    cell: (p) =>
                      p.cooling_down ? (
                        <StatusPill
                          status="cooldown"
                          detail={
                            p.cooldown_until ? `until ${formatShort(p.cooldown_until)}` : undefined
                          }
                        />
                      ) : (
                        <StatusPill status="healthy" label="Available" />
                      ),
                  },
                ]}
              />
            </Panel>
          </div>
        ) : null}

        <Panel
          title="Deployments"
          description={
            health.data
              ? `Credential × model. Refreshed every 15 s; generated ${formatWhen(health.data.generated_at)}.`
              : undefined
          }
          actions={
            <span className={styles.row}>
              <FormField label="Provider">
                <Select
                  value={provider}
                  onChange={(e) => setProvider(e.target.value)}
                  placeholder="All"
                  options={(health.data?.providers ?? []).map((p) => ({
                    value: p.slug,
                    label: p.slug,
                  }))}
                />
              </FormField>
              <FormField label="State">
                <Select
                  value={state}
                  onChange={(e) => setState(e.target.value)}
                  placeholder="All"
                  options={Object.entries(STATE).map(([k, v]) => ({ value: k, label: v.label }))}
                />
              </FormField>
            </span>
          }
          padding="flush"
        >
          <DataTable<DeploymentHealth>
            caption="Deployment health"
            hideCaption
            status={health.isPending ? 'loading' : health.isError ? 'error' : 'ready'}
            error={health.error}
            onRetry={() => void health.refetch()}
            rows={items}
            getRowId={(d) => d.deployment_id}
            empty={
              <EmptyState
                compact
                level={3}
                title="No deployments match"
                action={<Link to="/providers">Providers & Credentials</Link>}
              />
            }
            columns={[
              {
                id: 'dep',
                header: 'Deployment',
                rowHeader: true,
                sortValue: (d) => `${d.credential_name}/${d.model_id}`,
                cell: (d) => (
                  <button type="button" className={styles.linkButton} onClick={() => setOpen(d)}>
                    <span className={styles.nameCell}>
                      <span>{d.model_id}</span>
                      <span>
                        {d.provider_slug} · {d.credential_name}
                      </span>
                    </span>
                  </button>
                ),
              },
              {
                id: 'state',
                header: 'State',
                sortValue: (d) => d.state,
                cell: (d) => (
                  <span className={styles.nameCell}>
                    <StatusPill
                      status={STATE[d.state].status}
                      label={STATE[d.state].label}
                      detail={until(d)}
                    />
                    {d.reason ? <span>{REASON[d.reason] ?? d.reason}</span> : null}
                  </span>
                ),
              },
              {
                id: 'lat',
                header: 'Latency (EWMA)',
                align: 'end',
                sortValue: (d) => d.ewma_latency_ms,
                cell: (d) =>
                  d.ewma_latency_ms === null ? (
                    <span className={styles.muted}>no data</span>
                  ) : (
                    formatDuration(d.ewma_latency_ms)
                  ),
              },
              {
                id: 'counts',
                header: 'OK / failed',
                align: 'end',
                hideWhenCollapsed: true,
                cell: (d) => `${d.success_count} / ${d.failure_count}`,
              },
              {
                id: 'err',
                header: 'Last error',
                hideWhenCollapsed: true,
                cell: (d) =>
                  d.last_error_class ? (
                    <span className={styles.nameCell}>
                      <code>{d.last_error_class}</code>
                      <span>{formatWhen(d.last_failure_at)}</span>
                    </span>
                  ) : (
                    <span className={styles.muted}>none</span>
                  ),
              },
              {
                id: 'rl',
                header: 'Provider-reported limits',
                hideWhenCollapsed: true,
                cell: (d) =>
                  d.provider_ratelimit ? (
                    <Badge tone="info">reported</Badge>
                  ) : (
                    <span className={styles.muted}>—</span>
                  ),
              },
            ]}
          />
        </Panel>

        <DeploymentLatencyTable />

        <CredentialHealth credentials={credentials.data?.items} />

        <div className={styles.callout}>
          <Info size={16} aria-hidden="true" />
          <span>
            <strong>Provider-reported rate limits</strong> come from response headers such as{' '}
            <code>x-ratelimit-*</code>. They are shown as reported and are advisory: admission never
            uses them. Keyladder’s own limits are on the <Link to="/limits">Limits</Link> page.
          </span>
        </div>
      </div>
      <DeploymentDrawer d={open} onClose={() => setOpen(null)} />
    </>
  );
}

function CredentialHealth({ credentials }: { credentials: Credential[] | undefined }) {
  return (
    <Panel
      title="Credentials"
      description="Quarantine follows auth failures; re-test a credential to clear it."
      padding="flush"
    >
      <DataTable<Credential>
        caption="Credential health"
        hideCaption
        status={credentials ? 'ready' : 'loading'}
        rows={credentials}
        getRowId={(c) => c.id}
        defaultSort={{ columnId: 'priority', direction: 'asc' }}
        empty={
          <EmptyState
            compact
            level={3}
            title="No credentials"
            action={<Link to="/providers">Add a credential</Link>}
          />
        }
        columns={[
          {
            id: 'priority',
            header: '#',
            align: 'end',
            width: '48px',
            sortValue: (c) => c.priority,
            cell: (c) => c.priority,
          },
          { id: 'name', header: 'Credential', rowHeader: true, cell: (c) => c.name },
          {
            id: 'health',
            header: 'State',
            cell: (c) => {
              const h = credentialHealth(c);
              return <StatusPill status={h.status} detail={h.detail} />;
            },
          },
          { id: 'used', header: 'Last used', cell: (c) => formatWhen(c.last_used_at) },
          {
            id: 'tested',
            header: 'Last test',
            hideWhenCollapsed: true,
            cell: (c) =>
              c.last_validated_at
                ? `${c.last_validation_result ?? ''} · ${formatShort(c.last_validated_at)}`
                : 'never',
          },
        ]}
      />
    </Panel>
  );
}

function DeploymentDrawer({ d, onClose }: { d: DeploymentHealth | null; onClose: () => void }) {
  return (
    <Drawer
      open={d !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={d ? `${d.provider_slug}/${d.model_id}` : 'Deployment'}
      description={d ? `via ${d.credential_name}` : undefined}
    >
      {d ? (
        <div className={styles.stack}>
          <KeyValue
            items={[
              {
                label: 'State',
                value: <StatusPill status={STATE[d.state].status} label={STATE[d.state].label} />,
              },
              {
                label: 'Reason',
                value: d.reason ? `${REASON[d.reason] ?? d.reason} (${d.reason})` : '—',
              },
              {
                label: 'Cooldown until',
                value: d.cooldown_until ? formatShort(d.cooldown_until) : '—',
              },
              {
                label: 'Circuit open until',
                value: d.opened_until ? formatShort(d.opened_until) : '—',
              },
              { label: 'Consecutive failures', value: d.consecutive_failures },
              { label: 'Circuit trips', value: d.trip_count },
              { label: 'Successes / failures', value: `${d.success_count} / ${d.failure_count}` },
              {
                label: 'Latency (EWMA)',
                value: d.ewma_latency_ms === null ? 'no data' : formatDuration(d.ewma_latency_ms),
              },
              { label: 'Last success', value: formatWhen(d.last_success_at) },
              {
                label: 'Last failure',
                value: `${formatWhen(d.last_failure_at)}${d.last_error_class ? ` · ${d.last_error_class}` : ''}`,
              },
              { label: 'Probe started', value: formatWhen(d.probe_started_at, '—') },
              { label: 'Deployment id', value: d.deployment_id, mono: true },
            ]}
          />
          <Panel
            level={3}
            title="Provider-reported rate limits"
            description="As reported by the provider’s response headers; advisory only."
          >
            {d.provider_ratelimit ? (
              <KeyValue
                items={Object.entries(d.provider_ratelimit).map(([k, v]) => ({
                  label: k,
                  value: typeof v === 'string' ? v : JSON.stringify(v),
                  mono: true,
                }))}
              />
            ) : (
              <p className={styles.muted}>
                The provider has not reported rate-limit headers for this deployment.
              </p>
            )}
          </Panel>
        </div>
      ) : null}
    </Drawer>
  );
}
