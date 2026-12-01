import { screen, waitFor, within } from '@testing-library/react';
import type { QueryClient } from '@tanstack/react-query';
import { expectNoAxeViolations } from '@/test/axe';
import { fakeGateway, jsonResponse, renderApp } from '@/test/app';

const page = <T,>(items: T[]) => ({ items, total: items.length, limit: 500, offset: 0 });

/** Everything TanStack Query still holds: query data and mutation variables/results. */
function cacheDump(qc: QueryClient): string {
  return JSON.stringify({
    queries: qc
      .getQueryCache()
      .getAll()
      .map((q) => q.state.data),
    mutations: qc
      .getMutationCache()
      .getAll()
      .map((m) => ({ v: m.state.variables, d: m.state.data })),
  });
}

describe('I4: secrets do not linger in the TanStack caches', () => {
  it('a created virtual key is gone from the mutation cache once the reveal closes', async () => {
    const project = {
      id: 'p1',
      slug: 'agents',
      name: 'Agents',
      description: '',
      default_route: null,
      allowed_routes: null,
      may_use_reserve: false,
      enabled: true,
      created_at: '2026-11-27T00:00:00Z',
      updated_at: '2026-11-27T00:00:00Z',
    };
    const token = 'kl-abc123-I4-ONE-TIME-SECRET-VALUE';
    const key = {
      id: 'k1',
      public_id: 'abc123',
      name: 'ci',
      project_id: 'p1',
      allowed_routes: null,
      allowed_models: null,
      may_use_reserve: false,
      expires_at: null,
      revoked_at: null,
      last_used_at: null,
      rotated_at: null,
      previous_valid_until: null,
      created_at: '2026-11-27T00:00:00Z',
      updated_at: '2026-11-27T00:00:00Z',
      masked_token: 'kl-abc123-********',
    };
    const { user, queryClient } = renderApp(
      '/projects',
      fakeGateway({
        '/admin/api/projects': page([project]),
        '/admin/api/keys': (_u: string, init: RequestInit | undefined) =>
          init?.method === 'POST' ? jsonResponse(201, { key, token }) : jsonResponse(200, page([])),
      }),
    );
    await user.click((await screen.findAllByRole('button', { name: 'New key' }))[0]!);
    const form = await screen.findByRole('dialog', { name: 'New virtual key' });
    await user.type(within(form).getByRole('textbox', { name: /^name/i }), 'ci');
    await user.click(within(form).getByRole('button', { name: 'Create key' }));
    const reveal = await screen.findByRole('dialog', { name: /copy your new virtual key now/i });
    expect(reveal).toHaveTextContent(token);
    // Already while the reveal is open, only the reveal's own state holds the token.
    await waitFor(() => expect(cacheDump(queryClient)).not.toContain(token));
    await user.click(within(reveal).getByRole('checkbox', { name: /stored it/i }));
    await user.click(within(reveal).getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(document.body.textContent).not.toContain(token));
    expect(cacheDump(queryClient)).not.toContain(token);
  });

  it('a provider secret is not retained after the credential is saved', async () => {
    const secret = 'gsk_I4_provider_secret_value_9999';
    const saved = {
      id: 'c1',
      provider_slug: 'groq',
      name: 'groq-main',
      priority: 1,
      enabled: true,
      pool_id: null,
      allowed_project_ids: null,
      paid_allowed: false,
      billing: 'unknown',
      max_concurrency: null,
      cooldown_until: null,
      health_state: 'unknown',
      last_error_class: null,
      last_validated_at: null,
      last_validation_result: null,
      last_validation_detail: null,
      last_used_at: null,
      expires_at: null,
      rotation_note: null,
      secret_version: 1,
      secret_fingerprint: 'abcdef123456',
      secret_hint: '9999',
      secret_updated_at: '2026-11-27T00:00:00Z',
      created_at: '2026-11-27T00:00:00Z',
      updated_at: '2026-11-27T00:00:00Z',
    };
    const { user, queryClient } = renderApp(
      '/providers',
      fakeGateway({
        '/admin/api/providers': {
          catalog_available: true,
          catalog_error: null,
          items: [
            {
              slug: 'groq',
              display_name: 'Groq',
              source: 'catalog',
              enabled: true,
              configured: false,
              adapter: 'openai_compat',
              base_url: 'https://api.groq.com/openai/v1',
              docs_url: null,
              is_local: false,
              settings: {},
              credential_count: 0,
              updated_at: null,
              anomaly: null,
            },
          ],
        },
        '/admin/api/credentials': (_u: string, init: RequestInit | undefined) =>
          init?.method === 'POST' ? jsonResponse(201, saved) : jsonResponse(200, page([])),
      }),
    );
    await user.click(await screen.findByRole('button', { name: 'Add credential' }));
    const dialog = await screen.findByRole('dialog', { name: 'Add credential' });
    await user.selectOptions(within(dialog).getByRole('combobox', { name: /provider/i }), 'groq');
    await user.type(within(dialog).getByRole('textbox', { name: /name/i }), 'groq-main');
    await user.type(within(dialog).getByLabelText(/api key/i, { selector: 'input' }), secret);
    await user.click(within(dialog).getByRole('button', { name: 'Save credential' }));
    expect(await within(dialog).findByText('abcdef123456')).toBeInTheDocument();
    await waitFor(() => expect(cacheDump(queryClient)).not.toContain(secret));
  });
});

describe('upstream text is rendered as text, never as HTML', () => {
  it('escapes an HTML payload in trace messages and errors', async () => {
    const payload = '<img src=x onerror=alert(1)>';
    const trace = {
      id: 'req_x',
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
      status: 'error',
      http_status: 502,
      error_code: 'all_candidates_failed',
      provider_slug: null,
      model_id: null,
      credential_id: null,
      attempts_count: 1,
      first_byte_ms: null,
      total_ms: 900,
      input_tokens: null,
      output_tokens: null,
      cost_micro: null,
      cost_confidence: null,
      requirements: { required_capabilities: ['chat'] },
      decision: {
        error_message: payload,
        plan: {
          candidates: [
            {
              position: 1,
              deployment_id: 'd1',
              label: 'p/m via c',
              provider: 'p',
              model: 'm',
              credential: 'c',
            },
          ],
          rejected: [
            {
              deployment_id: 'd2',
              label: payload,
              provider: 'p',
              model: 'm2',
              credential: 'c',
              reasons: [payload],
            },
          ],
          explain: [payload],
        },
        attempts: [
          {
            ordinal: 1,
            deployment_id: 'd1',
            credential_name: 'c',
            provider_slug: 'p',
            upstream_model: 'm',
            outcome: 'error',
            error_class: 'upstream_unavailable',
            http_status: 502,
            started_at: '2026-11-27T10:00:00Z',
            ended_at: '2026-11-27T10:00:00.900Z',
            message: payload,
            adjustments: [payload],
          },
        ],
      },
      retention_until: null,
      attempts: [],
    };
    const { container } = renderApp(
      '/traces/req_x',
      fakeGateway({ '/admin/api/traces/req_x': trace }),
    );
    expect(await screen.findByRole('heading', { level: 1, name: 'Trace' })).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getAllByText(payload, { exact: false }).length).toBeGreaterThan(2),
    );
    expect(container.querySelector('img')).toBeNull();
    expect(document.querySelector('img[src="x"]')).toBeNull();
  });
});

describe('Playground replies render a safe Markdown subset', () => {
  const project = {
    id: 'p1',
    slug: 'app',
    name: 'App',
    description: '',
    default_route: null,
    allowed_routes: null,
    may_use_reserve: false,
    enabled: true,
    created_at: '2026-11-27T00:00:00Z',
    updated_at: '2026-11-27T00:00:00Z',
  };
  const reply = (content: string) => ({
    trace_id: 'req_md',
    response: {
      object: 'chat.completion',
      choices: [{ index: 0, message: { role: 'assistant', content }, finish_reason: 'stop' }],
    },
    served_by: { route: 'auto', provider: 'groq', model: 'm', credential: 'c', attempts: 1 },
  });

  it('shows <img onerror> and <script> in a reply as text, and renders bold, code and lists', async () => {
    const content = [
      "It's currently **17°C with light rain** in Lisbon.",
      '',
      'Payloads: <img src=x onerror=alert(1)> <script>alert(1)</script>',
      '',
      '- use `get_weather`',
      '- then answer',
      '',
      '```',
      '<b>not bold</b>',
      '```',
    ].join('\n');
    const { user, container } = renderApp(
      '/playground',
      fakeGateway({
        '/admin/api/projects': { items: [project], total: 1, limit: 500, offset: 0 },
        '/admin/api/playground': () => jsonResponse(200, reply(content)),
      }),
    );
    await user.click(await screen.findByRole('button', { name: 'Send' }));
    const message = await screen.findByRole('group', { name: 'Assistant message, turn 1' });
    expect(message).toHaveTextContent("It's currently 17°C with light rain in Lisbon.");
    expect(within(message).getByText('17°C with light rain').tagName).toBe('STRONG');
    expect(message).toHaveTextContent('<img src=x onerror=alert(1)> <script>alert(1)</script>');
    expect(within(message).getByText('get_weather').tagName).toBe('CODE');
    expect(within(message).getAllByRole('listitem')).toHaveLength(2);
    expect(message.querySelector('pre code')).toHaveTextContent('<b>not bold</b>');
    expect(container.querySelector('img, script:not([src])')).toBeNull();
    expect(document.querySelector('img[src="x"]')).toBeNull();
    expect(message.querySelector('b')).toBeNull();

    // The raw view shows the reply exactly as received, still as text.
    const raw = screen.getByRole('button', { name: 'Raw text' });
    expect(raw).toHaveAttribute('aria-pressed', 'false');
    await user.click(raw);
    expect(raw).toHaveAttribute('aria-pressed', 'true');
    expect(message.querySelector('pre')!.textContent).toBe(content);
    expect(message.querySelector('strong, img')).toBeNull();
    expect(screen.getByRole('button', { name: 'Copy reply, turn 1' })).toBeInTheDocument();
    await expectNoAxeViolations();
  });
});
