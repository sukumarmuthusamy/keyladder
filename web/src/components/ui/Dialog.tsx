import { X } from 'lucide-react';
import { useId } from 'react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { IconButton } from './IconButton';
import { ModalShell } from './ModalShell';
import styles from './Dialog.module.css';

export interface DialogProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  /** Announced with the title; recommended for every dialog. */
  description?: ReactNode;
  children?: ReactNode;
  /** Buttons, right-aligned. Primary action last. */
  footer?: ReactNode;
  size?: 'sm' | 'md' | 'lg';
  /**
   * false: Escape, backdrop clicks and the close button are disabled — the user must use an explicit
   * action (used for the one-time secret reveal before acknowledgement).
   */
  dismissible?: boolean;
}

export function Dialog({
  open,
  onOpenChange,
  title,
  description,
  children,
  footer,
  size = 'md',
  dismissible = true,
}: DialogProps) {
  const id = useId();
  return (
    <ModalShell
      open={open}
      onOpenChange={onOpenChange}
      dismissible={dismissible}
      labelledBy={`${id}-title`}
      describedBy={description ? `${id}-desc` : undefined}
      className={cx(styles.content, styles[size])}
    >
      <div className={styles.inner}>
        <header className={styles.header}>
          <h2 id={`${id}-title`} className={styles.title}>
            {title}
          </h2>
          {dismissible ? (
            <IconButton
              label="Close dialog"
              icon={<X />}
              size="sm"
              tooltip={false}
              onClick={() => onOpenChange(false)}
            />
          ) : null}
        </header>
        {description ? (
          <div id={`${id}-desc`} className={styles.description}>
            {description}
          </div>
        ) : null}
        {children ? <div className={styles.body}>{children}</div> : null}
        {footer ? <footer className={styles.footer}>{footer}</footer> : null}
      </div>
    </ModalShell>
  );
}
