/**
 * Component gallery — DEV ONLY (route /__gallery is not registered in production builds).
 * Every value below is a sample for visual review; none of it is gateway data.
 */
import { Inbox, KeyRound, Plus, Save, Trash2 } from 'lucide-react';
import { useState } from 'react';
import type { ReactNode } from 'react';
import { ApiError } from '@/api/client';
import { Wordmark } from '@/components/brand/Logo';
import { ThemeMenu } from '@/components/shell/ThemeMenu';
import {
  Badge,
  Button,
  Checkbox,
  CodeBlock,
  ConfirmDialog,
  DataTable,
  Dialog,
  Drawer,
  EmptyState,
  ErrorState,
  FallbackChain,
  FormField,
  IconButton,
  Input,
  Kbd,
  KeyValue,
  LoadingBlock,
  OneTimeSecretReveal,
  Panel,
  PasswordInput,
  PriorityList,
  QuotaMeter,
  Select,
  Skeleton,
  StatusPill,
  Switch,
  Tabs,
  Textarea,
  Tooltip,
  Waterfall,
  useOneTimeSecret,
  useToast,
} from '@/components/ui';
import type { Column, PriorityItem, Status } from '@/components/ui';
import { useTheme } from '@/theme/ThemeProvider';
import styles from './Gallery.module.css';

const SECTIONS = [
  'Buttons',
  'Status',
  'Forms',
  'Panels',
  'Quota',
  'Ladder',
  'Fallback',
  'Waterfall',
  'Table',
  'Overlays',
  'Feedback',
  'Code',
] as const;

function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section id={id} className={styles.section} aria-labelledby={`${id}-h`}>
      <h2 id={`${id}-h`} className={styles.sectionTitle}>
        {title}
      </h2>
      {children}
    </section>
  );
}

function Row({ children }: { children: ReactNode }) {
  return <div className={styles.row}>{children}</div>;
}

const health: Status[] = ['healthy', 'degraded', 'cooldown', 'open', 'disabled', 'unknown'];
const capability: Status[] = ['verified', 'documented', 'inferred', 'unknown', 'unsupported'];

interface SampleRow {
  id: string;
  name: string;
  provider: string;
  priority: number;
  status: Status;
  used: number;
}

const sampleRows: SampleRow[] = [
  {
    id: 'a',
    name: 'gemini-personal',
    provider: 'gemini',
    priority: 1,
    status: 'healthy',
    used: 14,
  },
  { id: 'b', name: 'groq-main', provider: 'groq', priority: 2, status: 'cooldown', used: 1000 },
  {
    id: 'c',
    name: 'openrouter-free',
    provider: 'openrouter',
    priority: 3,
    status: 'degraded',
    used: 48,
  },
  { id: 'd', name: 'nim-trial', provider: 'nvidia-nim', priority: 4, status: 'disabled', used: 0 },
];

const columns: Column<SampleRow>[] = [
  {
    id: 'priority',
    header: '#',
    align: 'end',
    width: '56px',
    cell: (r) => r.priority,
    sortValue: (r) => r.priority,
  },
  {
    id: 'name',
    header: 'Credential',
    rowHeader: true,
    cell: (r) => r.name,
    sortValue: (r) => r.name,
  },
  {
    id: 'provider',
    header: 'Provider',
    cell: (r) => <code>{r.provider}</code>,
    sortValue: (r) => r.provider,
  },
  {
    id: 'status',
    header: 'Health',
    cell: (r) => <StatusPill status={r.status} />,
    sortValue: (r) => r.status,
  },
  {
    id: 'used',
    header: 'Requests today',
    align: 'end',
    cell: (r) => r.used.toLocaleString(),
    sortValue: (r) => r.used,
    hideWhenCollapsed: true,
  },
];

export default function Gallery() {
  const { preference, setPreference } = useTheme();
  const toast = useToast();
  const reveal = useOneTimeSecret();
  const [ladder, setLadder] = useState<PriorityItem[]>([
    {
      id: 'g',
      name: 'gemini-personal',
      description: 'gemini · 3 models',
      meta: <StatusPill status="healthy" />,
    },
    {
      id: 'q',
      name: 'groq-main',
      description: 'groq · 5 models',
      meta: <StatusPill status="cooldown" detail="2m 10s" />,
    },
    {
      id: 'o',
      name: 'openrouter-free',
      description: 'openrouter · free models only',
      meta: <StatusPill status="degraded" />,
    },
    {
      id: 'n',
      name: 'nim-trial',
      description: 'nvidia-nim · trial credits',
      meta: <StatusPill status="disabled" />,
    },
  ]);
  const [dialog, setDialog] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [drawer, setDrawer] = useState(false);
  const [paid, setPaid] = useState(false);
  const [capture, setCapture] = useState(true);
  const [tableState, setTableState] = useState<'ready' | 'loading' | 'error' | 'empty'>('ready');
  const [pending, setPending] = useState(false);
  const now = new Date('2026-11-26T10:48:00Z');

  const sampleError = new ApiError({
    code: 'upstream_unavailable',
    message: 'Every candidate for route “auto” failed or was rejected.',
    status: 503,
    requestId: 'req_01JDQ7X3K9V2',
    retryable: true,
  });

  return (
    <div className={styles.page}>
      <header className={styles.header}>
        <Wordmark />
        <h1 className={styles.title}>Component gallery</h1>
        <Badge tone="warning" dashed>
          Dev only · sample values
        </Badge>
        <div className={styles.themeSwitch} role="group" aria-label="Theme">
          {(['light', 'dark', 'system'] as const).map((t) => (
            <Button
              key={t}
              size="sm"
              variant={preference === t ? 'primary' : 'secondary'}
              aria-pressed={preference === t}
              onClick={() => setPreference(t)}
            >
              {{ light: 'Light', dark: 'Dark', system: 'System' }[t]}
            </Button>
          ))}
          <ThemeMenu />
        </div>
      </header>
      <nav aria-label="Gallery sections" className={styles.toc}>
        {SECTIONS.map((s) => (
          <a key={s} href={`#${s.toLowerCase()}`}>
            {s}
          </a>
        ))}
      </nav>

      <main className={styles.main}>
        <Section id="buttons" title="Buttons">
          <Row>
            <Button variant="primary" iconStart={<Plus size={15} />}>
              Add credential
            </Button>
            <Button>Validate</Button>
            <Button variant="ghost">Cancel</Button>
            <Button variant="destructive" iconStart={<Trash2 size={15} />}>
              Revoke key
            </Button>
            <Button variant="primary" pending pendingLabel="Saving…">
              Save
            </Button>
            <Button disabled>Disabled</Button>
            <Button
              size="sm"
              pending={pending}
              iconStart={<Save size={14} />}
              onClick={() => {
                setPending(true);
                window.setTimeout(() => setPending(false), 1500);
              }}
            >
              Click: pending 1.5 s
            </Button>
          </Row>
          <Row>
            <IconButton label="Add" icon={<Plus />} />
            <IconButton label="Credentials" icon={<KeyRound />} variant="secondary" />
            <IconButton label="Delete" icon={<Trash2 />} disabled />
            <IconButton label="Working" icon={<Save />} pending />
            <Tooltip content="Tooltips supplement an existing name, never replace it">
              <Button size="sm">Hover or focus me</Button>
            </Tooltip>
            <span className={styles.kbds}>
              <Kbd>Space</Kbd> pick up · <Kbd>↑</Kbd>
              <Kbd>↓</Kbd> move · <Kbd>Esc</Kbd> cancel
            </span>
          </Row>
        </Section>

        <Section id="status" title="Status pills & badges">
          <p className={styles.note}>Health</p>
          <Row>
            {health.map((s) => (
              <StatusPill key={s} status={s} />
            ))}
            <StatusPill status="cooldown" detail="until 10:52" />
          </Row>
          <p className={styles.note}>Capability evidence</p>
          <Row>
            {capability.map((s) => (
              <StatusPill key={s} status={s} />
            ))}
          </Row>
          <p className={styles.note}>Tones</p>
          <Row>
            {(['neutral', 'info', 'success', 'warning', 'danger', 'violet'] as const).map((t) => (
              <Badge key={t} tone={t}>
                {t}
              </Badge>
            ))}
          </Row>
        </Section>

        <Section id="forms" title="Forms">
          <div className={styles.grid2}>
            <FormField
              label="Credential name"
              help="Shown in traces and the ladder. Not secret."
              required
            >
              <Input placeholder="gemini-personal" />
            </FormField>
            <FormField label="Provider" required>
              <Select
                placeholder="Choose a provider…"
                defaultValue=""
                options={[
                  { value: 'gemini', label: 'Google Gemini' },
                  { value: 'groq', label: 'Groq' },
                  { value: 'openrouter', label: 'OpenRouter' },
                  { value: 'nim', label: 'NVIDIA NIM' },
                  { value: 'anthropic', label: 'Anthropic' },
                ]}
              />
            </FormField>
            <FormField
              label="API key"
              help="A key is saved (…f3a9). Leave empty to keep it; type to replace."
            >
              <PasswordInput placeholder="Paste a new key to replace" />
            </FormField>
            <FormField label="Priority" error="Priority 2 is already used by groq-main.">
              <Input type="number" defaultValue={2} />
            </FormField>
            <FormField label="Rotation note" help="Free text, e.g. where the key is managed.">
              <Textarea rows={3} />
            </FormField>
            <FormField label="Base URL" help="Read-only example.">
              <Input mono readOnly value="https://api.groq.com/openai/v1" />
            </FormField>
          </div>
          <div className={styles.stack}>
            <Switch
              checked={paid}
              onCheckedChange={setPaid}
              label="Allow paid usage"
              description="Also requires per-credential opt-in."
            />
            <Switch
              checked={capture}
              onCheckedChange={setCapture}
              label="Saving…"
              pending
              description="Pending state while a toggle saves."
            />
            <Switch
              checked={false}
              onCheckedChange={() => undefined}
              label="Disabled switch"
              disabled
            />
            <Checkbox
              label="Only free models"
              description="Skip deployments with a price."
              defaultChecked
            />
            <Checkbox label="Indeterminate (some selected)" indeterminate />
            <Checkbox label="Disabled" disabled />
          </div>
        </Section>

        <Section id="panels" title="Panels, key-value, empty, skeleton">
          <div className={styles.grid2}>
            <Panel
              title="Credential"
              description="Panel with header actions"
              actions={<Button size="sm">Edit</Button>}
            >
              <KeyValue
                items={[
                  { label: 'Provider', value: 'groq', mono: true },
                  { label: 'Key prefix', value: 'gsk_…f3a9', mono: true },
                  { label: 'Last validated', value: 'Nov 26, 09:12 UTC' },
                  {
                    label: 'Credential id',
                    value: 'cred_01JDQ5H0',
                    mono: true,
                    copyValue: 'cred_01JDQ5H0',
                    copyWhat: 'credential id',
                  },
                ]}
              />
            </Panel>
            <Panel>
              <EmptyState
                icon={<Inbox />}
                title="No credentials yet"
                description="Add an API key for any provider to start routing."
                action={
                  <Button variant="primary" iconStart={<Plus size={15} />}>
                    Add credential
                  </Button>
                }
                compact
              />
            </Panel>
            <Panel title="Loading">
              <LoadingBlock label="Loading credentials" />
              <Skeleton width={120} height={24} />
            </Panel>
          </div>
        </Section>

        <Section id="quota" title="Quota meters">
          <div className={styles.grid2}>
            <Panel>
              <QuotaMeter
                label="Requests / day · gemini-personal"
                used={9}
                cap={20}
                reserve={5}
                resetsAt={new Date('2026-11-27T08:00:00Z')}
                timeZone="UTC"
                now={now}
              />
            </Panel>
            <Panel>
              <QuotaMeter
                label="Requests / day · drawing on reserve"
                used={17}
                cap={20}
                reserve={5}
                confidence="estimated"
                resetsAt={new Date('2026-11-27T08:00:00Z')}
                timeZone="UTC"
                now={now}
              />
            </Panel>
            <Panel>
              <QuotaMeter
                label="Tokens / minute · groq pool"
                used={6000}
                cap={6000}
                reserve={500}
                unit="tokens"
                confidence="uncertain"
                uncertain={800}
                resetsAt={new Date('2026-11-26T10:49:00Z')}
                timeZone="UTC"
                now={now}
              />
            </Panel>
            <Panel>
              <QuotaMeter
                label="Cost / month · project agents"
                used={412}
                cap={null}
                unit="µUSD"
                resetsAt={null}
              />
            </Panel>
          </div>
        </Section>

        <Section id="ladder" title="Priority ladder">
          <PriorityList
            label="Credential priority (sample)"
            items={ladder}
            onReorder={(ids) => setLadder(ids.flatMap((id) => ladder.filter((i) => i.id === id)))}
          />
          <p className={styles.note}>Emitted order: {ladder.map((i) => i.id).join(' → ')}</p>
        </Section>

        <Section id="fallback" title="Fallback chain">
          <FallbackChain
            label="Candidates for route auto (sample)"
            orientation="horizontal"
            steps={[
              {
                id: '1',
                label: 'gemini-personal',
                sublabel: 'gemini-2.5-flash',
                status: 'failed',
                reasons: [{ code: 'rate_limited', label: '429 rate limited' }],
                durationMs: 212,
              },
              {
                id: '2',
                label: 'groq-main',
                sublabel: 'llama-3.3-70b',
                status: 'rejected',
                reasons: [
                  { code: 'cooldown' },
                  { code: 'limit_reserve', label: 'reserve protected' },
                ],
              },
              {
                id: '3',
                label: 'openrouter-free',
                sublabel: 'deepseek-chat:free',
                status: 'succeeded',
                durationMs: 1840,
              },
              { id: '4', label: 'nim-trial', sublabel: 'llama-3.1-8b', status: 'skipped' },
            ]}
          />
          <FallbackChain
            label="Simulator plan (sample)"
            steps={[
              { id: 'a', label: 'gemini-personal', sublabel: 'priority 1', status: 'pending' },
              {
                id: 'b',
                label: 'anthropic-work',
                sublabel: 'priority 2',
                status: 'rejected',
                reasons: [{ code: 'paid_not_allowed', label: 'paid usage off' }],
              },
            ]}
          />
        </Section>

        <Section id="waterfall" title="Trace waterfall">
          <Panel>
            <Waterfall
              label="Attempts for request req_01JDQ7X3K9V2 (sample)"
              totalMs={2320}
              spans={[
                {
                  id: 'adm',
                  name: 'Admission',
                  label: 'Admission',
                  startMs: 0,
                  durationMs: 4,
                  outcome: 'success',
                },
                {
                  id: 'a1',
                  name: 'gemini-personal',
                  label: 'gemini-personal',
                  startMs: 6,
                  durationMs: 212,
                  outcome: 'error',
                  detail: '429 rate_limited',
                },
                {
                  id: 'a2',
                  name: 'openrouter-free',
                  label: 'openrouter-free',
                  startMs: 230,
                  durationMs: 1840,
                  outcome: 'success',
                  detail: '200 · 312 tok',
                },
                {
                  id: 'a3',
                  name: 'Settle usage',
                  label: 'Settle usage',
                  startMs: 2075,
                  durationMs: 9,
                  outcome: 'success',
                },
                {
                  id: 'a4',
                  name: 'Stream to client',
                  label: 'Stream to client',
                  startMs: 2090,
                  durationMs: null,
                  outcome: 'running',
                },
              ]}
            />
          </Panel>
        </Section>

        <Section id="table" title="Data table">
          <div className={styles.themeSwitch} role="group" aria-label="Table state">
            {(['ready', 'loading', 'error', 'empty'] as const).map((s) => (
              <Button
                key={s}
                size="sm"
                variant={tableState === s ? 'primary' : 'secondary'}
                aria-pressed={tableState === s}
                onClick={() => setTableState(s)}
              >
                {s}
              </Button>
            ))}
          </div>
          <Panel padding="flush">
            <DataTable
              caption="Credentials (sample)"
              hideCaption
              columns={columns}
              rows={tableState === 'empty' ? [] : sampleRows}
              getRowId={(r) => r.id}
              status={tableState === 'empty' ? 'ready' : tableState}
              error={sampleError}
              onRetry={() => setTableState('ready')}
              defaultSort={{ columnId: 'priority', direction: 'asc' }}
              empty={
                <EmptyState
                  compact
                  level={3}
                  title="No credentials match"
                  description="Clear the filter to see all credentials."
                  action={<Button size="sm">Clear filter</Button>}
                />
              }
            />
          </Panel>
          <div className={styles.narrow}>
            <p className={styles.note}>Same table in a 420px container (collapsed layout)</p>
            <Panel padding="flush">
              <DataTable
                caption="Credentials, narrow (sample)"
                hideCaption
                columns={columns}
                rows={sampleRows.slice(0, 2)}
                getRowId={(r) => r.id}
                empty={null}
              />
            </Panel>
          </div>
        </Section>

        <Section id="overlays" title="Dialogs, drawer, tabs">
          <Row>
            <Button onClick={() => setDialog(true)}>Open dialog</Button>
            <Button variant="destructive" onClick={() => setConfirm(true)}>
              Delete credential…
            </Button>
            <Button onClick={() => setDrawer(true)}>Open drawer</Button>
            <Button
              variant="primary"
              onClick={() => reveal.show('kl-7Hq2Lw-3vJp9cX0mZbN4rT6yU8iO1aS5dF7gH9jK2lQ4wE')}
            >
              Create virtual key (one-time reveal)
            </Button>
          </Row>
          <Tabs
            label="Credential detail (sample)"
            items={[
              {
                value: 'overview',
                label: 'Overview',
                content: <p className={styles.note}>Arrow keys move between tabs.</p>,
              },
              {
                value: 'models',
                label: 'Models',
                count: 5,
                content: <p className={styles.note}>Models tab.</p>,
              },
              {
                value: 'limits',
                label: 'Limits',
                count: 2,
                content: <p className={styles.note}>Limits tab.</p>,
              },
              { value: 'audit', label: 'Audit', disabled: true, content: null },
            ]}
          />
          <Dialog
            open={dialog}
            onOpenChange={setDialog}
            title="Rename credential"
            description="Names appear in traces and the ladder."
            footer={
              <>
                <Button variant="ghost" onClick={() => setDialog(false)}>
                  Cancel
                </Button>
                <Button variant="primary" onClick={() => setDialog(false)}>
                  Save
                </Button>
              </>
            }
          >
            <FormField label="Name">
              <Input defaultValue="groq-main" />
            </FormField>
          </Dialog>
          <ConfirmDialog
            open={confirm}
            onOpenChange={setConfirm}
            title="Delete credential groq-main?"
            description="The encrypted secret is destroyed. This cannot be undone."
            consequences={[
              'Routes stop using it immediately',
              '2 limits scoped to it are removed',
              'Past traces keep its name',
            ]}
            confirmLabel="Delete credential"
            destructive
            confirmPhrase="groq-main"
            onConfirm={() => new Promise((r) => window.setTimeout(r, 800))}
          />
          <Drawer
            open={drawer}
            onOpenChange={setDrawer}
            title="Trace req_01JDQ7X3K9V2"
            description="Sample drawer content"
          >
            <KeyValue
              layout="stacked"
              items={[
                { label: 'Route', value: 'auto', mono: true },
                {
                  label: 'Outcome',
                  value: <StatusPill status="healthy" label="Succeeded after fallback" />,
                },
              ]}
            />
          </Drawer>
          <OneTimeSecretReveal
            secret={reveal.secret}
            onClose={reveal.clear}
            title="Copy your new virtual key"
            subject="Virtual key “ci-runner” for project agents"
            usage="Send it as Authorization: Bearer <key> to /v1 on this gateway."
          />
        </Section>

        <Section id="feedback" title="Errors & toasts">
          <ErrorState
            error={sampleError}
            onRetry={() => toast({ title: 'Retried', tone: 'info' })}
          />
          <ErrorState
            error={
              new ApiError({
                code: 'network_error',
                message: 'Could not reach the gateway. Check that Keyladder is running.',
                status: 0,
              })
            }
            compact
            live={false}
          />
          <Row>
            <Button
              onClick={() =>
                toast({
                  title: 'Credential saved',
                  description: 'groq-main is now priority 2.',
                  tone: 'success',
                })
              }
            >
              Success toast
            </Button>
            <Button onClick={() => toast({ title: 'Validation started', tone: 'info' })}>
              Info toast
            </Button>
            <Button
              onClick={() =>
                toast({
                  title: 'Could not save',
                  description: 'priority_conflict · req_01JDQ',
                  tone: 'danger',
                })
              }
            >
              Error toast
            </Button>
          </Row>
        </Section>

        <Section id="code" title="Code block">
          <CodeBlock
            language="bash"
            label="curl example"
            code={`curl http://127.0.0.1:8787/v1/chat/completions \\
  -H "Authorization: Bearer $KEYLADDER_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'`}
          />
        </Section>
      </main>
    </div>
  );
}
