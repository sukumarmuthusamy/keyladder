import { Link } from 'react-router';
import { useLatency } from '@/api/queries';
import type { DeploymentLatency, ProviderLatency } from '@/api/types';
import { DataTable } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { LoadingBlock } from '@/components/ui/Skeleton';
import { Panel } from '@/components/ui/Panel';
import { Tooltip } from '@/components/ui/Tooltip';
import styles from '../pages.module.css';
import lat from './latency.module.css';

/** "123 ms" / "1.2 s" / "—" for a missing percentile. */
function ms(value: number | null | undefined): string {
  if (value === null || value === undefined) return '—';
  return value >= 1000 ? `${(value / 1000).toFixed(1)} s` : `${value} ms`;
}

/** Why a percentile is missing (shown on hover and focus, and read by screen readers). */
const WHY = {
  overhead:
    'No overhead recorded: these requests were traced before Keyladder stored upstream time separately (older traces), or none of them reached the provider.',
  latency: 'No successful request in the window.',
  upstream: 'No attempt with a measured upstream time.',
  attemptOverhead: 'No overhead recorded for these attempts (traced by an older version).',
} as const;

/** A clear "n/a" instead of a dash pair that looks broken, with the reason in a tooltip. */
function NotAvailable({ why }: { why: string }) {
  return (
    <Tooltip content={why}>
      {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- focusable so keyboard users can open the explanation */}
      <span tabIndex={0} className={lat.na}>
        n/a<span className="sr-only"> ({why})</span>
      </span>
    </Tooltip>
  );
}

/** "p50 / p95", or "n/a" (with the reason) when nothing was measured. */
function pair(p50: number | null | undefined, p95: number | null | undefined, why: string) {
  if ((p50 === null || p50 === undefined) && (p95 === null || p95 === undefined))
    return <NotAvailable why={why} />;
  return `${ms(p50)} / ${ms(p95)}`;
}

function stat(value: number | null | undefined, why: string) {
  return value === null || value === undefined ? <NotAvailable why={why} /> : ms(value);
}

/**
 * Overview: headline p50/p95 (total latency of successful requests and the gateway's own overhead) over
 * the last 24 h, and the busiest providers.
 */
export function LatencyHeadline({ top = 5 }: { top?: number }) {
  const latency = useLatency();
  const r = latency.data;
  const providers: ProviderLatency[] = (r?.providers ?? []).slice(0, top);
  return (
    <Panel
      title="Latency (last 24 h)"
      description="p50 / p95 from the request traces. Overhead is the gateway’s own time: total minus upstream."
      actions={<Link to="/status">Per deployment</Link>}
    >
      {r ? (
        <div className={styles.stackSm}>
          <div className={styles.stats}>
            <div className={styles.stat}>
              <span className={styles.statValue}>{stat(r.overall.p50_ms, WHY.latency)}</span>
              <span className={styles.statLabel}>p50 latency</span>
            </div>
            <div className={styles.stat}>
              <span className={styles.statValue}>{stat(r.overall.p95_ms, WHY.latency)}</span>
              <span className={styles.statLabel}>p95 latency</span>
            </div>
            <div className={styles.stat}>
              <span className={styles.statValue}>
                {stat(r.overall.overhead_p50_ms, WHY.overhead)}
              </span>
              <span className={styles.statLabel}>p50 overhead</span>
            </div>
            <div className={styles.stat}>
              <span className={styles.statValue}>
                {stat(r.overall.overhead_p95_ms, WHY.overhead)}
              </span>
              <span className={styles.statLabel}>p95 overhead</span>
            </div>
          </div>
          {providers.length ? (
            <DataTable<ProviderLatency>
              caption="Top providers by traffic"
              density="compact"
              rows={providers}
              getRowId={(p) => p.provider_slug}
              empty={null}
              columns={[
                {
                  id: 'provider',
                  header: 'Provider',
                  rowHeader: true,
                  cell: (p) => p.provider_slug,
                },
                { id: 'requests', header: 'Requests', align: 'end', cell: (p) => p.requests },
                { id: 'errors', header: 'Not successful', align: 'end', cell: (p) => p.errors },
                {
                  id: 'latency',
                  header: 'Latency p50 / p95',
                  align: 'end',
                  cell: (p) => pair(p.p50_ms, p.p95_ms, WHY.latency),
                },
                {
                  id: 'overhead',
                  header: 'Overhead p50 / p95',
                  align: 'end',
                  cell: (p) => pair(p.overhead_p50_ms, p.overhead_p95_ms, WHY.overhead),
                },
              ]}
            />
          ) : (
            <p className={styles.muted}>No upstream traffic in the last 24 hours.</p>
          )}
          {providers.some((p) => p.overhead_p50_ms === null) ? (
            <p className={styles.small}>
              Overhead n/a: those requests were traced before Keyladder recorded upstream time
              separately from its own, so the gateway’s share cannot be computed for them.
            </p>
          ) : null}
          {r.truncated ? (
            <p className={styles.small}>
              Based on the latest {r.sample_size.toLocaleString()} requests.
            </p>
          ) : null}
        </div>
      ) : latency.isError ? (
        <p className={styles.muted}>Could not load latency.</p>
      ) : (
        <LoadingBlock label="Loading latency" />
      )}
    </Panel>
  );
}

function deploymentLabel(d: DeploymentLatency): string {
  return `${d.provider_slug ?? '?'} · ${d.credential_name ?? d.credential_id ?? '?'} · ${d.model ?? d.model_id ?? '?'}`;
}

/** Health: per-deployment (credential × model) upstream time and pre-dispatch overhead, from attempts. */
export function DeploymentLatencyTable() {
  const latency = useLatency();
  return (
    <Panel
      title="Latency per deployment (last 24 h)"
      description="From every attempt: upstream time (dispatch to answer or failure) and the gateway’s time before dispatch (admission, secret decrypt, request build). p50 / p95."
      padding="flush"
    >
      <DataTable<DeploymentLatency>
        caption="Latency per deployment"
        hideCaption
        status={latency.isPending ? 'loading' : latency.isError ? 'error' : 'ready'}
        error={latency.error}
        onRetry={() => void latency.refetch()}
        rows={latency.data?.deployments}
        getRowId={(d) => `${d.provider_slug}|${d.credential_id}|${d.model_id}`}
        defaultSort={{ columnId: 'attempts', direction: 'desc' }}
        empty={
          <EmptyState
            compact
            level={3}
            title="No attempts in the last 24 hours"
            description="Send a request to see latency here."
            action={<Link to="/playground">Open the Playground</Link>}
          />
        }
        columns={[
          {
            id: 'deployment',
            header: 'Deployment',
            rowHeader: true,
            cell: (d) => deploymentLabel(d),
            sortValue: (d) => deploymentLabel(d),
          },
          {
            id: 'attempts',
            header: 'Attempts',
            align: 'end',
            cell: (d) => d.attempts,
            sortValue: (d) => d.attempts,
          },
          {
            id: 'ok',
            header: 'Succeeded',
            align: 'end',
            cell: (d) => d.successes,
            sortValue: (d) => d.successes,
          },
          {
            id: 'upstream',
            header: 'Upstream p50 / p95',
            align: 'end',
            cell: (d) => pair(d.upstream_p50_ms, d.upstream_p95_ms, WHY.upstream),
            sortValue: (d) => d.upstream_p95_ms ?? -1,
          },
          {
            id: 'overhead',
            header: 'Overhead p50 / p95',
            align: 'end',
            cell: (d) => pair(d.overhead_p50_ms, d.overhead_p95_ms, WHY.attemptOverhead),
            sortValue: (d) => d.overhead_p95_ms ?? -1,
          },
        ]}
      />
    </Panel>
  );
}
