import type { ReactNode } from 'react';
import { Wordmark } from '@/components/brand/Logo';
import { ThemeMenu } from './ThemeMenu';
import styles from './AuthLayout.module.css';

/** Centered single-card layout for setup and login. */
export function AuthLayout({
  title,
  intro,
  children,
  footer,
}: {
  title: string;
  intro?: ReactNode;
  children: ReactNode;
  footer?: ReactNode;
}) {
  return (
    <div className={styles.page}>
      <div className={styles.corner}>
        <ThemeMenu />
      </div>
      <main className={styles.card} aria-labelledby="page-title">
        <Wordmark />
        <div className={styles.heading}>
          <h1 id="page-title" className={styles.title}>
            {title}
          </h1>
          {intro ? <div className={styles.intro}>{intro}</div> : null}
        </div>
        {children}
        {footer ? <div className={styles.footnote}>{footer}</div> : null}
      </main>
    </div>
  );
}
