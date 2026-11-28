import { useState } from 'react';
import type { SubmitEvent, ReactNode } from 'react';
import { Button } from './Button';
import { Dialog } from './Dialog';
import { ErrorState } from './ErrorState';
import { FormField } from './FormField';
import { Input } from './Input';
import styles from './ConfirmDialog.module.css';

export interface ConfirmDialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description: ReactNode;
  /** What will happen, listed plainly (e.g. "3 virtual keys stop working immediately"). */
  consequences?: ReactNode[];
  confirmLabel: string;
  cancelLabel?: string;
  destructive?: boolean;
  /**
   * Exact text the user must type to enable the confirm button (e.g. the credential name).
   * Required for irreversible destructive actions.
   */
  confirmPhrase?: string;
  /** May be async; the dialog shows a pending state, stays open on error and shows it. */
  onConfirm: () => void | Promise<void>;
}

export function ConfirmDialog(props: ConfirmDialogProps) {
  const { open, onOpenChange, title, description } = props;
  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title={title}
      description={description}
      size="sm"
    >
      {/* Body is its own component so typed text and errors reset every time it opens. */}
      {open ? <ConfirmBody {...props} /> : null}
    </Dialog>
  );
}

function ConfirmBody({
  onOpenChange,
  consequences,
  confirmLabel,
  cancelLabel = 'Cancel',
  destructive,
  confirmPhrase,
  onConfirm,
}: ConfirmDialogProps) {
  const [typed, setTyped] = useState('');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const matches = !confirmPhrase || typed === confirmPhrase;

  async function submit(e: SubmitEvent) {
    e.preventDefault();
    if (!matches || pending) return;
    setPending(true);
    setError(null);
    try {
      await onConfirm();
      onOpenChange(false);
    } catch (err) {
      setError(err);
    } finally {
      setPending(false);
    }
  }

  return (
    <form onSubmit={(e) => void submit(e)} className={styles.form} noValidate>
      {consequences && consequences.length > 0 ? (
        <ul className={styles.consequences}>
          {consequences.map((c, i) => (
            <li key={i}>{c}</li>
          ))}
        </ul>
      ) : null}
      {confirmPhrase ? (
        <FormField
          label={
            <>
              Type <code className={styles.phrase}>{confirmPhrase}</code> to confirm
            </>
          }
        >
          <Input
            value={typed}
            onChange={(e) => {
              setTyped(e.target.value);
            }}
            autoComplete="off"
            autoCapitalize="off"
            spellCheck={false}
            mono
          />
        </FormField>
      ) : null}
      {error ? <ErrorState error={error} title="Could not complete the action" compact /> : null}
      <div className={styles.footer}>
        <Button variant="ghost" onClick={() => onOpenChange(false)}>
          {cancelLabel}
        </Button>
        <Button
          type="submit"
          variant={destructive ? 'destructive' : 'primary'}
          disabled={!matches}
          pending={pending}
        >
          {confirmLabel}
        </Button>
      </div>
    </form>
  );
}
