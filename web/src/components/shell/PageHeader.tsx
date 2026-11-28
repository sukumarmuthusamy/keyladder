import type { ReactNode } from 'react';
import styles from './PageHeader.module.css';

export interface PageHeaderProps {
  title: string;
  description?: ReactNode;
  /** Status next to the title (e.g. a "Not wired yet" badge). */
  badge?: ReactNode;
  actions?: ReactNode;
}

/** Every page starts with exactly one h1 via this component (the main landmark is labelled by it). */
export function PageHeader({ title, description, badge, actions }: PageHeaderProps) {
  return (
    <header className={styles.header}>
      <div className={styles.titles}>
        <div className={styles.titleRow}>
          <h1 id="page-title" className={styles.title}>
            {title}
          </h1>
          {badge}
        </div>
        {description ? <p className={styles.description}>{description}</p> : null}
      </div>
      {actions ? <div className={styles.actions}>{actions}</div> : null}
    </header>
  );
}
