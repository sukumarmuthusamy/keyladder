import { CircleAlert, CircleCheck, CircleDashed, ShieldAlert } from 'lucide-react';
import { useMemo } from 'react';
import type { ReactNode } from 'react';
import { Link } from 'react-router';
import {
  useAudit,
  useCredentials,
  useKeys,
  useLimitStatus,
  useSettings,
  useTraces,
  useUncertain,
} from '@/api/queries';
import type { LimitStatus } from '@/api/types';
import type { SettingsValues } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { EmptyState } from '@/components/ui/EmptyState';
import { LoadingBlock } from '@/components/ui/Skeleton';
import { Panel } from '@/components/ui/Panel';
import { QuotaMeter } from '@/components/ui/QuotaMeter';
import { StatusPill } from '@/components/ui/StatusPill';
import { credentialHealth, metricUnit } from '@/lib/domain';
import { LatencyHeadline } from '@/pages/usage/LatencyPanels';
import { formatDateTime, formatRelative } from '@/lib/format';
import styles from '../pages.module.css';
import o from './overview.module.css';

function startOfToday(): string {
  const d = new Date();
  d.setHours(0, 0, 0, 0);
  return d.toISOString();
}

interface Step {
  id: string;
  label: string;
  hint: string;
  to: string;
  done: boolean;
}

export default function OverviewPage() {
  const credentials = useCredentials();
  const keys = useKeys({ include_revoked: false });
  const since = useMemo(() => startOfToday(), []);
  const today = useTraces({ since, limit: 200 });
  const anyTrace = useTraces({ limit: 1 });
  const reorderAudit = useAudit({ action: 'credential.reorder', limit: 1 });
  const uncertain = useUncertain();
  const limits = useLimitStatus();
  const settings = useSettings();

  const creds = credentials.data?.items ?? [];
  const latest = anyTrace.data?.items[0];
  const steps: Step[] = [
    {
      id: 'credential',
      label: 'Add a provider credential',
      hint: 'Any provider; the secret is encrypted at rest.',
      to: '/providers',
      done: creds.length > 0,
    },
    {
      id: 'priority',
      label: 'Set the priority ladder',
      hint: 'Order credentials so the one you want first is on top.',
      to: '/providers',
      done: (reorderAudit.data?.items.length ?? 0) > 0,
    },
    {
      id: 'key',
      label: 'Create a project and a virtual key',
      hint: 'Your apps use the key instead of provider secrets.',
      to: '/projects',
      done: (keys.data?.total ?? 0) > 0,
    },
    {
      id: 'snippet',
      label: 'Copy the client snippet',
      hint: 'OpenAI SDK or curl with base_url pointing at this gateway. Marked done once a request arrives.',
      to: '/projects',
      done: Boolean(latest),
    },
    {
      id: 'request',
      label: 'Send a request',
      hint: 'model: "auto" (or a route name).',
      to: '/playground',
      done: Boolean(latest),
    },
    {
      id: 'trace',
      label: 'Inspect its trace',
      hint: 'See which credential served it and why.',
      to: latest ? `/traces/${latest.id}` : '/traces',
      done: false,
    },
  ];
  const doneCount = steps.filter((s) => s.done).length;
  const onboardingLoaded = credentials.data && keys.data && anyTrace.data && reorderAudit.data;
  const nextStep = steps.find((s) => !s.done);

  const s: SettingsValues | undefined = settings.data?.values;
  const attention: {
    id: string;
    tone: 'danger' | 'warning' | 'info';
    text: ReactNode;
    to: string;
  }[] = [];
  if (s?.kill_switch)
    attention.push({
      id: 'kill',
      tone: 'danger',
      text: 'Kill switch is ON: every /v1 request is refused.',
      to: '/settings',
    });
  for (const c of creds) {
    const h = credentialHealth(c);
    if (
      h.status === 'quarantined' ||
      h.status === 'expired' ||
      h.status === 'cooldown' ||
      h.status === 'degraded'
    ) {
      attention.push({
        id: `c-${c.id}`,
        tone: h.status === 'cooldown' || h.status === 'degraded' ? 'warning' : 'danger',
        text: (
          <>
            Credential <strong>{c.name}</strong> <StatusPill status={h.status} detail={h.detail} />
          </>
        ),
        to: '/providers',
      });
    }
  }
  for (const l of limits.data ?? []) {
    if (l.state === 'exhausted' || l.state === 'reserve_only') {
      attention.push({
        id: `l-${l.limit_id}`,
        tone: l.state === 'exhausted' ? 'danger' : 'warning',
        text: (
          <>
            Limit <strong>{l.name}</strong>{' '}
            {l.state === 'exhausted' ? 'is exhausted' : 'is inside its protected reserve'} (
            {l.used.effective}/{l.cap}
            {l.next_reset ? `, resets ${formatRelative(new Date(l.next_reset))}` : ''})
          </>
        ),
        to: '/limits',
      });
    }
  }
  if ((uncertain.data?.length ?? 0) > 0) {
    attention.push({
      id: 'uncertain',
      tone: 'warning',
      text: (
        <>
          <strong>{uncertain.data?.length}</strong> ledger row(s) are uncertain (the provider may
          have billed them); they count toward limits until resolved.
        </>
      ),
      to: '/usage',
    });
  }
  if (s?.paid_usage_enabled)
    attention.push({
      id: 'paid',
      tone: 'info',
      text: 'Paid usage is enabled gateway-wide.',
      to: '/settings',
    });

  const t = today.data?.items ?? [];
  const truncated = Boolean(today.data?.next_cursor);
  const fallbacks = t.filter((x) => x.attempts_count > 1).length;
  const failures = t.filter((x) => x.status !== 'success').length;

  const resets: LimitStatus[] = (limits.data ?? [])
    .filter((l) => l.next_reset)
    .sort((a, b) => (a.next_reset ?? '').localeCompare(b.next_reset ?? ''))
    .slice(0, 4);

  return (
    <>
      <PageHeader
        title="Overview"
        description="What needs attention, today’s traffic and the next quota resets."
      />
      <div className={styles.stack}>
        {onboardingLoaded && doneCount < 5 ? (
          <Panel
            title="Get started"
            description={`${doneCount} of ${steps.length} steps done. Each step reflects the gateway’s real state.`}
          >
            <ol className={o.steps}>
              {steps.map((st, i) => (
                <li key={st.id} className={st.done ? o.done : st === nextStep ? o.next : undefined}>
                  <span className={o.stepIcon} aria-hidden="true">
                    {st.done ? <CircleCheck size={18} /> : <CircleDashed size={18} />}
                  </span>
                  <span className={o.stepText}>
                    <Link to={st.to}>
                      {i + 1}. {st.label}
                    </Link>
                    <span className={styles.small}>{st.hint}</span>
                  </span>
                  <span className="sr-only">{st.done ? 'done' : 'not done yet'}</span>
                  {st === nextStep ? <Badge tone="info">next</Badge> : null}
                </li>
              ))}
            </ol>
          </Panel>
        ) : null}

        <div className={styles.main2}>
          <Panel
            title="Needs attention"
            description="Open problems across credentials, limits, the ledger and settings."
          >
            {credentials.isPending || limits.isPending ? (
              <LoadingBlock label="Checking" />
            ) : attention.length ? (
              <ul className={styles.list}>
                {attention.map((a) => (
                  <li key={a.id} className={styles.listItem}>
                    {a.tone === 'danger' ? (
                      <ShieldAlert size={16} className={o.danger} aria-hidden="true" />
                    ) : (
                      <CircleAlert
                        size={16}
                        className={a.tone === 'warning' ? o.warning : o.info}
                        aria-hidden="true"
                      />
                    )}
                    <span className={styles.grow}>{a.text}</span>
                    <Link to={a.to}>Open</Link>
                  </li>
                ))}
              </ul>
            ) : (
              <EmptyState
                compact
                level={3}
                icon={<CircleCheck />}
                title="Nothing needs attention"
                description="No quarantined or cooling credentials, no exhausted limits, no uncertain ledger rows."
                action={<Link to="/status">See health details</Link>}
              />
            )}
          </Panel>

          <Panel title="Today" description="Requests received since local midnight.">
            {today.data ? (
              <div className={styles.stackSm}>
                <div className={styles.stats}>
                  <div className={styles.stat}>
                    <span className={styles.statValue}>
                      {t.length}
                      {truncated ? '+' : ''}
                    </span>
                    <span className={styles.statLabel}>requests</span>
                  </div>
                  <div className={styles.stat}>
                    <span className={styles.statValue}>{fallbacks}</span>
                    <span className={styles.statLabel}>needed fallback</span>
                  </div>
                  <div className={styles.stat}>
                    <span className={styles.statValue}>{failures}</span>
                    <span className={styles.statLabel}>not successful</span>
                  </div>
                </div>
                {truncated ? (
                  <p className={styles.small}>Counts cover the latest 200 requests.</p>
                ) : null}
                <Link to="/traces">Open traces</Link>
              </div>
            ) : today.isError ? (
              <p className={styles.muted}>Could not load traces.</p>
            ) : (
              <LoadingBlock label="Loading today’s traffic" />
            )}
          </Panel>
        </div>

        <LatencyHeadline />

        <Panel
          title="Next resets"
          description="The limits that reset soonest."
          actions={<Link to="/limits">All limits</Link>}
        >
          {limits.data ? (
            resets.length ? (
              <div className={styles.grid3}>
                {resets.map((l) => (
                  <QuotaMeter
                    key={l.limit_id}
                    label={l.name}
                    used={l.used.effective}
                    cap={l.cap}
                    reserve={l.reserve}
                    unit={metricUnit(l.metric)}
                    confidence={
                      l.used.uncertain > 0
                        ? 'uncertain'
                        : l.used.reserved > 0
                          ? 'estimated'
                          : 'observed'
                    }
                    uncertain={l.used.uncertain}
                    resetsAt={l.next_reset ? new Date(l.next_reset) : null}
                  />
                ))}
              </div>
            ) : (
              <EmptyState
                compact
                level={3}
                title="No windowed limits"
                description="Limits protect provider quotas (for example 20 requests/day with 5 kept in reserve)."
                action={<Link to="/limits">Create a limit</Link>}
              />
            )
          ) : (
            <LoadingBlock label="Loading limits" />
          )}
          {limits.data && resets[0]?.next_reset ? (
            <p className={styles.small}>
              Soonest: {formatDateTime(new Date(resets[0].next_reset))}
            </p>
          ) : null}
        </Panel>
      </div>
    </>
  );
}
