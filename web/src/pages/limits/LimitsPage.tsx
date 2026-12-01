import { Info, Pencil, Plus, Trash2 } from 'lucide-react';
import { useMemo, useState } from 'react';
import { isApiError } from '@/api/client';
import { createLimit, deleteLimit, updateLimit } from '@/api/endpoints';
import {
  qk,
  useApiMutation,
  useCredentials,
  useKeys,
  useLimitStatus,
  useLimits,
  useModels,
  usePools,
  useProjects,
  useProviders,
} from '@/api/queries';
import type {
  Limit,
  LimitCreate,
  LimitMetric,
  LimitScope,
  LimitStatus,
  LimitWindow,
} from '@/api/types';
import { PageHeader } from '@/components/shell/PageHeader';
import { ActionMenu } from '@/components/ui/ActionMenu';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { Drawer } from '@/components/ui/Drawer';
import { EmptyState } from '@/components/ui/EmptyState';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { QuotaMeter } from '@/components/ui/QuotaMeter';
import { Select } from '@/components/ui/Select';
import { LoadingBlock } from '@/components/ui/Skeleton';
import { Switch } from '@/components/ui/Switch';
import { metricUnit } from '@/lib/domain';
import styles from '../pages.module.css';
import l from './limits.module.css';

const SCOPES: { value: LimitScope; label: string }[] = [
  { value: 'gateway', label: 'Gateway (all traffic)' },
  { value: 'project', label: 'Project' },
  { value: 'key', label: 'Virtual key' },
  { value: 'provider', label: 'Provider' },
  { value: 'credential', label: 'Credential' },
  { value: 'pool', label: 'Quota pool' },
  { value: 'model', label: 'Model' },
];
const METRICS: { value: LimitMetric; label: string }[] = [
  { value: 'requests', label: 'Requests' },
  { value: 'input_tokens', label: 'Input tokens' },
  { value: 'output_tokens', label: 'Output tokens' },
  { value: 'total_tokens', label: 'Total tokens' },
  { value: 'cost_micro_usd', label: 'Cost (µUSD)' },
  { value: 'concurrent', label: 'Concurrent requests' },
];
const WINDOWS: { value: LimitWindow; label: string }[] = [
  { value: 'minute', label: 'Per minute' },
  { value: 'hour', label: 'Per hour' },
  { value: 'day', label: 'Per day' },
  { value: 'month', label: 'Per month' },
  { value: 'rolling', label: 'Rolling (N seconds)' },
  { value: 'none', label: 'No window (lifetime / concurrency)' },
];

function useScopeOptions() {
  const projects = useProjects();
  const keys = useKeys({ include_revoked: false });
  const providers = useProviders();
  const credentials = useCredentials();
  const pools = usePools();
  const models = useModels();
  return useMemo(() => {
    const opts: Record<LimitScope, { value: string; label: string }[]> = {
      gateway: [],
      project: (projects.data?.items ?? []).map((p) => ({ value: p.id, label: p.name })),
      key: (keys.data?.items ?? []).map((k) => ({
        value: k.id,
        label: `${k.name} (${k.masked_token})`,
      })),
      provider: (providers.data?.items ?? []).map((p) => ({
        value: p.slug,
        label: p.display_name,
      })),
      credential: (credentials.data?.items ?? []).map((c) => ({
        value: c.id,
        label: `${c.name} (${c.provider_slug})`,
      })),
      pool: (pools.data?.items ?? []).map((p) => ({ value: p.id, label: p.name })),
      model: (models.data?.items ?? []).map((m) => ({
        value: m.id,
        label: `${m.provider_slug}/${m.model_id}`,
      })),
    };
    return opts;
  }, [projects.data, keys.data, providers.data, credentials.data, pools.data, models.data]);
}

function scopeLabel(
  type: string,
  id: string | null,
  opts: ReturnType<typeof useScopeOptions>,
): string {
  if (type === 'gateway') return 'Gateway';
  const found = (opts[type as LimitScope] as { value: string; label: string }[] | undefined)?.find(
    (o) => o.value === id,
  );
  return `${SCOPES.find((s) => s.value === type)?.label ?? type}: ${found?.label ?? id ?? '—'}`;
}

function windowLabel(x: Limit): string {
  if (x.window_kind === 'rolling') return `rolling ${x.window_seconds ?? '?'} s`;
  if (x.window_kind === 'none') return 'no window';
  const tz =
    x.timezone !== 'UTC' || x.reset_offset_minutes
      ? ` · ${x.timezone}${x.reset_offset_minutes ? ` +${x.reset_offset_minutes}m` : ''}`
      : '';
  return `per ${x.window_kind}${tz}`;
}

export default function LimitsPage() {
  const limits = useLimits();
  const status = useLimitStatus();
  const opts = useScopeOptions();
  const [edit, setEdit] = useState<{ limit: Limit | null } | null>(null);
  const [del, setDel] = useState<Limit | null>(null);
  const toggle = useApiMutation((x: Limit) => updateLimit(x.id, { enabled: !x.enabled }), {
    invalidate: [qk.limits, qk.limitStatus],
    success: (x) => `${x.name} ${x.enabled ? 'enabled' : 'disabled'}`,
  });
  const statusOf = (id: string): LimitStatus | undefined =>
    status.data?.find((s) => s.limit_id === id);

  return (
    <>
      <PageHeader
        title="Limits & Reserves"
        description="Caps enforced before any provider call, per scope and window, with optional protected reserves."
        actions={
          <Button
            variant="primary"
            iconStart={<Plus size={15} />}
            onClick={() => setEdit({ limit: null })}
          >
            New limit
          </Button>
        }
      />
      <div className={styles.stack}>
        <ReserveExplainer />
        {limits.isError ? (
          <ErrorState
            error={limits.error}
            title="Could not load limits"
            onRetry={() => void limits.refetch()}
          />
        ) : null}
        {limits.isPending ? <LoadingBlock label="Loading limits" /> : null}
        {limits.data && limits.data.items.length === 0 ? (
          <Panel>
            <EmptyState
              title="No limits yet"
              description="Without limits, Keyladder still honours provider 429s and cooldowns, but cannot keep you under a free tier before it runs out."
              action={
                <Button variant="primary" onClick={() => setEdit({ limit: null })}>
                  Create a limit
                </Button>
              }
            />
          </Panel>
        ) : null}
        <div className={l.cards}>
          {(limits.data?.items ?? []).map((x) => {
            const st = statusOf(x.id);
            return (
              <Panel
                key={x.id}
                title={x.name}
                level={2}
                pinActions
                className={l.card}
                description={
                  <>
                    {scopeLabel(x.scope_type, x.scope_id, opts)} ·{' '}
                    <span className={l.nowrap}>{windowLabel(x)}</span>
                    {x.source === 'provider' ? ' · mirrors a provider limit' : ''}
                  </>
                }
                actions={
                  <span className={styles.row}>
                    <Switch
                      checked={x.enabled}
                      onCheckedChange={() => toggle.mutate(x)}
                      label={<span className="sr-only">{x.name} enabled</span>}
                    />
                    <ActionMenu
                      label={`Actions for ${x.name}`}
                      items={[
                        {
                          label: 'Edit…',
                          icon: <Pencil size={15} />,
                          onSelect: () => setEdit({ limit: x }),
                        },
                        {
                          label: 'Delete…',
                          icon: <Trash2 size={15} />,
                          destructive: true,
                          onSelect: () => setDel(x),
                        },
                      ]}
                    />
                  </span>
                }
              >
                {!x.enabled ? (
                  <p className={styles.muted}>
                    <Badge tone="neutral" dashed>
                      disabled
                    </Badge>{' '}
                    Not enforced.
                  </p>
                ) : null}
                {st ? (
                  <QuotaMeter
                    label={<span className="sr-only">{x.name}</span>}
                    used={st.used.effective}
                    cap={st.cap}
                    reserve={st.reserve}
                    unit={metricUnit(st.metric)}
                    confidence={
                      st.used.uncertain > 0
                        ? 'uncertain'
                        : st.used.reserved > 0
                          ? 'estimated'
                          : 'observed'
                    }
                    uncertain={st.used.uncertain}
                    resetsAt={
                      st.next_reset
                        ? new Date(st.next_reset)
                        : st.window_kind === 'none'
                          ? null
                          : undefined
                    }
                    timeZone={x.timezone}
                  />
                ) : status.isPending ? (
                  <LoadingBlock label="Loading usage" lines={2} />
                ) : (
                  <p className={styles.muted}>No usage data.</p>
                )}
                {x.description ? <p className={styles.small}>{x.description}</p> : null}
              </Panel>
            );
          })}
        </div>
      </div>
      <LimitDrawer state={edit} onClose={() => setEdit(null)} opts={opts} />
      <DeleteLimit limit={del} onClose={() => setDel(null)} />
    </>
  );
}

function ReserveExplainer() {
  return (
    <div className={styles.callout}>
      <Info size={16} aria-hidden="true" />
      <div className={l.explainer}>
        <p>
          <strong>Protected reserve.</strong> A limit of{' '}
          <strong>20 requests/day with 5 reserved</strong> lets ordinary keys make 15 requests; the
          last 5 are kept for keys whose project <em>and</em> key both allow reserve use. Nobody
          exceeds 20. Usage counts admitted attempts, including reservations in flight and uncertain
          ones (the provider may have billed them).
        </p>
        <div className={l.example} aria-hidden="true">
          <QuotaMeter
            label="Example: 15 of 20 used"
            used={15}
            cap={20}
            reserve={5}
            resetsAt={undefined}
          />
        </div>
      </div>
    </div>
  );
}

interface Form {
  name: string;
  description: string;
  scope_type: LimitScope;
  scope_id: string;
  metric: LimitMetric;
  window_kind: LimitWindow;
  window_seconds: string;
  timezone: string;
  reset_offset_minutes: string;
  cap: string;
  reserve: string;
  enabled: boolean;
  source: 'user' | 'provider';
}

function toForm(x: Limit | null): Form {
  return {
    name: x?.name ?? '',
    description: x?.description ?? '',
    scope_type: (x?.scope_type as LimitScope | undefined) ?? 'gateway',
    scope_id: x?.scope_id ?? '',
    metric: (x?.metric as LimitMetric | undefined) ?? 'requests',
    window_kind: (x?.window_kind as LimitWindow | undefined) ?? 'day',
    window_seconds: x?.window_seconds ? String(x.window_seconds) : '',
    timezone: x?.timezone ?? 'UTC',
    reset_offset_minutes: String(x?.reset_offset_minutes ?? 0),
    cap: x ? String(x.cap) : '',
    reserve: String(x?.reserve ?? 0),
    enabled: x?.enabled ?? true,
    source: (x?.source as 'user' | 'provider' | undefined) ?? 'user',
  };
}

/** Client-side checks mirroring the server's (the server validates again). */
function validateLimit(f: Form): Record<string, string> {
  const e: Record<string, string> = {};
  if (!f.name.trim()) e.name = 'Name the limit.';
  if (f.scope_type !== 'gateway' && !f.scope_id) e.scope_id = 'Choose what the limit applies to.';
  const cap = Number(f.cap);
  const reserve = Number(f.reserve || 0);
  if (!f.cap || !Number.isInteger(cap) || cap < 1) e.cap = 'Cap must be a whole number ≥ 1.';
  if (!Number.isInteger(reserve) || reserve < 0) e.reserve = 'Reserve must be a whole number ≥ 0.';
  else if (!e.cap && reserve > cap) e.reserve = 'Reserve cannot exceed the cap.';
  if (f.metric === 'concurrent' && f.window_kind !== 'none')
    e.window_kind = 'Concurrency limits use “No window”.';
  if (f.window_kind === 'rolling' && !(Number(f.window_seconds) > 0))
    e.window_seconds = 'Give the rolling window in seconds.';
  return e;
}

const zones = (() => {
  try {
    return Intl.supportedValuesOf('timeZone');
  } catch {
    return ['UTC'];
  }
})();

function LimitDrawer({
  state,
  onClose,
  opts,
}: {
  state: { limit: Limit | null } | null;
  onClose: () => void;
  opts: ReturnType<typeof useScopeOptions>;
}) {
  return (
    <Drawer
      open={state !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={state?.limit ? `Edit ${state.limit.name}` : 'New limit'}
      width="md"
    >
      {state ? <LimitForm limit={state.limit} opts={opts} onDone={onClose} /> : null}
    </Drawer>
  );
}

function LimitForm({
  limit,
  opts,
  onDone,
}: {
  limit: Limit | null;
  opts: ReturnType<typeof useScopeOptions>;
  onDone: () => void;
}) {
  const [f, setF] = useState<Form>(() => toForm(limit));
  const [local, setLocal] = useState<Record<string, string>>({});
  const set = (p: Partial<Form>) => setF((prev) => ({ ...prev, ...p }));
  const m = useApiMutation(
    (body: LimitCreate) =>
      limit
        ? updateLimit(limit.id, {
            name: body.name,
            description: body.description ?? '',
            cap: body.cap,
            reserve: body.reserve ?? 0,
            window_kind: body.window_kind,
            window_seconds: body.window_seconds ?? null,
            timezone: body.timezone ?? 'UTC',
            reset_offset_minutes: body.reset_offset_minutes ?? 0,
            enabled: body.enabled ?? true,
            source: body.source ?? 'user',
          })
        : createLimit(body),
    {
      invalidate: [qk.limits, qk.limitStatus],
      success: limit ? 'Limit updated' : 'Limit created',
      errorToast: false,
    },
  );
  const errors = { ...(isApiError(m.error) ? m.error.fieldErrors : {}), ...local };
  const calendar = ['day', 'month', 'hour'].includes(f.window_kind);
  const capN = Number(f.cap) || 0;
  const reserveN = Math.min(Number(f.reserve) || 0, capN);

  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        const v = validateLimit(f);
        setLocal(v);
        if (Object.keys(v).length) return;
        m.mutate(
          {
            name: f.name.trim(),
            description: f.description.trim(),
            scope_type: f.scope_type,
            scope_id: f.scope_type === 'gateway' ? null : f.scope_id,
            metric: f.metric,
            window_kind: f.window_kind,
            window_seconds: f.window_kind === 'rolling' ? Number(f.window_seconds) : null,
            timezone: f.timezone || 'UTC',
            reset_offset_minutes: Number(f.reset_offset_minutes) || 0,
            cap: Number(f.cap),
            reserve: Number(f.reserve) || 0,
            enabled: f.enabled,
            source: f.source,
          },
          { onSuccess: onDone },
        );
      }}
    >
      {m.error && !Object.keys(isApiError(m.error) ? m.error.fieldErrors : {}).length ? (
        <ErrorState error={m.error} title="Not saved" compact />
      ) : null}
      <FormField label="Name" required error={errors.name}>
        <Input value={f.name} onChange={(e) => set({ name: e.target.value })} />
      </FormField>
      <div className={styles.formRow}>
        <FormField
          label="Applies to"
          required
          error={errors.scope_type}
          help={limit ? 'Scope cannot change; create a new limit instead.' : undefined}
        >
          <Select
            value={f.scope_type}
            disabled={Boolean(limit)}
            onChange={(e) => set({ scope_type: e.target.value as LimitScope, scope_id: '' })}
            options={SCOPES}
          />
        </FormField>
        {f.scope_type !== 'gateway' ? (
          <FormField label="Which one" required error={errors.scope_id}>
            <Select
              value={f.scope_id}
              disabled={Boolean(limit)}
              onChange={(e) => set({ scope_id: e.target.value })}
              placeholder="Choose…"
              options={opts[f.scope_type]}
            />
          </FormField>
        ) : null}
      </div>
      <div className={styles.formRow}>
        <FormField label="Metric" required error={errors.metric}>
          <Select
            value={f.metric}
            disabled={Boolean(limit)}
            onChange={(e) => {
              const metric = e.target.value as LimitMetric;
              set(metric === 'concurrent' ? { metric, window_kind: 'none' } : { metric });
            }}
            options={METRICS}
          />
        </FormField>
        <FormField label="Window" required error={errors.window_kind}>
          <Select
            value={f.window_kind}
            onChange={(e) => set({ window_kind: e.target.value as LimitWindow })}
            options={WINDOWS}
          />
        </FormField>
      </div>
      {f.window_kind === 'rolling' ? (
        <FormField label="Rolling window (seconds)" required error={errors.window_seconds}>
          <Input
            type="number"
            min={1}
            value={f.window_seconds}
            onChange={(e) => set({ window_seconds: e.target.value })}
          />
        </FormField>
      ) : null}
      {calendar ? (
        <div className={styles.formRow}>
          <FormField
            label="Timezone"
            error={errors.timezone}
            help="When the provider resets (e.g. Gemini’s daily quota resets at midnight America/Los_Angeles)."
          >
            <Input
              value={f.timezone}
              onChange={(e) => set({ timezone: e.target.value })}
              list="kl-zones"
              mono
            />
          </FormField>
          <FormField
            label="Reset offset (minutes)"
            error={errors.reset_offset_minutes}
            help="After local midnight / the hour."
          >
            <Input
              type="number"
              min={0}
              value={f.reset_offset_minutes}
              onChange={(e) => set({ reset_offset_minutes: e.target.value })}
            />
          </FormField>
          <datalist id="kl-zones">
            {zones.map((z) => (
              <option key={z} value={z} />
            ))}
          </datalist>
        </div>
      ) : null}
      <div className={styles.formRow}>
        <FormField
          label="Cap"
          required
          error={errors.cap}
          help={`Maximum ${metricUnit(f.metric)} per window.`}
        >
          <Input
            type="number"
            min={1}
            value={f.cap}
            onChange={(e) => set({ cap: e.target.value })}
          />
        </FormField>
        <FormField
          label="Protected reserve"
          error={errors.reserve}
          help="Part of the cap only reserve-entitled callers may use."
        >
          <Input
            type="number"
            min={0}
            value={f.reserve}
            onChange={(e) => set({ reserve: e.target.value })}
          />
        </FormField>
      </div>
      {capN > 0 ? (
        <div className={l.preview}>
          <QuotaMeter
            label={`Preview: ordinary keys get ${capN - reserveN}, reserve-entitled keys get all ${capN}`}
            used={0}
            cap={capN}
            reserve={reserveN}
            unit={metricUnit(f.metric)}
          />
        </div>
      ) : null}
      <FormField label="Description" error={errors.description}>
        <Input value={f.description} onChange={(e) => set({ description: e.target.value })} />
      </FormField>
      <Checkbox
        label="Mirrors a provider-side limit"
        description="Documents that this cap copies the provider’s own quota (still enforced by Keyladder)."
        checked={f.source === 'provider'}
        onChange={(e) => set({ source: e.target.checked ? 'provider' : 'user' })}
      />
      <Checkbox
        label="Enabled"
        checked={f.enabled}
        onChange={(e) => set({ enabled: e.target.checked })}
      />
      <div className={styles.formActions}>
        <Button onClick={onDone}>Cancel</Button>
        <Button variant="primary" type="submit" pending={m.isPending}>
          {limit ? 'Save limit' : 'Create limit'}
        </Button>
      </div>
    </form>
  );
}

function DeleteLimit({ limit, onClose }: { limit: Limit | null; onClose: () => void }) {
  const m = useApiMutation((x: Limit) => deleteLimit(x.id), {
    invalidate: [qk.limits, qk.limitStatus],
    success: (_d, x) => `${x.name} deleted`,
    errorToast: false,
  });
  return (
    <ConfirmDialog
      open={limit !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={`Delete limit ${limit?.name ?? ''}?`}
      description="Traffic is no longer checked against this cap. Ledger history is kept."
      confirmLabel="Delete limit"
      destructive
      confirmPhrase={limit?.name}
      onConfirm={async () => {
        if (limit) await m.mutateAsync(limit);
      }}
    />
  );
}
