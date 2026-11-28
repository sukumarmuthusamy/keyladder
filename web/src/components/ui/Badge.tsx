import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import styles from './Badge.module.css';

export type Tone = 'neutral' | 'info' | 'success' | 'warning' | 'danger' | 'violet';

export interface BadgeProps {
  tone?: Tone;
  icon?: ReactNode;
  /** Dashed outline: used for "unknown"/"not set" so state never relies on color alone. */
  dashed?: boolean;
  children: ReactNode;
  className?: string;
  title?: string;
}

export function Badge({ tone = 'neutral', icon, dashed, children, className, title }: BadgeProps) {
  return (
    <span
      className={cx(styles.badge, styles[tone], dashed && styles.dashed, className)}
      title={title}
    >
      {icon ? (
        <span className={styles.icon} aria-hidden="true">
          {icon}
        </span>
      ) : null}
      <span>{children}</span>
    </span>
  );
}
