import { ShieldAlert } from 'lucide-react';
import { useCallback, useState } from 'react';
import type { ReactNode } from 'react';
import { Button } from './Button';
import { Checkbox } from './Checkbox';
import { CopyButton } from './CopyButton';
import { Dialog } from './Dialog';
import styles from './OneTimeSecretReveal.module.css';

/**
 * Holder for a just-created secret. The value lives only in React state of the component
 * that called the hook; `clear()` drops it. Never put it in a query cache, context, URL or
 * browser storage. Typical use:
 *
 *   const reveal = useOneTimeSecret();
 *   onSuccess: (res) => reveal.show(res.secret)
 *   <OneTimeSecretReveal secret={reveal.secret} onClose={reveal.clear} ... />
 */
// eslint-disable-next-line react-refresh/only-export-components -- hook belongs with component
export function useOneTimeSecret() {
  const [secret, setSecret] = useState<string | null>(null);
  const show = useCallback((value: string) => {
    setSecret(value);
  }, []);
  const clear = useCallback(() => {
    setSecret(null);
  }, []);
  return { secret, show, clear };
}

export interface OneTimeSecretRevealProps {
  /** null = closed. */
  secret: string | null;
  /** Called after acknowledgement; must drop the secret (e.g. `reveal.clear`). */
  onClose: () => void;
  title?: string;
  /** What it is, e.g. "Virtual key for project “agents”". */
  subject?: string;
  /** Usage hint shown under the value, e.g. "Use it as the Bearer token for /v1". */
  usage?: string;
  /** Extra content under the value (e.g. client snippets that read the key from an env var). */
  children?: ReactNode;
}

export function OneTimeSecretReveal({
  secret,
  onClose,
  title = 'Copy your new key now',
  subject,
  usage,
  children,
}: OneTimeSecretRevealProps) {
  return (
    <Dialog
      open={secret !== null}
      onOpenChange={(o) => {
        if (!o) onClose();
      }}
      title={title}
      description={
        subject
          ? `${subject}. This is the only time it will be shown — Keyladder keeps only a hash.`
          : 'This is the only time it will be shown — Keyladder keeps only a hash.'
      }
      dismissible={false}
      size={children ? 'lg' : 'md'}
    >
      {secret !== null ? (
        <RevealBody secret={secret} usage={usage} onClose={onClose}>
          {children}
        </RevealBody>
      ) : null}
    </Dialog>
  );
}

function RevealBody({
  secret,
  usage,
  onClose,
  children,
}: {
  secret: string;
  usage: string | undefined;
  onClose: () => void;
  children?: ReactNode;
}) {
  // Acknowledgement is bound to this exact value, so a new secret always needs a new tick.
  const [ackFor, setAckFor] = useState<string | null>(null);
  const ack = ackFor === secret;
  return (
    <div className={styles.body}>
      <div className={styles.valueRow}>
        <code className={styles.value} data-private="true" aria-label="New secret value">
          {secret}
        </code>
        <CopyButton value={secret} what="secret" appearance="button" />
      </div>
      {usage ? <p className={styles.usage}>{usage}</p> : null}
      {children}
      <p className={styles.warning}>
        <ShieldAlert size={16} aria-hidden="true" />
        <span>If you lose it, revoke this key and create a new one. It cannot be recovered.</span>
      </p>
      <Checkbox
        label="I’ve stored it somewhere safe"
        checked={ack}
        onChange={(e) => {
          setAckFor(e.target.checked ? secret : null);
        }}
      />
      <div className={styles.footer}>
        <Button variant="primary" disabled={!ack} onClick={onClose}>
          Done
        </Button>
      </div>
    </div>
  );
}
