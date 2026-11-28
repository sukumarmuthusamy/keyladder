import { render, screen } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { Badge } from './Badge';
import { STATUS_META, StatusPill } from './StatusPill';
import type { Status } from './StatusPill';

const all = Object.keys(STATUS_META) as Status[];

describe('StatusPill', () => {
  it('every status has a text label (never color alone) and an icon', async () => {
    const { container } = render(
      <div>
        {all.map((s) => (
          <StatusPill key={s} status={s} />
        ))}
      </div>,
    );
    for (const s of all) expect(screen.getByText(STATUS_META[s].label)).toBeInTheDocument();
    expect(container.querySelectorAll('svg')).toHaveLength(all.length);
    await expectNoAxeViolations(container);
  });

  it('labels are unique within each vocabulary', () => {
    const labels = all.map((s) => STATUS_META[s].label);
    expect(new Set(labels).size).toBe(labels.length);
  });

  it('supports context and detail', () => {
    render(<StatusPill status="cooldown" context="Health" detail="until 14:05" />);
    expect(screen.getByText(/Cooldown/).closest('span[title]')).toHaveTextContent(
      'Health: Cooldown · until 14:05',
    );
  });

  it('Badge renders tone and dashed variants', () => {
    render(
      <Badge tone="danger" dashed>
        x
      </Badge>,
    );
    expect(screen.getByText('x').parentElement?.className).toMatch(/danger/);
  });
});
