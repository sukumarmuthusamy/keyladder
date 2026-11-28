import { FlaskConical } from 'lucide-react';
import { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { removeDemo } from '@/api/endpoints';
import { useCredentials, useProjects } from '@/api/queries';
import { Button } from '@/components/ui/Button';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { useToast } from '@/components/ui/Toast';
import { hasDemoData } from '@/lib/domain';
import styles from './DemoBanner.module.css';

/** Shown on every page while `keyladder serve --demo` data exists. */
export function DemoBanner() {
  const credentials = useCredentials();
  const projects = useProjects();
  const qc = useQueryClient();
  const toast = useToast();
  const [confirm, setConfirm] = useState(false);
  if (!hasDemoData(credentials.data?.items, projects.data?.items)) return null;
  return (
    <div className={styles.banner} role="region" aria-label="Demo mode">
      <FlaskConical size={16} aria-hidden="true" />
      <p>
        <strong>Demo mode.</strong> Mock providers with fake credentials (named <code>DEMO-…</code>)
        are configured. Requests to the <code>demo</code> route are answered by the built-in mock,
        never a real provider.
      </p>
      <Button size="sm" onClick={() => setConfirm(true)}>
        Remove demo data
      </Button>
      <ConfirmDialog
        open={confirm}
        onOpenChange={setConfirm}
        title="Remove demo data?"
        description="Deletes the DEMO providers, credentials, pool, project, route, limits and their keys. Your own configuration is not touched."
        consequences={[
          'Keys of the demo project stop working immediately',
          'Usage history and traces are kept',
        ]}
        confirmLabel="Remove demo data"
        destructive
        confirmPhrase="remove demo"
        onConfirm={async () => {
          await removeDemo();
          await qc.invalidateQueries();
          toast({ tone: 'success', title: 'Demo data removed' });
        }}
      />
    </div>
  );
}
