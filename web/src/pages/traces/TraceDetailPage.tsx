import { CircleAlert, Scissors } from 'lucide-react';
import { Link, useParams } from 'react-router';
import { useNameLookups } from '@/api/lookups';
import { useTrace } from '@/api/queries';
import type { CapturedContent as CapturedContentT, TraceDetail } from '@/api/types';
import type { Decision, DecisionAttempt, Requirements } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { CopyButton } from '@/components/ui/CopyButton';
import { DataTable } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { FallbackChain } from '@/components/ui/FallbackChain';
import { KeyValue } from '@/components/ui/KeyValue';
import { Panel } from '@/components/ui/Panel';
import { QueryView } from '@/components/ui/QueryView';
import { Waterfall } from '@/components/ui/Waterfall';
import type { SpanOutcome } from '@/components/ui/Waterfall';
import { formatMicroUsd, reasonText } from '@/lib/domain';
import { chainFromDecision } from './chain';
import { formatDuration, formatShort } from '@/lib/format';
import styles from '../pages.module.css';
import { Confidence, TraceStatus } from './traceUi';

function waterfallSpans(t: TraceDetail, attempts: DecisionAttempt[]) {
  const t0 = new Date(t.created_at).getTime();
  return attempts.map((a) => {
    const start = a.started_at ? new Date(a.started_at).getTime() - t0 : 0;
    const dur =
      a.ended_at && a.started_at
        ? new Date(a.ended_at).getTime() - new Date(a.started_at).getTime()
        : null;
    const outcome: SpanOutcome =
      a.outcome === 'success'
        ? 'success'
        : a.outcome === 'cancelled'
          ? 'cancelled'
          : dur === null
            ? 'running'
            : 'error';
    const name = `${a.credential_name ?? a.credential_id ?? '?'} · ${a.provider_slug ?? ''}/${a.upstream_model ?? ''}`;
    return {
      id: String(a.ordinal),
      name,
      label: name,
      startMs: Math.max(0, start),
      durationMs: dur,
      outcome,
      detail:
        [a.http_status, a.error_class, a.outcome === 'partial' ? 'incomplete output' : null]
          .filter(Boolean)
          .join(' ') || undefined,
    };
  });
}

const REQ_FLAGS: (keyof Requirements)[] = [
  'streaming',
  'tools',
  'json_object',
  'json_schema',
  'vision',
  'reasoning',
  'embeddings',
  'assistant_prefill',
];

export default function TraceDetailPage() {
  const { id = '' } = useParams();
  const trace = useTrace(id);
  const names = useNameLookups();
  return (
    <>
      <PageHeader
        title="Trace"
        description={
          <span className={styles.row}>
            <code>{id}</code> <CopyButton value={id} what="request id" />
          </span>
        }
        actions={<Link to="/traces">All traces</Link>}
      />
      <QueryView query={trace} loadingLabel="Loading trace" errorTitle="Could not load this trace">
        {(t) => {
          const d: Decision = t.decision ?? {};
          const reqs: Requirements = t.requirements ?? {};
          const attempts = d.attempts ?? [];
          const adjustments = [...new Set(attempts.flatMap((a) => a.adjustments ?? []))];
          const rejected = d.plan?.rejected ?? [];
          const planError = d.plan?.error;
          return (
            <div className={styles.stack}>
              {t.status === 'partial' ? (
                <p className={`${styles.callout} ${styles.calloutWarn}`} role="note">
                  <Scissors size={16} aria-hidden="true" />
                  <span>
                    <strong>Incomplete output.</strong> The stream broke after output reached the
                    client; it was not retried elsewhere (the client already saw part of the
                    answer). Usage is the gateway’s estimate.
                  </span>
                </p>
              ) : null}
              {t.cost_confidence === 'uncertain' ||
              attempts.some((a) => a.ledger_state === 'uncertain') ? (
                <p className={`${styles.callout} ${styles.calloutWarn}`} role="note">
                  <CircleAlert size={16} aria-hidden="true" />
                  <span>
                    <strong>Billing uncertain.</strong> The provider may have processed and billed
                    this request (timeout or disconnect). It keeps counting toward limits until you
                    resolve it on the <Link to="/usage">Usage</Link> page.
                  </span>
                </p>
              ) : null}

              <div className={styles.main2}>
                <Panel title="Summary">
                  <KeyValue
                    items={[
                      { label: 'Status', value: <TraceStatus status={t.status} /> },
                      {
                        label: 'Time',
                        value: `${formatShort(t.created_at)} · ${t.total_ms === null ? '—' : formatDuration(t.total_ms)} total`,
                      },
                      {
                        label: 'Endpoint',
                        value: `${t.endpoint}${t.stream ? ' (stream)' : ''}`,
                        mono: true,
                      },
                      { label: 'Requested model', value: t.requested_model ?? '—', mono: true },
                      {
                        label: 'Route',
                        value: t.route_name
                          ? `${t.route_name} v${t.route_version ?? '?'} · ${t.strategy ?? ''}`
                          : '—',
                      },
                      {
                        label: 'Project / key',
                        value: `${names.project(t.project_id)} / ${names.key(t.key_id)}`,
                      },
                      {
                        label: 'Served by',
                        value: t.provider_slug
                          ? `${t.provider_slug}/${names.model(t.model_id)} via ${names.credential(t.credential_id)}`
                          : '—',
                      },
                      {
                        label: 'HTTP',
                        value: `${t.http_status ?? '—'}${t.error_code ? ` · ${t.error_code}` : ''}`,
                        mono: true,
                      },
                      ...(d.error_message ? [{ label: 'Error', value: d.error_message }] : []),
                      ...(t.first_byte_ms !== null
                        ? [{ label: 'First byte', value: formatDuration(t.first_byte_ms) }]
                        : []),
                      ...(t.upstream_ms !== null && t.upstream_ms !== undefined
                        ? [{ label: 'Upstream time', value: formatDuration(t.upstream_ms) }]
                        : []),
                      ...(t.overhead_ms !== null && t.overhead_ms !== undefined
                        ? [{ label: 'Gateway overhead', value: formatDuration(t.overhead_ms) }]
                        : []),
                      ...(t.client_request_id
                        ? [{ label: 'Client request id', value: t.client_request_id, mono: true }]
                        : []),
                    ]}
                  />
                </Panel>
                <Panel title="Usage & cost">
                  <KeyValue
                    items={[
                      { label: 'Input tokens', value: t.input_tokens ?? '—' },
                      { label: 'Output tokens', value: t.output_tokens ?? '—' },
                      {
                        label: 'Cost',
                        value: (
                          <span className={styles.row}>
                            {formatMicroUsd(t.cost_micro)} <Confidence value={t.cost_confidence} />
                          </span>
                        ),
                      },
                      { label: 'Attempts', value: t.attempts_count },
                      { label: 'Kept until', value: formatShort(t.retention_until) },
                    ]}
                  />
                  <p className={styles.small}>
                    observed = reported by the provider · estimated = the gateway’s estimate ·
                    uncertain = the provider may have billed it.
                  </p>
                </Panel>
              </div>

              <Panel
                title="Requirements"
                description="Derived from the request body; every candidate had to support these."
              >
                <div className={styles.stackSm}>
                  <div className={styles.chips} aria-label="Required capabilities">
                    {(reqs.required_capabilities ?? []).map((c) => (
                      <span key={c} className={styles.chip}>
                        {c}
                      </span>
                    ))}
                  </div>
                  <p className={styles.muted}>
                    Estimated input {reqs.estimated_input_tokens ?? '?'} tokens · requested max
                    output {reqs.requested_max_output ?? 'not set'}
                    {REQ_FLAGS.filter((k) => reqs[k]).length
                      ? ` · ${REQ_FLAGS.filter((k) => reqs[k]).join(', ')}`
                      : ''}
                  </p>
                </div>
              </Panel>

              <Panel
                title="Decision"
                description={
                  d.plan
                    ? `${d.plan.resolution ?? ''} ${d.plan.route ? `route ${d.plan.route}` : ''} · strategy ${d.plan.strategy ?? '—'} · max ${d.plan.max_attempts ?? '?'} attempts`
                    : 'No routing plan was recorded (the request was refused before routing).'
                }
              >
                <div className={styles.stackSm}>
                  {planError ? (
                    <p className={`${styles.callout} ${styles.calloutDanger}`}>
                      <CircleAlert size={16} aria-hidden="true" />
                      <span>
                        {typeof planError === 'string'
                          ? planError
                          : `${planError.code ?? ''}: ${planError.message ?? ''}`}
                      </span>
                    </p>
                  ) : null}
                  {d.plan?.candidates?.length ? (
                    <FallbackChain
                      label="Ranked candidates in try order"
                      steps={chainFromDecision(d)}
                      orientation="horizontal"
                    />
                  ) : (
                    <p className={styles.muted}>No eligible candidates.</p>
                  )}
                  {rejected.length ? (
                    <DataTable
                      caption={`Filtered out before ranking (${rejected.length})`}
                      rows={rejected}
                      getRowId={(r) => r.deployment_id}
                      empty={null}
                      columns={[
                        {
                          id: 'label',
                          header: 'Deployment',
                          rowHeader: true,
                          cell: (r) => r.label,
                        },
                        {
                          id: 'reasons',
                          header: 'Why',
                          cell: (r) => (
                            <span className={styles.stackSm}>
                              {r.reasons.map((code) => (
                                <span key={code}>
                                  <code className={styles.chip}>{code}</code> {reasonText(code)}
                                </span>
                              ))}
                            </span>
                          ),
                        },
                      ]}
                    />
                  ) : null}
                </div>
              </Panel>

              <Panel
                title="Attempts"
                description="Upstream calls in order. Admission denials and skips made no upstream call."
              >
                {attempts.length ? (
                  <Waterfall
                    label={`Attempts for ${t.id}`}
                    spans={waterfallSpans(t, attempts)}
                    totalMs={t.total_ms ?? undefined}
                  />
                ) : (
                  <EmptyState
                    compact
                    level={3}
                    title="No upstream call was made"
                    action={<Link to="/simulator">Try the request in the Simulator</Link>}
                  />
                )}
                {attempts.length ? (
                  <DataTable
                    caption="Attempt details"
                    hideCaption
                    rows={attempts}
                    getRowId={(a) => String(a.ordinal)}
                    empty={null}
                    columns={[
                      { id: 'n', header: '#', align: 'end', width: '40px', cell: (a) => a.ordinal },
                      {
                        id: 'cred',
                        header: 'Credential',
                        rowHeader: true,
                        cell: (a) => a.credential_name ?? '—',
                      },
                      {
                        id: 'outcome',
                        header: 'Outcome',
                        cell: (a) => (
                          <Badge tone={a.outcome === 'success' ? 'success' : 'danger'}>
                            {a.error_class ?? a.outcome}
                          </Badge>
                        ),
                      },
                      {
                        id: 'tok',
                        header: 'Tokens',
                        align: 'end',
                        cell: (a) => `${a.input_tokens ?? '—'} / ${a.output_tokens ?? '—'}`,
                      },
                      {
                        id: 'conf',
                        header: 'Usage',
                        cell: (a) => <Confidence value={a.usage_confidence} />,
                      },
                      { id: 'ledger', header: 'Ledger', cell: (a) => a.ledger_state ?? '—' },
                      {
                        id: 'msg',
                        header: 'Message',
                        hideWhenCollapsed: true,
                        cell: (a) => a.message ?? '',
                      },
                    ]}
                  />
                ) : null}
              </Panel>

              <Panel
                title="Adjustments"
                description="Changes the gateway or adapter made to fit the provider."
              >
                {adjustments.length ? (
                  <div className={styles.chips}>
                    {adjustments.map((a) => (
                      <span key={a} className={styles.chip}>
                        {a}
                      </span>
                    ))}
                  </div>
                ) : (
                  <p className={styles.muted}>None.</p>
                )}
              </Panel>

              {t.captured_content ? <CapturedContent content={t.captured_content} /> : null}

              {d.plan?.explain?.length ? (
                <Panel title="Planner explanation">
                  {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
                  <pre className={styles.pre} tabIndex={0} aria-label="Planner explanation">
                    {d.plan.explain.join('\n')}
                  </pre>
                </Panel>
              ) : null}
            </div>
          );
        }}
      </QueryView>
    </>
  );
}

/** Opt-in captured content: shown only when the trace has some (scrubbed, short retention). */
function CapturedContent({ content }: { content: CapturedContentT }) {
  return (
    <Panel
      title="Captured content"
      description={`Content capture is on. Known secrets were replaced with [REDACTED] before storage. Deleted ${formatShort(content.expires_at)}.`}
    >
      <div className={styles.stackSm}>
        {content.truncated ? <p className={styles.small}>Truncated to the size cap.</p> : null}
        {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
        <pre className={styles.pre} tabIndex={0} aria-label="Captured request messages">
          {content.request_messages ? JSON.stringify(content.request_messages, null, 2) : '—'}
        </pre>
        {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
        <pre className={styles.pre} tabIndex={0} aria-label="Captured response text">
          {content.response_text ?? '(no response)'}
        </pre>
      </div>
    </Panel>
  );
}
