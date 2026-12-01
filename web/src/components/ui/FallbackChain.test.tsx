import { render, screen, within } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { FallbackChain } from './FallbackChain';
import { Waterfall } from './Waterfall';

describe('FallbackChain', () => {
  it('lists steps in order with status text and reason chips', async () => {
    const { container } = render(
      <FallbackChain
        label="Candidates"
        orientation="horizontal"
        steps={[
          {
            id: '1',
            label: 'gemini',
            status: 'failed',
            reasons: [{ code: 'rate_limited', label: '429 rate limited' }],
            durationMs: 212,
          },
          { id: '2', label: 'groq', status: 'rejected', reasons: [{ code: 'cooldown' }] },
          { id: '3', label: 'openrouter', status: 'succeeded' },
          { id: '4', label: 'nim', status: 'skipped' },
        ]}
      />,
    );
    const list = screen.getByRole('list', { name: 'Candidates' });
    const steps = within(list)
      .getAllByRole('listitem')
      .filter((li) => li.parentElement === list);
    expect(steps).toHaveLength(4);
    expect(steps[0]).toHaveTextContent('Failed, fell through');
    expect(steps[0]).toHaveTextContent('429 rate limited');
    expect(steps[0]).toHaveTextContent('212 ms');
    expect(steps[1]).toHaveTextContent('Rejected');
    expect(steps[1]).toHaveTextContent('cooldown');
    expect(steps[2]).toHaveTextContent('Succeeded');
    expect(steps[3]).toHaveTextContent('Not reached');
    await expectNoAxeViolations(container);
  });

  it('wraps a long horizontal chain onto more rows instead of clipping or scrolling it', async () => {
    const long = 'cloudflare/@cf/meta/llama-3.3-70b-instruct-fp8-fast';
    const { container } = render(
      <FallbackChain
        label="Candidates"
        orientation="horizontal"
        steps={Array.from({ length: 6 }, (_, i) => ({
          id: String(i),
          label: `account-${i}`,
          sublabel: long,
          status: 'skipped' as const,
          reasons: [{ code: 'limit_exhausted', label: 'limit groq-per-minute: 2+1 > 2' }],
        }))}
      />,
    );
    const list = screen.getByRole('list', { name: 'Candidates' });
    // Wrapping layout: the list itself is the chain (no fixed-width scroller around it) ...
    expect(list.className).toMatch(/horizontal/);
    expect(container.firstElementChild).toBe(list);
    expect(screen.queryByRole('group', { name: /scrollable/ })).toBeNull();
    expect(container.querySelector('[tabindex]')).toBeNull();
    // ... and every card keeps its full text (wrapped inside the card, not cut off).
    expect(screen.getAllByText(long)).toHaveLength(6);
    expect(screen.getAllByText('limit groq-per-minute: 2+1 > 2')).toHaveLength(6);
    await expectNoAxeViolations(container);
  });
});

describe('Waterfall', () => {
  it('positions bars by offset/duration and exposes text for each attempt', async () => {
    const { container } = render(
      <Waterfall
        label="Attempts"
        totalMs={1000}
        spans={[
          {
            id: 'a',
            name: 'gemini',
            label: 'gemini',
            startMs: 0,
            durationMs: 250,
            outcome: 'error',
            detail: '429',
          },
          {
            id: 'b',
            name: 'groq',
            label: 'groq',
            startMs: 250,
            durationMs: 500,
            outcome: 'success',
          },
          {
            id: 'c',
            name: 'stream',
            label: 'stream',
            startMs: 800,
            durationMs: null,
            outcome: 'running',
          },
        ]}
      />,
    );
    const items = within(screen.getByRole('list', { name: 'Attempts' })).getAllByRole('listitem');
    expect(items[0]).toHaveTextContent('gemini: Failed, started at +0 ms');
    expect(items[1]).toHaveTextContent('500 ms');
    expect(items[2]).toHaveTextContent('running');
    const bar = items[1]!.querySelector('[class*="bar"]') as HTMLElement;
    expect(bar.style.left).toBe('25%');
    expect(bar.style.width).toBe('50%');
    await expectNoAxeViolations(container);
  });
});
