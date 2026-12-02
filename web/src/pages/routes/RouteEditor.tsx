import { ChevronDown, ChevronUp, FlaskConical, Plus, Send, Trash2, X } from 'lucide-react';
import { useState } from 'react';
import type { SubmitEvent } from 'react';
import { isApiError } from '@/api/client';
import {
  createRoute,
  discardRouteDraft,
  publishRoute,
  saveRouteDraft,
  simulate,
  updateRoute,
} from '@/api/endpoints';
import {
  qk,
  useApiMutation,
  useCredentials,
  useModels,
  useProjects,
  useProviders,
} from '@/api/queries';
import type { PublishCheck, PublishIn, Route } from '@/api/types';
import type { RouteConfig, RouteTarget, SimulateResult } from '@/api/untyped';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { Dialog } from '@/components/ui/Dialog';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { IconButton } from '@/components/ui/IconButton';
import { Input } from '@/components/ui/Input';
import { Select } from '@/components/ui/Select';
import { Tabs } from '@/components/ui/Tabs';
import { Textarea } from '@/components/ui/Textarea';
import { hasChanges, jsonDiff } from '@/lib/diff';
import { planErrorText, reasonText } from '@/lib/domain';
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
  return route ? <DraftEditor route={route} onDone={onDone} /> : <NewRoute onDone={onDone} />;
}

/** Config editor shared by both modes: the simple form and the raw JSON, kept in sync. */
function useConfigEditor(initial: RouteConfig) {
  const [config, setConfig] = useState<RouteConfig>(() => ({ ...DEFAULT_CONFIG, ...initial }));
  const [mode, setMode] = useState('simple');
  const [json, setJson] = useState(() =>
    JSON.stringify({ ...DEFAULT_CONFIG, ...initial }, null, 2),
  );
  const [jsonError, setJsonError] = useState<string | null>(null);

  function switchMode(next: string) {
    if (next === 'json') {
      setJson(JSON.stringify(config, null, 2));
      setJsonError(null);
      setMode(next);
      return;
    }
    if (mode !== 'json') {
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
        `Fix the JSON before switching tabs: ${e instanceof Error ? e.message : 'invalid JSON'}`,
      );
    }
  }

  /** The config as currently edited, or null (with an error shown) when the JSON does not parse. */
  function current(): RouteConfig | null {
    if (mode !== 'json') return config;
    try {
      return JSON.parse(json) as RouteConfig;
    } catch (e) {
      setJsonError(e instanceof Error ? e.message : 'invalid JSON');
      return null;
    }
  }

  const tabs = [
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
          help="Validated by the gateway; see docs/routing.md."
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
  ];
  return { config, mode, switchMode, current, tabs, jsonError };
}

function validationDetails(error: unknown) {
  return isApiError(error) && Array.isArray(error.details)
    ? (error.details as { loc?: unknown; msg?: string }[]).filter((d) => d.msg)
    : [];
}

function RejectedConfig({ error }: { error: unknown }) {
  const details = validationDetails(error);
  return (
    <ErrorState
      error={error}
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
  );
}

/** A new route is published as v1 on create (there is no traffic on it yet). */
function NewRoute({ onDone }: { onDone: () => void }) {
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [comment, setComment] = useState('');
  const ed = useConfigEditor({});
  const m = useApiMutation(
    (cfg: RouteConfig) =>
      createRoute({
        name: name.trim(),
        description,
        config: cfg,
        comment: comment || 'created in dashboard',
        enabled: true,
      }),
    { invalidate: [qk.routes], success: 'Route created', errorToast: false },
  );
  function save() {
    const cfg = ed.current();
    if (cfg) m.mutate(cfg, { onSuccess: onDone });
  }
  return (
    <div className={styles.form}>
      <div className={styles.formRow}>
        <FormField label="Name" required help="What clients send as model, e.g. coder.">
          <Input value={name} onChange={(e) => setName(e.target.value)} mono />
        </FormField>
        <FormField label="Description">
          <Input value={description} onChange={(e) => setDescription(e.target.value)} />
        </FormField>
      </div>
      <Tabs label="Editor mode" value={ed.mode} onValueChange={ed.switchMode} items={ed.tabs} />
      {ed.jsonError && ed.mode !== 'json' ? <p className={styles.small}>{ed.jsonError}</p> : null}
      {m.error ? <RejectedConfig error={m.error} /> : null}
      <FormField label="Change note" help="Stored with version 1.">
        <Input value={comment} onChange={(e) => setComment(e.target.value)} />
      </FormField>
      <div className={styles.formActions}>
        <Button onClick={onDone}>Cancel</Button>
        <Button variant="primary" pending={m.isPending} disabled={!name.trim()} onClick={save}>
          Create route
        </Button>
      </div>
    </div>
  );
}

/**
 * An existing route is edited as a draft (ADR 0010): saving never affects traffic; publishing runs the
 * gateway's validation and synthetic checks and needs a comment. The published config stays visible
 * next to the draft, with a diff.
 */
function DraftEditor({ route, onDone }: { route: Route; onDone: () => void }) {
  // Defaults filled in the same way as the editor's, so the diff shows real changes only (the gateway
  // stores normalised configs, which already carry every field).
  const published: RouteConfig | undefined = route.current_version
    ? { ...DEFAULT_CONFIG, ...route.current_version.config }
    : undefined;
  const [description, setDescription] = useState(route.description);
  const [note, setNote] = useState(route.draft?.comment ?? '');
  const ed = useConfigEditor(route.draft?.config ?? published ?? {});
  const [publishing, setPublishing] = useState(false);
  const projects = useProjects();
  const [projectId, setProjectId] = useState('');
  const simProject = projectId || projects.data?.items[0]?.id || '';
  const invalidate = [qk.routes, qk.routeVersions(route.id)];

  const persist = async (cfg: RouteConfig) => {
    if (description !== route.description) await updateRoute(route.id, { description });
    return saveRouteDraft(route.id, { config: cfg, comment: note });
  };
  const save = useApiMutation(persist, {
    invalidate,
    success: 'Draft saved. Live traffic still uses the published version.',
    errorToast: false,
  });
  const discard = useApiMutation(() => discardRouteDraft(route.id), {
    invalidate,
    success: 'Draft discarded',
  });
  const sim = useApiMutation(
    (cfg: RouteConfig) =>
      simulate({ project_id: simProject, model: route.name, route_config: cfg }),
    { errorToast: false },
  );

  const draftNow = ed.mode === 'json' ? undefined : ed.config;
  const diff = jsonDiff(published, draftNow ?? published);

  const tabs = [
    ...ed.tabs,
    {
      value: 'compare',
      label: hasChanges(diff) ? 'Published vs draft •' : 'Published vs draft',
      content: (
        <Compare
          published={published}
          draft={
            draftNow ?? (route.draft ? { ...DEFAULT_CONFIG, ...route.draft.config } : undefined)
          }
        />
      ),
    },
  ];

  return (
    <div className={styles.form}>
      <div className={styles.formRow}>
        <FormField label="Name" help="Names cannot change.">
          <Input value={route.name} readOnly mono />
        </FormField>
        <FormField label="Description">
          <Input value={description} onChange={(e) => setDescription(e.target.value)} />
        </FormField>
      </div>
      <div className={styles.row}>
        <Badge tone="success">published v{route.current_version?.version ?? '—'}</Badge>
        {route.draft ? (
          <Badge tone={route.draft.stale ? 'warning' : 'info'}>
            {route.draft.stale
              ? `draft based on v${route.draft.base_version ?? '—'} (published version changed since)`
              : 'unpublished draft saved'}
          </Badge>
        ) : (
          <Badge>no saved draft</Badge>
        )}
        {route.draft && !route.draft.validation.ok ? (
          <Badge tone="danger">draft does not validate</Badge>
        ) : null}
      </div>
      <Tabs label="Editor mode" value={ed.mode} onValueChange={ed.switchMode} items={tabs} />
      {ed.jsonError && ed.mode !== 'json' ? <p className={styles.small}>{ed.jsonError}</p> : null}
      {save.error ? <RejectedConfig error={save.error} /> : null}
      <FormField label="Draft note" help="A working note kept with the draft.">
        <Input value={note} onChange={(e) => setNote(e.target.value)} />
      </FormField>

      <fieldset className={styles.fieldset}>
        <legend>Simulate the draft</legend>
        <p className={styles.small}>
          Dry-runs the configuration in the editor (saved or not) with the gateway’s own router and
          read-only admission. Nothing is stored and no provider is called.
        </p>
        <div className={styles.toolbar}>
          <FormField label="As project">
            <Select
              value={simProject}
              onChange={(e) => setProjectId(e.target.value)}
              options={(projects.data?.items ?? []).map((p) => ({ value: p.id, label: p.name }))}
            />
          </FormField>
          <div>
            <Button
              iconStart={<FlaskConical size={15} />}
              pending={sim.isPending}
              disabled={!simProject}
              onClick={() => {
                const cfg = ed.current();
                if (cfg) sim.mutate(cfg);
              }}
            >
              Simulate draft
            </Button>
          </div>
        </div>
        {sim.error ? <ErrorState error={sim.error} title="Simulation failed" compact /> : null}
        {sim.data ? <SimulationSummary result={sim.data} /> : null}
      </fieldset>

      <div className={styles.formActions}>
        <Button onClick={onDone}>Close</Button>
        {route.draft ? (
          <Button
            variant="ghost"
            iconStart={<Trash2 size={15} />}
            pending={discard.isPending}
            onClick={() => discard.mutate(undefined, { onSuccess: onDone })}
          >
            Discard draft
          </Button>
        ) : null}
        <Button
          pending={save.isPending}
          onClick={() => {
            const cfg = ed.current();
            if (cfg) save.mutate(cfg);
          }}
        >
          Save draft
        </Button>
        <Button
          variant="primary"
          iconStart={<Send size={15} />}
          onClick={() => {
            if (ed.current()) setPublishing(true);
          }}
        >
          Publish…
        </Button>
      </div>
      <PublishDialog
        open={publishing}
        onOpenChange={setPublishing}
        route={route}
        prepare={async () => {
          const cfg = ed.current();
          if (!cfg) throw new Error('Fix the JSON first');
          await persist(cfg);
        }}
        onPublished={onDone}
      />
    </div>
  );
}

function Compare({ published, draft }: { published: unknown; draft: unknown }) {
  const lines = jsonDiff(published, draft ?? published);
  return (
    <div className={styles.stack}>
      <div className={styles.grid2}>
        <div>
          <h4 className={styles.small}>Published (live)</h4>
          {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
          <pre className={styles.pre} tabIndex={0} aria-label="Published configuration">
            {JSON.stringify(published ?? null, null, 2)}
          </pre>
        </div>
        <div>
          <h4 className={styles.small}>Draft</h4>
          {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
          <pre className={styles.pre} tabIndex={0} aria-label="Draft configuration">
            {JSON.stringify(draft ?? published ?? null, null, 2)}
          </pre>
        </div>
      </div>
      <div>
        <h4 className={styles.small}>
          {hasChanges(lines) ? 'Changes (keys sorted)' : 'No changes from the published version'}
        </h4>
        {hasChanges(lines) ? (
          <pre className={r.diff} aria-label="Differences between published and draft">
            {lines.map((l, i) => (
              <span key={i} className={r[l.kind]} data-kind={l.kind}>
                {l.kind === 'add' ? '+ ' : l.kind === 'del' ? '- ' : '  '}
                {l.text}
                {'\n'}
              </span>
            ))}
          </pre>
        ) : null}
      </div>
    </div>
  );
}

function SimulationSummary({ result }: { result: SimulateResult }) {
  const err = result.error;
  const rejected = result.plan?.rejected ?? [];
  return (
    <div className={styles.stackSm} aria-live="polite">
      {err ? (
        <p>
          <Badge tone="danger">{err.code}</Badge> {planErrorText(err.code)} {err.message}
        </p>
      ) : (
        <p>
          <Badge tone="success">would try</Badge>{' '}
          {(result.would_try ?? []).join(' → ') || 'nothing'}
        </p>
      )}
      {rejected.length ? (
        <ul className={styles.list}>
          {rejected.slice(0, 12).map((x) => (
            <li key={x.deployment_id} className={styles.listItem}>
              <code>{x.label}</code>
              <span className={styles.grow}>{x.reasons.map(reasonText).join('; ')}</span>
            </li>
          ))}
        </ul>
      ) : null}
    </div>
  );
}

function checksFrom(error: unknown): PublishCheck[] {
  if (!isApiError(error) || error.code !== 'publish_checks_failed' || !Array.isArray(error.details))
    return [];
  return error.details as PublishCheck[];
}

function PublishDialog({
  open,
  onOpenChange,
  route,
  prepare,
  onPublished,
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  route: Route;
  prepare: () => Promise<void>;
  onPublished: () => void;
}) {
  const [comment, setComment] = useState('');
  // checks the owner chose not to require for this route (a narrow route on purpose); sent as `waive`
  const [waive, setWaive] = useState<PublishCheck['name'][]>([]);
  const m = useApiMutation(
    async (c: string) => {
      await prepare();
      const body: PublishIn = { comment: c };
      if (waive.length) body.waive = waive as NonNullable<PublishIn['waive']>;
      return publishRoute(route.id, body);
    },
    {
      invalidate: [qk.routes, qk.routeVersions(route.id)],
      success: (rt) => `Published ${rt.name} v${rt.current_version?.version ?? ''}`,
      errorToast: false,
    },
  );
  const checks = checksFrom(m.error);
  const routesNothing = checks.length > 0 && checks.every((c) => !c.ok);
  const toggle = (name: string, on: boolean) =>
    setWaive((w) => (on ? [...w.filter((x) => x !== name), name] : w.filter((x) => x !== name)));
  function submit(e: SubmitEvent) {
    e.preventDefault();
    if (!comment.trim()) return;
    m.mutate(comment.trim(), {
      onSuccess: () => {
        onOpenChange(false);
        onPublished();
      },
    });
  }
  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title={`Publish ${route.name}?`}
      description="Saves the draft, then the gateway validates it and runs four synthetic checks (plain chat, tool calling, strict JSON, streaming). If every check finds an eligible model, the draft becomes the live version immediately. Rollback stays available."
      size="md"
    >
      <form onSubmit={submit} className={styles.form} noValidate>
        <FormField label="Comment" required help="Why this version exists; stored with it.">
          <Input value={comment} onChange={(e) => setComment(e.target.value)} />
        </FormField>
        {checks.length ? (
          <div className={styles.stackSm}>
            <p>
              <strong>
                {routesNothing
                  ? 'Publish refused: the draft routes nothing. No check found an eligible model.'
                  : 'Publish refused: some checks found no eligible model.'}
              </strong>
            </p>
            {routesNothing ? null : (
              <p className={styles.muted}>
                If this route is not meant to handle a failing request type (for example, it has
                only text models, so no tool calling), tick it to stop requiring it, then publish
                again. The choice is recorded in the audit log.
              </p>
            )}
            <ul className={styles.list}>
              {checks.map((c) => (
                <li key={c.name} className={styles.listItem}>
                  <Badge tone={c.ok ? 'success' : c.waived ? 'neutral' : 'danger'}>
                    {c.description}
                  </Badge>
                  <span className={styles.grow}>{c.message}</span>
                </li>
              ))}
            </ul>
            {routesNothing ? null : (
              <fieldset className={styles.fieldset}>
                <legend>Not required for this route</legend>
                {checks
                  .filter((c) => !c.ok)
                  .map((c) => (
                    <Checkbox
                      key={c.name}
                      label={`Don't require ${c.description}`}
                      checked={waive.includes(c.name)}
                      onChange={(e) => toggle(c.name, e.target.checked)}
                    />
                  ))}
              </fieldset>
            )}
          </div>
        ) : m.error ? (
          <RejectedConfig error={m.error} />
        ) : null}
        <div className={styles.formActions}>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
          <Button type="submit" variant="primary" disabled={!comment.trim()} pending={m.isPending}>
            Publish
          </Button>
        </div>
      </form>
    </Dialog>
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
          <FormField
            label="Max cost per request (micro-USD)"
            help="Paid candidates whose estimated maximum cost is higher are skipped. Empty = no ceiling."
          >
            <Input
              type="number"
              min={0}
              value={config.max_cost_micro_usd ?? ''}
              onChange={(e) =>
                set({ max_cost_micro_usd: e.target.value ? Number(e.target.value) : null })
              }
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
