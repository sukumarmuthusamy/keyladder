import { CircleAlert, FlaskConical } from 'lucide-react';
import { useMemo, useState } from 'react';
import type { SubmitEvent } from 'react';
import { simulate } from '@/api/endpoints';
import {
  useApiMutation,
  useKeys,
  useModels,
  useProjects,
  useProviders,
  useRoutes,
} from '@/api/queries';
import type { SimulateIn } from '@/api/types';
import type { SimulateResult } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { DataTable } from '@/components/ui/DataTable';
import { ErrorState } from '@/components/ui/ErrorState';
import { FallbackChain } from '@/components/ui/FallbackChain';
import type { ChainStep } from '@/components/ui/FallbackChain';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { formatMicroUsd, planErrorText, reasonText } from '@/lib/domain';
import { ROUTE_PRESETS } from '@/lib/gateway';
import styles from '../pages.module.css';

interface Form {
  principal: 'project' | 'key';
  project_id: string;
  key_id: string;
  model: string;
  streaming: boolean;
  tools: boolean;
  json_schema: boolean;
  vision: boolean;
  input_tokens: string;
  max_output: string;
  provider: string;
  max_attempts: string;
  free_only: boolean;
  no_fallback: boolean;
}

/** Plan + admission → chain steps: admitted & within max_attempts = would try; denied = rejected by a limit. */
function planSteps(r: SimulateResult): ChainStep[] {
  const would = new Set(r.would_try ?? []);
  return (r.plan?.candidates ?? []).map((c) => {
    const adm = r.admission?.find((a) => a.deployment_id === c.deployment_id);
    const base = {
      id: c.deployment_id,
      label: c.credential,
      sublabel: `${c.provider}/${c.model}${c.paid ? ` · paid ≤ ${formatMicroUsd(c.estimated_max_cost_micro_usd)}` : ''}${c.probe ? ' · circuit probe' : ''}`,
    };
    if (adm && !adm.admitted) {
      return {
        ...base,
        status: 'rejected' as const,
        reasons: [{ code: 'limit_exhausted', label: `limit ${adm.denial?.limit_name ?? ''} full` }],
      };
    }
    if (would.has(c.label)) {
      return {
        ...base,
        status: 'pending' as const,
        reasons: adm?.uses_reserve
          ? [{ code: 'uses_reserve', label: 'uses protected reserve' }]
          : undefined,
      };
    }
    return {
      ...base,
      status: 'skipped' as const,
      reasons: [{ code: 'beyond_max_attempts', label: 'beyond max attempts' }],
    };
  });
}

export default function SimulatorPage() {
  const projects = useProjects();
  const keys = useKeys({ include_revoked: false });
  const routes = useRoutes();
  const models = useModels({ enabled: true });
  const providers = useProviders();
  const [f, setF] = useState<Form>({
    principal: 'project',
    project_id: '',
    key_id: '',
    model: 'auto',
    streaming: false,
    tools: false,
    json_schema: false,
    vision: false,
    input_tokens: '',
    max_output: '',
    provider: '',
    max_attempts: '',
    free_only: false,
    no_fallback: false,
  });
  const set = (p: Partial<Form>) => setF((prev) => ({ ...prev, ...p }));
  const projectId = f.project_id || projects.data?.items[0]?.id || '';
  const m = useApiMutation((b: SimulateIn) => simulate(b), { errorToast: false });
  const result = m.data;

  const modelOptions = useMemo(() => {
    const names = new Set<string>(ROUTE_PRESETS.map((p) => p.name));
    for (const r of routes.data?.items ?? []) names.add(r.name);
    for (const x of models.data?.items ?? []) names.add(`${x.provider_slug}/${x.model_id}`);
    return [...names];
  }, [routes.data, models.data]);

  function submit(e: SubmitEvent) {
    e.preventDefault();
    const requirements: Record<string, unknown> = {
      streaming: f.streaming,
      tools: f.tools,
      json_schema: f.json_schema,
      vision: f.vision,
    };
    if (f.input_tokens) requirements.estimated_input_tokens = Number(f.input_tokens);
    if (f.max_output) requirements.requested_max_output = Number(f.max_output);
    const overrides: Record<string, unknown> = {};
    if (f.provider) overrides.provider = f.provider;
    if (f.max_attempts) overrides.max_attempts = Number(f.max_attempts);
    if (f.free_only) overrides.free_only = 'true';
    if (f.no_fallback) overrides.fallback = 'false';
    m.mutate({
      ...(f.principal === 'key' ? { key_id: f.key_id } : { project_id: projectId }),
      model: f.model.trim(),
      requirements,
      overrides: Object.keys(overrides).length ? overrides : null,
    });
  }

  return (
    <>
      <PageHeader
        title="Simulator"
        description="See exactly which deployments a request would try, in order, and why every other one was rejected."
        badge={
          <Badge tone="info" icon={<FlaskConical />}>
            Dry run: no upstream call is made
          </Badge>
        }
      />
      <div className={styles.stack}>
        <Panel title="Request">
          <form className={styles.form} onSubmit={submit} noValidate>
            <div className={styles.formRow}>
              <FormField label="Simulate as">
                <Select
                  value={f.principal}
                  onChange={(e) => set({ principal: e.target.value as Form['principal'] })}
                  options={[
                    { value: 'project', label: 'A project (any key)' },
                    { value: 'key', label: 'A specific key' },
                  ]}
                />
              </FormField>
              {f.principal === 'project' ? (
                <FormField label="Project" required>
                  <Select
                    value={projectId}
                    onChange={(e) => set({ project_id: e.target.value })}
                    options={(projects.data?.items ?? []).map((p) => ({
                      value: p.id,
                      label: p.name,
                    }))}
                    placeholder={projects.data?.items.length ? undefined : 'No projects yet'}
                  />
                </FormField>
              ) : (
                <FormField label="Key" required>
                  <Select
                    value={f.key_id}
                    onChange={(e) => set({ key_id: e.target.value })}
                    placeholder="Choose a key…"
                    options={(keys.data?.items ?? []).map((k) => ({
                      value: k.id,
                      label: `${k.name} (${k.masked_token})`,
                    }))}
                  />
                </FormField>
              )}
              <FormField label="model" required help="A route, a preset or provider/model_id.">
                <Input
                  value={f.model}
                  onChange={(e) => set({ model: e.target.value })}
                  list="kl-sim-models"
                  mono
                />
              </FormField>
              <datalist id="kl-sim-models">
                {modelOptions.map((x) => (
                  <option key={x} value={x} />
                ))}
              </datalist>
            </div>
            <fieldset className={styles.fieldset}>
              <legend>Requirements</legend>
              <div className={styles.formRow}>
                <Checkbox
                  label="Streaming"
                  checked={f.streaming}
                  onChange={(e) => set({ streaming: e.target.checked })}
                />
                <Checkbox
                  label="Tools"
                  checked={f.tools}
                  onChange={(e) => set({ tools: e.target.checked })}
                />
                <Checkbox
                  label="JSON schema output"
                  checked={f.json_schema}
                  onChange={(e) => set({ json_schema: e.target.checked })}
                />
                <Checkbox
                  label="Vision (image input)"
                  checked={f.vision}
                  onChange={(e) => set({ vision: e.target.checked })}
                />
              </div>
              <div className={styles.formRow}>
                <FormField
                  label="Input size (tokens)"
                  help="Checked against each model’s context window."
                >
                  <Input
                    type="number"
                    min={0}
                    value={f.input_tokens}
                    onChange={(e) => set({ input_tokens: e.target.value })}
                  />
                </FormField>
                <FormField label="Max output (tokens)">
                  <Input
                    type="number"
                    min={1}
                    value={f.max_output}
                    onChange={(e) => set({ max_output: e.target.value })}
                  />
                </FormField>
              </div>
            </fieldset>
            <fieldset className={styles.fieldset}>
              <legend>Request overrides (can only narrow)</legend>
              <div className={styles.formRow}>
                <FormField label="Pin provider">
                  <Select
                    value={f.provider}
                    onChange={(e) => set({ provider: e.target.value })}
                    placeholder="No pin"
                    options={(providers.data?.items ?? []).map((p) => ({
                      value: p.slug,
                      label: p.display_name,
                    }))}
                  />
                </FormField>
                <FormField label="Max attempts">
                  <Input
                    type="number"
                    min={1}
                    max={10}
                    value={f.max_attempts}
                    onChange={(e) => set({ max_attempts: e.target.value })}
                  />
                </FormField>
                <Checkbox
                  label="Free only"
                  checked={f.free_only}
                  onChange={(e) => set({ free_only: e.target.checked })}
                />
                <Checkbox
                  label="No fallback"
                  checked={f.no_fallback}
                  onChange={(e) => set({ no_fallback: e.target.checked })}
                />
              </div>
            </fieldset>
            <div className={styles.formActions}>
              <Button
                type="submit"
                variant="primary"
                pending={m.isPending}
                pendingLabel="Planning…"
                disabled={f.principal === 'key' ? !f.key_id : !projectId}
              >
                Simulate
              </Button>
            </div>
          </form>
        </Panel>

        {m.error ? (
          <ErrorState error={m.error} title="The simulator could not plan this request" />
        ) : null}

        {result ? (
          <section aria-label="Simulation result" className={styles.stack}>
            <p className={styles.callout} role="status">
              <FlaskConical size={16} aria-hidden="true" />
              <span>
                <strong>Dry run.</strong> No upstream call was made and nothing was written to the
                ledger. Admission uses current usage, so the answer can change as traffic arrives.
              </span>
            </p>
            {result.error ? (
              <p className={`${styles.callout} ${styles.calloutDanger}`}>
                <CircleAlert size={16} aria-hidden="true" />
                <span>
                  <strong>
                    Would fail: <code>{result.error.code}</code>
                    {result.error.http_status ? ` (HTTP ${result.error.http_status})` : ''}.
                  </strong>{' '}
                  {result.error.message}{' '}
                  {planErrorText(result.error.code) !== result.error.code
                    ? planErrorText(result.error.code)
                    : ''}
                </span>
              </p>
            ) : null}

            <Panel
              title="Plan"
              description={
                result.plan
                  ? `${result.plan.resolution ?? ''}${result.plan.route ? ` → route ${result.plan.route}` : ''} · strategy ${result.plan.strategy ?? '—'} · up to ${result.plan.max_attempts ?? '?'} attempts${result.plan.deadline_ms ? ` · deadline ${result.plan.deadline_ms} ms` : ''}`
                  : undefined
              }
            >
              {result.plan?.candidates?.length ? (
                <FallbackChain
                  label="Candidates in try order"
                  steps={planSteps(result)}
                  orientation="horizontal"
                />
              ) : (
                <p className={styles.muted}>No candidate survived the filters.</p>
              )}
              {result.would_try?.length ? (
                <p className={styles.muted}>Would try, in order: {result.would_try.join(' → ')}</p>
              ) : null}
            </Panel>

            {result.admission?.length ? (
              <Panel
                title="Admission check per candidate"
                description="Read-only: the same limit evaluation as a real request."
                padding="flush"
              >
                <DataTable
                  caption="Admission"
                  hideCaption
                  rows={result.admission}
                  getRowId={(a) => a.deployment_id}
                  empty={null}
                  columns={[
                    {
                      id: 'pos',
                      header: '#',
                      align: 'end',
                      width: '40px',
                      cell: (a) => a.position,
                    },
                    { id: 'label', header: 'Candidate', rowHeader: true, cell: (a) => a.label },
                    {
                      id: 'admitted',
                      header: 'Admission',
                      cell: (a) =>
                        a.admitted ? (
                          <Badge tone="success">
                            {a.uses_reserve ? 'admitted (reserve)' : 'admitted'}
                          </Badge>
                        ) : (
                          <Badge tone="danger">denied by {a.denial?.limit_name ?? 'a limit'}</Badge>
                        ),
                    },
                    {
                      id: 'limits',
                      header: 'Limits checked',
                      cell: (a) =>
                        a.limits.length ? (
                          <span className={styles.stackSm}>
                            {a.limits.map((x) => (
                              <span key={x.limit_id} className={styles.small}>
                                {x.ok ? '✓' : '✗'} {x.name}: {x.used} + {x.requested} of {x.cap}
                                {x.reserve ? ` (reserve ${x.reserve})` : ''}
                              </span>
                            ))}
                          </span>
                        ) : (
                          <span className={styles.muted}>no limits apply</span>
                        ),
                    },
                  ]}
                />
              </Panel>
            ) : null}

            {result.plan?.rejected?.length ? (
              <Panel title={`Rejected candidates (${result.plan.rejected.length})`} padding="flush">
                <DataTable
                  caption="Rejected candidates"
                  hideCaption
                  rows={result.plan.rejected}
                  getRowId={(r) => r.deployment_id}
                  empty={null}
                  columns={[
                    { id: 'label', header: 'Deployment', rowHeader: true, cell: (r) => r.label },
                    {
                      id: 'reasons',
                      header: 'Reason',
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
              </Panel>
            ) : null}

            {result.explanation?.length ? (
              <Panel title="Explanation">
                {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
                <pre className={styles.pre} tabIndex={0} aria-label="Planner explanation">
                  {result.explanation.join('\n')}
                </pre>
              </Panel>
            ) : null}
          </section>
        ) : null}
      </div>
    </>
  );
}
