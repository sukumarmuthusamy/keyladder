import { screen, waitFor, within } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { fakeGateway, jsonResponse, renderApp } from '@/test/app';
import {
  applyEvent,
  emptyAssembled,
  parseSchema,
  parseTools,
  readSse,
} from '@/pages/playground/stream';

const stats = (over: Record<string, unknown> = {}) => ({
  requests: 0,
  errors: 0,
  p50_ms: null,
  p95_ms: null,
  upstream_p50_ms: null,
  upstream_p95_ms: null,
  overhead_p50_ms: null,
  overhead_p95_ms: null,
  ...over,
});

const latency = {
  since: '2026-11-26T00:00:00Z',
  until: '2026-11-27T00:00:00Z',
  sample_size: 12,
  truncated: false,
  overall: stats({
    requests: 12,
    errors: 1,
    p50_ms: 420,
    p95_ms: 1830,
    overhead_p50_ms: 7,
    overhead_p95_ms: 31,
  }),
  providers: [
    {
      provider_slug: 'groq',
      ...stats({
        requests: 9,
        errors: 1,
        p50_ms: 300,
        p95_ms: 900,
        overhead_p50_ms: 6,
        overhead_p95_ms: 20,
      }),
    },
    {
      provider_slug: 'gemini',
      ...stats({ requests: 3, p50_ms: 800, p95_ms: 1830, overhead_p50_ms: 9, overhead_p95_ms: 31 }),
    },
  ],
  models: [],
  deployments: [
    {
      provider_slug: 'groq',
      credential_id: 'c1',
      credential_name: 'groq-main',
      model_id: 'm1',
      model: 'llama-3.1-8b',
      attempts: 10,
      successes: 9,
      upstream_p50_ms: 290,
      upstream_p95_ms: 880,
      overhead_p50_ms: 2,
      overhead_p95_ms: 5,
    },
  ],
};

function callsTo(
  fetchMock: { mock: { calls: [input: string | URL | Request, init?: RequestInit][] } },
  path: string,
) {
  return fetchMock.mock.calls
    .map(
      ([u, init]) => [typeof u === 'string' ? u : u instanceof URL ? u.href : u.url, init] as const,
    )
    .filter(([u]) => u.split('?')[0] === path);
}

describe('Latency (observability)', () => {
  it('Overview shows the headline p50/p95, overhead and the top providers', async () => {
    renderApp('/', fakeGateway({ '/admin/api/usage/latency': latency }));
    const panel = await screen.findByRole('heading', { name: 'Latency (last 24 h)' });
    const region: HTMLElement = panel.closest('section') ?? document.body;
    expect(await within(region).findByText('420 ms')).toBeInTheDocument();
    expect(within(region).getByText('1.8 s')).toBeInTheDocument();
    expect(within(region).getByText('31 ms')).toBeInTheDocument();
    const table = screen.getByRole('table', { name: 'Top providers by traffic' });
    const rows = within(table).getAllByRole('row');
    expect(rows[1]).toHaveTextContent('groq');
    expect(rows[2]).toHaveTextContent('gemini');
    await expectNoAxeViolations();
  });

  it('Overview shows a clear n/a with its reason, not a dash pair, when overhead was not recorded', async () => {
    const { user } = renderApp(
      '/',
      fakeGateway({
        '/admin/api/usage/latency': {
          ...latency,
          providers: [
            latency.providers[0],
            {
              provider_slug: 'cloudflare',
              ...stats({ requests: 2, p50_ms: 615, p95_ms: 10011 }),
            },
          ],
        },
      }),
    );
    const table = await screen.findByRole('table', { name: 'Top providers by traffic' });
    const row = within(table).getByRole('row', { name: /cloudflare/ });
    expect(row).toHaveTextContent('615 ms / 10.0 s');
    expect(row).not.toHaveTextContent('—');
    const na = within(row).getByText('n/a');
    // The reason is in the accessible text and in a tooltip on hover/focus.
    expect(na).toHaveTextContent(/traced before Keyladder stored upstream time separately/);
    expect(na).toHaveAttribute('tabindex', '0');
    await user.click(document.body);
    na.focus();
    expect(await screen.findByRole('tooltip')).toHaveTextContent(/No overhead recorded/);
    expect(screen.getByText(/^Overhead n\/a:/)).toBeInTheDocument();
    // The provider that has data keeps its numbers.
    expect(within(table).getByRole('row', { name: /groq/ })).toHaveTextContent('6 ms / 20 ms');
    await expectNoAxeViolations();
  });

  it('Health shows the per-deployment latency table', async () => {
    renderApp('/status', fakeGateway({ '/admin/api/usage/latency': latency }));
    const table = await screen.findByRole('table', { name: 'Latency per deployment' });
    expect(await within(table).findByText('groq · groq-main · llama-3.1-8b')).toBeInTheDocument();
    expect(within(table).getByText('290 ms / 880 ms')).toBeInTheDocument();
    expect(within(table).getByText('2 ms / 5 ms')).toBeInTheDocument();
    await expectNoAxeViolations();
  });
});

describe('Exports', () => {
  beforeEach(() => {
    URL.createObjectURL = vi.fn(() => 'blob:x');
    URL.revokeObjectURL = vi.fn();
  });

  it('Traces exports JSONL for the applied time range', async () => {
    const jsonl = () =>
      new Response('{"id":"req_1"}\n', {
        status: 200,
        headers: {
          'content-type': 'application/x-ndjson',
          'content-disposition': 'attachment; filename="keyladder-traces-x.jsonl"',
        },
      });
    const { user, fetchMock } = renderApp(
      '/traces',
      fakeGateway({ '/admin/api/traces/export': jsonl }),
    );
    await user.type(await screen.findByLabelText('Since'), '2026-11-20T10:00');
    await user.click(screen.getByRole('button', { name: 'Apply' }));
    await user.click(screen.getByRole('button', { name: 'Export JSONL' }));
    expect(await screen.findByText('Saved keyladder-traces-x.jsonl')).toBeInTheDocument();
    const [url] = callsTo(fetchMock, '/admin/api/traces/export')[0]!;
    expect(url).toContain('since=');
    expect(URL.createObjectURL).toHaveBeenCalled();
    await expectNoAxeViolations();
  });

  it('Audit exports JSONL', async () => {
    const { user, fetchMock } = renderApp(
      '/audit',
      fakeGateway({
        '/admin/api/audit/export': () =>
          new Response('', { status: 200, headers: { 'content-type': 'application/x-ndjson' } }),
      }),
    );
    await user.click(await screen.findByRole('button', { name: 'Export JSONL' }));
    expect(await screen.findByText('Saved keyladder-audit.jsonl')).toBeInTheDocument();
    expect(callsTo(fetchMock, '/admin/api/audit/export')).toHaveLength(1);
  });
});

const baseTrace = {
  id: 'req_c',
  client_request_id: null,
  created_at: '2026-11-27T10:00:00Z',
  finished_at: '2026-11-27T10:00:01Z',
  project_id: null,
  key_id: null,
  endpoint: '/v1/chat/completions',
  requested_model: 'auto',
  route_name: 'auto',
  route_version: 1,
  strategy: 'priority',
  stream: false,
  status: 'success',
  http_status: 200,
  error_code: null,
  provider_slug: 'groq',
  model_id: 'm1',
  credential_id: 'c1',
  attempts_count: 1,
  first_byte_ms: null,
  total_ms: 500,
  upstream_ms: 480,
  overhead_ms: 20,
  input_tokens: 3,
  output_tokens: 4,
  cost_micro: 0,
  cost_confidence: 'observed',
  requirements: { required_capabilities: ['chat'] },
  decision: { plan: { candidates: [], rejected: [] }, attempts: [] },
  retention_until: null,
  attempts: [],
};

describe('Trace detail', () => {
  it('shows timings, and captured content only when present', async () => {
    const captured = {
      ...baseTrace,
      captured_content: {
        created_at: '2026-11-27T10:00:00Z',
        expires_at: '2026-11-28T10:00:00Z',
        request_messages: [{ role: 'user', content: 'hello [REDACTED]' }],
        response_text: 'hi there',
        truncated: false,
      },
    };
    renderApp('/traces/req_c', fakeGateway({ '/admin/api/traces/req_c': captured }));
    expect(await screen.findByRole('heading', { name: 'Captured content' })).toBeInTheDocument();
    expect(screen.getByLabelText('Captured response text')).toHaveTextContent('hi there');
    expect(screen.getByText('Gateway overhead')).toBeInTheDocument();
    await expectNoAxeViolations();
  });

  it('has no captured-content panel without content', async () => {
    renderApp('/traces/req_c', fakeGateway({ '/admin/api/traces/req_c': baseTrace }));
    expect(await screen.findByText('Upstream time')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Captured content' })).toBeNull();
  });
});

describe('Settings: content capture', () => {
  it('warns clearly, saves the retention and purges after confirmation', async () => {
    const { user, fetchMock } = renderApp(
      '/settings',
      fakeGateway({ '/admin/api/content/purge': () => jsonResponse(200, { purged: 3 }) }),
    );
    expect(await screen.findByText('Captured content is sensitive.')).toBeInTheDocument();
    expect(document.body.textContent).not.toContain('has no effect');
    const hours = screen.getByLabelText('Keep captured content (hours)');
    await user.clear(hours);
    await user.type(hours, '200');
    expect(screen.getByRole('button', { name: 'Save content retention' })).toBeDisabled();
    await user.clear(hours);
    await user.type(hours, '6');
    await user.click(screen.getByRole('button', { name: 'Save content retention' }));
    await waitFor(() => {
      const patch = callsTo(fetchMock, '/admin/api/settings').find(
        ([, i]) => i?.method === 'PATCH',
      );
      expect(JSON.parse(patch![1]!.body as string)).toEqual({
        values: { content_capture_retention_hours: 6 },
        confirm_paid_usage: false,
      });
    });
    await user.click(screen.getByRole('button', { name: 'Purge captured content now' }));
    const dialog = await screen.findByRole('dialog', { name: 'Purge all captured content?' });
    expect(callsTo(fetchMock, '/admin/api/content/purge')).toHaveLength(0);
    await user.click(within(dialog).getByRole('button', { name: 'Purge content' }));
    expect(await screen.findByText('Purged captured content of 3 trace(s)')).toBeInTheDocument();
    expect(callsTo(fetchMock, '/admin/api/content/purge')).toHaveLength(1);
    await expectNoAxeViolations();
  });
});

const model = {
  id: 'm1',
  provider_slug: 'groq',
  model_id: 'llama-3.1-8b',
  origin: 'catalog',
  catalog_version: '1',
  catalog: {},
  effective: { display_name: 'Llama 3.1 8B', capabilities: {} },
  overrides: {},
  enabled: true,
  quality_tier: null,
  created_at: '2026-11-27T00:00:00Z',
  updated_at: '2026-11-27T00:00:00Z',
};

const probeOut = (over: Record<string, unknown>) => ({
  model_id: 'm1',
  provider_slug: 'groq',
  model: 'llama-3.1-8b',
  credential: 'groq/groq-main',
  dry_run: true,
  confirmed: false,
  credentials: [
    { credential: 'groq/groq-main', provider: 'groq', status: 'ok', detail: 'credential accepted' },
  ],
  plan: [
    {
      credential: 'groq/groq-main',
      provider: 'groq',
      model: 'llama-3.1-8b',
      probe: 'chat',
      est_input_tokens: 20,
      max_output_tokens: 128,
      paid: false,
    },
    {
      credential: 'groq/groq-main',
      provider: 'groq',
      model: 'llama-3.1-8b',
      probe: 'tools',
      est_input_tokens: 60,
      max_output_tokens: 256,
      paid: false,
    },
  ],
  skipped: [
    {
      credential: 'groq/groq-main',
      model: 'llama-3.1-8b',
      probe: 'vision',
      reason: 'documented unsupported',
    },
  ],
  outcomes: [],
  calls_made: 0,
  planned_calls: 2,
  estimated_tokens: { input: 80, max_output: 384 },
  warnings: [],
  ...over,
});

describe('Models: capability check', () => {
  it('plans with a dry run, asks for confirmation, then shows results', async () => {
    const bodies: unknown[] = [];
    const { user, fetchMock } = renderApp(
      '/models',
      fakeGateway({
        '/admin/api/models': { items: [model], total: 1, limit: 500, offset: 0 },
        '/admin/api/models/m1/probe': (_u: string, init: RequestInit | undefined) => {
          const body = JSON.parse(init!.body as string) as { dry_run: boolean };
          bodies.push(body);
          return jsonResponse(
            200,
            body.dry_run
              ? probeOut({})
              : probeOut({
                  dry_run: false,
                  confirmed: true,
                  calls_made: 2,
                  outcomes: [
                    {
                      credential: 'groq/groq-main',
                      provider: 'groq',
                      model: 'llama-3.1-8b',
                      probe: 'chat',
                      result: 'verified',
                      detail: 'answered',
                      latency_ms: 120,
                      written: true,
                    },
                    {
                      credential: 'groq/groq-main',
                      provider: 'groq',
                      model: 'llama-3.1-8b',
                      probe: 'tools',
                      result: 'unsupported',
                      detail: 'rejected with the tools feature',
                      latency_ms: 90,
                      written: true,
                    },
                  ],
                }),
          );
        },
      }),
    );
    await user.click(await screen.findByRole('button', { name: /Llama 3.1 8B|llama-3.1-8b/ }));
    const drawer = await screen.findByRole('dialog');
    await user.click(within(drawer).getByRole('tab', { name: 'Check capabilities' }));
    await user.click(within(drawer).getByRole('button', { name: 'Check capabilities' }));
    const planTable = await within(drawer).findByRole('table', { name: 'Planned checks' });
    expect(within(planTable).getByText('chat')).toBeInTheDocument();
    expect(within(drawer).getByText('documented unsupported')).toBeInTheDocument();
    expect(bodies).toEqual([{ include_vision: false, reprobe: false, dry_run: true }]);
    await user.click(within(drawer).getByRole('button', { name: 'Run 2 check(s)…' }));
    const confirm = await screen.findByRole('dialog', { name: 'Run 2 capability check(s)?' });
    expect(bodies).toHaveLength(1); // nothing runs before the confirmation
    await expectNoAxeViolations();
    await user.click(within(confirm).getByRole('button', { name: 'Run checks' }));
    const results = await screen.findByRole('table', { name: 'Capability check results' });
    expect(within(results).getByText('verified')).toBeInTheDocument();
    expect(within(results).getByText('unsupported')).toBeInTheDocument();
    expect(bodies[1]).toEqual({
      include_vision: false,
      reprobe: false,
      dry_run: false,
      consent: true,
    });
    expect(callsTo(fetchMock, '/admin/api/models/m1/probe')).toHaveLength(2);
  });
});

const project = {
  id: 'p1',
  slug: 'app',
  name: 'App',
  enabled: true,
};

function sse(events: string[], headers: Record<string, string> = {}) {
  const enc = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const e of events) controller.enqueue(enc.encode(e));
      controller.close();
    },
  });
  return new Response(body, {
    status: 200,
    headers: { 'content-type': 'text/event-stream', ...headers },
  });
}

const chunk = (delta: Record<string, unknown>, finish: string | null = null) =>
  `data: ${JSON.stringify({ id: 'c', object: 'chat.completion.chunk', model: 'm', choices: [{ index: 0, delta, finish_reason: finish }] })}\n\n`;

const completion = (content: string | null, toolCalls?: unknown[]) => ({
  trace_id: `req_${content ?? 'tools'}`,
  response: {
    object: 'chat.completion',
    choices: [
      {
        index: 0,
        message: { role: 'assistant', content, tool_calls: toolCalls },
        finish_reason: toolCalls ? 'tool_calls' : 'stop',
      },
    ],
  },
  served_by: { route: 'auto', provider: 'groq', model: 'm', credential: 'groq-main', attempts: 1 },
});

describe('Playground', () => {
  it('validates the tools editor and sends tools, tool_choice and a JSON schema', async () => {
    const bodies: Record<string, unknown>[] = [];
    const { user } = renderApp(
      '/playground',
      fakeGateway({
        '/admin/api/projects': { items: [project], total: 1, limit: 500, offset: 0 },
        '/admin/api/playground': (_u: string, init: RequestInit | undefined) => {
          bodies.push(JSON.parse(init!.body as string) as Record<string, unknown>);
          return jsonResponse(200, completion('{"answer":"hi"}'));
        },
      }),
    );
    const tools = await screen.findByLabelText('Tools (JSON)');
    await user.click(tools);
    await user.paste('[{"type": "function"}]');
    expect(await screen.findByText(/"function" object/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Send' })).toBeDisabled();
    await user.clear(tools);
    await user.paste(
      '[{"type":"function","function":{"name":"get_time","parameters":{"type":"object"}}}]',
    );
    await user.selectOptions(screen.getByLabelText('tool_choice'), 'required');
    await user.selectOptions(screen.getByLabelText('Response format'), 'json_schema');
    const schema = screen.getByLabelText(/^Schema\W*$/);
    await user.clear(schema);
    await user.paste('[1]');
    expect(await screen.findByText('The schema must be a JSON object.')).toBeInTheDocument();
    await user.clear(schema);
    await user.paste('{"type":"object"}');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    expect(
      await screen.findByRole('link', { name: 'Decision trace req_{"answer":"hi"}' }),
    ).toBeInTheDocument();
    expect(bodies[0]).toMatchObject({
      project_id: 'p1',
      stream: false,
      tools: [{ type: 'function', function: { name: 'get_time' } }],
      tool_choice: 'required',
      response_format: {
        type: 'json_schema',
        json_schema: { name: 'answer', schema: { type: 'object' }, strict: true },
      },
    });
    await expectNoAxeViolations();
  });

  it('keeps multi-turn history in memory only and links each turn to its trace', async () => {
    const bodies: { messages: Record<string, unknown>[] }[] = [];
    const replies = [completion('first answer'), completion('second answer')];
    const { user } = renderApp(
      '/playground',
      fakeGateway({
        '/admin/api/projects': { items: [project], total: 1, limit: 500, offset: 0 },
        '/admin/api/playground': (_u: string, init: RequestInit | undefined) => {
          bodies.push(JSON.parse(init!.body as string) as { messages: Record<string, unknown>[] });
          return jsonResponse(200, replies[bodies.length - 1]);
        },
      }),
    );
    await user.type(await screen.findByLabelText('System message'), 'Be brief.');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('first answer')).toBeInTheDocument();
    const next = screen.getByLabelText(/^Next user message/);
    await user.type(next, 'And again?');
    await user.click(screen.getByRole('button', { name: 'Send' }));
    expect(await screen.findByText('second answer')).toBeInTheDocument();
    expect(bodies[1]!.messages).toEqual([
      { role: 'system', content: 'Be brief.' },
      { role: 'user', content: 'Say hello in one short sentence.' },
      { role: 'assistant', content: 'first answer' },
      { role: 'user', content: 'And again?' },
    ]);
    expect(screen.getByRole('link', { name: 'Decision trace req_first answer' })).toHaveAttribute(
      'href',
      '/traces/req_first answer',
    );
    expect(
      screen.getByRole('link', { name: 'Decision trace req_second answer' }),
    ).toBeInTheDocument();
    const dump = (st: Storage) =>
      Array.from({ length: st.length }, (_, i) => `${st.key(i)}=${st.getItem(st.key(i) ?? '')}`);
    const stored = JSON.stringify([...dump(localStorage), ...dump(sessionStorage)]);
    expect(stored).not.toContain('first answer');
    expect(stored).not.toContain('And again?');
    await user.click(screen.getByRole('button', { name: 'Clear' }));
    expect(screen.queryByText('first answer')).toBeNull();
  });

  it('answers tool calls with tool messages on the next turn', async () => {
    const bodies: { messages: Record<string, unknown>[] }[] = [];
    const call = {
      id: 'call_1',
      type: 'function',
      function: { name: 'get_time', arguments: '{}' },
    };
    const replies = [completion(null, [call]), completion('It is noon.')];
    const { user } = renderApp(
      '/playground',
      fakeGateway({
        '/admin/api/projects': { items: [project], total: 1, limit: 500, offset: 0 },
        '/admin/api/playground': (_u: string, init: RequestInit | undefined) => {
          bodies.push(JSON.parse(init!.body as string) as { messages: Record<string, unknown>[] });
          return jsonResponse(200, replies[bodies.length - 1]);
        },
      }),
    );
    await user.click(await screen.findByRole('button', { name: 'Send' }));
    const result = await screen.findByLabelText(/^Result of get_time/);
    await user.type(result, '12:00');
    await user.click(screen.getByRole('button', { name: 'Send tool results' }));
    expect(await screen.findByText('It is noon.')).toBeInTheDocument();
    expect(bodies[1]!.messages.slice(-2)).toEqual([
      { role: 'assistant', content: null, tool_calls: [call] },
      { role: 'tool', tool_call_id: 'call_1', content: '12:00' },
    ]);
  });

  it('streams tokens as they arrive and shows the trace link', async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((r) => {
      release = r;
    });
    const enc = new TextEncoder();
    const { user } = renderApp(
      '/playground',
      fakeGateway({
        '/admin/api/projects': { items: [project], total: 1, limit: 500, offset: 0 },
        '/admin/api/playground': (_u: string, init: RequestInit | undefined) => {
          expect(JSON.parse(init!.body as string)).toMatchObject({ stream: true });
          const body = new ReadableStream<Uint8Array>({
            async start(controller) {
              controller.enqueue(enc.encode(chunk({ role: 'assistant', content: 'Hel' })));
              await gate;
              controller.enqueue(
                enc.encode(chunk({ content: 'lo!' }, 'stop') + 'data: [DONE]\n\n'),
              );
              controller.close();
            },
          });
          return new Response(body, {
            status: 200,
            headers: {
              'content-type': 'text/event-stream',
              'x-keyladder-trace-id': 'req_stream',
              'x-keyladder-provider': 'groq',
              'x-keyladder-model': 'm',
              'x-keyladder-credential': 'groq-main',
            },
          });
        },
      }),
    );
    await user.click(await screen.findByRole('switch', { name: 'Stream the response' }));
    await user.click(screen.getByRole('button', { name: 'Send' }));
    const message = await screen.findByLabelText('Assistant message, turn 1');
    await waitFor(() => expect(message).toHaveTextContent('Hel'));
    expect(message).not.toHaveTextContent('Hello!');
    release();
    await waitFor(() => expect(message).toHaveTextContent('Hello!'));
    expect(screen.getByRole('link', { name: 'Decision trace req_stream' })).toBeInTheDocument();
    expect(screen.getByText(/Served by groq\/m via groq-main/)).toBeInTheDocument();
  });
});

describe('playground stream helpers', () => {
  it('assembles content and tool-call fragments; surfaces stream errors', () => {
    let acc = emptyAssembled();
    acc = applyEvent(acc, JSON.stringify({ choices: [{ delta: { content: 'a' } }] }));
    acc = applyEvent(
      acc,
      JSON.stringify({
        choices: [
          {
            delta: {
              tool_calls: [{ index: 0, id: 't1', function: { name: 'get_', arguments: '{"a"' } }],
            },
          },
        ],
      }),
    );
    acc = applyEvent(
      acc,
      JSON.stringify({
        choices: [
          {
            delta: { tool_calls: [{ index: 0, function: { name: 'time', arguments: ':1}' } }] },
            finish_reason: 'tool_calls',
          },
        ],
      }),
    );
    acc = applyEvent(acc, '[DONE]');
    expect(acc.content).toBe('a');
    expect(acc.toolCalls).toEqual([
      { id: 't1', type: 'function', function: { name: 'get_time', arguments: '{"a":1}' } },
    ]);
    expect(acc.finish).toBe('tool_calls');
    expect(applyEvent(acc, '{"error":{"message":"boom"}}').error).toBe('boom');
    expect(applyEvent(acc, 'not json')).toBe(acc);
  });

  it('reads SSE events split across network chunks', async () => {
    const seen: string[] = [];
    await readSse(sse(['data: {"a"', ':1}\n', '\ndata: [DONE]\r\n\r\n']), (d) => seen.push(d));
    expect(seen).toEqual(['{"a":1}', '[DONE]']);
  });

  it('validates tools and schemas', () => {
    expect(parseTools('')).toEqual({ ok: true, value: null });
    expect(parseTools('{').ok).toBe(false);
    expect(parseTools('[]').ok).toBe(false);
    expect(parseTools('[{"type":"function","function":{"name":"bad name"}}]').ok).toBe(false);
    expect(parseTools('[{"type":"function","function":{"name":"ok","parameters":[]}}]').ok).toBe(
      false,
    );
    expect(parseTools('[{"type":"function","function":{"name":"ok"}}]').ok).toBe(true);
    expect(parseSchema('{"type":"object"}').ok).toBe(true);
    expect(parseSchema('"x"').ok).toBe(false);
  });
});
