import { screen, waitFor, within } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { fakeGateway, jsonResponse, renderApp } from '@/test/app';

const page = <T,>(items: T[]) => ({ items, total: items.length, limit: 500, offset: 0 });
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
const PUBLISHED = { version: 1, strategy: 'priority', targets: [{ provider: 'gemini' }] };
const DRAFT = { version: 1, strategy: 'latency', targets: [{ provider: 'gemini' }] };
const route = (extra: Record<string, unknown> = {}) => ({
  id: 'r1',
  name: 'coder',
  description: '',
  enabled: true,
  current_version: {
    id: 'v1',
    version: 1,
    config: PUBLISHED,
    comment: 'first',
    created_at: '2026-11-27T00:00:00Z',
  },
  draft: {
    config: DRAFT,
    comment: 'try latency',
    updated_at: '2026-11-28T00:00:00Z',
    base_version: 1,
    stale: false,
    validation: { ok: true, error: null },
  },
  created_at: '2026-11-27T00:00:00Z',
  updated_at: '2026-11-27T00:00:00Z',
  ...extra,
});

type Call = [string, RequestInit | undefined];
const calls = (fetchMock: { mock: { calls: unknown[][] } }, path: string, method: string) =>
  (fetchMock.mock.calls as Call[]).filter(([u, i]) => u === path && i?.method === method);
interface Sent {
  config?: { strategy?: string };
  route_config?: { strategy?: string };
  [k: string]: unknown;
}
const body = (c: Call | undefined): Sent =>
  JSON.parse((c?.[1]?.body as string | undefined) ?? 'null') as Sent;

async function openDraft(user: ReturnType<typeof renderApp>['user']) {
  await user.click(await screen.findByRole('button', { name: 'Actions for route coder' }));
  await user.click(await screen.findByRole('menuitem', { name: /edit draft/i }));
  return screen.findByRole('dialog', { name: 'Edit draft of coder' });
}

describe('Routes: drafts and publishing (ADR 0010)', () => {
  it('shows the published config next to the draft with a diff, simulates and publishes', async () => {
    const r = route();
    const { user, fetchMock } = renderApp(
      '/routes',
      fakeGateway({
        '/admin/api/routes': page([r]),
        '/admin/api/projects': page([project]),
        '/admin/api/routes/r1/draft': r,
        '/admin/api/routes/r1/publish': { ...r, draft: null },
        '/admin/api/simulate': {
          model: 'coder',
          route_config_override: true,
          plan: { candidates: [], rejected: [] },
          admission: [],
          would_try: ['gemini/flash via Primary'],
        },
      }),
    );
    expect(await screen.findByText('unpublished draft')).toBeInTheDocument();
    const drawer = await openDraft(user);
    expect(within(drawer).getByText('unpublished draft saved')).toBeInTheDocument();

    await user.click(within(drawer).getByRole('tab', { name: /published vs draft/i }));
    const diff = within(drawer).getByLabelText('Differences between published and draft');
    expect(diff.querySelector('[data-kind="del"]')).toHaveTextContent('"strategy": "priority"');
    expect(diff.querySelector('[data-kind="add"]')).toHaveTextContent('"strategy": "latency"');
    expect(within(drawer).getByLabelText('Published configuration')).toHaveTextContent('priority');

    await user.click(within(drawer).getByRole('button', { name: 'Save draft' }));
    await waitFor(() =>
      expect(calls(fetchMock, '/admin/api/routes/r1/draft', 'PUT')).toHaveLength(1),
    );
    expect(body(calls(fetchMock, '/admin/api/routes/r1/draft', 'PUT')[0]).config?.strategy).toBe(
      'latency',
    );

    await waitFor(() =>
      expect(within(drawer).getByRole('button', { name: 'Simulate draft' })).toBeEnabled(),
    );
    await user.click(within(drawer).getByRole('button', { name: 'Simulate draft' }));
    expect(await within(drawer).findByText(/gemini\/flash via Primary/)).toBeInTheDocument();
    const sim = body(calls(fetchMock, '/admin/api/simulate', 'POST')[0]);
    expect(sim).toMatchObject({ project_id: 'p1', model: 'coder' });
    expect(sim.route_config?.strategy).toBe('latency');

    await user.click(within(drawer).getByRole('button', { name: 'Publish…' }));
    const dialog = await screen.findByRole('dialog', { name: 'Publish coder?' });
    const publish = within(dialog).getByRole('button', { name: 'Publish' });
    expect(publish).toBeDisabled(); // a comment is required
    await user.type(within(dialog).getByRole('textbox', { name: /comment/i }), 'faster first');
    await user.click(publish);
    await waitFor(() =>
      expect(calls(fetchMock, '/admin/api/routes/r1/publish', 'POST')).toHaveLength(1),
    );
    expect(body(calls(fetchMock, '/admin/api/routes/r1/publish', 'POST')[0])).toEqual({
      comment: 'faster first',
    });
    await expectNoAxeViolations(document.body);
  });

  it('explains every failing synthetic check when the gateway refuses to publish', async () => {
    const r = route();
    const details = [
      {
        name: 'chat',
        description: 'plain chat',
        ok: false,
        message: 'no eligible candidate: 2x missing_capability:tools',
        eligible: [],
        deferred: [],
        reasons: {},
        notes: [],
      },
      {
        name: 'tools',
        description: 'tool calling',
        ok: false,
        message: 'no eligible candidate: 2x missing_capability:tools',
        eligible: [],
        deferred: [],
        reasons: {},
        notes: [],
      },
    ];
    const { user } = renderApp(
      '/routes',
      fakeGateway({
        '/admin/api/routes': page([r]),
        '/admin/api/projects': page([project]),
        '/admin/api/routes/r1/draft': r,
        '/admin/api/routes/r1/publish': () =>
          jsonResponse(422, {
            error: {
              code: 'publish_checks_failed',
              message: 'publish refused',
              retryable: false,
              details,
            },
          }),
      }),
    );
    const drawer = await openDraft(user);
    await user.click(within(drawer).getByRole('button', { name: 'Publish…' }));
    const dialog = await screen.findByRole('dialog', { name: 'Publish coder?' });
    await user.type(within(dialog).getByRole('textbox', { name: /comment/i }), 'x');
    await user.click(within(dialog).getByRole('button', { name: 'Publish' }));
    expect(await within(dialog).findByText(/the draft routes nothing/i)).toBeInTheDocument();
    expect(within(dialog).getByText('tool calling')).toBeInTheDocument();
    expect(within(dialog).getAllByText(/missing_capability:tools/)).toHaveLength(2);
    // nothing to waive when no check passes: the draft is simply wrong
    expect(within(dialog).queryByRole('checkbox')).not.toBeInTheDocument();
  });

  it('publishes a narrow route only after the owner waives the check it cannot pass', async () => {
    const r = route();
    const check = (name: string, description: string, ok: boolean) => ({
      name,
      description,
      ok,
      message: ok
        ? '1 eligible candidate(s); first: groq/llama'
        : 'no eligible candidate: 1x missing_capability:tools',
      eligible: [],
      deferred: [],
      reasons: {},
      notes: [],
      waived: false,
    });
    let attempt = 0;
    const { user, fetchMock } = renderApp(
      '/routes',
      fakeGateway({
        '/admin/api/routes': page([r]),
        '/admin/api/projects': page([project]),
        '/admin/api/routes/r1/draft': r,
        '/admin/api/routes/r1/publish': () => {
          attempt += 1;
          if (attempt > 1) return jsonResponse(200, { ...r, draft: null });
          return jsonResponse(422, {
            error: {
              code: 'publish_checks_failed',
              message: 'publish refused',
              retryable: false,
              details: [
                check('chat', 'plain chat', true),
                check('tools', 'tool calling', false),
                check('strict_json', 'strict JSON schema output', true),
                check('stream', 'streaming chat', true),
              ],
            },
          });
        },
      }),
    );
    const drawer = await openDraft(user);
    await user.click(within(drawer).getByRole('button', { name: 'Publish…' }));
    const dialog = await screen.findByRole('dialog', { name: 'Publish coder?' });
    await user.type(within(dialog).getByRole('textbox', { name: /comment/i }), 'text only');
    await user.click(within(dialog).getByRole('button', { name: 'Publish' }));
    expect(
      await within(dialog).findByText(/some checks found no eligible model/i),
    ).toBeInTheDocument();
    // only the failing check can be waived
    expect(within(dialog).getAllByRole('checkbox')).toHaveLength(1);
    await user.click(within(dialog).getByRole('checkbox', { name: "Don't require tool calling" }));
    await expectNoAxeViolations(document.body);
    await user.click(within(dialog).getByRole('button', { name: 'Publish' }));
    await waitFor(() =>
      expect(calls(fetchMock, '/admin/api/routes/r1/publish', 'POST')).toHaveLength(2),
    );
    expect(body(calls(fetchMock, '/admin/api/routes/r1/publish', 'POST')[1])).toEqual({
      comment: 'text only',
      waive: ['tools'],
    });
  });

  it('lists the reasoning and exact presets', async () => {
    renderApp('/routes', fakeGateway());
    expect(await screen.findByText('reasoning')).toBeInTheDocument();
    expect(screen.getByText('exact')).toBeInTheDocument();
  });
});

describe('Keys: endpoint scope and cost ceiling', () => {
  it('sends allowed_endpoints and max_cost_micro_usd on create', async () => {
    const key = {
      id: 'k1',
      public_id: 'abc123',
      name: 'embedder',
      project_id: 'p1',
      allowed_routes: null,
      allowed_models: null,
      allowed_endpoints: ['embeddings'],
      max_cost_micro_usd: 5000,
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
    const { user, fetchMock } = renderApp(
      '/projects',
      fakeGateway({
        '/admin/api/projects': page([project]),
        '/admin/api/keys': (_u: string, init: RequestInit | undefined) =>
          init?.method === 'POST'
            ? jsonResponse(201, { key, token: 'kl-abc123-SECRET' })
            : jsonResponse(200, page([])),
      }),
    );
    await user.click((await screen.findAllByRole('button', { name: 'New key' }))[0]!);
    const form = await screen.findByRole('dialog', { name: 'New virtual key' });
    await user.type(within(form).getByRole('textbox', { name: /^name/i }), 'embedder');
    await user.click(within(form).getByRole('checkbox', { name: 'All endpoints' }));
    await user.click(within(form).getByRole('checkbox', { name: /embeddings/i }));
    await user.type(within(form).getByRole('spinbutton', { name: /max cost/i }), '5000');
    await user.click(within(form).getByRole('button', { name: 'Create key' }));
    await waitFor(() => expect(calls(fetchMock, '/admin/api/keys', 'POST')).toHaveLength(1));
    expect(body(calls(fetchMock, '/admin/api/keys', 'POST')[0])).toMatchObject({
      allowed_endpoints: ['embeddings'],
      max_cost_micro_usd: 5000,
    });
  });
});
