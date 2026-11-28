import { X } from 'lucide-react';
import { useId } from 'react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { IconButton } from './IconButton';
import { ModalShell } from './ModalShell';
import styles from './Drawer.module.css';

export interface DrawerProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title: ReactNode;
  description?: ReactNode;
  side?: 'right' | 'left';
  /** Visually hide the header title (still the dialog's accessible name). */
  hideTitle?: boolean;
  width?: 'sm' | 'md' | 'lg';
  children: ReactNode;
  footer?: ReactNode;
  className?: string;
  /** Remove body padding (navigation lists, tables). */
  flush?: boolean;
}

/** Side sheet (modal, native <dialog>). Used for create/edit forms, detail views and the mobile nav. */
export function Drawer({
  open,
  onOpenChange,
  title,
  description,
  side = 'right',
  hideTitle,
  width = 'md',
  children,
  footer,
  className,
  flush,
}: DrawerProps) {
  const id = useId();
  return (
    <ModalShell
      open={open}
      onOpenChange={onOpenChange}
      labelledBy={`${id}-title`}
      describedBy={description ? `${id}-desc` : undefined}
      className={cx(styles.content, styles[side], styles[width], className)}
    >
      <div className={styles.inner}>
        <header className={cx(styles.header, hideTitle && styles.headerBare)}>
          <div className={hideTitle ? 'sr-only' : styles.titles}>
            <h2 id={`${id}-title`} className={styles.title}>
              {title}
            </h2>
            {description ? (
              <p id={`${id}-desc`} className={styles.description}>
                {description}
              </p>
            ) : null}
          </div>
          <IconButton
            label="Close panel"
            icon={<X />}
            size="sm"
            tooltip={false}
            onClick={() => onOpenChange(false)}
          />
        </header>
        <div className={cx(styles.body, flush && styles.flush)}>{children}</div>
        {footer ? <footer className={styles.footer}>{footer}</footer> : null}
      </div>
    </ModalShell>
  );
}
