import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, RouterProvider } from 'react-router';
import { configureApiClient, resetApiClient } from '@/api/client';
import { routes } from '@/app/routes';
import { ToastProvider } from '@/components/ui/Toast';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { ThemeProvider } from '@/theme/ThemeProvider';

export type Handler = (url: string, init: RequestInit | undefined) => Response | Promise<Response>;

export function jsonResponse(status: number, body: unknown) {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: body === undefined ? {} : { 'content-type': 'application/json' },
  });
}

export const authed = {
  authenticated: true,
  needs_setup: false,
  username: 'ada',
  csrf_token: null,
  token_required: false,
};

const page = { items: [], total: 0, limit: 500, offset: 0 };
const DEFAULTS: Record<string, unknown> = {
  '/admin/api/session': authed,
  '/admin/api/providers': { catalog_available: true, catalog_error: null, items: [] },
  '/admin/api/traces': { items: [], next_cursor: null },
  '/admin/api/audit': { items: [], next_cursor: null },
  '/admin/api/usage/limits': [],
  '/admin/api/ledger/uncertain': [],
  '/admin/api/usage/summary': { group_by: null, since: null, until: null, groups: [] },
  '/admin/api/usage/latency': {
    since: '2026-11-26T00:00:00Z',
    until: '2026-11-27T00:00:00Z',
    sample_size: 0,
    truncated: false,
    overall: {
      requests: 0,
      errors: 0,
      p50_ms: null,
      p95_ms: null,
      upstream_p50_ms: null,
      upstream_p95_ms: null,
      overhead_p50_ms: null,
      overhead_p95_ms: null,
    },
    providers: [],
    models: [],
    deployments: [],
  },
  '/admin/api/settings': {
    values: {
      paid_usage_enabled: false,
      kill_switch: false,
      content_capture: false,
      content_capture_retention_hours: 24,
      trace_retention_days: 14,
      audit_retention_days: 90,
      unknown_capability_policy: 'reject',
    },
    descriptions: {},
  },
  '/admin/api/me': {
    username: 'ada',
    created_at: '2026-11-27T00:00:00Z',
    last_login_at: null,
    password_changed_at: '2026-11-27T00:00:00Z',
  },
  '/admin/api/sessions': [],
  '/admin/api/evals/scenarios': { suite: 'scenarios', available: true, items: [] },
  '/admin/api/evals/runs': { items: [], total: 0, limit: 50, offset: 0 },
  '/admin/api/health/deployments': {
    generated_at: '2026-11-27T00:00:00Z',
    items: [],
    providers: [],
    pools: [],
  },
  '/admin/api/simulate': {
    model: 'auto',
    plan: { candidates: [], rejected: [] },
    admission: [],
    would_try: [],
  },
};
for (const p of ['credentials', 'pools', 'models', 'routes', 'projects', 'keys', 'limits']) {
  DEFAULTS[`/admin/api/${p}`] = page;
}

/** Fake gateway: every admin read answers with empty data; `overrides` maps a path to a body or handler. */
export function fakeGateway(overrides: Record<string, unknown> = {}): Handler {
  return (url, init) => {
    const path = url.split('?')[0] ?? url;
    const o = overrides[path];
    if (typeof o === 'function') return (o as Handler)(url, init);
    if (o !== undefined) return jsonResponse(200, o);
    if (path in DEFAULTS) return jsonResponse(200, DEFAULTS[path]);
    return jsonResponse(404, { error: { code: 'not_found', message: `no fake for ${path}` } });
  };
}

/** Render the real route tree at `path` with a fake gateway. */
export function renderApp(path: string, handler: Handler) {
  resetApiClient();
  const fetchMock = vi.fn<typeof fetch>(async (input, init) =>
    handler(
      typeof input === 'string' ? input : input instanceof URL ? input.href : input.url,
      init,
    ),
  );
  configureApiClient({ fetch: fetchMock, onUnauthorized: vi.fn() });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter(routes, { initialEntries: [path] });
  const user = userEvent.setup();
  const utils = render(
    <ThemeProvider>
      <QueryClientProvider client={queryClient}>
        <TooltipProvider delayDuration={0}>
          <ToastProvider>
            <RouterProvider router={router} />
          </ToastProvider>
        </TooltipProvider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
  return { ...utils, user, router, fetchMock, queryClient };
}
