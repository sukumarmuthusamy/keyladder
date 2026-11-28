import { render, screen } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { QuotaMeter } from './QuotaMeter';

const now = new Date('2026-11-26T10:48:00Z');

describe('QuotaMeter', () => {
  it('20/day with 5 protected: 15 usable, reserve shown distinctly', async () => {
    const { container } = render(
      <QuotaMeter
        label="Requests / day"
        used={9}
        cap={20}
        reserve={5}
        resetsAt={new Date('2026-11-27T08:00:00Z')}
        timeZone="UTC"
        now={now}
      />,
    );
    const meter = screen.getByRole('meter', { name: 'Requests / day' });
    expect(meter).toHaveAttribute('aria-valuemax', '20');
    expect(meter).toHaveAttribute('aria-valuenow', '9');
    expect(meter.getAttribute('aria-valuetext')).toBe(
      '9 of 20 requests used. 6 usable before the reserve; 5 of 5 protected reserve left. Usage is observed.',
    );
    expect(screen.getByText('6 usable left')).toBeInTheDocument();
    expect(screen.getByText('5 protected')).toBeInTheDocument();
    expect(screen.getByText('Observed')).toBeInTheDocument();
    expect(screen.getByText(/Resets in 21h 12m/)).toBeInTheDocument();
    // Segments: used 9/20, free 6/20, reserve band 5/20.
    const segs = meter.children;
    expect((segs[0] as HTMLElement).style.width).toBe('45%');
    expect((segs[1] as HTMLElement).style.width).toBe('30%');
    expect((segs[2] as HTMLElement).style.width).toBe('25%');
    await expectNoAxeViolations(container);
  });

  it('flags drawing on reserve and estimated usage', () => {
    render(<QuotaMeter label="L" used={17} cap={20} reserve={5} confidence="estimated" />);
    expect(screen.getByText('Drawing on reserve')).toBeInTheDocument();
    expect(screen.getByText('Estimated')).toBeInTheDocument();
    expect(screen.getByText('5 protected (2 drawn)')).toBeInTheDocument();
  });

  it('flags cap reached, over cap and uncertain portions', () => {
    const { rerender } = render(
      <QuotaMeter label="L" used={20} cap={20} reserve={5} confidence="uncertain" uncertain={3} />,
    );
    expect(screen.getByText('Cap reached')).toBeInTheDocument();
    expect(screen.getByText('Uncertain')).toBeInTheDocument();
    expect(screen.getByText('3 uncertain')).toBeInTheDocument();
    rerender(<QuotaMeter label="L" used={23} cap={20} />);
    expect(screen.getByText('Over cap by 3')).toBeInTheDocument();
    expect(screen.getByRole('meter')).toHaveAttribute('aria-valuenow', '20');
  });

  it('uncapped and non-resetting limits', () => {
    render(<QuotaMeter label="L" used={412} cap={null} unit="tokens" resetsAt={null} />);
    expect(screen.queryByRole('meter')).not.toBeInTheDocument();
    expect(screen.getByText(/no cap/)).toBeInTheDocument();
    expect(screen.getByText('Does not reset')).toBeInTheDocument();
  });
});
