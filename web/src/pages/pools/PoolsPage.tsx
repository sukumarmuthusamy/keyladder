import { Info, Layers, Pencil, Plus, Trash2, Unlink } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router';
import { isApiError } from '@/api/client';
import { attachToPool, createPool, deletePool, detachFromPool, updatePool } from '@/api/endpoints';
import {
  qk,
  useApiMutation,
  useCredentials,
  useLimitStatus,
  usePools,
  useProviders,
} from '@/api/queries';
import type { Credential, Pool } from '@/api/types';
import { PageHeader } from '@/components/shell/PageHeader';
import { ActionMenu } from '@/components/ui/ActionMenu';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { Dialog } from '@/components/ui/Dialog';
import { EmptyState } from '@/components/ui/EmptyState';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { IconButton } from '@/components/ui/IconButton';
import { Input } from '@/components/ui/Input';
import { Panel } from '@/components/ui/Panel';
import { QuotaMeter } from '@/components/ui/QuotaMeter';
import { Select } from '@/components/ui/Select';
import { LoadingBlock } from '@/components/ui/Skeleton';
import { StatusPill } from '@/components/ui/StatusPill';
import { credentialHealth, metricUnit } from '@/lib/domain';
import styles from '../pages.module.css';

export default function PoolsPage() {
  const pools = usePools();
  const credentials = useCredentials();
  const providers = useProviders();
  const status = useLimitStatus();
  const [form, setForm] = useState<{ pool: Pool | null } | null>(null);
  const [attach, setAttach] = useState<Pool | null>(null);
  const [del, setDel] = useState<Pool | null>(null);
  const creds = credentials.data?.items ?? [];
  const providerName = (slug: string) =>
    providers.data?.items.find((p) => p.slug === slug)?.display_name ?? slug;

  const detach = useApiMutation(
    ({ pool, c }: { pool: Pool; c: Credential }) => detachFromPool(pool.id, c.id),
    {
      invalidate: [qk.pools, qk.credentials],
      success: (_d, v) => `${v.c.name} left ${v.pool.name}`,
    },
  );

  return (
    <>
      <PageHeader
        title="Quota Pools"
        description="Group credentials that draw on the same provider account so their quota is counted once."
        actions={
          <Button
            variant="primary"
            iconStart={<Plus size={15} />}
            onClick={() => setForm({ pool: null })}
          >
            New pool
          </Button>
        }
      />
      <div className={styles.stack}>
        <div className={styles.callout}>
          <Info size={16} aria-hidden="true" />
          <span>
            <strong>Why pools:</strong> two API keys created in the same provider account (for
            example one Google Cloud project) share that account’s quota — adding keys does not add
            quota. Put them in one pool and set the limit on the pool: a pool cap of 10/day admits
            10 requests in total, however they split between the keys. When one pooled key reports
            quota exhaustion, the whole pool cools down.
          </span>
        </div>
        {pools.isError ? (
          <ErrorState
            error={pools.error}
            title="Could not load pools"
            onRetry={() => void pools.refetch()}
          />
        ) : null}
        {pools.isPending ? <LoadingBlock label="Loading pools" /> : null}
        {pools.data?.items.length === 0 ? (
          <Panel>
            <EmptyState
              icon={<Layers />}
              title="No pools"
              description="Create a pool when two or more credentials share one provider account."
              action={
                <Button variant="primary" onClick={() => setForm({ pool: null })}>
                  New pool
                </Button>
              }
            />
          </Panel>
        ) : null}
        <div className={styles.grid2}>
          {(pools.data?.items ?? []).map((pool) => {
            const members = creds.filter((c) => c.pool_id === pool.id);
            const limits = (status.data ?? []).filter(
              (l) => l.scope_type === 'pool' && l.scope_id === pool.id,
            );
            return (
              <Panel
                key={pool.id}
                title={pool.name}
                description={`${providerName(pool.provider_slug)} · ${members.length} credential${members.length === 1 ? '' : 's'}${pool.description ? ` · ${pool.description}` : ''}`}
                actions={
                  <span className={styles.row}>
                    <Button size="sm" onClick={() => setAttach(pool)}>
                      Add credentials
                    </Button>
                    <ActionMenu
                      label={`Actions for ${pool.name}`}
                      items={[
                        {
                          label: 'Edit…',
                          icon: <Pencil size={15} />,
                          onSelect: () => setForm({ pool }),
                        },
                        {
                          label: 'Delete…',
                          icon: <Trash2 size={15} />,
                          destructive: true,
                          separated: true,
                          onSelect: () => setDel(pool),
                        },
                      ]}
                    />
                  </span>
                }
              >
                <div className={styles.stackSm}>
                  {members.length ? (
                    <ul className={styles.list} aria-label={`Members of ${pool.name}`}>
                      {members.map((c) => {
                        const h = credentialHealth(c);
                        return (
                          <li key={c.id} className={styles.listItem}>
                            <span className={styles.grow}>
                              {c.name} <span className={styles.small}>priority {c.priority}</span>
                            </span>
                            <StatusPill status={h.status} detail={h.detail} />
                            <IconButton
                              size="sm"
                              label={`Remove ${c.name} from ${pool.name}`}
                              icon={<Unlink />}
                              onClick={() => detach.mutate({ pool, c })}
                            />
                          </li>
                        );
                      })}
                    </ul>
                  ) : (
                    <p className={styles.muted}>No members yet.</p>
                  )}
                  {limits.length ? (
                    limits.map((l) => (
                      <QuotaMeter
                        key={l.limit_id}
                        label={l.name}
                        used={l.used.effective}
                        cap={l.cap}
                        reserve={l.reserve}
                        unit={metricUnit(l.metric)}
                        uncertain={l.used.uncertain}
                        confidence={
                          l.used.uncertain > 0
                            ? 'uncertain'
                            : l.used.reserved > 0
                              ? 'estimated'
                              : 'observed'
                        }
                        resetsAt={l.next_reset ? new Date(l.next_reset) : null}
                      />
                    ))
                  ) : (
                    <p className={styles.small}>
                      No limit on this pool. <Link to="/limits">Add one</Link> to cap the shared
                      quota.
                    </p>
                  )}
                </div>
              </Panel>
            );
          })}
        </div>
      </div>
      <PoolDialog state={form} onClose={() => setForm(null)} />
      <AttachDialog pool={attach} credentials={creds} onClose={() => setAttach(null)} />
      <DeletePool pool={del} onClose={() => setDel(null)} />
    </>
  );
}

function PoolDialog({
  state,
  onClose,
}: {
  state: { pool: Pool | null } | null;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={state !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={state?.pool ? `Edit ${state.pool.name}` : 'New pool'}
    >
      {state ? <PoolForm pool={state.pool} onDone={onClose} /> : null}
    </Dialog>
  );
}

function PoolForm({ pool, onDone }: { pool: Pool | null; onDone: () => void }) {
  const providers = useProviders();
  const [name, setName] = useState(pool?.name ?? '');
  const [provider, setProvider] = useState(pool?.provider_slug ?? '');
  const [description, setDescription] = useState(pool?.description ?? '');
  const m = useApiMutation(
    () =>
      pool
        ? updatePool(pool.id, { name: name.trim(), description: description.trim() })
        : createPool({
            name: name.trim(),
            provider_slug: provider,
            description: description.trim(),
          }),
    { invalidate: [qk.pools], success: pool ? 'Pool updated' : 'Pool created', errorToast: false },
  );
  const errs = isApiError(m.error) ? m.error.fieldErrors : {};
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        m.mutate(undefined, { onSuccess: onDone });
      }}
    >
      {m.error && !Object.keys(errs).length ? <ErrorState error={m.error} compact /> : null}
      <FormField label="Name" required error={errs.name}>
        <Input value={name} onChange={(e) => setName(e.target.value)} />
      </FormField>
      <FormField
        label="Provider"
        required
        error={errs.provider_slug}
        help={pool ? 'A pool’s provider cannot change.' : undefined}
      >
        <Select
          value={provider}
          disabled={Boolean(pool)}
          onChange={(e) => setProvider(e.target.value)}
          placeholder="Choose…"
          options={(providers.data?.items ?? []).map((p) => ({
            value: p.slug,
            label: p.display_name,
          }))}
        />
      </FormField>
      <FormField
        label="Description"
        error={errs.description}
        help="e.g. which provider account this is."
      >
        <Input value={description} onChange={(e) => setDescription(e.target.value)} />
      </FormField>
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onDone}>
          Cancel
        </Button>
        <Button
          variant="primary"
          type="submit"
          pending={m.isPending}
          disabled={!name.trim() || (!pool && !provider)}
        >
          {pool ? 'Save' : 'Create pool'}
        </Button>
      </div>
    </form>
  );
}

function AttachDialog({
  pool,
  credentials,
  onClose,
}: {
  pool: Pool | null;
  credentials: Credential[];
  onClose: () => void;
}) {
  return (
    <Dialog
      open={pool !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={pool ? `Add credentials to ${pool.name}` : 'Add credentials'}
      description="Only credentials of the pool’s provider can join. A credential belongs to at most one pool."
    >
      {pool ? <AttachForm pool={pool} credentials={credentials} onDone={onClose} /> : null}
    </Dialog>
  );
}

function AttachForm({
  pool,
  credentials,
  onDone,
}: {
  pool: Pool;
  credentials: Credential[];
  onDone: () => void;
}) {
  const eligible = credentials.filter(
    (c) => c.provider_slug === pool.provider_slug && c.pool_id !== pool.id,
  );
  const [selected, setSelected] = useState<string[]>([]);
  const m = useApiMutation(() => attachToPool(pool.id, selected), {
    invalidate: [qk.pools, qk.credentials],
    success: `Added to ${pool.name}`,
    errorToast: false,
  });
  return (
    <div className={styles.form}>
      {eligible.length ? (
        eligible.map((c) => (
          <Checkbox
            key={c.id}
            label={c.name}
            description={c.pool_id ? 'Currently in another pool — it will move.' : undefined}
            checked={selected.includes(c.id)}
            onChange={(e) =>
              setSelected(
                e.target.checked ? [...selected, c.id] : selected.filter((x) => x !== c.id),
              )
            }
          />
        ))
      ) : (
        <p className={styles.muted}>No other credentials of this provider.</p>
      )}
      {m.error ? <ErrorState error={m.error} compact /> : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onDone}>
          Cancel
        </Button>
        <Button
          variant="primary"
          disabled={!selected.length}
          pending={m.isPending}
          onClick={() => m.mutate(undefined, { onSuccess: onDone })}
        >
          Add {selected.length || ''}
        </Button>
      </div>
    </div>
  );
}

function DeletePool({ pool, onClose }: { pool: Pool | null; onClose: () => void }) {
  const m = useApiMutation((p: Pool) => deletePool(p.id), {
    invalidate: [qk.pools, qk.credentials],
    success: (_d, p) => `Pool ${p.name} deleted`,
    errorToast: false,
  });
  return (
    <ConfirmDialog
      open={pool !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={`Delete pool ${pool?.name ?? ''}?`}
      description="Member credentials stay but no longer share a quota; their pool limits stop applying."
      confirmLabel="Delete pool"
      destructive
      confirmPhrase={pool?.name}
      onConfirm={async () => {
        if (pool) await m.mutateAsync(pool);
      }}
    />
  );
}
