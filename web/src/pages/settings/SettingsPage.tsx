import { TriangleAlert } from 'lucide-react';
import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { isApiError } from '@/api/client';
import {
  changePassword,
  getMe,
  listSessions,
  patchSettings,
  purgeContent,
  revokeSession,
} from '@/api/endpoints';
import { qk, useApiMutation, useSettings } from '@/api/queries';
import type { SessionOut, SettingsPatch } from '@/api/types';
import type { SettingsValues } from '@/api/untyped';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { DataTable } from '@/components/ui/DataTable';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { KeyValue } from '@/components/ui/KeyValue';
import { PasswordInput } from '@/components/ui/PasswordInput';
import { Panel } from '@/components/ui/Panel';
import { QueryView } from '@/components/ui/QueryView';
import { Select } from '@/components/ui/Select';
import { Switch } from '@/components/ui/Switch';
import { formatShort } from '@/lib/format';
import { checkPassword } from '@/lib/passwordStrength';
import styles from '../pages.module.css';

type Confirm = { kind: 'paid' | 'kill' | 'capture' } | null;

export default function SettingsPage() {
  const settings = useSettings();
  const [confirm, setConfirm] = useState<Confirm>(null);
  const save = useApiMutation((b: SettingsPatch) => patchSettings(b), {
    invalidate: [qk.settings],
    success: 'Setting saved',
  });

  return (
    <>
      <PageHeader title="Settings" description="Gateway-wide switches. Every change is audited." />
      <QueryView query={settings} loadingLabel="Loading settings">
        {(s) => {
          const v = s.values as SettingsValues;
          const d = s.descriptions as Record<string, string>;
          const set = (values: Record<string, unknown>, confirmPaid = false) =>
            save.mutate({ values, confirm_paid_usage: confirmPaid });
          return (
            <div className={styles.stack}>
              <Panel title="Traffic">
                <div className={styles.stack}>
                  <Switch
                    checked={Boolean(v.paid_usage_enabled)}
                    onCheckedChange={(on) =>
                      on ? setConfirm({ kind: 'paid' }) : set({ paid_usage_enabled: false })
                    }
                    label="Allow paid usage"
                    description={`${d.paid_usage_enabled ?? ''} Off by default.`}
                    pending={save.isPending}
                  />
                  <Switch
                    checked={Boolean(v.kill_switch)}
                    onCheckedChange={(on) =>
                      on ? setConfirm({ kind: 'kill' }) : set({ kill_switch: false })
                    }
                    label="Kill switch"
                    description={d.kill_switch ?? 'Refuse all data-plane traffic immediately.'}
                    pending={save.isPending}
                  />
                  {v.kill_switch ? (
                    <p className={`${styles.callout} ${styles.calloutDanger}`} role="status">
                      <TriangleAlert size={16} aria-hidden="true" />
                      <span>
                        <strong>Kill switch is ON.</strong> Every /v1 request is refused with 503
                        kill_switch_active.
                      </span>
                    </p>
                  ) : null}
                  <FormField
                    label="Unknown capability policy"
                    help="When a request needs a capability whose support is only inferred or unknown. Routes can override it."
                  >
                    <Select
                      value={v.unknown_capability_policy ?? 'reject'}
                      onChange={(e) => set({ unknown_capability_policy: e.target.value })}
                      options={[
                        {
                          value: 'reject',
                          label: 'Reject — only route to verified/documented support (default)',
                        },
                        { value: 'allow', label: 'Allow — try models with unknown support' },
                      ]}
                    />
                  </FormField>
                </div>
              </Panel>

              <Panel title="Data">
                <div className={styles.stack}>
                  <Switch
                    checked={Boolean(v.content_capture)}
                    onCheckedChange={(on) =>
                      on ? setConfirm({ kind: 'capture' }) : set({ content_capture: false })
                    }
                    label="Content capture"
                    description="Store the request messages and response text of each chat and messages request with its trace, for debugging. Off by default."
                    pending={save.isPending}
                  />
                  <p
                    className={`${styles.callout} ${v.content_capture ? styles.calloutDanger : styles.calloutWarn}`}
                    role="note"
                  >
                    <TriangleAlert size={16} aria-hidden="true" />
                    <span>
                      <strong>
                        {v.content_capture
                          ? 'Content capture is ON: prompts and responses are being stored.'
                          : 'Captured content is sensitive.'}
                      </strong>{' '}
                      Prompts often contain personal data and secrets. Known provider keys, the
                      caller’s virtual key and common key formats are replaced with [REDACTED]
                      before storage, but anything else your users send is stored as sent and is
                      readable by anyone with dashboard access. Captured content is deleted after{' '}
                      {v.content_capture_retention_hours ?? 24} h, never exported, and embeddings
                      are never captured. It is never exported or included in backups.
                    </span>
                  </p>
                  <CaptureRetention
                    hours={v.content_capture_retention_hours ?? 24}
                    onSave={(h) => set({ content_capture_retention_hours: h })}
                    pending={save.isPending}
                  />
                  <PurgeContent />
                  <RetentionForm
                    trace={v.trace_retention_days ?? 14}
                    audit={v.audit_retention_days ?? 90}
                    onSave={(t, a) => set({ trace_retention_days: t, audit_retention_days: a })}
                    pending={save.isPending}
                  />
                </div>
              </Panel>

              <AccountPanel />

              <ConfirmDialog
                open={confirm?.kind === 'paid'}
                onOpenChange={(o) => {
                  if (!o) setConfirm(null);
                }}
                title="Allow paid usage?"
                description="Requests may then be sent to paid deployments, and providers will charge the account behind those credentials."
                consequences={[
                  'Each credential must still opt in (“Allow paid usage on this credential”)',
                  'Models without a known price are never used for paid traffic',
                  'Free requests still never fall back to paid unless a route allows it',
                ]}
                confirmLabel="Allow paid usage"
                destructive
                confirmPhrase="allow charges"
                onConfirm={async () => {
                  await save.mutateAsync({
                    values: { paid_usage_enabled: true },
                    confirm_paid_usage: true,
                  });
                }}
              />
              <ConfirmDialog
                open={confirm?.kind === 'kill'}
                onOpenChange={(o) => {
                  if (!o) setConfirm(null);
                }}
                title="Engage the kill switch?"
                description="Every /v1 request is refused immediately until you turn it off. The dashboard keeps working."
                confirmLabel="Stop all traffic"
                destructive
                confirmPhrase="stop traffic"
                onConfirm={async () => {
                  await save.mutateAsync({ values: { kill_switch: true } });
                }}
              />
              <ConfirmDialog
                open={confirm?.kind === 'capture'}
                onOpenChange={(o) => {
                  if (!o) setConfirm(null);
                }}
                title="Turn on content capture?"
                description="The request messages and response text of every chat and messages request are stored with its trace, including anything sensitive your users send."
                consequences={[
                  `Content is kept for ${v.content_capture_retention_hours ?? 24} hours, then deleted automatically`,
                  'Known keys are redacted; any other personal or secret data is stored as sent',
                  'Anyone with dashboard access can read it; you can purge it at any time',
                ]}
                confirmLabel="Turn on capture"
                onConfirm={async () => {
                  await save.mutateAsync({ values: { content_capture: true } });
                }}
              />
            </div>
          );
        }}
      </QueryView>
    </>
  );
}

function CaptureRetention({
  hours,
  onSave,
  pending,
}: {
  hours: number;
  onSave: (h: number) => void;
  pending: boolean;
}) {
  const [h, setH] = useState(String(hours));
  const n = Number(h);
  const error =
    !Number.isInteger(n) || n < 1 || n > 168 ? 'A whole number of hours, 1 to 168.' : undefined;
  return (
    <form
      className={styles.toolbar}
      noValidate
      onSubmit={(e) => {
        e.preventDefault();
        if (!error) onSave(n);
      }}
    >
      <FormField
        label="Keep captured content (hours)"
        help="Default 24. The trace metadata keeps its own retention."
        error={error}
      >
        <Input type="number" min={1} max={168} value={h} onChange={(e) => setH(e.target.value)} />
      </FormField>
      <div className={styles.toolbarEnd}>
        <Button type="submit" pending={pending} disabled={Boolean(error)}>
          Save content retention
        </Button>
      </div>
    </form>
  );
}

function PurgeContent() {
  const [open, setOpen] = useState(false);
  const purge = useApiMutation(() => purgeContent(), {
    invalidate: [qk.tracesAll, ['trace']],
    success: (r) => `Purged captured content of ${r.purged} trace(s)`,
  });
  return (
    <div className={styles.row}>
      <Button variant="destructive" onClick={() => setOpen(true)}>
        Purge captured content now
      </Button>
      <span className={styles.small}>Traces keep their metadata; only captured content goes.</span>
      <ConfirmDialog
        open={open}
        onOpenChange={setOpen}
        title="Purge all captured content?"
        description="Every stored prompt and response is deleted now. This cannot be undone."
        confirmLabel="Purge content"
        destructive
        onConfirm={async () => {
          await purge.mutateAsync(undefined);
        }}
      />
    </div>
  );
}

function RetentionForm({
  trace,
  audit,
  onSave,
  pending,
}: {
  trace: number;
  audit: number;
  onSave: (t: number, a: number) => void;
  pending: boolean;
}) {
  const [t, setT] = useState(String(trace));
  const [a, setA] = useState(String(audit));
  return (
    <form
      className={styles.toolbar}
      onSubmit={(e) => {
        e.preventDefault();
        onSave(Number(t), Number(a));
      }}
    >
      <FormField label="Keep traces (days)" help="The usage ledger is never pruned.">
        <Input type="number" min={1} value={t} onChange={(e) => setT(e.target.value)} />
      </FormField>
      <FormField label="Keep audit events (days)">
        <Input type="number" min={1} value={a} onChange={(e) => setA(e.target.value)} />
      </FormField>
      <div className={styles.toolbarEnd}>
        <Button type="submit" pending={pending}>
          Save retention
        </Button>
      </div>
    </form>
  );
}

function AccountPanel() {
  const me = useQuery({ queryKey: qk.me, queryFn: ({ signal }) => getMe(signal) });
  const sessions = useQuery({
    queryKey: ['sessions'],
    queryFn: ({ signal }) => listSessions(signal),
  });
  const revoke = useApiMutation((id: string) => revokeSession(id), {
    invalidate: [['sessions']],
    success: 'Session revoked',
  });
  return (
    <Panel title="Owner account">
      <div className={styles.stack}>
        {me.data ? (
          <KeyValue
            items={[
              { label: 'Username', value: me.data.username },
              { label: 'Password changed', value: formatShort(me.data.password_changed_at) },
              { label: 'Last sign-in', value: formatShort(me.data.last_login_at) },
            ]}
          />
        ) : null}
        <PasswordChange />
        <DataTable<SessionOut>
          caption="Signed-in sessions"
          status={sessions.isPending ? 'loading' : sessions.isError ? 'error' : 'ready'}
          error={sessions.error}
          rows={sessions.data}
          getRowId={(x) => x.id}
          empty={null}
          columns={[
            {
              id: 'created',
              header: 'Started',
              rowHeader: true,
              cell: (x) => formatShort(x.created_at),
            },
            { id: 'seen', header: 'Last seen', cell: (x) => formatShort(x.last_seen_at) },
            { id: 'exp', header: 'Expires', cell: (x) => formatShort(x.expires_at) },
            {
              id: 'cur',
              header: 'This tab',
              cell: (x) => (x.current ? <Badge tone="info">current</Badge> : ''),
            },
            {
              id: 'act',
              header: <span className="sr-only">Actions</span>,
              headerText: 'Actions',
              align: 'end',
              cell: (x) =>
                x.current ? null : (
                  <Button size="sm" onClick={() => revoke.mutate(x.id)}>
                    Revoke
                  </Button>
                ),
            },
          ]}
        />
      </div>
    </Panel>
  );
}

function PasswordChange() {
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const m = useApiMutation(() => changePassword(current, next), {
    success: 'Password changed; other sessions were signed out',
    errorToast: false,
  });
  const weak = next && checkPassword(next, '').checks.some((c) => c.required && !c.ok);
  return (
    <form
      className={styles.toolbar}
      aria-label="Change password"
      onSubmit={(e) => {
        e.preventDefault();
        m.mutate(undefined, {
          onSuccess: () => {
            setCurrent('');
            setNext('');
          },
        });
      }}
    >
      <FormField
        label="Current password"
        error={isApiError(m.error) ? m.error.fieldErrors.current_password : undefined}
      >
        <PasswordInput
          purpose="current-password"
          value={current}
          onChange={(e) => setCurrent(e.target.value)}
        />
      </FormField>
      <FormField
        label="New password"
        error={
          weak
            ? 'At least 12 characters.'
            : isApiError(m.error)
              ? m.error.fieldErrors.new_password
              : undefined
        }
      >
        <PasswordInput
          purpose="new-password"
          value={next}
          onChange={(e) => setNext(e.target.value)}
        />
      </FormField>
      <div className={styles.toolbarEnd}>
        <Button type="submit" disabled={!current || !next || Boolean(weak)} pending={m.isPending}>
          Change password
        </Button>
      </div>
      {m.error && !isApiError(m.error) ? <ErrorState error={m.error} compact /> : null}
      {isApiError(m.error) && !Object.keys(m.error.fieldErrors).length ? (
        <ErrorState error={m.error} compact />
      ) : null}
    </form>
  );
}
