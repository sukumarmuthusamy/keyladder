import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import styles from './EmptyState.module.css';

export interface EmptyStateProps {
  icon?: ReactNode;
  title: ReactNode;
  description?: ReactNode;
  /**
   * The next step. Required on purpose: an empty screen must always say what to do —
   * a primary Button/Link, or a short instruction when no action is possible here.
   */
  action: ReactNode;
  secondaryAction?: ReactNode;
  compact?: boolean;
  /** Heading level of the title (default 2). */
  level?: 2 | 3;
  className?: string;
}

export function EmptyState({
  icon,
  title,
  description,
  action,
  secondaryAction,
  compact,
  level = 2,
  className,
}: EmptyStateProps) {
  const H = level === 2 ? 'h2' : 'h3';
  return (
    <div className={cx(styles.empty, compact && styles.compact, className)}>
      {icon ? (
        <span className={styles.icon} aria-hidden="true">
          {icon}
        </span>
      ) : null}
      <H className={styles.title}>{title}</H>
      {description ? <p className={styles.description}>{description}</p> : null}
      <div className={styles.actions}>
        {action}
        {secondaryAction}
      </div>
    </div>
  );
}
