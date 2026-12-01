import { screen, within } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { fakeGateway, renderApp } from '@/test/app';

const LONG = 'nvidia/minimaxai/minimax-m3.1-flash';

const trace = (id: string, extra: Record<string, unknown> = {}) => ({
  id,
  client_request_id: null,
  created_at: '2026-11-30T19:55:00Z',
  finished_at: '2026-11-30T19:55:01Z',
  project_id: null,
  key_id: null,
  endpoint: '/v1/chat/completions',
  requested_model: LONG,
  route_name: null,
  route_version: null,
  strategy: null,
  stream: false,
  status: 'success',
  http_status: 200,
  error_code: null,
  provider_slug: 'nvidia',
  model_id: 'm1',
  credential_id: 'c1',
  attempts_count: 1,
  first_byte_ms: null,
  total_ms: 861,
  input_tokens: 483,
  output_tokens: 14,
  cost_micro: 0,
  cost_confidence: 'observed',
  ...extra,
});

describe('Traces list', () => {
  it('keeps time, tokens, cost and duration on one line and truncates long ids with a full-text title', async () => {
    const { container } = renderApp(
      '/traces',
      fakeGateway({
        '/admin/api/traces': {
          items: [
            trace('req_1'),
            trace('req_2', {
              requested_model: 'free-ladder',
              route_name: 'free-ladder',
              strategy: 'priority',
              attempts_count: 2,
            }),
          ],
          next_cursor: null,
        },
        '/admin/api/models': {
          items: [{ id: 'm1', provider_slug: 'nvidia', model_id: 'minimaxai/minimax-m3.1-flash' }],
          total: 1,
          limit: 500,
          offset: 0,
        },
        '/admin/api/credentials': {
          items: [{ id: 'c1', provider_slug: 'nvidia', name: 'personal' }],
          total: 1,
          limit: 500,
          offset: 0,
        },
      }),
    );
    const table = await screen.findByRole('table', { name: 'Requests' });
    const row = within(table).getByRole('row', { name: /trace req_1/ });
    const cells = within(row).getAllByRole('cell');
    const [status, requested, served, , tokens, cost, total] = cells;
    expect(status).toHaveTextContent('Success');

    // Time (the row header link), tokens and total never wrap.
    const time = within(row).getByRole('link', { name: /trace req_1/ });
    expect(time.className).toMatch(/nowrap/);
    expect(within(tokens!).getByText('483 / 14').className).toMatch(/nowrap/);
    // Token counts give way first in a narrow table (they are on the trace page too).
    expect(tokens!.className).toMatch(/narrowHidden/);
    expect(within(total!).getByText('861 ms').className).toMatch(/nowrap/);

    // The cost and its confidence chip share one inline, non-wrapping container.
    const chip = within(cost!).getByText('observed');
    const costBox = chip.closest('.cost')!;
    expect(costBox.parentElement).toBe(cost);
    expect(costBox).toHaveTextContent('$0');
    expect(costBox).toHaveTextContent('observed');

    // Long ids truncate with an ellipsis (CSS) and keep the full text in a title tooltip.
    const req = within(requested!).getByText(LONG);
    expect(req.tagName).toBe('CODE');
    expect(req).toHaveAttribute('title', LONG);
    expect(req.parentElement!.className).toMatch(/idCell/);
    const model = within(served!).getByText('minimaxai/minimax-m3.1-flash');
    expect(model).toHaveAttribute('title', LONG);
    expect(within(served!).getByText('nvidia · personal')).toHaveAttribute(
      'title',
      'nvidia · personal',
    );

    // A routed request keeps its route line, also titled.
    const routed = within(table).getByRole('row', { name: /trace req_2/ });
    expect(within(routed).getByText('route free-ladder · priority')).toHaveAttribute(
      'title',
      'route free-ladder · priority',
    );
    expect(within(routed).getByText('2 · fallback')).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });
});
