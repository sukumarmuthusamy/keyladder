import {
  FileUp,
  FlaskConical,
  KeyRound,
  Pencil,
  Plus,
  Power,
  RefreshCcw,
  Search,
  Settings2,
  Trash2,
} from 'lucide-react';
import { useState } from 'react';
import {
  deleteCredential,
  disableCredential,
  enableCredential,
  patchProvider,
} from '@/api/endpoints';
import {
  qk,
  useApiMutation,
  useCredentials,
  usePools,
  useProjects,
  useProviders,
} from '@/api/queries';
import type { Credential, Provider } from '@/api/types';
import { PageHeader } from '@/components/shell/PageHeader';
import { ActionMenu } from '@/components/ui/ActionMenu';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { DataTable } from '@/components/ui/DataTable';
import type { Column } from '@/components/ui/DataTable';
import { EmptyState } from '@/components/ui/EmptyState';
import { ErrorState } from '@/components/ui/ErrorState';
import { Panel } from '@/components/ui/Panel';
import { StatusPill } from '@/components/ui/StatusPill';
import { Switch } from '@/components/ui/Switch';
import { credentialHealth, nextPriority } from '@/lib/domain';
import { formatWhen } from '@/lib/format';
import styles from '../pages.module.css';
import {
  BulkImportDrawer,
  CustomProviderDialog,
  DiscoverModelsDialog,
  TestCredentialDialog,
} from './CredentialActions';
import { AddCredentialDrawer, EditCredentialDrawer, RotateSecretDialog } from './CredentialForms';
import { Ladder } from './Ladder';
import { ProviderVariablesDialog } from './ProviderVariablesDialog';

/** "set settings.account_id" style hint for a provider whose base URL still has placeholders. */
function missingHint(p: Provider | undefined): string | null {
  const missing = p?.missing_variables ?? [];
  return missing.length ? `not configured: set ${missing.join(', ')}` : null;
}

type Dialogs =
  | { kind: 'edit' | 'rotate' | 'test' | 'discover' | 'delete'; credential: Credential }
  | { kind: 'add' | 'bulk' | 'custom' }
  | { kind: 'configure'; provider: Provider }
  | null;

export default function ProvidersPage() {
  const credentials = useCredentials();
  const providers = useProviders();
  const pools = usePools();
  const projects = useProjects();
  const [dialog, setDialog] = useState<Dialogs>(null);

  const providerList = providers.data?.items ?? [];
  const lookups = {
    providers: providerList,
    pools: pools.data?.items ?? [],
    projects: projects.data?.items ?? [],
  };
  const providerOf = (slug: string) => providerList.find((p) => p.slug === slug);
  const close = () => setDialog(null);

  const toggle = useApiMutation(
    (c: Credential) => (c.enabled ? disableCredential(c.id) : enableCredential(c.id)),
    {
      invalidate: [qk.credentials],
      success: (c) => `${c.name} ${c.enabled ? 'enabled' : 'disabled'}`,
    },
  );
  const providerToggle = useApiMutation(
    (p: Provider) => patchProvider(p.slug, { enabled: !p.enabled }),
    {
      invalidate: [qk.providers],
      success: (p) => `${p.display_name} ${p.enabled ? 'enabled' : 'disabled'}`,
    },
  );

  const credentialColumns: Column<Credential>[] = [
    {
      id: 'priority',
      header: '#',
      align: 'end',
      width: '48px',
      cell: (c) => c.priority,
      sortValue: (c) => c.priority,
    },
    {
      id: 'name',
      header: 'Credential',
      rowHeader: true,
      sortValue: (c) => c.name,
      cell: (c) => (
        <span className={styles.nameCell}>
          <span>{c.name}</span>
          <span className={styles.mono}>
            {c.secret_fingerprint} · …{c.secret_hint || '••••'}
          </span>
        </span>
      ),
    },
    {
      id: 'health',
      header: 'Health',
      sortValue: (c) => credentialHealth(c).status,
      cell: (c) => {
        const h = credentialHealth(c);
        return <StatusPill status={h.status} detail={h.detail} />;
      },
    },
    {
      id: 'validated',
      header: 'Last test',
      hideWhenCollapsed: true,
      cell: (c) =>
        c.last_validated_at ? (
          <span title={c.last_validation_detail ?? undefined}>
            {c.last_validation_result ?? '—'} · {formatWhen(c.last_validated_at)}
          </span>
        ) : (
          <span className={styles.muted}>never tested</span>
        ),
    },
    {
      id: 'billing',
      header: 'Billing',
      hideWhenCollapsed: true,
      cell: (c) => (
        <span className={styles.row}>
          <Badge
            tone={c.billing === 'paid' ? 'warning' : c.billing === 'free' ? 'success' : 'neutral'}
          >
            {c.billing ?? 'unknown'}
          </Badge>
          {c.paid_allowed ? <Badge tone="warning">paid allowed</Badge> : null}
        </span>
      ),
    },
    {
      id: 'actions',
      header: <span className="sr-only">Actions</span>,
      headerText: 'Actions',
      align: 'end',
      width: '48px',
      cell: (c) => (
        <ActionMenu
          label={`Actions for ${c.name}`}
          items={[
            {
              label: 'Test…',
              icon: <FlaskConical size={15} />,
              onSelect: () => setDialog({ kind: 'test', credential: c }),
            },
            {
              label: 'Discover models…',
              icon: <Search size={15} />,
              onSelect: () => setDialog({ kind: 'discover', credential: c }),
            },
            {
              label: 'Edit…',
              icon: <Pencil size={15} />,
              onSelect: () => setDialog({ kind: 'edit', credential: c }),
            },
            {
              label: 'Rotate secret…',
              icon: <RefreshCcw size={15} />,
              onSelect: () => setDialog({ kind: 'rotate', credential: c }),
            },
            {
              label: c.enabled ? 'Disable' : 'Enable',
              icon: <Power size={15} />,
              onSelect: () => toggle.mutate(c),
            },
            {
              label: 'Delete…',
              icon: <Trash2 size={15} />,
              destructive: true,
              separated: true,
              onSelect: () => setDialog({ kind: 'delete', credential: c }),
            },
          ]}
        />
      ),
    },
  ];

  const creds = credentials.data?.items ?? [];
  const grouped = [...new Set(creds.map((c) => c.provider_slug))].sort().map((slug) => ({
    slug,
    provider: providerOf(slug),
    items: creds.filter((c) => c.provider_slug === slug),
  }));

  const loadError = credentials.error ?? providers.error;

  return (
    <>
      <PageHeader
        title="Providers & Credentials"
        description="API keys per provider, ordered into one priority ladder. Lower numbers are tried first."
        actions={
          <>
            <Button iconStart={<FileUp size={15} />} onClick={() => setDialog({ kind: 'bulk' })}>
              Bulk import
            </Button>
            <Button
              variant="primary"
              iconStart={<Plus size={15} />}
              onClick={() => setDialog({ kind: 'add' })}
            >
              Add credential
            </Button>
          </>
        }
      />
      {loadError && !credentials.data ? (
        <ErrorState
          error={loadError}
          title="Could not load credentials"
          onRetry={() => void credentials.refetch()}
        />
      ) : null}
      {providers.data && !providers.data.catalog_available ? (
        <ErrorState
          error={providers.data.catalog_error ?? 'catalog unavailable'}
          title="The provider catalog could not be loaded"
          remedy="Built-in providers are unavailable until the gateway can read its catalog. Check the server log."
          live={false}
        />
      ) : null}
      <div className={styles.stack}>
        <Panel
          title="Priority ladder"
          description="The auto route tries credentials top to bottom; inside a route target, the same order applies. Drag a handle, use Space + arrow keys on it, or the Move buttons. Each change is saved atomically."
        >
          {credentials.data ? (
            creds.length ? (
              <Ladder credentials={creds} providers={providerList} pools={lookups.pools} />
            ) : (
              <EmptyState
                compact
                level={3}
                icon={<KeyRound />}
                title="No credentials yet"
                description="Add an API key for any provider. It becomes the first rung of the ladder."
                action={
                  <Button variant="primary" onClick={() => setDialog({ kind: 'add' })}>
                    Add credential
                  </Button>
                }
              />
            )
          ) : (
            <p className={styles.muted}>Loading…</p>
          )}
        </Panel>

        {grouped.map((g) => (
          <Panel
            key={g.slug}
            title={g.provider?.display_name ?? g.slug}
            description={
              <>
                <code>{g.slug}</code>
                {g.provider?.effective_base_url || g.provider?.base_url ? (
                  <> · {g.provider.effective_base_url ?? g.provider.base_url}</>
                ) : null}{' '}
                · {g.items.length} credential{g.items.length === 1 ? '' : 's'}
                {missingHint(g.provider) ? (
                  <>
                    {' '}
                    <Badge tone="warning">{missingHint(g.provider)}</Badge>
                  </>
                ) : null}
              </>
            }
            padding="flush"
          >
            <DataTable
              caption={`Credentials for ${g.provider?.display_name ?? g.slug}`}
              hideCaption
              columns={credentialColumns}
              rows={g.items}
              getRowId={(c) => c.id}
              defaultSort={{ columnId: 'priority', direction: 'asc' }}
              empty={null}
            />
          </Panel>
        ))}

        <Panel
          title="Providers"
          description="Built-in providers come from the catalog. Disabling a provider removes all its deployments from routing."
          actions={
            <Button
              size="sm"
              iconStart={<Plus size={14} />}
              onClick={() => setDialog({ kind: 'custom' })}
            >
              Custom provider
            </Button>
          }
          padding="flush"
        >
          <DataTable
            caption="Providers"
            hideCaption
            status={providers.isPending ? 'loading' : providers.isError ? 'error' : 'ready'}
            error={providers.error}
            onRetry={() => void providers.refetch()}
            rows={providerList}
            getRowId={(p) => p.slug}
            empty={
              <EmptyState
                compact
                level={3}
                title="No providers"
                action={<p>Check that the catalog loads (server log).</p>}
              />
            }
            columns={[
              {
                id: 'name',
                header: 'Provider',
                rowHeader: true,
                sortValue: (p) => p.display_name,
                cell: (p) => (
                  <span className={styles.nameCell}>
                    <span>
                      {p.display_name} {p.anomaly ? <Badge tone="danger">{p.anomaly}</Badge> : null}
                    </span>
                    <span className={styles.mono}>{p.slug}</span>
                  </span>
                ),
              },
              {
                id: 'source',
                header: 'Source',
                hideWhenCollapsed: true,
                cell: (p) => (
                  <span className={styles.row}>
                    <Badge tone={p.source === 'catalog' ? 'neutral' : 'info'}>{p.source}</Badge>
                    {p.is_local ? <Badge tone="violet">local</Badge> : null}
                  </span>
                ),
              },
              {
                id: 'creds',
                header: 'Credentials',
                align: 'end',
                sortValue: (p) => p.credential_count,
                cell: (p) => p.credential_count,
              },
              {
                id: 'url',
                header: 'Base URL',
                hideWhenCollapsed: true,
                cell: (p) => (
                  <span className={styles.nameCell}>
                    <span className={styles.mono}>{p.effective_base_url ?? p.base_url ?? '—'}</span>
                    {missingHint(p) ? <Badge tone="warning">{missingHint(p)}</Badge> : null}
                  </span>
                ),
              },
              {
                id: 'configure',
                header: <span className="sr-only">Configure</span>,
                headerText: 'Configure',
                align: 'end',
                cell: (p) =>
                  p.base_url_variables?.length ? (
                    <Button
                      size="sm"
                      variant={p.missing_variables?.length ? 'primary' : 'ghost'}
                      iconStart={<Settings2 size={14} />}
                      onClick={() => setDialog({ kind: 'configure', provider: p })}
                      aria-label={`Configure ${p.display_name}`}
                    >
                      Configure
                    </Button>
                  ) : null,
              },
              {
                id: 'enabled',
                header: 'Enabled',
                cell: (p) => (
                  <Switch
                    checked={p.enabled}
                    onCheckedChange={() => providerToggle.mutate(p)}
                    label={<span className="sr-only">{p.display_name} enabled</span>}
                    pending={providerToggle.isPending && providerToggle.variables.slug === p.slug}
                  />
                ),
              },
            ]}
          />
        </Panel>
      </div>

      <AddCredentialDrawer
        open={dialog?.kind === 'add'}
        onOpenChange={(o) => setDialog(o ? { kind: 'add' } : null)}
        lookups={lookups}
        defaultPriority={nextPriority(creds)}
        onTest={(c) => setDialog({ kind: 'test', credential: c })}
      />
      <EditCredentialDrawer
        credential={dialog?.kind === 'edit' ? dialog.credential : null}
        onClose={close}
        lookups={lookups}
      />
      <RotateSecretDialog
        credential={dialog?.kind === 'rotate' ? dialog.credential : null}
        onClose={close}
      />
      <TestCredentialDialog
        credential={dialog?.kind === 'test' ? dialog.credential : null}
        provider={dialog?.kind === 'test' ? providerOf(dialog.credential.provider_slug) : undefined}
        onClose={close}
      />
      <DiscoverModelsDialog
        credential={dialog?.kind === 'discover' ? dialog.credential : null}
        provider={
          dialog?.kind === 'discover' ? providerOf(dialog.credential.provider_slug) : undefined
        }
        onClose={close}
      />
      <BulkImportDrawer
        open={dialog?.kind === 'bulk'}
        onOpenChange={(o) => setDialog(o ? { kind: 'bulk' } : null)}
      />
      <CustomProviderDialog
        open={dialog?.kind === 'custom'}
        onOpenChange={(o) => setDialog(o ? { kind: 'custom' } : null)}
      />
      <DeleteCredential
        credential={dialog?.kind === 'delete' ? dialog.credential : null}
        onClose={close}
      />
      <ProviderVariablesDialog
        provider={dialog?.kind === 'configure' ? dialog.provider : null}
        onClose={close}
      />
    </>
  );
}

function DeleteCredential({
  credential,
  onClose,
}: {
  credential: Credential | null;
  onClose: () => void;
}) {
  const m = useApiMutation((c: Credential) => deleteCredential(c.id), {
    invalidate: [qk.credentials, qk.providers, qk.pools],
    success: (_d, c) => `${c.name} deleted`,
    errorToast: false,
  });
  return (
    <ConfirmDialog
      open={credential !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={`Delete ${credential?.name ?? 'credential'}?`}
      description="The encrypted secret is destroyed. This cannot be undone."
      consequences={['Routing stops using it immediately', 'Past traces keep its name']}
      confirmLabel="Delete credential"
      destructive
      confirmPhrase={credential?.name}
      onConfirm={async () => {
        if (credential) await m.mutateAsync(credential);
      }}
    />
  );
}
