import { Plug } from 'lucide-react';
import type { ReactNode } from 'react';
import { Badge } from '@/components/ui/Badge';
import { EmptyState } from '@/components/ui/EmptyState';
import { Panel } from '@/components/ui/Panel';
import { PageHeader } from './PageHeader';
import styles from './PagePlaceholder.module.css';

export interface PagePlaceholderProps {
  title: string;
  description: string;
  /** What the finished page will offer. Plain statements, no sample data. */
  planned: string[];
  /** What the owner can do meanwhile (e.g. the CLI command). */
  interim: ReactNode;
}

/** Honest placeholder for a page whose admin API is not connected yet. Never shows fake data. */
export function PagePlaceholder({ title, description, planned, interim }: PagePlaceholderProps) {
  return (
    <>
      <PageHeader
        title={title}
        description={description}
        badge={
          <Badge tone="info" icon={<Plug />} dashed>
            Not wired yet
          </Badge>
        }
      />
      <div className={styles.grid}>
        <Panel>
          <EmptyState
            icon={<Plug />}
            title="Not wired yet"
            description="This screen is not connected to the gateway's admin API yet, so it shows no data at all — nothing here is a sample or a guess."
            action={<p className={styles.interim}>{interim}</p>}
          />
        </Panel>
        <Panel title="What this page will do" level={2}>
          <ul className={styles.planned}>
            {planned.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        </Panel>
      </div>
    </>
  );
}
