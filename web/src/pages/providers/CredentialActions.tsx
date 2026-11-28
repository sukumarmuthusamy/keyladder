import { Send } from 'lucide-react';
import { useState } from 'react';
import {
  createCustomProvider,
  discoverModels,
  importCredentials,
  testCredential,
} from '@/api/endpoints';
import { qk, useApiMutation } from '@/api/queries';
import type {
  BulkResult,
  Credential,
  CredentialTestResult,
  DiscoverResult,
  Provider,
} from '@/api/types';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { DataTable } from '@/components/ui/DataTable';
import { Dialog } from '@/components/ui/Dialog';
import { Drawer } from '@/components/ui/Drawer';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { KeyValue } from '@/components/ui/KeyValue';
import { Textarea } from '@/components/ui/Textarea';
import { isApiError } from '@/api/client';
import { formatDuration } from '@/lib/format';
import styles from '../pages.module.css';

function Consent({ provider, action }: { provider: Provider | undefined; action: string }) {
  return (
    <p className={`${styles.callout} ${styles.calloutWarn}`}>
      <Send size={16} aria-hidden="true" />
      <span>
        <strong>This sends a request to {provider?.display_name ?? 'the provider'}</strong>
        {provider?.base_url ? (
          <>
            {' '}
            (<code>{provider.base_url}</code>)
          </>
        ) : null}{' '}
        using this credential, to {action}. No inference is run, but the provider sees the call and
        may count it.
      </span>
    </p>
  );
}

/** Explicit-consent credential test (models listing / key info endpoint; never inference). */
export function TestCredentialDialog({
  credential,
  provider,
  onClose,
}: {
  credential: Credential | null;
  provider: Provider | undefined;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={credential !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={credential ? `Test ${credential.name}` : 'Test credential'}
    >
      {credential ? (
        <TestBody credential={credential} provider={provider} onClose={onClose} />
      ) : null}
    </Dialog>
  );
}

function TestBody({
  credential,
  provider,
  onClose,
}: {
  credential: Credential;
  provider: Provider | undefined;
  onClose: () => void;
}) {
  const [result, setResult] = useState<CredentialTestResult | null>(null);
  const m = useApiMutation(() => testCredential(credential.id), {
    invalidate: [qk.credentials],
    errorToast: false,
  });
  return (
    <div className={styles.form}>
      <Consent provider={provider} action="check that the key is accepted" />
      {result ? (
        <div role="status" className={styles.stackSm}>
          <KeyValue
            items={[
              {
                label: 'Result',
                value: (
                  <Badge
                    tone={
                      result.status === 'ok'
                        ? 'success'
                        : result.status === 'not_available'
                          ? 'neutral'
                          : 'danger'
                    }
                  >
                    {result.status === 'ok'
                      ? 'Accepted'
                      : result.status === 'not_available'
                        ? 'Test not available'
                        : 'Failed'}
                  </Badge>
                ),
              },
              { label: 'Detail', value: result.detail || '—' },
              ...(result.error_class
                ? [{ label: 'Error class', value: result.error_class, mono: true }]
                : []),
              ...(result.latency_ms !== null
                ? [{ label: 'Latency', value: formatDuration(result.latency_ms) }]
                : []),
              { label: 'Health now', value: result.credential.health_state },
            ]}
          />
          {result.error_class === 'auth_failed' || result.error_class === 'permission_denied' ? (
            <p className={styles.muted}>
              The credential is quarantined: routing skips it until a test succeeds. Rotate the
              secret if it was revoked.
            </p>
          ) : null}
        </div>
      ) : null}
      {m.error ? <ErrorState error={m.error} title="The test could not run" compact /> : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onClose}>
          {result ? 'Close' : 'Cancel'}
        </Button>
        <Button
          variant="primary"
          pending={m.isPending}
          pendingLabel="Testing…"
          onClick={() => m.mutate(undefined, { onSuccess: setResult })}
        >
          {result ? 'Test again' : 'Send test request'}
        </Button>
      </div>
    </div>
  );
}

export function DiscoverModelsDialog({
  credential,
  provider,
  onClose,
}: {
  credential: Credential | null;
  provider: Provider | undefined;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={credential !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={credential ? `Discover models with ${credential.name}` : 'Discover models'}
      description="New models are added as “discovered” with unknown capabilities and price, so they are not routed until you complete them on the Models page."
    >
      {credential ? (
        <DiscoverBody credential={credential} provider={provider} onClose={onClose} />
      ) : null}
    </Dialog>
  );
}

function DiscoverBody({
  credential,
  provider,
  onClose,
}: {
  credential: Credential;
  provider: Provider | undefined;
  onClose: () => void;
}) {
  const [result, setResult] = useState<DiscoverResult | null>(null);
  const m = useApiMutation(() => discoverModels(credential.id), {
    invalidate: [qk.modelsAll],
    errorToast: false,
  });
  return (
    <div className={styles.form}>
      <Consent provider={provider} action="list the models this key can use" />
      {result ? (
        <div role="status" className={styles.stackSm}>
          <p>
            {result.total} models listed: <strong>{result.added.length} new</strong>,{' '}
            {result.existing.length} already known.
          </p>
          {result.added.length ? (
            <div className={styles.chips}>
              {result.added.map((m2) => (
                <span key={m2} className={styles.chip}>
                  {m2}
                </span>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
      {m.error ? <ErrorState error={m.error} title="Discovery failed" compact /> : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onClose}>
          {result ? 'Close' : 'Cancel'}
        </Button>
        {!result ? (
          <Button
            variant="primary"
            pending={m.isPending}
            pendingLabel="Listing…"
            onClick={() => m.mutate(undefined, { onSuccess: setResult })}
          >
            List models
          </Button>
        ) : null}
      </div>
    </div>
  );
}

/** Paste `PROVIDER:NAME=secret` lines; dry run first, then import. The text is cleared after import. */
export function BulkImportDrawer({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
}) {
  return (
    <Drawer
      open={open}
      onOpenChange={onOpenChange}
      title="Bulk import credentials"
      description="One credential per line: provider:name=secret. Secrets are never echoed back."
      width="lg"
    >
      <BulkBody onDone={() => onOpenChange(false)} />
    </Drawer>
  );
}

function BulkBody({ onDone }: { onDone: () => void }) {
  const [text, setText] = useState('');
  const [result, setResult] = useState<BulkResult | null>(null);
  const m = useApiMutation((dry: boolean) => importCredentials(text, dry), {
    sensitive: true,
    invalidate: [qk.credentials, qk.providers],
    errorToast: false,
    success: (r) => (r.dry_run ? 'Preview ready' : `${r.created} credential(s) imported`),
  });
  return (
    <div className={styles.form}>
      <FormField
        label="Credentials"
        help="Example: groq:groq-main=gsk_… — names must not look like keys. At most 500 lines."
      >
        <Textarea
          rows={8}
          mono
          value={text}
          onChange={(e) => setText(e.target.value)}
          autoComplete="off"
          spellCheck={false}
          autoCapitalize="off"
          data-1p-ignore="true"
          data-lpignore="true"
        />
      </FormField>
      {m.error ? <ErrorState error={m.error} title="Import failed" compact /> : null}
      {result ? (
        <DataTable
          caption={
            result.dry_run ? 'Preview (nothing saved yet)' : `Imported: ${result.created} created`
          }
          columns={[
            { id: 'line', header: 'Line', align: 'end', width: '60px', cell: (r) => r.line },
            { id: 'provider', header: 'Provider', cell: (r) => r.provider_slug ?? '—' },
            { id: 'name', header: 'Name', cell: (r) => r.name ?? '—' },
            {
              id: 'status',
              header: 'Status',
              cell: (r) => (
                <Badge
                  tone={
                    r.status === 'created' || r.status === 'would_create'
                      ? 'success'
                      : r.status === 'invalid'
                        ? 'danger'
                        : 'neutral'
                  }
                >
                  {r.status.replace('_', ' ')}
                </Badge>
              ),
            },
            { id: 'error', header: 'Problem', cell: (r) => r.error ?? '' },
          ]}
          rows={result.results}
          getRowId={(r) => String(r.line)}
          empty={<p className={styles.muted}>No lines found.</p>}
        />
      ) : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onDone}>
          Close
        </Button>
        <Button
          disabled={!text.trim()}
          pending={m.isPending && m.variables}
          onClick={() =>
            m.mutate(true, {
              onSuccess: (r) => {
                setResult(r);
                m.reset();
              },
            })
          }
        >
          Preview
        </Button>
        <Button
          variant="primary"
          disabled={!text.trim()}
          pending={m.isPending && !m.variables}
          onClick={() =>
            m.mutate(false, {
              onSuccess: (r) => {
                setResult(r);
                setText('');
                m.reset();
              },
            })
          }
        >
          Import
        </Button>
      </div>
    </div>
  );
}

export function CustomProviderDialog({
  open,
  onOpenChange,
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
}) {
  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title="Add custom OpenAI-compatible provider"
      description="For self-hosted or other OpenAI-compatible endpoints. Non-local endpoints must use https; private addresses need “local”."
    >
      {open ? <CustomBody onDone={() => onOpenChange(false)} /> : null}
    </Dialog>
  );
}

function CustomBody({ onDone }: { onDone: () => void }) {
  const [slug, setSlug] = useState('');
  const [name, setName] = useState('');
  const [url, setUrl] = useState('');
  const [local, setLocal] = useState(false);
  const m = useApiMutation(
    () =>
      createCustomProvider({
        slug: slug.trim(),
        display_name: name.trim(),
        base_url: url.trim(),
        is_local: local,
      }),
    { invalidate: [qk.providers], success: 'Provider added', errorToast: false },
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
      <div className={styles.formRow}>
        <FormField
          label="Slug"
          required
          error={errs.slug}
          help="Lowercase id used in routes, e.g. my-vllm"
        >
          <Input value={slug} onChange={(e) => setSlug(e.target.value)} mono autoComplete="off" />
        </FormField>
        <FormField label="Display name" required error={errs.display_name}>
          <Input value={name} onChange={(e) => setName(e.target.value)} />
        </FormField>
      </div>
      <FormField
        label="Base URL"
        required
        error={errs.base_url}
        help="Up to /v1, e.g. https://llm.example.com/v1"
      >
        <Input
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          mono
          inputMode="url"
          autoComplete="off"
        />
      </FormField>
      <Checkbox
        label="Local endpoint"
        description="Allows loopback / private network addresses (e.g. Ollama on this machine)."
        checked={local}
        onChange={(e) => setLocal(e.target.checked)}
      />
      {m.error && !Object.keys(errs).length ? <ErrorState error={m.error} compact /> : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onDone}>
          Cancel
        </Button>
        <Button variant="primary" type="submit" pending={m.isPending}>
          Add provider
        </Button>
      </div>
    </form>
  );
}
