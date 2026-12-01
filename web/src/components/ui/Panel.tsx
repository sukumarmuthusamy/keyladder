import type { ReactNode } from 'react';
import { useId } from 'react';
import { cx } from '@/lib/cx';
import styles from './Panel.module.css';

export interface PanelProps {
  title?: ReactNode;
  description?: ReactNode;
  /** Buttons/links aligned to the header's end. */
  actions?: ReactNode;
  /**
   * Keep `actions` on the title's first line whatever the title/description length (the text wraps
   * instead). Use it for grids of cards, so every card's header has the same layout.
   */
  pinActions?: boolean;
  /** Heading level for the title (default 2). */
  level?: 2 | 3;
  /** `flush` removes body padding (for tables and lists that bring their own). */
  padding?: 'md' | 'flush';
  className?: string;
  children: ReactNode;
}

/** A bordered region. Renders <section aria-labelledby> when titled, plain <div> otherwise. */
export function Panel({
  title,
  description,
  actions,
  pinActions = false,
  level = 2,
  padding = 'md',
  className,
  children,
}: PanelProps) {
  const id = useId();
  const H = level === 2 ? 'h2' : 'h3';
  const body = (
    <div className={cx(styles.body, padding === 'flush' && styles.flush)}>{children}</div>
  );
  if (!title) return <div className={cx(styles.panel, className)}>{body}</div>;
  return (
    <section className={cx(styles.panel, className)} aria-labelledby={id}>
      <header className={cx(styles.header, pinActions && styles.pinned)}>
        <div className={styles.titles}>
          <H id={id} className={styles.title}>
            {title}
          </H>
          {description ? <p className={styles.description}>{description}</p> : null}
        </div>
        {actions ? <div className={styles.actions}>{actions}</div> : null}
      </header>
      {body}
    </section>
  );
}
