import { ChevronDown, ChevronUp, Plus, X } from 'lucide-react';
import { useState } from 'react';
import { isApiError } from '@/api/client';
import { createRoute, updateRoute } from '@/api/endpoints';
import { qk, useApiMutation, useCredentials, useModels, useProviders } from '@/api/queries';
import type { Route } from '@/api/types';
import type { RouteConfig, RouteTarget } from '@/api/untyped';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { IconButton } from '@/components/ui/IconButton';
import { Input } from '@/components/ui/Input';
import { Select } from '@/components/ui/Select';
import { Tabs } from '@/components/ui/Tabs';
import { Textarea } from '@/components/ui/Textarea';
import styles from '../pages.module.css';
import r from './routes.module.css';

const STRATEGIES = [
  { value: 'priority', label: 'priority — ladder order' },
  { value: 'round_robin', label: 'round_robin — rotate survivors' },
  { value: 'weighted', label: 'weighted — by target weight' },
  { value: 'latency', label: 'latency — fastest first' },
  { value: 'cost', label: 'cost — cheapest first' },
  { value: 'reliability', label: 'reliability — most successful first' },
];

const DEFAULT_CONFIG: RouteConfig = {
  version: 1,
  strategy: 'priority',
  targets: [{ provider: null, model: null, credentials: null, weight: null }],
  filters: { free_only: false, min_quality_tier: null, providers_allow: null, providers_deny: [] },
  max_attempts: 3,
  deadline_ms: 60000,
  allow_model_fallback: true,
  allow_paid_fallback: false,
  unknown_capability: null,
  retry_uncertain: false,
  stream_first_byte_timeout_ms: 30000,
};

export function RouteEditor({ route, onDone }: { route: Route | null; onDone: () => void }) {
  const [name, setName] = useState(route?.name ?? '');
  const [description, setDescription] = useState(route?.description ?? '');
  const [comment, setComment] = useState('');
  const [config, setConfig] = useState<RouteConfig>(() => ({
    ...DEFAULT_CONFIG,
    ...(route?.current_version?.config ?? {}),
  }));
  const [mode, setMode] = useState('simple');
  const [json, setJson] = useState(() => JSON.stringify(config, null, 2));
  const [jsonError, setJsonError] = useState<string | null>(null);

  const m = useApiMutation(
    (cfg: RouteConfig) =>
      route
        ? updateRoute(route.id, {
            config: cfg,
            description,
            comment: comment || 'edited in dashboard',
          })
        : createRoute({
            name: name.trim(),
            description,
            config: cfg,
            comment: comment || 'created in dashboard',
            enabled: true,
          }),
    {
      invalidate: [qk.routes],
      success: route ? 'Route saved as a new version' : 'Route created',
      errorToast: false,
    },
  );

  function switchMode(next: string) {
    if (next === 'json') {
      setJson(JSON.stringify(config, null, 2));
      setJsonError(null);
      setMode(next);
      return;
    }
    try {
      const parsed = JSON.parse(json) as RouteConfig;
      setConfig({ ...DEFAULT_CONFIG, ...parsed });
      setJsonError(null);
      setMode(next);
    } catch (e) {
      setJsonError(
        `Fix the JSON before switching back: ${e instanceof Error ? e.message : 'invalid JSON'}`,
      );
    }
  }

  function save() {
    let cfg = config;
    if (mode === 'json') {
      try {
        cfg = JSON.parse(json) as RouteConfig;
      } catch (e) {
        setJsonError(e instanceof Error ? e.message : 'invalid JSON');
        return;
      }
    }
    m.mutate(cfg, { onSuccess: onDone });
  }

  const details =
    isApiError(m.error) && Array.isArray(m.error.details)
      ? (m.error.details as { loc?: unknown; msg?: string }[])
      : [];

  return (
    <div className={styles.form}>
      <div className={styles.formRow}>
        <FormField
          label="Name"
          required
          help={route ? 'Names cannot change.' : 'What clients send as model, e.g. coder.'}
        >
          <Input
            value={name}
            onChange={(e) => setName(e.target.value)}
            readOnly={Boolean(route)}
            mono
          />
        </FormField>
        <FormField label="Description">
          <Input value={description} onChange={(e) => setDescription(e.target.value)} />
        </FormField>
      </div>
      <Tabs
        label="Editor mode"
        value={mode}
        onValueChange={switchMode}
        items={[
          {
            value: 'simple',
            label: 'Simple',
            content: <SimpleEditor config={config} setConfig={setConfig} />,
          },
          {
            value: 'json',
            label: 'Advanced (JSON)',
            content: (
              <FormField
                label="Route configuration (version 1)"
                error={jsonError ?? undefined}
                help="Validated by the gateway when you save; see docs/routing.md."
              >
                <Textarea
                  rows={22}
                  mono
                  value={json}
                  onChange={(e) => {
                    setJson(e.target.value);
                    setJsonError(null);
                  }}
                  spellCheck={false}
                />
              </FormField>
            ),
          },
        ]}
      />
      {jsonError && mode !== 'json' ? <p className={styles.small}>{jsonError}</p> : null}
      {m.error ? (
        <ErrorState
          error={m.error}
          title="The gateway rejected this configuration"
          remedy={
            details.length ? (
              <ul>
                {details.map((d, i) => (
                  <li key={i}>
                    <code>{String(d.loc)}</code>: {d.msg}
                  </li>
                ))}
              </ul>
            ) : undefined
          }
          compact
        />
      ) : null}
      <FormField label="Change note" help="Stored with the version.">
        <Input value={comment} onChange={(e) => setComment(e.target.value)} />
      </FormField>
      <div className={styles.formActions}>
        <Button onClick={onDone}>Cancel</Button>
        <Button variant="primary" pending={m.isPending} disabled={!name.trim()} onClick={save}>
          {route ? 'Save new version' : 'Create route'}
        </Button>
      </div>
    </div>
  );
}

function SimpleEditor({
  config,
  setConfig,
}: {
  config: RouteConfig;
  setConfig: (c: RouteConfig) => void;
}) {
  const providers = useProviders();
  const models = useModels({ enabled: true });
  const credentials = useCredentials();
  const targets = config.targets ?? [];
  const set = (p: Partial<RouteConfig>) => setConfig({ ...config, ...p });
  const setTarget = (i: number, p: Partial<RouteTarget>) =>
    set({ targets: targets.map((t, j) => (j === i ? { ...t, ...p } : t)) });
  const move = (i: number, d: -1 | 1) => {
    const next = [...targets];
    const [x] = next.splice(i, 1);
    if (x) next.splice(i + d, 0, x);
    set({ targets: next });
  };
  const filters = config.filters ?? {};

  return (
    <div className={styles.form}>
      <div className={styles.formRow}>
        <FormField label="Strategy">
          <Select
            value={config.strategy ?? 'priority'}
            onChange={(e) => set({ strategy: e.target.value })}
            options={STRATEGIES}
          />
        </FormField>
        <FormField label="Max attempts" help="Upstream dispatches, 1–10.">
          <Input
            type="number"
            min={1}
            max={10}
            value={config.max_attempts ?? 3}
            onChange={(e) => set({ max_attempts: Number(e.target.value) })}
          />
        </FormField>
        <FormField label="Deadline (ms)" help="Whole request, all attempts.">
          <Input
            type="number"
            min={1000}
            value={config.deadline_ms ?? ''}
            onChange={(e) => set({ deadline_ms: e.target.value ? Number(e.target.value) : null })}
          />
        </FormField>
      </div>

      <fieldset className={styles.fieldset}>
        <legend>Targets, tried in this order</legend>
        <p className={styles.small}>
          Each target selects deployments (provider and/or model, optionally specific credentials);
          inside a target, credential priority applies. An empty target matches every deployment.
        </p>
        <ol className={r.targets}>
          {targets.map((t, i) => {
            const provModels = (models.data?.items ?? []).filter(
              (m) => !t.provider || m.provider_slug === t.provider,
            );
            const listId = `kl-route-models-${i}`;
            return (
              <li key={i} className={r.target}>
                <span className={r.index} aria-hidden="true">
                  {i + 1}
                </span>
                <div className={r.targetFields}>
                  <FormField label={`Target ${i + 1} provider`}>
                    <Select
                      value={t.provider ?? ''}
                      onChange={(e) => setTarget(i, { provider: e.target.value || null })}
                      placeholder="Any provider"
                      options={(providers.data?.items ?? []).map((p) => ({
                        value: p.slug,
                        label: p.display_name,
                      }))}
                    />
                  </FormField>
                  <FormField label="Model">
                    <Input
                      value={t.model ?? ''}
                      onChange={(e) => setTarget(i, { model: e.target.value || null })}
                      list={listId}
                      mono
                      placeholder="any"
                    />
                  </FormField>
                  <datalist id={listId}>
                    {provModels.map((m) => (
                      <option key={m.id} value={m.model_id} />
                    ))}
                  </datalist>
                  <FormField label="Credentials" help="Comma-separated names; empty = all.">
                    <Input
                      value={(t.credentials ?? []).join(', ')}
                      onChange={(e) => {
                        const list = e.target.value
                          .split(',')
                          .map((s) => s.trim())
                          .filter(Boolean);
                        setTarget(i, { credentials: list.length ? list : null });
                      }}
                      list={`kl-route-creds-${i}`}
                    />
                  </FormField>
                  <datalist id={`kl-route-creds-${i}`}>
                    {(credentials.data?.items ?? [])
                      .filter((c) => !t.provider || c.provider_slug === t.provider)
                      .map((c) => (
                        <option key={c.id} value={c.name} />
                      ))}
                  </datalist>
                  {config.strategy === 'weighted' ? (
                    <FormField label="Weight">
                      <Input
                        type="number"
                        min={1}
                        value={t.weight ?? 1}
                        onChange={(e) => setTarget(i, { weight: Number(e.target.value) })}
                      />
                    </FormField>
                  ) : null}
                </div>
                <div className={r.targetActions}>
                  <IconButton
                    size="sm"
                    label={`Move target ${i + 1} up`}
                    icon={<ChevronUp />}
                    disabled={i === 0}
                    onClick={() => move(i, -1)}
                    tooltip={false}
                  />
                  <IconButton
                    size="sm"
                    label={`Move target ${i + 1} down`}
                    icon={<ChevronDown />}
                    disabled={i === targets.length - 1}
                    onClick={() => move(i, 1)}
                    tooltip={false}
                  />
                  <IconButton
                    size="sm"
                    label={`Remove target ${i + 1}`}
                    icon={<X />}
                    disabled={targets.length === 1}
                    onClick={() => set({ targets: targets.filter((_, j) => j !== i) })}
                    tooltip={false}
                  />
                </div>
              </li>
            );
          })}
        </ol>
        <div>
          <Button
            size="sm"
            iconStart={<Plus size={14} />}
            onClick={() =>
              set({
                targets: [
                  ...targets,
                  { provider: null, model: null, credentials: null, weight: null },
                ],
              })
            }
          >
            Add target
          </Button>
        </div>
      </fieldset>

      <fieldset className={styles.fieldset}>
        <legend>Filters and policy</legend>
        <Checkbox
          label="Free deployments only"
          checked={Boolean(filters.free_only)}
          onChange={(e) => set({ filters: { ...filters, free_only: e.target.checked } })}
        />
        <Checkbox
          label="Allow paid fallback"
          description="Off: a free request never silently becomes paid, even when free candidates are cooling down."
          checked={Boolean(config.allow_paid_fallback)}
          onChange={(e) => set({ allow_paid_fallback: e.target.checked })}
        />
        <Checkbox
          label="Allow model fallback"
          description="Off: only the first eligible model’s deployments are tried."
          checked={config.allow_model_fallback !== false}
          onChange={(e) => set({ allow_model_fallback: e.target.checked })}
        />
        <Checkbox
          label="Retry after uncertain timeouts"
          description="Allows fallback after a read timeout. The first provider may already have billed the request."
          checked={Boolean(config.retry_uncertain)}
          onChange={(e) => set({ retry_uncertain: e.target.checked })}
        />
        <div className={styles.formRow}>
          <FormField
            label="Unknown capability"
            help="When a required capability is inferred/unknown."
          >
            <Select
              value={config.unknown_capability ?? ''}
              onChange={(e) =>
                set({
                  unknown_capability: (e.target.value || null) as RouteConfig['unknown_capability'],
                })
              }
              placeholder="Use gateway policy"
              options={[
                { value: 'reject', label: 'Reject (safe)' },
                { value: 'allow', label: 'Allow (try anyway)' },
              ]}
            />
          </FormField>
          <FormField label="Minimum quality tier">
            <Input
              type="number"
              min={0}
              value={filters.min_quality_tier ?? ''}
              onChange={(e) =>
                set({
                  filters: {
                    ...filters,
                    min_quality_tier: e.target.value ? Number(e.target.value) : null,
                  },
                })
              }
            />
          </FormField>
          <FormField label="Exclude providers" help="Comma-separated slugs.">
            <Input
              value={(filters.providers_deny ?? []).join(', ')}
              onChange={(e) =>
                set({
                  filters: {
                    ...filters,
                    providers_deny: e.target.value
                      .split(',')
                      .map((s) => s.trim())
                      .filter(Boolean),
                  },
                })
              }
              mono
            />
          </FormField>
          <FormField label="First-byte timeout (ms)" help="Streams only.">
            <Input
              type="number"
              min={1000}
              value={config.stream_first_byte_timeout_ms ?? ''}
              onChange={(e) =>
                set({
                  stream_first_byte_timeout_ms: e.target.value ? Number(e.target.value) : null,
                })
              }
            />
          </FormField>
        </div>
      </fieldset>
    </div>
  );
}
