import { CircleCheck } from 'lucide-react';
import { useState } from 'react';
import type { SubmitEvent } from 'react';
import { isApiError } from '@/api/client';
import { createCredential, rotateCredentialSecret, updateCredential } from '@/api/endpoints';
import { qk, useApiMutation } from '@/api/queries';
import type {
  Credential,
  CredentialCreate,
  CredentialUpdate,
  Pool,
  Project,
  Provider,
} from '@/api/types';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { Dialog } from '@/components/ui/Dialog';
import { Drawer } from '@/components/ui/Drawer';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { KeyValue } from '@/components/ui/KeyValue';
import { PasswordInput } from '@/components/ui/PasswordInput';
import { Select } from '@/components/ui/Select';
import { Textarea } from '@/components/ui/Textarea';
import styles from '../pages.module.css';

interface Lookups {
  providers: Provider[];
  pools: Pool[];
  projects: Project[];
}

interface Values {
  provider_slug: string;
  name: string;
  priority: string;
  pool_id: string;
  billing: string;
  paid_allowed: boolean;
  max_concurrency: string;
  expires_at: string;
  rotation_note: string;
  allProjects: boolean;
  project_ids: string[];
}

function toLocalInput(iso: string | null): string {
  if (!iso) return '';
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function initial(c: Credential | null, priority: number): Values {
  return {
    provider_slug: c?.provider_slug ?? '',
    name: c?.name ?? '',
    priority: String(c?.priority ?? priority),
    pool_id: c?.pool_id ?? '',
    billing: c?.billing ?? 'unknown',
    paid_allowed: c?.paid_allowed ?? false,
    max_concurrency: c?.max_concurrency ? String(c.max_concurrency) : '',
    expires_at: toLocalInput(c?.expires_at ?? null),
    rotation_note: c?.rotation_note ?? '',
    allProjects: c?.allowed_project_ids === null || c?.allowed_project_ids === undefined,
    project_ids: c?.allowed_project_ids ?? [],
  };
}

function common(v: Values): CredentialUpdate {
  return {
    name: v.name.trim(),
    priority: v.priority ? Number(v.priority) : null,
    pool_id: v.pool_id || null,
    billing: v.billing as CredentialUpdate['billing'],
    paid_allowed: v.paid_allowed,
    max_concurrency: v.max_concurrency ? Number(v.max_concurrency) : null,
    expires_at: v.expires_at ? new Date(v.expires_at).toISOString() : null,
    rotation_note: v.rotation_note.trim() || null,
    allowed_project_ids: v.allProjects ? null : v.project_ids,
  };
}

function Fields({
  v,
  set,
  errors,
  lookups,
}: {
  v: Values;
  set: (patch: Partial<Values>) => void;
  errors: Record<string, string>;
  lookups: Lookups;
}) {
  const pools = lookups.pools.filter((p) => p.provider_slug === v.provider_slug);
  return (
    <>
      <div className={styles.formRow}>
        <FormField
          label="Name"
          required
          error={errors.name}
          help="Shown in traces, headers and the ladder. Not secret."
        >
          <Input
            value={v.name}
            onChange={(e) => set({ name: e.target.value })}
            autoComplete="off"
          />
        </FormField>
        <FormField label="Priority" error={errors.priority} help="Lower is tried first.">
          <Input
            type="number"
            min={1}
            value={v.priority}
            onChange={(e) => set({ priority: e.target.value })}
          />
        </FormField>
      </div>
      <div className={styles.formRow}>
        <FormField
          label="Quota pool"
          error={errors.pool_id}
          help={
            pools.length
              ? 'Credentials sharing one provider account must share a pool.'
              : 'No pool exists for this provider.'
          }
        >
          <Select
            value={v.pool_id}
            onChange={(e) => set({ pool_id: e.target.value })}
            placeholder="No pool"
            options={pools.map((p) => ({ value: p.id, label: p.name }))}
          />
        </FormField>
        <FormField
          label="Billing"
          error={errors.billing}
          help="“paid” makes every model on this key paid."
        >
          <Select
            value={v.billing}
            onChange={(e) => set({ billing: e.target.value })}
            options={[
              { value: 'unknown', label: 'Unknown' },
              { value: 'free', label: 'Free tier' },
              { value: 'paid', label: 'Paid (billing enabled)' },
            ]}
          />
        </FormField>
      </div>
      <Checkbox
        label="Allow paid usage on this credential"
        description="Also requires the gateway-wide paid usage switch and a known price."
        checked={v.paid_allowed}
        onChange={(e) => set({ paid_allowed: e.target.checked })}
      />
      <div className={styles.formRow}>
        <FormField
          label="Max concurrent requests"
          error={errors.max_concurrency}
          help="Empty = no implicit limit."
        >
          <Input
            type="number"
            min={1}
            value={v.max_concurrency}
            onChange={(e) => set({ max_concurrency: e.target.value })}
          />
        </FormField>
        <FormField label="Expires" error={errors.expires_at} help="Never routed after this time.">
          <Input
            type="datetime-local"
            value={v.expires_at}
            onChange={(e) => set({ expires_at: e.target.value })}
          />
        </FormField>
      </div>
      <FormField
        label="Rotation note"
        error={errors.rotation_note}
        help="Where this key is managed; not secret."
      >
        <Textarea
          rows={2}
          value={v.rotation_note}
          onChange={(e) => set({ rotation_note: e.target.value })}
        />
      </FormField>
      <fieldset className={styles.fieldset}>
        <legend>Projects allowed to use it</legend>
        <Checkbox
          label="All projects"
          checked={v.allProjects}
          onChange={(e) => set({ allProjects: e.target.checked })}
        />
        {!v.allProjects
          ? lookups.projects.map((p) => (
              <Checkbox
                key={p.id}
                label={p.name}
                description={p.slug}
                checked={v.project_ids.includes(p.id)}
                onChange={(e) =>
                  set({
                    project_ids: e.target.checked
                      ? [...v.project_ids, p.id]
                      : v.project_ids.filter((x) => x !== p.id),
                  })
                }
              />
            ))
          : null}
        {!v.allProjects && lookups.projects.length === 0 ? (
          <p className={styles.small}>No projects yet.</p>
        ) : null}
      </fieldset>
    </>
  );
}

const fieldErrors = (e: unknown) => (isApiError(e) ? e.fieldErrors : {});

export function AddCredentialDrawer({
  open,
  onOpenChange,
  lookups,
  defaultPriority,
  onTest,
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  lookups: Lookups;
  defaultPriority: number;
  onTest: (c: Credential) => void;
}) {
  return (
    <Drawer
      open={open}
      onOpenChange={onOpenChange}
      title="Add credential"
      description="The secret is encrypted at rest and never shown again."
      width="md"
    >
      <AddCredentialBody
        lookups={lookups}
        defaultPriority={defaultPriority}
        onTest={onTest}
        onDone={() => onOpenChange(false)}
      />
    </Drawer>
  );
}

function AddCredentialBody({
  lookups,
  defaultPriority,
  onTest,
  onDone,
}: {
  lookups: Lookups;
  defaultPriority: number;
  onTest: (c: Credential) => void;
  onDone: () => void;
}) {
  const [v, setV] = useState<Values>(() => initial(null, defaultPriority));
  const [secret, setSecret] = useState('');
  const [saved, setSaved] = useState<Credential | null>(null);
  const [localErrors, setLocalErrors] = useState<Record<string, string>>({});
  const m = useApiMutation((body: CredentialCreate) => createCredential(body), {
    sensitive: true,
    invalidate: [qk.credentials, qk.providers, qk.pools],
    success: (c) => `Credential ${c.name} saved`,
    errorToast: false,
  });
  const errors = { ...fieldErrors(m.error), ...localErrors };
  const provider = lookups.providers.find((p) => p.slug === v.provider_slug);

  function submit(e: SubmitEvent) {
    e.preventDefault();
    const local: Record<string, string> = {};
    if (!v.provider_slug) local.provider_slug = 'Choose a provider.';
    if (!v.name.trim()) local.name = 'Give the credential a name.';
    if (!secret) local.secret = 'Paste the API key.';
    setLocalErrors(local);
    if (Object.keys(local).length) return;
    m.mutate(
      {
        ...common(v),
        provider_slug: v.provider_slug,
        name: v.name.trim(),
        secret,
      },
      {
        onSuccess: (c) => {
          setSecret('');
          setSaved(c);
          m.reset(); // the request body held the secret (I4)
        },
      },
    );
  }

  if (saved) {
    return (
      <div className={styles.form}>
        <p className={styles.row} role="status">
          <CircleCheck size={16} aria-hidden="true" /> <strong>{saved.name}</strong> saved. The
          secret is no longer held by this page.
        </p>
        <KeyValue
          items={[
            { label: 'Provider', value: saved.provider_slug, mono: true },
            { label: 'Fingerprint', value: saved.secret_fingerprint, mono: true },
            {
              label: 'Ends with',
              value: saved.secret_hint ? `…${saved.secret_hint}` : 'not shown (short secret)',
              mono: true,
            },
            { label: 'Priority', value: saved.priority },
          ]}
        />
        <p className={styles.muted}>
          The fingerprint identifies this secret in the dashboard and CLI without revealing it. Test
          the key to confirm the provider accepts it.
        </p>
        <div className={styles.formActions}>
          <Button onClick={onDone}>Close</Button>
          <Button
            onClick={() => {
              setSaved(null);
              setV(initial(null, defaultPriority + 1));
            }}
          >
            Add another
          </Button>
          <Button variant="primary" onClick={() => onTest(saved)}>
            Test this credential…
          </Button>
        </div>
      </div>
    );
  }

  return (
    <form className={styles.form} onSubmit={submit} noValidate>
      {m.error && !Object.keys(fieldErrors(m.error)).length ? (
        <ErrorState error={m.error} title="Not saved" compact />
      ) : null}
      <FormField label="Provider" required error={errors.provider_slug}>
        <Select
          value={v.provider_slug}
          onChange={(e) => setV({ ...v, provider_slug: e.target.value, pool_id: '' })}
          placeholder="Choose a provider…"
          options={lookups.providers
            .filter((p) => !p.anomaly)
            .map((p) => ({ value: p.slug, label: `${p.display_name} (${p.slug})` }))}
        />
      </FormField>
      <FormField
        label="API key"
        required
        error={errors.secret}
        help={
          provider?.docs_url ? (
            <>Paste the key exactly as the provider issued it. It is never displayed again.</>
          ) : (
            'It is never displayed again.'
          )
        }
      >
        <PasswordInput
          value={secret}
          onChange={(e) => setSecret(e.target.value)}
          purpose="secret"
        />
      </FormField>
      <Fields v={v} set={(p) => setV({ ...v, ...p })} errors={errors} lookups={lookups} />
      <div className={styles.formActions}>
        <Button variant="primary" type="submit" pending={m.isPending} pendingLabel="Saving…">
          Save credential
        </Button>
      </div>
    </form>
  );
}

export function EditCredentialDrawer({
  credential,
  onClose,
  lookups,
}: {
  credential: Credential | null;
  onClose: () => void;
  lookups: Lookups;
}) {
  return (
    <Drawer
      open={credential !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={credential ? `Edit ${credential.name}` : 'Edit credential'}
      description="Settings only. Use “Rotate secret” to replace the key itself."
    >
      {credential ? <EditBody credential={credential} lookups={lookups} onDone={onClose} /> : null}
    </Drawer>
  );
}

function EditBody({
  credential,
  lookups,
  onDone,
}: {
  credential: Credential;
  lookups: Lookups;
  onDone: () => void;
}) {
  const [v, setV] = useState<Values>(() => initial(credential, credential.priority));
  const m = useApiMutation((body: CredentialUpdate) => updateCredential(credential.id, body), {
    invalidate: [qk.credentials, qk.pools],
    success: 'Credential updated',
    errorToast: false,
  });
  const errors = fieldErrors(m.error);
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        m.mutate(common(v), { onSuccess: onDone });
      }}
    >
      {m.error && !Object.keys(errors).length ? (
        <ErrorState error={m.error} title="Not saved" compact />
      ) : null}
      <KeyValue
        items={[
          { label: 'Provider', value: credential.provider_slug, mono: true },
          { label: 'Fingerprint', value: credential.secret_fingerprint, mono: true },
        ]}
      />
      <Fields v={v} set={(p) => setV({ ...v, ...p })} errors={errors} lookups={lookups} />
      <div className={styles.formActions}>
        <Button onClick={onDone}>Cancel</Button>
        <Button variant="primary" type="submit" pending={m.isPending}>
          Save changes
        </Button>
      </div>
    </form>
  );
}

/** Replace the secret. The new value is sent once and dropped from state on success. */
export function RotateSecretDialog({
  credential,
  onClose,
}: {
  credential: Credential | null;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={credential !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={credential ? `Rotate secret of ${credential.name}` : 'Rotate secret'}
      description="Paste the new key. The old one stops being used immediately; health and quarantine are reset."
    >
      {credential ? <RotateBody credential={credential} onDone={onClose} /> : null}
    </Dialog>
  );
}

function RotateBody({ credential, onDone }: { credential: Credential; onDone: () => void }) {
  const [secret, setSecret] = useState('');
  const m = useApiMutation((s: string) => rotateCredentialSecret(credential.id, s), {
    sensitive: true,
    invalidate: [qk.credentials],
    success: (c) => `Secret rotated — new fingerprint ${c.secret_fingerprint}`,
    errorToast: false,
  });
  return (
    <form
      className={styles.form}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        if (!secret) return;
        m.mutate(secret, {
          onSuccess: () => {
            setSecret('');
            onDone();
          },
        });
      }}
    >
      <KeyValue
        items={[{ label: 'Current fingerprint', value: credential.secret_fingerprint, mono: true }]}
      />
      <FormField
        label="New API key"
        required
        error={isApiError(m.error) ? m.error.fieldErrors.secret : undefined}
      >
        <PasswordInput
          value={secret}
          onChange={(e) => setSecret(e.target.value)}
          purpose="secret"
        />
      </FormField>
      {m.error && !(isApiError(m.error) && m.error.fieldErrors.secret) ? (
        <ErrorState error={m.error} compact />
      ) : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onDone}>
          Cancel
        </Button>
        <Button variant="primary" type="submit" disabled={!secret} pending={m.isPending}>
          Rotate secret
        </Button>
      </div>
    </form>
  );
}
