import { useQueryClient } from '@tanstack/react-query';
import { Code, Eraser, Send, Square, TerminalSquare } from 'lucide-react';
import { useMemo, useRef, useState } from 'react';
import { Link } from 'react-router';
import { runPlayground, streamPlayground } from '@/api/endpoints';
import { qk, useProjects, useRoutes } from '@/api/queries';
import type { PlaygroundIn } from '@/api/types';
import { ClientSnippets } from '@/components/shell/ClientSnippets';
import { PageHeader } from '@/components/shell/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Checkbox } from '@/components/ui/Checkbox';
import { CopyButton } from '@/components/ui/CopyButton';
import { ErrorState } from '@/components/ui/ErrorState';
import { FormField } from '@/components/ui/FormField';
import { Input } from '@/components/ui/Input';
import { Markdown } from '@/components/ui/Markdown';
import { Panel } from '@/components/ui/Panel';
import { Select } from '@/components/ui/Select';
import { Switch } from '@/components/ui/Switch';
import { Textarea } from '@/components/ui/Textarea';
import { ROUTE_PRESETS } from '@/lib/gateway';
import styles from '../pages.module.css';
import { applyEvent, emptyAssembled, parseSchema, parseTools, readSse } from './stream';
import type { Assembled, ToolCall } from './stream';

type Message = Record<string, unknown>;
type Format = 'text' | 'json_object' | 'json_schema';

interface Turn {
  id: number;
  /** The messages this turn added (a user message, or tool results). */
  sent: Message[];
  label: string;
  stream: boolean;
  /** The response format asked for: JSON replies open in the raw view. */
  format: Format;
  status: 'running' | 'done' | 'stopped' | 'error';
  out: Assembled;
  traceId: string | null;
  servedBy: string | null;
  error: unknown;
}

const EXAMPLE_TOOLS = `[
  {
    "type": "function",
    "function": {
      "name": "get_weather",
      "description": "Current weather for a city",
      "parameters": {
        "type": "object",
        "properties": { "city": { "type": "string" } },
        "required": ["city"]
      }
    }
  }
]`;

const EXAMPLE_SCHEMA = `{
  "type": "object",
  "properties": { "answer": { "type": "string" } },
  "required": ["answer"],
  "additionalProperties": false
}`;

function servedByFrom(h: Headers): string | null {
  const provider = h.get('x-keyladder-provider');
  if (!provider) return null;
  return `${provider}/${h.get('x-keyladder-model') ?? '?'} via ${h.get('x-keyladder-credential') ?? '?'}`;
}

/** The assistant message a finished turn contributes to the conversation history. */
function assistantMessage(out: Assembled): Message {
  const msg: Message = { role: 'assistant', content: out.content || null };
  if (out.toolCalls.length) msg.tool_calls = out.toolCalls;
  return msg;
}

/**
 * Sends real chat completions through the gateway pipeline as a project (POST /admin/api/playground).
 * No virtual key ever reaches the browser. The conversation lives in this component's memory only: it is
 * never written to browser storage and is gone when you leave the page.
 */
export default function PlaygroundPage() {
  const projects = useProjects();
  const routes = useRoutes();
  const qc = useQueryClient();
  const [projectId, setProjectId] = useState('');
  const [model, setModel] = useState('auto');
  const [system, setSystem] = useState('');
  const [prompt, setPrompt] = useState('Say hello in one short sentence.');
  const [maxTokens, setMaxTokens] = useState('256');
  const [freeOnly, setFreeOnly] = useState(true);
  const [stream, setStream] = useState(false);
  const [toolsText, setToolsText] = useState('');
  const [toolChoice, setToolChoice] = useState('auto');
  const [format, setFormat] = useState<Format>('text');
  const [schemaName, setSchemaName] = useState('answer');
  const [schemaText, setSchemaText] = useState(EXAMPLE_SCHEMA);
  const [strict, setStrict] = useState(true);
  const [turns, setTurns] = useState<Turn[]>([]);
  const [toolResults, setToolResults] = useState<Record<string, string>>({});
  const abort = useRef<AbortController | null>(null);
  const nextId = useRef(1);

  const project = projectId || projects.data?.items.find((p) => p.enabled)?.id || '';
  const names = useMemo(
    () => [
      ...new Set([
        ...ROUTE_PRESETS.map((p) => p.name),
        ...(routes.data?.items ?? []).map((r) => r.name),
      ]),
    ],
    [routes.data],
  );
  const tools = parseTools(toolsText);
  const schema = format === 'json_schema' ? parseSchema(schemaText) : null;
  const schemaNameError =
    format === 'json_schema' && !/^[A-Za-z0-9_-]{1,64}$/.test(schemaName)
      ? '1-64 letters, digits, "_" or "-".'
      : undefined;
  const running = turns.some((t) => t.status === 'running');
  // A failed turn is not part of the history: tool calls still wait on the last turn that worked.
  const last = turns.filter((t) => t.status !== 'error').at(-1);
  const pendingCalls: ToolCall[] =
    last && (last.status === 'done' || last.status === 'stopped') ? last.out.toolCalls : [];
  const answeringTools = pendingCalls.length > 0;
  const invalid =
    !tools.ok || (schema !== null && !schema.ok) || Boolean(schemaNameError) || !project;
  const canSend =
    !invalid &&
    !running &&
    (answeringTools ? pendingCalls.every((c) => (toolResults[c.id] ?? '').trim()) : prompt.trim());

  function history(): Message[] {
    const out: Message[] = [];
    if (system.trim()) out.push({ role: 'system', content: system });
    for (const t of turns) {
      if (t.status === 'error') continue;
      out.push(...t.sent, assistantMessage(t.out));
    }
    return out;
  }

  function update(id: number, patch: Partial<Turn> | ((t: Turn) => Partial<Turn>)) {
    setTurns((all) =>
      all.map((t) =>
        t.id === id ? { ...t, ...(typeof patch === 'function' ? patch(t) : patch) } : t,
      ),
    );
  }

  async function send() {
    const sent: Message[] = answeringTools
      ? pendingCalls.map((c) => ({
          role: 'tool',
          tool_call_id: c.id,
          content: toolResults[c.id] ?? '',
        }))
      : [{ role: 'user', content: prompt }];
    const label = answeringTools
      ? `Tool result${pendingCalls.length > 1 ? 's' : ''} for ${pendingCalls.map((c) => c.function.name).join(', ')}`
      : prompt;
    const body: PlaygroundIn = {
      project_id: project,
      model: model.trim(),
      messages: [...history(), ...sent],
      max_tokens: maxTokens ? Number(maxTokens) : null,
      overrides: freeOnly ? { free_only: true } : null,
    };
    if (tools.ok && tools.value) {
      body.tools = tools.value;
      body.tool_choice = toolChoice;
    }
    if (format === 'json_object') body.response_format = { type: 'json_object' };
    if (format === 'json_schema' && schema?.ok) {
      body.response_format = {
        type: 'json_schema',
        json_schema: { name: schemaName, schema: schema.value, strict },
      };
    }
    const id = nextId.current++;
    setTurns((all) => [
      ...all,
      {
        id,
        sent,
        label,
        stream,
        format,
        status: 'running',
        out: emptyAssembled(),
        traceId: null,
        servedBy: null,
        error: null,
      },
    ]);
    setToolResults({});
    if (!answeringTools) setPrompt('');
    const ctrl = new AbortController();
    abort.current = ctrl;
    try {
      if (stream) {
        const res = await streamPlayground(body, ctrl.signal);
        update(id, {
          traceId: res.headers.get('x-keyladder-trace-id'),
          servedBy: servedByFrom(res.headers),
        });
        await readSse(res, (data) => update(id, (t) => ({ out: applyEvent(t.out, data) })));
        update(id, (t) => ({ status: t.out.error ? 'error' : 'done' }));
      } else {
        const r = await runPlayground(body, ctrl.signal);
        const choice = (
          r.response as {
            choices?: {
              message?: { content?: string | null; tool_calls?: ToolCall[] };
              finish_reason?: string;
            }[];
          }
        ).choices?.[0];
        update(id, {
          status: 'done',
          traceId: r.trace_id,
          servedBy: `${r.served_by.provider ?? '?'}/${r.served_by.model ?? '?'} via ${r.served_by.credential ?? '?'} · ${r.served_by.attempts} attempt(s)`,
          out: {
            content: choice?.message?.content ?? '',
            toolCalls: choice?.message?.tool_calls ?? [],
            finish: choice?.finish_reason ?? null,
            error: null,
          },
        });
      }
    } catch (e) {
      if (ctrl.signal.aborted) update(id, { status: 'stopped' });
      else update(id, { status: 'error', error: e });
    } finally {
      abort.current = null;
      void qc.invalidateQueries({ queryKey: qk.tracesAll });
      void qc.invalidateQueries({ queryKey: qk.limitStatus });
      void qc.invalidateQueries({ queryKey: qk.usageAll });
    }
  }

  return (
    <>
      <PageHeader
        title="Playground"
        description="Send real requests through the gateway as a project, then inspect exactly what each did."
        badge={
          <Badge tone="warning" icon={<Send />}>
            Real request: may reach a provider and counts against limits
          </Badge>
        }
      />
      <div className={styles.stack}>
        <div className={styles.main2}>
          <Panel title="Request">
            <form
              className={styles.form}
              noValidate
              onSubmit={(e) => {
                e.preventDefault();
                if (canSend) void send();
              }}
            >
              <div className={styles.formRow}>
                <FormField
                  label="Project"
                  required
                  help="Runs with this project’s routes, limits and permissions (never its reserve)."
                >
                  <Select
                    value={project}
                    onChange={(e) => setProjectId(e.target.value)}
                    options={(projects.data?.items ?? []).map((p) => ({
                      value: p.id,
                      label: p.enabled ? p.name : `${p.name} (disabled)`,
                    }))}
                    placeholder={projects.data?.items.length ? undefined : 'No projects yet'}
                  />
                </FormField>
                <FormField label="model" required help="A route, a preset or provider/model_id.">
                  <Input
                    value={model}
                    onChange={(e) => setModel(e.target.value)}
                    list="kl-pg-models"
                    mono
                  />
                </FormField>
                <datalist id="kl-pg-models">
                  {names.map((n) => (
                    <option key={n} value={n} />
                  ))}
                </datalist>
              </div>
              <FormField label="System message" help="Optional; sent first on every turn.">
                <Textarea rows={2} value={system} onChange={(e) => setSystem(e.target.value)} />
              </FormField>
              {answeringTools ? (
                <fieldset className={styles.fieldset}>
                  <legend>Tool results</legend>
                  {pendingCalls.map((c) => (
                    <FormField
                      key={c.id}
                      label={`Result of ${c.function.name}`}
                      help={`Arguments: ${c.function.arguments || '{}'} (call ${c.id})`}
                      required
                    >
                      <Textarea
                        rows={2}
                        value={toolResults[c.id] ?? ''}
                        onChange={(e) => setToolResults({ ...toolResults, [c.id]: e.target.value })}
                      />
                    </FormField>
                  ))}
                </fieldset>
              ) : (
                <FormField label={turns.length ? 'Next user message' : 'User message'} required>
                  <Textarea rows={4} value={prompt} onChange={(e) => setPrompt(e.target.value)} />
                </FormField>
              )}
              <div className={styles.formRow}>
                <FormField label="Max output tokens">
                  <Input
                    type="number"
                    min={1}
                    value={maxTokens}
                    onChange={(e) => setMaxTokens(e.target.value)}
                  />
                </FormField>
                <FormField
                  label="Response format"
                  help="JSON modes are only routed to models with that capability."
                >
                  <Select
                    value={format}
                    onChange={(e) => setFormat(e.target.value as Format)}
                    options={[
                      { value: 'text', label: 'Text' },
                      { value: 'json_object', label: 'JSON object' },
                      { value: 'json_schema', label: 'JSON schema' },
                    ]}
                  />
                </FormField>
              </div>
              {format === 'json_schema' ? (
                <fieldset className={styles.fieldset}>
                  <legend>JSON schema</legend>
                  <div className={styles.formRow}>
                    <FormField label="Schema name" required error={schemaNameError}>
                      <Input
                        value={schemaName}
                        onChange={(e) => setSchemaName(e.target.value)}
                        mono
                      />
                    </FormField>
                  </div>
                  <FormField
                    label="Schema"
                    required
                    error={schema && !schema.ok ? schema.error : undefined}
                  >
                    <Textarea
                      rows={7}
                      value={schemaText}
                      onChange={(e) => setSchemaText(e.target.value)}
                      spellCheck={false}
                    />
                  </FormField>
                  <Checkbox
                    label="Strict"
                    description="Only models with strict structured output qualify."
                    checked={strict}
                    onChange={(e) => setStrict(e.target.checked)}
                  />
                </fieldset>
              ) : null}
              <FormField
                label="Tools (JSON)"
                help="Optional: an array of OpenAI function tools. Only tool-capable models are routed to."
                error={tools.ok ? undefined : tools.error}
              >
                <Textarea
                  rows={toolsText ? 8 : 2}
                  value={toolsText}
                  onChange={(e) => setToolsText(e.target.value)}
                  placeholder='[{"type": "function", "function": {"name": "get_weather", ...}}]'
                  spellCheck={false}
                />
              </FormField>
              <div className={styles.row}>
                {!toolsText ? (
                  <Button size="sm" variant="ghost" onClick={() => setToolsText(EXAMPLE_TOOLS)}>
                    Insert an example tool
                  </Button>
                ) : null}
                {tools.ok && tools.value ? (
                  <FormField label="tool_choice">
                    <Select
                      value={toolChoice}
                      onChange={(e) => setToolChoice(e.target.value)}
                      options={['auto', 'none', 'required'].map((v) => ({ value: v, label: v }))}
                    />
                  </FormField>
                ) : null}
              </div>
              <Switch
                checked={stream}
                onCheckedChange={setStream}
                label="Stream the response"
                description="Tokens appear as they arrive (server-sent events)."
              />
              <Checkbox
                label="Free deployments only"
                description="Narrows routing for this request so it cannot reach a paid deployment."
                checked={freeOnly}
                onChange={(e) => setFreeOnly(e.target.checked)}
              />
              <div className={styles.formActions}>
                {running ? (
                  <Button iconStart={<Square size={15} />} onClick={() => abort.current?.abort()}>
                    Stop
                  </Button>
                ) : null}
                <Button
                  type="submit"
                  variant="primary"
                  iconStart={<Send size={15} />}
                  pending={running}
                  pendingLabel="Waiting for the gateway…"
                  disabled={!canSend}
                >
                  {answeringTools ? 'Send tool results' : 'Send'}
                </Button>
              </div>
            </form>
          </Panel>

          <Panel
            title="Conversation"
            description="Kept in this page’s memory only: never stored, gone when you leave."
            actions={
              turns.length ? (
                <Button
                  size="sm"
                  iconStart={<Eraser size={15} />}
                  disabled={running}
                  onClick={() => {
                    setTurns([]);
                    setToolResults({});
                  }}
                >
                  Clear
                </Button>
              ) : null
            }
          >
            {turns.length ? (
              <ol className={styles.stack} aria-label="Conversation turns">
                {turns.map((t, i) => (
                  <TurnView key={t.id} turn={t} index={i + 1} />
                ))}
              </ol>
            ) : (
              <p className={styles.muted}>Nothing sent yet.</p>
            )}
          </Panel>
        </div>

        <Panel
          title="From your own code"
          description="The same request from an app, with a virtual key in KEYLADDER_API_KEY."
          actions={
            <Badge tone="neutral" icon={<TerminalSquare />}>
              snippets never contain a key
            </Badge>
          }
        >
          <ClientSnippets model={model || 'auto'} label="Request snippets" />
        </Panel>
      </div>
    </>
  );
}

function TurnView({ turn, index }: { turn: Turn; index: number }) {
  const { out } = turn;
  // Replies render as (safe) Markdown; JSON-mode replies start in the raw view.
  const [raw, setRaw] = useState<boolean | null>(null);
  const showRaw = raw ?? turn.format !== 'text';
  return (
    <li className={styles.stackSm} aria-label={`Turn ${index}`}>
      <div className={styles.row}>
        <strong>Turn {index}</strong>
        {turn.stream ? <Badge tone="info">streamed</Badge> : null}
        {turn.status === 'running' ? <Badge tone="info">running</Badge> : null}
        {turn.status === 'stopped' ? <Badge tone="warning">stopped</Badge> : null}
        {turn.traceId ? (
          <Link to={`/traces/${turn.traceId}`}>Decision trace {turn.traceId}</Link>
        ) : null}
      </div>
      <p className={styles.small}>{turn.label}</p>
      {turn.status === 'error' && turn.error ? (
        <ErrorState
          error={turn.error}
          title="The gateway refused or could not complete the request"
          compact
        />
      ) : null}
      {out.error ? (
        <p className={`${styles.callout} ${styles.calloutDanger}`}>{out.error}</p>
      ) : null}
      {turn.status !== 'error' || out.content ? (
        <>
          {out.content && turn.status !== 'running' ? (
            <div className={styles.row}>
              <Button
                size="sm"
                variant="ghost"
                iconStart={<Code size={14} />}
                aria-pressed={showRaw}
                onClick={() => setRaw(!showRaw)}
              >
                Raw text
              </Button>
              <CopyButton value={out.content} what={`reply, turn ${index}`} />
            </div>
          ) : null}
          <div
            className={styles.reply}
            // eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region
            tabIndex={0}
            role="group"
            aria-label={`Assistant message, turn ${index}`}
            aria-live={turn.status === 'running' ? 'polite' : undefined}
          >
            {out.content && !showRaw ? (
              <Markdown text={out.content} />
            ) : (
              <pre className={styles.replyRaw}>
                {out.content ||
                  (out.toolCalls.length
                    ? out.toolCalls
                        .map((c) => `${c.function.name}(${c.function.arguments || ''})`)
                        .join('\n')
                    : turn.status === 'running'
                      ? '…'
                      : '(no content)')}
              </pre>
            )}
          </div>
        </>
      ) : null}
      {out.content && out.toolCalls.length ? (
        <pre className={styles.pre} aria-label={`Tool calls, turn ${index}`}>
          {JSON.stringify(out.toolCalls, null, 2)}
        </pre>
      ) : null}
      <p className={styles.small}>
        {[
          turn.servedBy ? `Served by ${turn.servedBy}` : null,
          out.finish ? `finish: ${out.finish}` : null,
          out.toolCalls.length
            ? `${out.toolCalls.length} tool call(s): answer them in the request form`
            : null,
        ]
          .filter(Boolean)
          .join(' · ')}
      </p>
    </li>
  );
}
