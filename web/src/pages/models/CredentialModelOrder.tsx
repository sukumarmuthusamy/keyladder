import { X } from 'lucide-react';
import { useState } from 'react';
import { putCredentialModels } from '@/api/endpoints';
import { qk, useApiMutation, useCredentialModels, useCredentials, useModels } from '@/api/queries';
import type { Assignment, Credential } from '@/api/types';
import { Button } from '@/components/ui/Button';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { IconButton } from '@/components/ui/IconButton';
import { Panel } from '@/components/ui/Panel';
import { PriorityList } from '@/components/ui/PriorityList';
import { Select } from '@/components/ui/Select';
import { LoadingBlock } from '@/components/ui/Skeleton';
import styles from '../pages.module.css';

/**
 * Which models a credential serves, and in what order. No rows = every enabled model of the provider in
 * catalog order. Explicit rows restrict the models and order them by rank.
 */
export function CredentialModelOrder() {
  const credentials = useCredentials();
  const [id, setId] = useState('');
  const cred = credentials.data?.items.find((c) => c.id === id) ?? null;
  return (
    <Panel
      title="Per-credential model order"
      description="Within one credential, models are tried in this order (after credential priority)."
    >
      <div className={styles.stack}>
        <FormField label="Credential">
          <Select
            value={id}
            onChange={(e) => setId(e.target.value)}
            placeholder="Choose a credential…"
            options={(credentials.data?.items ?? []).map((c) => ({
              value: c.id,
              label: `${c.name} (${c.provider_slug})`,
            }))}
          />
        </FormField>
        {cred ? <Editor key={cred.id} credential={cred} /> : null}
      </div>
    </Panel>
  );
}

function Editor({ credential }: { credential: Credential }) {
  const assignments = useCredentialModels(credential.id);
  const models = useModels({ provider: credential.provider_slug });
  const [draft, setDraft] = useState<Assignment[] | null>(null);
  const [add, setAdd] = useState('');
  const save = useApiMutation(
    (items: Assignment[]) =>
      putCredentialModels(
        credential.id,
        items.map((a, i) => ({ model_id: a.model_id, rank: i, enabled: a.enabled })),
      ),
    { invalidate: [qk.credentialModels(credential.id)], success: 'Model order saved' },
  );
  if (assignments.isPending || models.isPending)
    return <LoadingBlock label="Loading assignments" />;
  if (assignments.isError)
    return <ErrorState error={assignments.error} onRetry={() => void assignments.refetch()} />;
  const current = draft ?? assignments.data;
  const providerModels = models.data?.items ?? [];
  const nameOf = (modelId: string) =>
    providerModels.find((m) => m.id === modelId)?.model_id ?? modelId;
  const unassigned = providerModels.filter((m) => !current.some((a) => a.model_id === m.id));

  if (!current.length && draft === null) {
    return (
      <div className={styles.stackSm}>
        <p className={styles.muted}>
          No explicit list: {credential.name} serves every enabled {credential.provider_slug} model
          ({providerModels.filter((m) => m.enabled).length}) in catalog order.
        </p>
        <div>
          <Button
            onClick={() =>
              setDraft(
                providerModels
                  .filter((m) => m.enabled)
                  .map((m, i) => ({
                    model_id: m.id,
                    rank: i,
                    enabled: true,
                    upstream_model_id: m.model_id,
                  })),
              )
            }
          >
            Customize order
          </Button>
        </div>
      </div>
    );
  }

  return (
    <div className={styles.stackSm}>
      <PriorityList
        label={`Models served by ${credential.name}`}
        items={current.map((a) => ({
          id: a.model_id,
          name: nameOf(a.model_id),
          meta: (
            <IconButton
              size="sm"
              label={`Remove ${nameOf(a.model_id)}`}
              icon={<X />}
              onClick={() => setDraft(current.filter((x) => x.model_id !== a.model_id))}
            />
          ),
        }))}
        onReorder={(ids) =>
          setDraft(ids.flatMap((mid) => current.filter((a) => a.model_id === mid)))
        }
      />
      <div className={styles.toolbar}>
        <FormField label="Add a model">
          <Select
            value={add}
            onChange={(e) => setAdd(e.target.value)}
            placeholder="Choose…"
            options={unassigned.map((m) => ({ value: m.id, label: m.model_id }))}
          />
        </FormField>
        <Button
          disabled={!add}
          onClick={() => {
            setDraft([
              ...current,
              {
                model_id: add,
                rank: current.length,
                enabled: true,
                upstream_model_id: nameOf(add),
              },
            ]);
            setAdd('');
          }}
        >
          Add
        </Button>
        <div className={styles.toolbarEnd}>
          <Button onClick={() => save.mutate([], { onSuccess: () => setDraft(null) })}>
            Reset to all models
          </Button>
          <Button
            variant="primary"
            disabled={draft === null}
            pending={save.isPending}
            onClick={() => save.mutate(current, { onSuccess: () => setDraft(null) })}
          >
            Save order
          </Button>
        </div>
      </div>
    </div>
  );
}
