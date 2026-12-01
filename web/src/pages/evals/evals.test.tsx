import { screen, waitFor, within } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { fakeGateway, jsonResponse, renderApp } from '@/test/app';

const scenario = (id: string, category: string, slow = false) => ({
  id,
  category,
  slow,
  title: `Title ${id}`,
  description: '',
  digest: 'd',
  max_concurrency: 1,
  requests: 2,
  tags: [],
  version: 1,
});
const scenarios = {
  suite: 'scenarios',
  available: true,
  items: [
    scenario('policy.a', 'policy'),
    scenario('policy.b', 'policy'),
    scenario('reliability.slow', 'reliability', true),
  ],
};
const summary = (status: string, extra: Record<string, unknown> = {}) => ({
  id: 'run1',
  status,
  created_at: '2026-11-27T10:00:00Z',
  finished_at: status === 'passed' ? '2026-11-27T10:00:05Z' : null,
  label: 'nightly',
  config_hash: 'abcd',
  scenario_ids: ['policy'],
  include_slow: false,
  check_reproducibility: false,
  compare_policy: null,
  progress: {
    done: 1,
    total: 2,
    passes: 1,
    results: [{ id: 'policy.a', version: 1, verdict: 'pass', failed_checks: 0 }],
  },
  verdict: status === 'passed' ? 'pass' : null,
  scenarios: status === 'passed' ? { pass: 2, fail: 0, error: 0, skipped: 0 } : null,
  checks: status === 'passed' ? { total: 6, failed: 0 } : null,
  error: null,
  ...extra,
});

describe('Eval Lab', () => {
  it('shows the synthetic notice, groups scenarios and starts a run', async () => {
    let posted: unknown = null;
    const { user, router, container } = renderApp(
      '/evals',
      fakeGateway({
        '/admin/api/evals/scenarios': scenarios,
        '/admin/api/evals/runs': (_u: string, init: RequestInit | undefined) => {
          if (init?.method === 'POST') {
            posted = JSON.parse(init.body as string);
            return jsonResponse(202, summary('queued'));
          }
          return jsonResponse(200, { items: [], total: 0, limit: 50, offset: 0 });
        },
        '/admin/api/evals/runs/run1': summary('queued', { gates: null, report: null }),
      }),
    );
    expect(await screen.findByRole('note', { name: /synthetic/i })).toHaveTextContent(
      'Synthetic: scripted mock upstreams, not real providers.',
    );
    const policy = await screen.findByRole('checkbox', { name: 'policy (2)' });
    expect(screen.getByRole('checkbox', { name: /Title reliability.slow/ })).toBeDisabled();
    await user.click(policy);
    expect(screen.getByText(/2 scenarios selected/)).toBeInTheDocument();
    await expectNoAxeViolations(container);
    await user.click(screen.getByRole('button', { name: 'Start run' }));
    await waitFor(() => expect(router.state.location.pathname).toBe('/evals/runs/run1'));
    expect(posted).toEqual({
      scenario_ids: ['policy'],
      include_slow: false,
      check_reproducibility: false,
      label: '',
    });
  });

  it('explains a 409 when another run is active', async () => {
    const { user } = renderApp(
      '/evals',
      fakeGateway({
        '/admin/api/evals/scenarios': scenarios,
        '/admin/api/evals/runs': (_u: string, init: RequestInit | undefined) =>
          init?.method === 'POST'
            ? jsonResponse(409, {
                error: { code: 'conflict', message: 'an evaluation run is already active' },
              })
            : jsonResponse(200, { items: [], total: 0, limit: 50, offset: 0 }),
      }),
    );
    await user.click(await screen.findByRole('button', { name: 'All fast' }));
    await user.click(screen.getByRole('button', { name: 'Start run' }));
    expect(await screen.findByText('Another run is already active')).toBeInTheDocument();
  });

  it('run detail: gate cards never show not_measured as a number; checks expand; reports download as files', async () => {
    const report = {
      notice: 'Synthetic run — routing engine only.',
      gates: [
        {
          key: 'eligibility_accuracy',
          status: 'pass',
          value: 100,
          unit: '%',
          passed: 6,
          total: 6,
          definition: 'Eligible picks',
        },
        {
          key: 'evaluation_reproducibility',
          status: 'not_measured',
          value: 0,
          unit: '%',
          reason: 'run without --check-reproducibility',
        },
        {
          key: 'secret_leaks',
          status: 'fail',
          value: 1,
          unit: 'violations',
          failing: ['policy.b:no-leak'],
        },
        {
          key: 'added_overhead_p50_p95',
          status: 'recorded',
          value: { measured: true, p50_ms: 1.5, p95_ms: 4.2 },
        },
      ],
      scenarios: [
        {
          id: 'policy.b',
          title: 'Policy B',
          category: 'policy',
          verdict: 'fail',
          checks_total: 2,
          checks_failed: 1,
          checks: [
            { id: 'r1.route', passed: true, expected: 'auto', actual: 'auto', reason: null },
            {
              id: 'no-leak',
              passed: false,
              expected: 'no secret',
              actual: '<b>leaked</b>',
              reason: 'found key in body',
            },
          ],
        },
      ],
    };
    const createObjectURL = vi.fn(() => 'blob:fake');
    Object.assign(URL, { createObjectURL, revokeObjectURL: vi.fn() });
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => undefined);
    const { user, fetchMock, container } = renderApp(
      '/evals/runs/run1',
      fakeGateway({
        '/admin/api/evals/runs/run1': summary('passed', { gates: report.gates, report }),
        '/admin/api/evals/runs/run1/report': () =>
          new Response('<html><script>alert(1)</script></html>', {
            status: 200,
            headers: {
              'content-type': 'text/html',
              'content-disposition': 'attachment; filename="keyladder-eval-run1.html"',
            },
          }),
      }),
    );
    expect(await screen.findByText('Synthetic run — routing engine only.')).toBeInTheDocument();
    const notMeasured = screen.getByRole('article', { name: 'evaluation reproducibility' });
    expect(notMeasured).toHaveTextContent('Not measured');
    expect(notMeasured).toHaveTextContent('run without --check-reproducibility');
    expect(notMeasured).not.toHaveTextContent('0%');
    expect(screen.getByRole('article', { name: 'eligibility accuracy' })).toHaveTextContent('100%');
    expect(screen.getByRole('article', { name: 'secret leaks' })).toHaveTextContent('1 violation');
    expect(screen.getByRole('article', { name: 'added overhead p50 p95' })).toHaveTextContent(
      'p50 1.5 ms',
    );
    // Failed scenario starts expanded and shows expected/actual/reason as text.
    expect(screen.getByRole('button', { name: /Policy B/ })).toHaveAttribute(
      'aria-expanded',
      'true',
    );
    expect(screen.getByText('found key in body')).toBeInTheDocument();
    expect(screen.getByText('<b>leaked</b>')).toBeInTheDocument();
    expect(container.querySelector('b')).toBeNull();
    await expectNoAxeViolations(container);

    await user.click(screen.getByRole('button', { name: 'Report .html' }));
    await waitFor(() => expect(click).toHaveBeenCalled());
    const call = fetchMock.mock.calls.find(([u]) =>
      (u as string).startsWith('/admin/api/evals/runs/run1/report'),
    )!;
    expect(call[0]).toBe('/admin/api/evals/runs/run1/report?format=html');
    expect(createObjectURL).toHaveBeenCalled();
    expect(document.querySelector('script')).toBeNull();
  });

  it('run detail: a long selection collapses to its count with a disclosure', async () => {
    const ids = Array.from({ length: 54 }, (_, i) => `policy.scenario-${i + 1}`);
    const { user, container } = renderApp(
      '/evals/runs/run1',
      fakeGateway({
        '/admin/api/evals/runs/run1': summary('passed', {
          scenario_ids: ids,
          gates: null,
          report: null,
        }),
      }),
    );
    const toggle = await screen.findByRole('button', { name: '54 scenarios' });
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('policy.scenario-1')).toBeNull();
    expect(screen.queryByRole('list', { name: 'Selected scenarios' })).toBeNull();
    await user.click(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    const list = screen.getByRole('list', { name: 'Selected scenarios' });
    expect(toggle).toHaveAttribute('aria-controls', list.id);
    expect(within(list).getAllByRole('listitem')).toHaveLength(54);
    expect(within(list).getByText('policy.scenario-54')).toBeInTheDocument();
    await expectNoAxeViolations(container);
    // Keyboard: Enter collapses it again.
    toggle.focus();
    await user.keyboard('{Enter}');
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByRole('list', { name: 'Selected scenarios' })).toBeNull();
  });

  it('run detail: a short selection is listed inline; none means all scenarios', async () => {
    renderApp(
      '/evals/runs/run1',
      fakeGateway({
        '/admin/api/evals/runs/run1': summary('passed', {
          scenario_ids: ['policy.a', 'policy.b'],
          gates: null,
          report: null,
        }),
      }),
    );
    expect(await screen.findByText('policy.a, policy.b')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /scenarios$/ })).toBeNull();
  });

  it('compares two runs', async () => {
    renderApp(
      '/evals/compare?a=r1&b=r2',
      fakeGateway({
        '/admin/api/evals/compare': {
          a: { label: 'base', verdict: 'pass' },
          b: { label: 'naive', verdict: 'fail' },
          metrics: [{ label: 'eligibility mistakes', a: 0, b: 23 }],
          verdict: 'base wins: 0 vs 23 safety mistakes',
          scenarios: [
            {
              id: 'policy.a',
              a: { verdict: 'pass' },
              b: { verdict: 'fail' },
              changed_checks: ['r1.route'],
              same_route: false,
            },
            {
              id: 'policy.b',
              a: { verdict: 'pass' },
              b: { verdict: 'pass' },
              changed_checks: [],
              same_route: true,
            },
          ],
          synthetic: true,
        },
      }),
    );
    expect(await screen.findByText('base wins: 0 vs 23 safety mistakes')).toBeInTheDocument();
    const differ = screen.getByRole('table', { name: 'Differing scenarios' });
    expect(within(differ).getAllByRole('row')).toHaveLength(2);
    expect(within(differ).getByText('route changed')).toBeInTheDocument();
  });
});
