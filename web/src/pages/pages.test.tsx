import { screen, waitFor, within } from '@testing-library/react';
import { chainFromDecision } from '@/pages/traces/chain';
import { expectNoAxeViolations } from '@/test/axe';
import { fakeGateway, jsonResponse, renderApp } from '@/test/app';

const cred = (id: string, name: string, priority: number, extra: Record<string, unknown> = {}) => ({
  id,
  provider_slug: 'groq',
  name,
  priority,
  enabled: true,
  pool_id: null,
  allowed_project_ids: null,
  paid_allowed: false,
  billing: 'unknown',
  max_concurrency: null,
  cooldown_until: null,
  health_state: 'healthy',
  last_error_class: null,
  last_validated_at: null,
  last_validation_result: null,
  last_validation_detail: null,
  last_used_at: null,
  expires_at: null,
  rotation_note: null,
  secret_version: 1,
  secret_fingerprint: 'abcdef123456',
  secret_hint: 'WXYZ',
  secret_updated_at: '2026-11-27T00:00:00Z',
  created_at: '2026-11-27T00:00:00Z',
  updated_at: '2026-11-27T00:00:00Z',
  ...extra,
});
const page = <T,>(items: T[]) => ({ items, total: items.length, limit: 500, offset: 0 });

describe('Providers & Credentials', () => {
  it('reorders the global ladder atomically with sequential priorities', async () => {
    const creds = [
      cred('a', 'alpha', 1),
      cred('b', 'bravo', 2),
      cred('c', 'charlie', 3, { health_state: 'quarantined' }),
    ];
    const { user, fetchMock } = renderApp(
      '/providers',
      fakeGateway({
        '/admin/api/credentials': page(creds),
        '/admin/api/credentials/reorder': () => jsonResponse(200, creds),
      }),
    );
    const ladder = await screen.findByRole('list', { name: 'Global credential priority' });
    expect(within(ladder).getByText('Quarantined')).toBeInTheDocument();
    await user.click(within(ladder).getByRole('button', { name: 'Move charlie up' }));
    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([u]) => u === '/admin/api/credentials/reorder')).toBe(true),
    );
    const call = fetchMock.mock.calls.find(([u]) => u === '/admin/api/credentials/reorder')!;
    expect(JSON.parse(call[1]!.body as string)).toEqual({
      items: [
        { id: 'a', priority: 1 },
        { id: 'c', priority: 2 },
        { id: 'b', priority: 3 },
      ],
    });
    expect(await screen.findByText('Priority ladder saved')).toBeInTheDocument();
  });

  it('shows the fingerprint after saving and never echoes the secret', async () => {
    const saved = cred('n', 'groq-main', 1);
    const { user, fetchMock } = renderApp(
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
    const secret = within(dialog).getByLabelText(/api key/i, { selector: 'input' });
    expect(secret).toHaveAttribute('autocomplete', 'off');
    await user.type(secret, 'gsk_super_secret_value_WXYZ');
    await user.click(within(dialog).getByRole('button', { name: 'Save credential' }));
    expect(await within(dialog).findByText('abcdef123456')).toBeInTheDocument();
    expect(dialog.textContent).not.toContain('gsk_super_secret_value');
    const post = fetchMock.mock.calls.find(
      ([u, i]) => u === '/admin/api/credentials' && i?.method === 'POST',
    )!;
    expect(JSON.parse(post[1]!.body as string)).toMatchObject({
      provider_slug: 'groq',
      name: 'groq-main',
      secret: 'gsk_super_secret_value_WXYZ',
    });
    expect(sessionStorage.length + localStorage.length).toBeLessThanOrEqual(1);
    expect(JSON.stringify(Object.entries(sessionStorage))).not.toContain('gsk_');
  });

  it('asks for a missing base-URL variable and saves it with the provider PATCH', async () => {
    const cloudflare = {
      slug: 'cloudflare',
      display_name: 'Cloudflare Workers AI',
      source: 'catalog',
      enabled: true,
      configured: true,
      adapter: 'openai_compat',
      base_url: 'https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1',
      docs_url: null,
      is_local: false,
      settings: { note: 'keep me' },
      credential_count: 1,
      updated_at: null,
      anomaly: null,
      effective_base_url: null,
      base_url_variables: ['account_id'],
      missing_variables: ['account_id'],
    };
    const { user, fetchMock } = renderApp(
      '/providers',
      fakeGateway({
        '/admin/api/providers': {
          catalog_available: true,
          catalog_error: null,
          items: [cloudflare],
        },
        '/admin/api/providers/cloudflare': () =>
          jsonResponse(200, { ...cloudflare, missing_variables: [] }),
      }),
    );
    expect(await screen.findByText('not configured: set account_id')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Configure Cloudflare Workers AI' }));
    const dialog = await screen.findByRole('dialog', { name: 'Configure Cloudflare Workers AI' });
    await user.type(within(dialog).getByRole('textbox', { name: /account_id/ }), 'abc123');
    await user.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(
          ([u, i]) => u === '/admin/api/providers/cloudflare' && i?.method === 'PATCH',
        ),
      ).toBe(true),
    );
    const patch = fetchMock.mock.calls.find(
      ([u, i]) => u === '/admin/api/providers/cloudflare' && i?.method === 'PATCH',
    )!;
    expect(JSON.parse(patch[1]!.body as string)).toEqual({
      settings: { note: 'keep me', account_id: 'abc123' },
    });
  });

  it('asks for explicit consent before testing a credential', async () => {
    const { user } = renderApp(
      '/providers',
      fakeGateway({ '/admin/api/credentials': page([cred('a', 'alpha', 1)]) }),
    );
    await user.click(await screen.findByRole('button', { name: 'Actions for alpha' }));
    await user.click(await screen.findByRole('menuitem', { name: /test/i }));
    const dialog = await screen.findByRole('dialog', { name: 'Test alpha' });
    expect(dialog).toHaveTextContent(/This sends a request to/);
    await expectNoAxeViolations(document.body);
  });
});

describe('Projects & Keys', () => {
  it('reveals a new key once with snippets and never stores it', async () => {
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
    const token = 'kl-abc123-THE-ONE-TIME-SECRET';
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
    const { user } = renderApp(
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
    expect(reveal).toHaveTextContent('/v1');
    expect(reveal.textContent?.split(token).length).toBe(2); // shown exactly once (snippets use an env var)
    await user.click(within(reveal).getByRole('checkbox', { name: /stored it/i }));
    await user.click(within(reveal).getByRole('button', { name: 'Done' }));
    await waitFor(() => expect(document.body.textContent).not.toContain(token));
    expect(
      JSON.stringify([...Object.entries(localStorage), ...Object.entries(sessionStorage)]),
    ).not.toContain(token);
  });
});

describe('Simulator', () => {
  it('labels the dry run and shows rejected candidates with reason text', async () => {
    const result = {
      model: 'auto',
      plan: {
        resolution: 'alias',
        route: 'auto',
        strategy: 'priority',
        max_attempts: 3,
        candidates: [
          {
            position: 1,
            deployment_id: 'd1',
            label: 'groq/llama via alpha',
            provider: 'groq',
            model: 'llama',
            credential: 'alpha',
          },
        ],
        rejected: [
          {
            deployment_id: 'd2',
            label: 'groq/llama via bravo',
            provider: 'groq',
            model: 'llama',
            credential: 'bravo',
            reasons: ['cooldown', 'missing_capability:tools'],
          },
        ],
      },
      admission: [
        {
          position: 1,
          deployment_id: 'd1',
          label: 'groq/llama via alpha',
          admitted: true,
          uses_reserve: false,
          limits: [],
        },
      ],
      would_try: ['groq/llama via alpha'],
    };
    const project = {
      id: 'p1',
      slug: 'x',
      name: 'X',
      description: '',
      default_route: null,
      allowed_routes: null,
      may_use_reserve: false,
      enabled: true,
      created_at: '',
      updated_at: '',
    };
    const { user, container } = renderApp(
      '/simulator',
      fakeGateway({ '/admin/api/projects': page([project]), '/admin/api/simulate': result }),
    );
    expect(await screen.findByText('Dry run: no upstream call is made')).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Simulate' })).toBeEnabled());
    await user.click(screen.getByRole('button', { name: 'Simulate' }));
    expect(await screen.findByText('Model does not support tools')).toBeInTheDocument();
    expect(screen.getByText(/In cooldown/)).toBeInTheDocument();
    expect(screen.getByRole('list', { name: 'Candidates in try order' })).toHaveTextContent(
      'alpha',
    );
    await expectNoAxeViolations(container);
  });
});

describe('Limits', () => {
  it('validates reserve ≤ cap before calling the API', async () => {
    const { user, fetchMock } = renderApp('/limits', fakeGateway());
    await user.click(await screen.findByRole('button', { name: 'New limit' }));
    const d = await screen.findByRole('dialog', { name: 'New limit' });
    await user.type(within(d).getByRole('textbox', { name: /^name/i }), 'daily');
    await user.type(within(d).getByRole('spinbutton', { name: /^cap/i }), '20');
    const reserve = within(d).getByRole('spinbutton', { name: /protected reserve/i });
    await user.clear(reserve);
    await user.type(reserve, '25');
    await user.click(within(d).getByRole('button', { name: 'Create limit' }));
    expect(await within(d).findByText('Reserve cannot exceed the cap.')).toBeInTheDocument();
    expect(
      fetchMock.mock.calls.some(([u, i]) => u === '/admin/api/limits' && i?.method === 'POST'),
    ).toBe(false);
  });

  it('gives every limit card the same header: switch and menu beside the title, never below', async () => {
    const limit = (id: string, name: string, extra: Record<string, unknown> = {}) => ({
      id,
      name,
      description: null,
      scope_type: 'gateway',
      scope_id: null,
      metric: 'requests',
      window_kind: 'day',
      window_seconds: null,
      timezone: 'America/Los_Angeles',
      reset_offset_minutes: 0,
      cap: 200,
      reserve: 20,
      enabled: true,
      source: 'user',
      created_at: '2026-11-27T00:00:00Z',
      updated_at: '2026-11-27T00:00:00Z',
      ...extra,
    });
    const items = [
      limit('l1', 'groq-per-day'),
      limit('l2', 'gemini-account-a-per-day-with-a-much-longer-name', {
        window_kind: 'rolling',
        window_seconds: 60,
      }),
    ];
    const { container } = renderApp(
      '/limits',
      fakeGateway({ '/admin/api/limits': { items, total: 2, limit: 500, offset: 0 } }),
    );
    for (const x of items) {
      const heading = await screen.findByRole('heading', { level: 2, name: x.name });
      const header = heading.closest('header')!;
      // Same structure on every card: the actions live in the header row, pinned beside the title.
      expect(header.className).toMatch(/pinned/);
      expect(within(header).getByRole('switch', { name: `${x.name} enabled` })).toBeInTheDocument();
      expect(
        within(header).getByRole('button', { name: `Actions for ${x.name}` }),
      ).toBeInTheDocument();
      expect(header.closest('section')!.className).toMatch(/card/);
    }
    await expectNoAxeViolations(container);
  });
});

describe('Overview', () => {
  it('reflects real onboarding state and lists attention items', async () => {
    renderApp(
      '/',
      fakeGateway({
        '/admin/api/credentials': page([cred('a', 'alpha', 1, { health_state: 'quarantined' })]),
        '/admin/api/usage/limits': [
          {
            limit_id: 'l1',
            name: 'daily',
            scope_type: 'gateway',
            scope_id: null,
            metric: 'requests',
            window_kind: 'day',
            cap: 20,
            reserve: 5,
            used: { settled: 16, reserved: 0, uncertain: 0, effective: 16 },
            remaining_normal: 0,
            remaining_including_reserve: 4,
            window_start: null,
            window_end: null,
            next_reset: '2026-11-28T00:00:00Z',
            state: 'reserve_only',
          },
        ],
      }),
    );
    expect(await screen.findByText(/1 of 6 steps done/)).toBeInTheDocument();
    expect(await screen.findByText(/is inside its protected reserve/)).toBeInTheDocument();
    expect(screen.getAllByText('Quarantined').length).toBeGreaterThan(0);
  });
});

describe('trace chain', () => {
  it('merges plan, attempts, admission denials and skips in order', () => {
    const steps = chainFromDecision({
      plan: {
        candidates: [
          {
            position: 1,
            deployment_id: 'd1',
            label: '',
            provider: 'p',
            model: 'm',
            credential: 'one',
          },
          {
            position: 2,
            deployment_id: 'd2',
            label: '',
            provider: 'p',
            model: 'm',
            credential: 'two',
          },
          {
            position: 3,
            deployment_id: 'd3',
            label: '',
            provider: 'p',
            model: 'm',
            credential: 'three',
          },
          {
            position: 4,
            deployment_id: 'd4',
            label: '',
            provider: 'p',
            model: 'm',
            credential: 'four',
          },
        ],
      },
      attempts: [
        {
          ordinal: 1,
          deployment_id: 'd1',
          outcome: 'error',
          error_class: 'rate_limited',
          http_status: 429,
          started_at: '2026-01-01T00:00:00Z',
          ended_at: '2026-01-01T00:00:00.200Z',
        },
        {
          ordinal: 2,
          deployment_id: 'd3',
          outcome: 'success',
          started_at: '2026-01-01T00:00:01Z',
          ended_at: '2026-01-01T00:00:02Z',
        },
      ],
      admission_denials: [
        { deployment_id: 'd2', limit_name: 'daily', used: 15, requested: 1, cap: 20, reserve: 5 },
      ],
    });
    expect(steps.map((s) => s.status)).toEqual(['failed', 'rejected', 'succeeded', 'skipped']);
    expect(steps[0]!.durationMs).toBe(200);
    expect(steps[1]!.reasons?.[0]?.label).toContain('daily');
  });
});
