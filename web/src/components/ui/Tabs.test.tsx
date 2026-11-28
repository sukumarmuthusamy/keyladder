import { screen } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { Button } from './Button';
import { Tabs } from './Tabs';
import { Tooltip } from './Tooltip';

describe('Tabs', () => {
  it('arrow keys move between tabs and show the panel', async () => {
    const { user, container } = renderUi(
      <Tabs
        label="Detail"
        items={[
          { value: 'a', label: 'Overview', content: <p>First</p> },
          { value: 'b', label: 'Models', count: 5, content: <p>Second</p> },
        ]}
      />,
    );
    expect(screen.getByRole('tablist', { name: 'Detail' })).toBeInTheDocument();
    await user.tab();
    expect(screen.getByRole('tab', { name: 'Overview' })).toHaveFocus();
    await user.keyboard('{ArrowRight}');
    expect(screen.getByRole('tab', { name: /Models/ })).toHaveAttribute('aria-selected', 'true');
    expect(screen.getByRole('tabpanel')).toHaveTextContent('Second');
    await expectNoAxeViolations(container);
  });
});

describe('Tooltip', () => {
  it('appears on keyboard focus', async () => {
    const { user } = renderUi(
      <Tooltip content="More detail">
        <Button>Info</Button>
      </Tooltip>,
    );
    await user.tab();
    expect(await screen.findByRole('tooltip')).toHaveTextContent('More detail');
  });
});
