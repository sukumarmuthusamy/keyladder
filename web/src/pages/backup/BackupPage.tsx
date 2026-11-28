import { ShieldCheck } from 'lucide-react';
import { PageHeader } from '@/components/shell/PageHeader';
import { CodeBlock } from '@/components/ui/CodeBlock';
import { Panel } from '@/components/ui/Panel';
import styles from '../pages.module.css';

/** Backup/restore are deliberately CLI-only: the dashboard never streams secrets (even encrypted) to a browser. */
export default function BackupPage() {
  return (
    <>
      <PageHeader
        title="Backup"
        description="Backups, restores and master-key rotation run from the command line on the machine that hosts the gateway."
      />
      <div className={styles.stack}>
        <p className={styles.callout}>
          <ShieldCheck size={16} aria-hidden="true" />
          <span>
            <strong>Why not a download button?</strong> A backup holds every provider secret
            (encrypted) plus your traces and audit log. Keeping it off the browser means it never
            lands in a downloads folder, a synced drive or a browser cache. The master key is never
            part of a backup: store it separately (<code>data/master.key</code> or{' '}
            <code>KEYLADDER_MASTER_KEY</code>).
          </span>
        </p>
        <Panel
          title="Back up"
          description="Safe while the gateway is running; writes a consistent, authenticated archive."
        >
          <CodeBlock
            language="bash"
            label="backup command"
            code={`keyladder backup -o keyladder-$(date +%Y%m%d).klbak`}
          />
        </Panel>
        <Panel
          title="Restore"
          description="Stop the gateway first. --force wipes a non-empty database (a pre-restore backup is written first)."
        >
          <CodeBlock
            language="bash"
            label="restore command"
            code={`keyladder restore keyladder-20261127.klbak\n# into a database that already has data:\nkeyladder restore keyladder-20261127.klbak --force`}
          />
          <p className={styles.small}>
            Restore needs the same master key the backup was made with. Every restored session is
            revoked, so you sign in again afterwards.
          </p>
        </Panel>
        <Panel
          title="Configuration as code"
          description="Non-secret configuration (providers, pools, projects, routes, limits) as YAML."
        >
          <CodeBlock
            language="bash"
            label="export and apply commands"
            code={`keyladder export -o keyladder.yaml\n# review changes before applying:\nkeyladder apply keyladder.yaml --dry-run\nkeyladder apply keyladder.yaml`}
          />
        </Panel>
        <Panel
          title="Rotate the master key"
          description="Re-wraps every secret’s data key in one transaction after a verified decrypt test. Stop the gateway first."
        >
          <CodeBlock
            language="bash"
            label="rotate master key command"
            code={`keyladder rotate-master-key\n# when the key comes from KEYLADDER_MASTER_KEY, write the new one to a file:\nkeyladder rotate-master-key --output new-master.key`}
          />
        </Panel>
      </div>
    </>
  );
}
