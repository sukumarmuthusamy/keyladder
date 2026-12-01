import { Ban, KeyRound, Pencil, Plus, RefreshCcw, Trash2 } from 'lucide-react';
import { useMemo, useState } from 'react';
import { isApiError } from '@/api/client';
import {
  createKey,
  createProject,
  deleteProject,
  revokeKey,
  rotateKey,
  updateKey,
  updateProject,
} from '@/api/endpoints';
import { qk, useApiMutation, useKeys, useProjects, useRoutes } from '@/api/queries';
import type { KeyWithToken, Project, ProjectCreate, VirtualKey } from '@/api/types';
import { ClientSnippets } from '@/components/shell/ClientSnippets';
import { PageHeader } from '@/components/shell/PageHeader';
import { ActionMenu } from '@/components/ui/ActionMenu';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { DataTable } from '@/components/ui/DataTable';
import { Dialog } from '@/components/ui/Dialog';
import { Drawer } from '@/components/ui/Drawer';
import { EmptyState } from '@/components/ui/EmptyState';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { OneTimeSecretReveal } from '@/components/ui/OneTimeSecretReveal';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { Switch } from '@/components/ui/Switch';
import { Textarea } from '@/components/ui/Textarea';
import { formatShort, formatWhen } from '@/lib/format';
import { ROUTE_PRESETS } from '@/lib/gateway';
import styles from '../pages.module.css';

function slugify(s: string) {
  return s
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48);
}

function useRouteNames(): string[] {
  const routes = useRoutes();
  return useMemo(() => {
    const names = new Set(ROUTE_PRESETS.map((p) => p.name));
    for (const r of routes.data?.items ?? []) names.add(r.name);
    return [...names].sort();
  }, [routes.data]);
}

function keyState(
  k: VirtualKey,
  now = new Date(),
): { label: string; tone: 'success' | 'danger' | 'warning' | 'neutral' } {
  if (k.revoked_at) return { label: 'revoked', tone: 'danger' };
  if (k.expires_at && new Date(k.expires_at) <= now) return { label: 'expired', tone: 'danger' };
  if (k.previous_valid_until && new Date(k.previous_valid_until) > now)
    return { label: 'rotating (old key in grace)', tone: 'warning' };
  return { label: 'active', tone: 'success' };
}

/** Checkbox list for allowed routes. null = no restriction. */
function RouteScope({
  value,
  onChange,
  routeNames,
  legend,
}: {
  value: string[] | null;
  onChange: (v: string[] | null) => void;
  routeNames: string[];
  legend: string;
}) {
  return (
    <fieldset className={styles.fieldset}>
      <legend>{legend}</legend>
      <Checkbox
        label="Any route"
        checked={value === null}
        onChange={(e) => onChange(e.target.checked ? null : [])}
      />
      {value !== null
        ? routeNames.map((r) => (
            <Checkbox
              key={r}
              label={r}
              checked={value.includes(r)}
              onChange={(e) =>
                onChange(e.target.checked ? [...value, r] : value.filter((x) => x !== r))
              }
            />
          ))
        : null}
    </fieldset>
  );
}

type KeyEndpoint = 'chat' | 'messages' | 'embeddings' | 'models';
const KEY_ENDPOINTS: { value: KeyEndpoint; label: string }[] = [
  { value: 'chat', label: 'Chat completions (/v1/chat/completions)' },
  { value: 'messages', label: 'Anthropic messages (/v1/messages)' },
  { value: 'embeddings', label: 'Embeddings (/v1/embeddings)' },
  { value: 'models', label: 'Model list (/v1/models)' },
];

/** `/v1` endpoints a key may call; null = all (fresh-eyes review m6). */
function EndpointScope({
  value,
  onChange,
}: {
  value: KeyEndpoint[] | null;
  onChange: (v: KeyEndpoint[] | null) => void;
}) {
  return (
    <fieldset className={styles.fieldset}>
      <legend>Endpoints this key may call</legend>
      <Checkbox
        label="All endpoints"
        checked={value === null}
        onChange={(e) => onChange(e.target.checked ? null : [])}
      />
      {value !== null
        ? KEY_ENDPOINTS.map((ep) => (
            <Checkbox
              key={ep.value}
              label={ep.label}
              checked={value.includes(ep.value)}
              onChange={(e) =>
                onChange(
                  e.target.checked ? [...value, ep.value] : value.filter((x) => x !== ep.value),
                )
              }
            />
          ))
        : null}
      {value !== null && value.length === 0 ? (
        <p className={styles.small}>No endpoint selected: the key will be refused everywhere.</p>
      ) : null}
    </fieldset>
  );
}

function parseCost(text: string): number | null {
  const n = Number(text);
  return text.trim() === '' || !Number.isFinite(n) ? null : Math.max(0, Math.floor(n));
}

const COST_HELP =
  'Optional per-request ceiling in micro-USD (1,000,000 = $1). Paid candidates whose estimated maximum cost is higher are skipped. Empty = none.';

type Dlg =
  | { kind: 'project'; project: Project | null }
  | { kind: 'delete-project'; project: Project }
  | { kind: 'key'; projectId: string }
  | { kind: 'edit-key'; key: VirtualKey }
  | { kind: 'revoke'; key: VirtualKey }
  | { kind: 'rotate'; key: VirtualKey }
  | null;

export default function ProjectsPage() {
  const projects = useProjects();
  const [showRevoked, setShowRevoked] = useState(false);
  const keys = useKeys({ include_revoked: showRevoked });
  const [dlg, setDlg] = useState<Dlg>(null);
  const [reveal, setReveal] = useState<{ token: string; key: VirtualKey; rotated: boolean } | null>(
    null,
  );
  const routeNames = useRouteNames();
  const projectList = projects.data?.items ?? [];
  const projectName = (id: string) => projectList.find((p) => p.id === id)?.name ?? id;
  const close = () => setDlg(null);

  const toggleProject = useApiMutation(
    (p: Project) => updateProject(p.id, { enabled: !p.enabled }),
    {
      invalidate: [qk.projects],
      success: (p) => `${p.name} ${p.enabled ? 'enabled' : 'disabled — its keys stop working'}`,
    },
  );

  const onToken = (r: KeyWithToken, rotated: boolean) =>
    setReveal({ token: r.token, key: r.key, rotated });

  return (
    <>
      <PageHeader
        title="Projects & Keys"
        description="Projects carry route permissions, a default route and reserve access. Apps authenticate with a project’s virtual keys."
        actions={
          <Button
            variant="primary"
            iconStart={<Plus size={15} />}
            onClick={() => setDlg({ kind: 'project', project: null })}
          >
            New project
          </Button>
        }
      />
      <div className={styles.stack}>
        <Panel title="Projects" padding="flush">
          <DataTable
            caption="Projects"
            hideCaption
            status={projects.isPending ? 'loading' : projects.isError ? 'error' : 'ready'}
            error={projects.error}
            onRetry={() => void projects.refetch()}
            rows={projectList}
            getRowId={(p) => p.id}
            empty={
              <EmptyState
                compact
                level={3}
                title="No projects yet"
                description="Create a project, then a virtual key for each app or environment."
                action={
                  <Button onClick={() => setDlg({ kind: 'project', project: null })}>
                    New project
                  </Button>
                }
              />
            }
            columns={[
              {
                id: 'name',
                header: 'Project',
                rowHeader: true,
                sortValue: (p) => p.name,
                cell: (p) => (
                  <span className={styles.nameCell}>
                    <span>{p.name}</span>
                    <span className={styles.mono}>{p.slug}</span>
                  </span>
                ),
              },
              {
                id: 'default',
                header: 'Default route',
                cell: (p) => <code>{p.default_route ?? 'auto'}</code>,
              },
              {
                id: 'routes',
                header: 'Allowed routes',
                hideWhenCollapsed: true,
                cell: (p) =>
                  p.allowed_routes === null ? (
                    <span className={styles.muted}>any</span>
                  ) : (
                    p.allowed_routes.join(', ') || 'none'
                  ),
              },
              {
                id: 'reserve',
                header: 'Reserve',
                cell: (p) =>
                  p.may_use_reserve ? (
                    <Badge tone="violet">may use reserve</Badge>
                  ) : (
                    <span className={styles.muted}>no</span>
                  ),
              },
              {
                id: 'enabled',
                header: 'Enabled',
                cell: (p) => (
                  <Switch
                    checked={p.enabled}
                    onCheckedChange={() => toggleProject.mutate(p)}
                    label={<span className="sr-only">{p.name} enabled</span>}
                  />
                ),
              },
              {
                id: 'actions',
                header: <span className="sr-only">Actions</span>,
                headerText: 'Actions',
                align: 'end',
                cell: (p) => (
                  <span className={styles.row}>
                    <Button
                      size="sm"
                      iconStart={<KeyRound size={14} />}
                      onClick={() => setDlg({ kind: 'key', projectId: p.id })}
                    >
                      New key
                    </Button>
                    <ActionMenu
                      label={`Actions for ${p.name}`}
                      items={[
                        {
                          label: 'Edit…',
                          icon: <Pencil size={15} />,
                          onSelect: () => setDlg({ kind: 'project', project: p }),
                        },
                        {
                          label: 'Delete…',
                          icon: <Trash2 size={15} />,
                          destructive: true,
                          separated: true,
                          onSelect: () => setDlg({ kind: 'delete-project', project: p }),
                        },
                      ]}
                    />
                  </span>
                ),
              },
            ]}
          />
        </Panel>

        <Panel
          title="Virtual keys"
          description="Shown once at creation; afterwards only the public prefix. Revocation takes effect on the next request."
          actions={
            <Checkbox
              label="Show revoked"
              checked={showRevoked}
              onChange={(e) => setShowRevoked(e.target.checked)}
            />
          }
          padding="flush"
        >
          <DataTable
            caption="Virtual keys"
            hideCaption
            status={keys.isPending ? 'loading' : keys.isError ? 'error' : 'ready'}
            error={keys.error}
            onRetry={() => void keys.refetch()}
            rows={keys.data?.items}
            getRowId={(k) => k.id}
            empty={
              <EmptyState
                compact
                level={3}
                title="No keys"
                description={
                  projectList.length
                    ? 'Create a key for a project to call /v1.'
                    : 'Create a project first.'
                }
                action={
                  projectList[0] ? (
                    <Button
                      onClick={() => setDlg({ kind: 'key', projectId: projectList[0]?.id ?? '' })}
                    >
                      New key
                    </Button>
                  ) : (
                    <Button onClick={() => setDlg({ kind: 'project', project: null })}>
                      New project
                    </Button>
                  )
                }
              />
            }
            columns={[
              {
                id: 'name',
                header: 'Key',
                rowHeader: true,
                sortValue: (k) => k.name,
                cell: (k) => (
                  <span className={styles.nameCell}>
                    <span>{k.name}</span>
                    <span className={styles.mono}>{k.masked_token}</span>
                  </span>
                ),
              },
              {
                id: 'project',
                header: 'Project',
                sortValue: (k) => projectName(k.project_id),
                cell: (k) => projectName(k.project_id),
              },
              {
                id: 'state',
                header: 'State',
                cell: (k) => {
                  const st = keyState(k);
                  return <Badge tone={st.tone}>{st.label}</Badge>;
                },
              },
              {
                id: 'used',
                header: 'Last used',
                hideWhenCollapsed: true,
                cell: (k) => formatWhen(k.last_used_at),
              },
              {
                id: 'created',
                header: 'Created',
                hideWhenCollapsed: true,
                sortValue: (k) => k.created_at,
                cell: (k) => formatShort(k.created_at),
              },
              {
                id: 'actions',
                header: <span className="sr-only">Actions</span>,
                headerText: 'Actions',
                align: 'end',
                cell: (k) =>
                  k.revoked_at ? null : (
                    <ActionMenu
                      label={`Actions for key ${k.name}`}
                      items={[
                        {
                          label: 'Edit scope…',
                          icon: <Pencil size={15} />,
                          onSelect: () => setDlg({ kind: 'edit-key', key: k }),
                        },
                        {
                          label: 'Rotate…',
                          icon: <RefreshCcw size={15} />,
                          onSelect: () => setDlg({ kind: 'rotate', key: k }),
                        },
                        {
                          label: 'Revoke…',
                          icon: <Ban size={15} />,
                          destructive: true,
                          separated: true,
                          onSelect: () => setDlg({ kind: 'revoke', key: k }),
                        },
                      ]}
                    />
                  ),
              },
            ]}
          />
        </Panel>
      </div>

      <ProjectDrawer
        state={dlg?.kind === 'project' ? dlg : null}
        onClose={close}
        routeNames={routeNames}
      />
      <KeyDialog
        projectId={dlg?.kind === 'key' ? dlg.projectId : null}
        projects={projectList}
        routeNames={routeNames}
        onClose={close}
        onCreated={(r) => {
          close();
          onToken(r, false);
        }}
      />
      <EditKeyDialog
        keyRow={dlg?.kind === 'edit-key' ? dlg.key : null}
        routeNames={routeNames}
        onClose={close}
      />
      <RotateKeyDialog
        keyRow={dlg?.kind === 'rotate' ? dlg.key : null}
        onClose={close}
        onRotated={(r) => {
          close();
          onToken(r, true);
        }}
      />
      <RevokeKey keyRow={dlg?.kind === 'revoke' ? dlg.key : null} onClose={close} />
      <DeleteProject
        project={dlg?.kind === 'delete-project' ? dlg.project : null}
        onClose={close}
      />

      <OneTimeSecretReveal
        secret={reveal?.token ?? null}
        onClose={() => setReveal(null)}
        title={reveal?.rotated ? 'Copy the rotated key now' : 'Copy your new virtual key now'}
        subject={
          reveal
            ? `Key “${reveal.key.name}” for project ${projectName(reveal.key.project_id)}`
            : undefined
        }
        usage={
          reveal?.rotated && reveal.key.previous_valid_until
            ? `The previous key keeps working until ${formatShort(reveal.key.previous_valid_until)}. Store this one as KEYLADDER_API_KEY.`
            : 'Store it as the KEYLADDER_API_KEY environment variable; the snippets below read it from there.'
        }
      >
        <ClientSnippets label="Client code for this key" />
      </OneTimeSecretReveal>
    </>
  );
}

function ProjectDrawer({
  state,
  onClose,
  routeNames,
}: {
  state: { project: Project | null } | null;
  onClose: () => void;
  routeNames: string[];
}) {
  return (
    <Drawer
      open={state !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={state?.project ? `Edit ${state.project.name}` : 'New project'}
    >
      {state ? (
        <ProjectForm project={state.project} routeNames={routeNames} onDone={onClose} />
      ) : null}
    </Drawer>
  );
}

function ProjectForm({
  project,
  routeNames,
  onDone,
}: {
  project: Project | null;
  routeNames: string[];
  onDone: () => void;
}) {
  const [name, setName] = useState(project?.name ?? '');
  const [slug, setSlug] = useState(project?.slug ?? '');
  const [slugTouched, setSlugTouched] = useState(Boolean(project));
  const [description, setDescription] = useState(project?.description ?? '');
  const [defaultRoute, setDefaultRoute] = useState(project?.default_route ?? '');
  const [allowed, setAllowed] = useState<string[] | null>(project?.allowed_routes ?? null);
  const [reserve, setReserve] = useState(project?.may_use_reserve ?? false);
  const m = useApiMutation(
    (body: ProjectCreate) =>
      project
        ? updateProject(project.id, {
            name: body.name,
            description: body.description ?? null,
            default_route: body.default_route ?? null,
            allowed_routes: body.allowed_routes ?? null,
            may_use_reserve: body.may_use_reserve ?? false,
          })
        : createProject(body),
    {
      invalidate: [qk.projects],
      success: project ? 'Project updated' : 'Project created',
      errorToast: false,
    },
  );
  const errs = isApiError(m.error) ? m.error.fieldErrors : {};
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        m.mutate(
          {
            name: name.trim(),
            slug: slug.trim(),
            description: description.trim(),
            default_route: defaultRoute || null,
            allowed_routes: allowed,
            may_use_reserve: reserve,
          },
          { onSuccess: onDone },
        );
      }}
    >
      {m.error && !Object.keys(errs).length ? (
        <ErrorState error={m.error} title="Not saved" compact />
      ) : null}
      <FormField label="Name" required error={errs.name}>
        <Input
          value={name}
          onChange={(e) => {
            setName(e.target.value);
            if (!slugTouched) setSlug(slugify(e.target.value));
          }}
        />
      </FormField>
      <FormField
        label="Slug"
        required
        error={errs.slug}
        help={project ? 'The slug cannot change.' : 'Used in key names and logs.'}
      >
        <Input
          value={slug}
          mono
          readOnly={Boolean(project)}
          onChange={(e) => {
            setSlugTouched(true);
            setSlug(e.target.value);
          }}
        />
      </FormField>
      <FormField label="Description" error={errs.description}>
        <Textarea rows={2} value={description} onChange={(e) => setDescription(e.target.value)} />
      </FormField>
      <FormField
        label="Default route"
        error={errs.default_route}
        help='Used when a client sends model: "default".'
      >
        <Select
          value={defaultRoute}
          onChange={(e) => setDefaultRoute(e.target.value)}
          placeholder="auto (built-in)"
          options={routeNames.map((r) => ({ value: r, label: r }))}
        />
      </FormField>
      <RouteScope
        legend="Routes this project may use"
        value={allowed}
        onChange={setAllowed}
        routeNames={routeNames}
      />
      <Checkbox
        label="May use protected reserves"
        description="Keys of this project can draw on limit reserves only if the key also allows it."
        checked={reserve}
        onChange={(e) => setReserve(e.target.checked)}
      />
      <div className={styles.formActions}>
        <Button onClick={onDone}>Cancel</Button>
        <Button variant="primary" type="submit" pending={m.isPending}>
          {project ? 'Save project' : 'Create project'}
        </Button>
      </div>
    </form>
  );
}

function KeyDialog({
  projectId,
  projects,
  routeNames,
  onClose,
  onCreated,
}: {
  projectId: string | null;
  projects: Project[];
  routeNames: string[];
  onClose: () => void;
  onCreated: (r: KeyWithToken) => void;
}) {
  return (
    <Dialog
      open={projectId !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title="New virtual key"
      description="The key is shown once after creation."
    >
      {projectId ? (
        <KeyForm
          projectId={projectId}
          projects={projects}
          routeNames={routeNames}
          onClose={onClose}
          onCreated={onCreated}
        />
      ) : null}
    </Dialog>
  );
}

function KeyForm({
  projectId,
  projects,
  routeNames,
  onClose,
  onCreated,
}: {
  projectId: string;
  projects: Project[];
  routeNames: string[];
  onClose: () => void;
  onCreated: (r: KeyWithToken) => void;
}) {
  const [project, setProject] = useState(projectId);
  const [name, setName] = useState('');
  const [reserve, setReserve] = useState(false);
  const [expires, setExpires] = useState('');
  const [routes, setRoutes] = useState<string[] | null>(null);
  const [models, setModels] = useState('');
  const [endpoints, setEndpoints] = useState<KeyEndpoint[] | null>(null);
  const [maxCost, setMaxCost] = useState('');
  const m = useApiMutation(createKey, {
    sensitive: true,
    invalidate: [qk.keysAll],
    success: (r) => `Key ${r.key.name} created`,
    errorToast: false,
  });
  const errs = isApiError(m.error) ? m.error.fieldErrors : {};
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        const list = models
          .split(/[\s,]+/)
          .map((x) => x.trim())
          .filter(Boolean);
        m.mutate(
          {
            project_id: project,
            name: name.trim(),
            may_use_reserve: reserve,
            expires_at: expires ? new Date(expires).toISOString() : null,
            allowed_routes: routes,
            allowed_models: list.length ? list : null,
            allowed_endpoints: endpoints,
            max_cost_micro_usd: parseCost(maxCost),
          },
          {
            onSuccess: (r) => {
              // Hand the token to the one-time reveal, then drop it from the mutation (I4).
              onCreated(r);
              m.reset();
            },
          },
        );
      }}
    >
      {m.error && !Object.keys(errs).length ? (
        <ErrorState error={m.error} title="Not created" compact />
      ) : null}
      <FormField label="Project" required error={errs.project_id}>
        <Select
          value={project}
          onChange={(e) => setProject(e.target.value)}
          options={projects.map((p) => ({ value: p.id, label: p.name }))}
        />
      </FormField>
      <FormField
        label="Name"
        required
        error={errs.name}
        help="Which app or environment uses it, e.g. ci-runner."
      >
        <Input value={name} onChange={(e) => setName(e.target.value)} autoComplete="off" />
      </FormField>
      <RouteScope
        legend="Routes this key may use (intersected with the project’s)"
        value={routes}
        onChange={setRoutes}
        routeNames={routeNames}
      />
      <FormField
        label="Allowed concrete models"
        error={errs.allowed_models}
        help="Optional, space or comma separated (provider/model_id). Empty = any model the routes allow."
      >
        <Input value={models} onChange={(e) => setModels(e.target.value)} mono />
      </FormField>
      <EndpointScope value={endpoints} onChange={setEndpoints} />
      <FormField
        label="Max cost per request (micro-USD)"
        error={errs.max_cost_micro_usd}
        help={COST_HELP}
      >
        <Input type="number" min={0} value={maxCost} onChange={(e) => setMaxCost(e.target.value)} />
      </FormField>
      <div className={styles.formRow}>
        <FormField label="Expires" error={errs.expires_at}>
          <Input
            type="datetime-local"
            value={expires}
            onChange={(e) => setExpires(e.target.value)}
          />
        </FormField>
      </div>
      <Checkbox
        label="May use protected reserves"
        description="Only effective if the project also allows it."
        checked={reserve}
        onChange={(e) => setReserve(e.target.checked)}
      />
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onClose}>
          Cancel
        </Button>
        <Button variant="primary" type="submit" pending={m.isPending}>
          Create key
        </Button>
      </div>
    </form>
  );
}

function EditKeyDialog({
  keyRow,
  routeNames,
  onClose,
}: {
  keyRow: VirtualKey | null;
  routeNames: string[];
  onClose: () => void;
}) {
  return (
    <Dialog
      open={keyRow !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={keyRow ? `Edit key ${keyRow.name}` : 'Edit key'}
    >
      {keyRow ? <EditKeyForm k={keyRow} routeNames={routeNames} onClose={onClose} /> : null}
    </Dialog>
  );
}

function EditKeyForm({
  k,
  routeNames,
  onClose,
}: {
  k: VirtualKey;
  routeNames: string[];
  onClose: () => void;
}) {
  const [name, setName] = useState(k.name);
  const [routes, setRoutes] = useState<string[] | null>(k.allowed_routes);
  const [models, setModels] = useState((k.allowed_models ?? []).join(' '));
  const [reserve, setReserve] = useState(k.may_use_reserve);
  const [endpoints, setEndpoints] = useState<KeyEndpoint[] | null>(
    (k.allowed_endpoints as KeyEndpoint[] | null | undefined) ?? null,
  );
  const [maxCost, setMaxCost] = useState(
    k.max_cost_micro_usd === null || k.max_cost_micro_usd === undefined
      ? ''
      : String(k.max_cost_micro_usd),
  );
  const m = useApiMutation(
    () => {
      const list = models.split(/[\s,]+/).filter(Boolean);
      return updateKey(k.id, {
        name: name.trim(),
        allowed_routes: routes,
        allowed_models: list.length ? list : null,
        allowed_endpoints: endpoints,
        max_cost_micro_usd: parseCost(maxCost),
        may_use_reserve: reserve,
      });
    },
    { invalidate: [qk.keysAll], success: 'Key updated', errorToast: false },
  );
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        m.mutate(undefined, { onSuccess: onClose });
      }}
    >
      {m.error ? <ErrorState error={m.error} compact /> : null}
      <FormField label="Name" required>
        <Input value={name} onChange={(e) => setName(e.target.value)} />
      </FormField>
      <RouteScope
        legend="Routes this key may use"
        value={routes}
        onChange={setRoutes}
        routeNames={routeNames}
      />
      <FormField label="Allowed concrete models" help="Space or comma separated. Empty = any.">
        <Input value={models} onChange={(e) => setModels(e.target.value)} mono />
      </FormField>
      <EndpointScope value={endpoints} onChange={setEndpoints} />
      <FormField label="Max cost per request (micro-USD)" help={COST_HELP}>
        <Input type="number" min={0} value={maxCost} onChange={(e) => setMaxCost(e.target.value)} />
      </FormField>
      <Checkbox
        label="May use protected reserves"
        checked={reserve}
        onChange={(e) => setReserve(e.target.checked)}
      />
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onClose}>
          Cancel
        </Button>
        <Button variant="primary" type="submit" pending={m.isPending}>
          Save
        </Button>
      </div>
    </form>
  );
}

const GRACE = [
  { value: '0', label: 'No grace: old key stops now' },
  { value: '3600', label: '1 hour' },
  { value: '86400', label: '24 hours' },
  { value: '604800', label: '7 days' },
];

function RotateKeyDialog({
  keyRow,
  onClose,
  onRotated,
}: {
  keyRow: VirtualKey | null;
  onClose: () => void;
  onRotated: (r: KeyWithToken) => void;
}) {
  return (
    <Dialog
      open={keyRow !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={keyRow ? `Rotate key ${keyRow.name}` : 'Rotate key'}
      description="Issues a new secret for the same key. During the grace period both the old and the new secret work, so you can redeploy without downtime."
    >
      {keyRow ? <RotateForm k={keyRow} onClose={onClose} onRotated={onRotated} /> : null}
    </Dialog>
  );
}

function RotateForm({
  k,
  onClose,
  onRotated,
}: {
  k: VirtualKey;
  onClose: () => void;
  onRotated: (r: KeyWithToken) => void;
}) {
  const [grace, setGrace] = useState('86400');
  const m = useApiMutation(() => rotateKey(k.id, Number(grace)), {
    sensitive: true,
    invalidate: [qk.keysAll],
    success: 'Key rotated',
    errorToast: false,
  });
  return (
    <div className={styles.form}>
      <FormField label="Grace period for the old secret">
        <Select value={grace} onChange={(e) => setGrace(e.target.value)} options={GRACE} />
      </FormField>
      {m.error ? <ErrorState error={m.error} compact /> : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onClose}>
          Cancel
        </Button>
        <Button
          variant="primary"
          pending={m.isPending}
          onClick={() =>
            m.mutate(undefined, {
              onSuccess: (r) => {
                onRotated(r);
                m.reset();
              },
            })
          }
        >
          Rotate key
        </Button>
      </div>
    </div>
  );
}

function RevokeKey({ keyRow, onClose }: { keyRow: VirtualKey | null; onClose: () => void }) {
  const m = useApiMutation((k: VirtualKey) => revokeKey(k.id), {
    invalidate: [qk.keysAll],
    success: (k) => `Key ${k.name} revoked`,
    errorToast: false,
  });
  return (
    <ConfirmDialog
      open={keyRow !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={`Revoke key ${keyRow?.name ?? ''}?`}
      description="Requests using this key are refused immediately (401). This cannot be undone; create a new key instead."
      confirmLabel="Revoke key"
      destructive
      confirmPhrase={keyRow?.name}
      onConfirm={async () => {
        if (keyRow) await m.mutateAsync(keyRow);
      }}
    />
  );
}

function DeleteProject({ project, onClose }: { project: Project | null; onClose: () => void }) {
  const m = useApiMutation((p: Project) => deleteProject(p.id), {
    invalidate: [qk.projects, qk.keysAll],
    success: (_d, p) => `Project ${p.name} deleted`,
    errorToast: false,
  });
  return (
    <ConfirmDialog
      open={project !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={`Delete project ${project?.name ?? ''}?`}
      description="Only possible once every key of the project is revoked (the gateway refuses otherwise)."
      consequences={[
        'Its settings, permissions and revoked keys are removed',
        'Traces and usage history are kept',
      ]}
      confirmLabel="Delete project"
      destructive
      confirmPhrase={project?.slug}
      onConfirm={async () => {
        if (project) await m.mutateAsync(project);
      }}
    />
  );
}
