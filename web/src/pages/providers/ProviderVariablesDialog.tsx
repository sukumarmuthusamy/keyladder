import { useState } from 'react';
import { isApiError } from '@/api/client';
import { patchProvider } from '@/api/endpoints';
import { qk, useApiMutation } from '@/api/queries';
import type { Provider } from '@/api/types';
import { Button } from '@/components/ui/Button';
import { Dialog } from '@/components/ui/Dialog';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import styles from '../pages.module.css';

/** Placeholders in a provider's base URL (e.g. Cloudflare's {account_id}), stored as settings.<name>. */
export function ProviderVariablesDialog({
  provider,
  onClose,
}: {
  provider: Provider | null;
  onClose: () => void;
}) {
  return (
    <Dialog
      open={provider !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={`Configure ${provider?.display_name ?? 'provider'}`}
      description="Values filled into the provider's base URL. They are not secret. Until every one is set, Keyladder sends nothing to this provider."
    >
      {provider ? <VariablesBody provider={provider} onDone={onClose} /> : null}
    </Dialog>
  );
}

function current(provider: Provider, name: string): string {
  const value = (provider.settings as Record<string, unknown> | undefined)?.[name];
  return typeof value === 'string' ? value : '';
}

function VariablesBody({ provider, onDone }: { provider: Provider; onDone: () => void }) {
  const names = provider.base_url_variables ?? [];
  const [values, setValues] = useState<Record<string, string>>(() =>
    Object.fromEntries(names.map((n) => [n, current(provider, n)])),
  );
  const m = useApiMutation(
    () => {
      // PATCH replaces the settings mapping: keep every other key as it is.
      const settings: Record<string, unknown> = { ...provider.settings };
      for (const n of names) settings[n] = values[n]?.trim() ? values[n].trim() : null;
      return patchProvider(provider.slug, { settings });
    },
    {
      invalidate: [qk.providers],
      success: (p) => `${p.display_name} configured`,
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
        m.mutate(undefined, { onSuccess: onDone });
      }}
    >
      {names.map((n) => (
        <FormField
          key={n}
          label={n}
          required
          error={errs[`settings.${n}`]}
          help={`Letters, digits, “_” or “-” (up to 64). Fills {${n}} in ${provider.base_url ?? 'the base URL'}.`}
        >
          <Input
            value={values[n] ?? ''}
            onChange={(e) => setValues((v) => ({ ...v, [n]: e.target.value }))}
            mono
            autoComplete="off"
            spellCheck={false}
          />
        </FormField>
      ))}
      {m.error && !Object.keys(errs).length ? <ErrorState error={m.error} compact /> : null}
      <div className={styles.formActions}>
        <Button variant="ghost" onClick={onDone}>
          Cancel
        </Button>
        <Button variant="primary" type="submit" pending={m.isPending}>
          Save
        </Button>
      </div>
    </form>
  );
}
