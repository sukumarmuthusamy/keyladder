import { History, Pencil, Plus, Trash2 } from 'lucide-react';
import { useState } from 'react';
import { deleteRoute, rollbackRoute, updateRoute } from '@/api/endpoints';
import { qk, useApiMutation, useRouteVersions, useRoutes } from '@/api/queries';
import type { Route, RouteVersion } from '@/api/types';
import type { RouteConfig } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { ActionMenu } from '@/components/ui/ActionMenu';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { DataTable } from '@/components/ui/DataTable';
import { Drawer } from '@/components/ui/Drawer';
import { EmptyState } from '@/components/ui/EmptyState';
import { Panel } from '@/components/ui/Panel';
import { LoadingBlock } from '@/components/ui/Skeleton';
import { ErrorState } from '@/components/ui/ErrorState';
import { Switch } from '@/components/ui/Switch';
import { formatShort } from '@/lib/format';
import { ROUTE_PRESETS } from '@/lib/gateway';
import styles from '../pages.module.css';
import { RouteEditor } from './RouteEditor';

function strategyOf(r: Route): string | undefined {
  const cfg: RouteConfig | undefined = r.current_version?.config;
  return cfg?.strategy;
}

function targetsSummary(cfg: RouteConfig | undefined): string {
  const t = cfg?.targets ?? [];
  if (!t.length) return 'no targets';
  return t
    .map((x) => [x.provider, x.model].filter(Boolean).join('/') || 'any deployment')
    .slice(0, 4)
    .join(' → ')
    .concat(t.length > 4 ? ` (+${t.length - 4})` : '');
}

export default function RoutesPage() {
  const routes = useRoutes();
  const [editor, setEditor] = useState<{ route: Route | null } | null>(null);
  const [versions, setVersions] = useState<Route | null>(null);
  const [del, setDel] = useState<Route | null>(null);
  const toggle = useApiMutation(
    (r: Route) =>
      updateRoute(r.id, { enabled: !r.enabled, comment: r.enabled ? 'disabled' : 'enabled' }),
    {
      invalidate: [qk.routes],
      success: (r) => `Route ${r.name} ${r.enabled ? 'enabled' : 'disabled'}`,
    },
  );
  const owner = routes.data?.items ?? [];

  return (
    <>
      <PageHeader
        title="Routes"
        description="Routing Studio: what clients name in model. Edits are drafts that never touch traffic; publishing (with a comment and passing checks) creates an immutable version you can roll back to."
        actions={
          <Button
            variant="primary"
            iconStart={<Plus size={15} />}
            onClick={() => setEditor({ route: null })}
          >
            New route
          </Button>
        }
      />
      <div className={styles.stack}>
        <Panel title="Your routes" padding="flush">
          <DataTable<Route>
            caption="Routes"
            hideCaption
            status={routes.isPending ? 'loading' : routes.isError ? 'error' : 'ready'}
            error={routes.error}
            onRetry={() => void routes.refetch()}
            rows={owner}
            getRowId={(r) => r.id}
            empty={
              <EmptyState
                compact
                level={3}
                title="No custom routes"
                description="The presets below work without configuration. Create a route to fix an order of providers and models."
                action={<Button onClick={() => setEditor({ route: null })}>New route</Button>}
              />
            }
            columns={[
              {
                id: 'name',
                header: 'Route',
                rowHeader: true,
                sortValue: (r) => r.name,
                cell: (r) => (
                  <span className={styles.nameCell}>
                    <code>{r.name}</code>
                    <span>{r.description}</span>
                  </span>
                ),
              },
              {
                id: 'strategy',
                header: 'Strategy',
                cell: (r) => <Badge>{strategyOf(r) ?? '—'}</Badge>,
              },
              {
                id: 'targets',
                header: 'Targets',
                hideWhenCollapsed: true,
                cell: (r) => (
                  <span className={styles.small}>{targetsSummary(r.current_version?.config)}</span>
                ),
              },
              {
                id: 'version',
                header: 'Version',
                cell: (r) =>
                  r.current_version
                    ? `v${r.current_version.version} · ${formatShort(r.current_version.created_at)}`
                    : '—',
              },
              {
                id: 'draft',
                header: 'Draft',
                hideWhenCollapsed: true,
                cell: (r) =>
                  r.draft ? (
                    <Badge tone={r.draft.stale || !r.draft.validation.ok ? 'warning' : 'info'}>
                      {!r.draft.validation.ok
                        ? 'draft (invalid)'
                        : r.draft.stale
                          ? 'draft (stale)'
                          : 'unpublished draft'}
                    </Badge>
                  ) : (
                    '—'
                  ),
              },
              {
                id: 'enabled',
                header: 'Enabled',
                cell: (r) => (
                  <Switch
                    checked={r.enabled}
                    onCheckedChange={() => toggle.mutate(r)}
                    label={<span className="sr-only">{r.name} enabled</span>}
                  />
                ),
              },
              {
                id: 'actions',
                header: <span className="sr-only">Actions</span>,
                headerText: 'Actions',
                align: 'end',
                cell: (r) => (
                  <ActionMenu
                    label={`Actions for route ${r.name}`}
                    items={[
                      {
                        label: r.draft ? 'Edit draft…' : 'Edit (as a draft)…',
                        icon: <Pencil size={15} />,
                        onSelect: () => setEditor({ route: r }),
                      },
                      {
                        label: 'Versions & rollback…',
                        icon: <History size={15} />,
                        onSelect: () => setVersions(r),
                      },
                      {
                        label: 'Delete…',
                        icon: <Trash2 size={15} />,
                        destructive: true,
                        separated: true,
                        onSelect: () => setDel(r),
                      },
                    ]}
                  />
                ),
              },
            ]}
          />
        </Panel>
        <Panel
          title="Built-in presets"
          description="Always available. A route of yours with the same name replaces the preset."
        >
          <ul className={styles.list}>
            {ROUTE_PRESETS.map((p) => {
              const replaced = owner.some((r) => r.name === p.name);
              return (
                <li key={p.name} className={styles.listItem}>
                  <code>{p.name}</code>
                  <span className={styles.grow}>{p.description}</span>
                  {replaced ? <Badge tone="info">replaced by your route</Badge> : null}
                </li>
              );
            })}
          </ul>
        </Panel>
      </div>
      <Drawer
        open={editor !== null}
        onOpenChange={(o) => {
          if (!o) setEditor(null);
        }}
        title={editor?.route ? `Edit draft of ${editor.route.name}` : 'New route'}
        description={
          editor?.route
            ? 'Save drafts freely; live traffic keeps the published version until you publish.'
            : 'Validated by the gateway. Creating a route publishes it as version 1.'
        }
        width="lg"
      >
        {editor ? <RouteEditor route={editor.route} onDone={() => setEditor(null)} /> : null}
      </Drawer>
      <VersionsDrawer route={versions} onClose={() => setVersions(null)} />
      <DeleteRoute route={del} onClose={() => setDel(null)} />
    </>
  );
}

function VersionsDrawer({ route, onClose }: { route: Route | null; onClose: () => void }) {
  return (
    <Drawer
      open={route !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={route ? `Versions of ${route.name}` : 'Versions'}
      description="Rolling back points live traffic at an earlier version; history is kept."
      width="lg"
    >
      {route ? <Versions route={route} /> : null}
    </Drawer>
  );
}

function Versions({ route }: { route: Route }) {
  const versions = useRouteVersions(route.id);
  const [target, setTarget] = useState<RouteVersion | null>(null);
  const m = useApiMutation(
    (v: RouteVersion) => rollbackRoute(route.id, v.version, `rollback to v${v.version}`),
    {
      invalidate: [qk.routes, qk.routeVersions(route.id)],
      success: (_d, v) => `Rolled back to v${v.version}`,
      errorToast: false,
    },
  );
  if (versions.isPending) return <LoadingBlock label="Loading versions" />;
  if (versions.isError)
    return <ErrorState error={versions.error} onRetry={() => void versions.refetch()} />;
  const current = route.current_version?.version;
  return (
    <div className={styles.stack}>
      {[...versions.data]
        .sort((a, b) => b.version - a.version)
        .map((v) => (
          <Panel
            key={v.id}
            level={3}
            title={`v${v.version}${v.version === current ? ' (current)' : ''}`}
            description={`${formatShort(v.created_at)}${v.comment ? ` · ${v.comment}` : ''}`}
            actions={
              v.version !== current ? (
                <Button size="sm" onClick={() => setTarget(v)}>
                  Roll back to this
                </Button>
              ) : null
            }
          >
            {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
            <pre className={styles.pre} tabIndex={0} aria-label={`Configuration v${v.version}`}>
              {JSON.stringify(v.config, null, 2)}
            </pre>
          </Panel>
        ))}
      <ConfirmDialog
        open={target !== null}
        onOpenChange={(o) => {
          if (!o) setTarget(null);
        }}
        title={`Roll back ${route.name} to v${target?.version ?? ''}?`}
        description="Live traffic switches to that configuration immediately. History is kept."
        confirmLabel="Roll back"
        onConfirm={async () => {
          if (target) await m.mutateAsync(target);
        }}
      />
    </div>
  );
}

function DeleteRoute({ route, onClose }: { route: Route | null; onClose: () => void }) {
  const m = useApiMutation((r: Route) => deleteRoute(r.id), {
    invalidate: [qk.routes],
    success: (_d, r) => `Route ${r.name} deleted`,
    errorToast: false,
  });
  return (
    <ConfirmDialog
      open={route !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={`Delete route ${route?.name ?? ''}?`}
      description="Clients naming this route get model_not_found (or the preset of the same name, if there is one)."
      confirmLabel="Delete route"
      destructive
      confirmPhrase={route?.name}
      onConfirm={async () => {
        if (route) await m.mutateAsync(route);
      }}
    />
  );
}
