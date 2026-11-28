import { useQueryClient } from '@tanstack/react-query';
import { useMemo, useRef, useState } from 'react';
import { reorderCredentials } from '@/api/endpoints';
import { qk } from '@/api/queries';
import type { Credential, Pool, Provider } from '@/api/types';
import { Badge } from '@/components/ui/Badge';
import { ErrorState } from '@/components/ui/ErrorState';
import { PriorityList } from '@/components/ui/PriorityList';
import type { PriorityItem } from '@/components/ui/PriorityList';
import { StatusPill } from '@/components/ui/StatusPill';
import { useToast } from '@/components/ui/Toast';
import { credentialHealth, sortLadder } from '@/lib/domain';
import styles from '../pages.module.css';

/**
 * The global priority ladder (lower = tried first). Every move saves the whole order in one atomic
 * POST /credentials/reorder; on failure the previous order is restored and the error is shown.
 */
export function Ladder({
  credentials,
  providers,
  pools,
}: {
  credentials: Credential[];
  providers: Provider[];
  pools: Pool[];
}) {
  const qc = useQueryClient();
  const toast = useToast();
  const [optimistic, setOptimistic] = useState<string[] | null>(null);
  const [pending, setPending] = useState(0);
  const [error, setError] = useState<unknown>(null);
  // Saves are serialized so rapid keyboard moves land in order; controls stay enabled (focus is kept).
  const chain = useRef<Promise<void>>(Promise.resolve());
  const inFlight = useRef(0);

  const byId = useMemo(() => new Map(credentials.map((c) => [c.id, c])), [credentials]);
  const ordered = optimistic
    ? optimistic.flatMap((id) => {
        const c = byId.get(id);
        return c ? [c] : [];
      })
    : sortLadder(credentials);
  const providerName = (slug: string) =>
    providers.find((p) => p.slug === slug)?.display_name ?? slug;
  const poolName = (id: string | null) => (id ? pools.find((p) => p.id === id)?.name : undefined);

  const items: PriorityItem[] = ordered.map((c) => {
    const h = credentialHealth(c);
    const pool = poolName(c.pool_id);
    return {
      id: c.id,
      name: c.name,
      description: (
        <>
          {providerName(c.provider_slug)}
          {pool ? ` · pool ${pool}` : ''} · key …{c.secret_hint || '••••'}
        </>
      ),
      meta: (
        <>
          {c.paid_allowed ? <Badge tone="warning">paid allowed</Badge> : null}
          <StatusPill status={h.status} detail={h.detail} context="Health" />
        </>
      ),
    };
  });

  function onReorder(ids: string[]) {
    setOptimistic(ids);
    setError(null);
    inFlight.current += 1;
    setPending(inFlight.current);
    chain.current = chain.current.then(async () => {
      try {
        await reorderCredentials(ids.map((id, i) => ({ id, priority: i + 1 })));
        await qc.invalidateQueries({ queryKey: qk.credentials });
        toast({ tone: 'success', title: 'Priority ladder saved' });
      } catch (e) {
        setError(e);
        setOptimistic(null);
        await qc.invalidateQueries({ queryKey: qk.credentials });
      } finally {
        inFlight.current -= 1;
        if (inFlight.current === 0) setOptimistic(null);
        setPending(inFlight.current);
      }
    });
  }

  return (
    <div className={styles.stackSm}>
      <PriorityList label="Global credential priority" items={items} onReorder={onReorder} />
      {pending > 0 ? (
        <p className={styles.small} role="status">
          Saving order…
        </p>
      ) : null}
      {error ? (
        <ErrorState
          error={error}
          title="The new order was not saved; the previous order is restored"
          compact
        />
      ) : null}
    </div>
  );
}
