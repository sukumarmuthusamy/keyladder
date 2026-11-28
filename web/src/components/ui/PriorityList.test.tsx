import { act, screen, within } from '@testing-library/react';
import { useState } from 'react';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { PriorityList } from './PriorityList';
import type { PriorityItem } from './PriorityList';

const initial: PriorityItem[] = [
  { id: 'a', name: 'alpha' },
  { id: 'b', name: 'bravo' },
  { id: 'c', name: 'charlie' },
];

function Harness({ onReorder }: { onReorder: (ids: string[]) => void }) {
  const [items, setItems] = useState(initial);
  return (
    <PriorityList
      label="Credential priority"
      items={items}
      onReorder={(ids) => {
        onReorder(ids);
        setItems(ids.flatMap((id) => items.filter((i) => i.id === id)));
      }}
    />
  );
}

const order = () =>
  within(screen.getByRole('list', { name: 'Credential priority' }))
    .getAllByRole('listitem')
    .map((li) => li.textContent);

describe('PriorityList', () => {
  it('renders an ordered, labelled ladder with numbers and controls', async () => {
    const { container } = renderUi(<Harness onReorder={vi.fn()} />);
    expect(order()[0]).toMatch(/^1.*alpha/);
    expect(screen.getByRole('button', { name: 'Move alpha up' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Move charlie down' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Reorder alpha, position 1' })).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it('Move buttons emit ordered ids, announce, and keep focus on the moved item', async () => {
    const onReorder = vi.fn();
    const { user } = renderUi(<Harness onReorder={onReorder} />);
    await user.click(screen.getByRole('button', { name: 'Move charlie up' }));
    expect(onReorder).toHaveBeenLastCalledWith(['a', 'c', 'b']);
    expect(screen.getByText('charlie moved to position 2 of 3.')).toHaveAttribute(
      'aria-live',
      'polite',
    );
    expect(screen.getByRole('button', { name: 'Move charlie up' })).toHaveFocus();
    await user.keyboard('{Enter}');
    expect(onReorder).toHaveBeenLastCalledWith(['c', 'a', 'b']);
    // At the top, "up" is disabled so focus moves to "down".
    expect(screen.getByRole('button', { name: 'Move charlie down' })).toHaveFocus();
    expect(screen.getByText('charlie moved to position 1 of 3.')).toBeInTheDocument();
  });

  it('keyboard drag: Space picks up, ArrowDown moves, Space drops', async () => {
    const onReorder = vi.fn();
    const { user } = renderUi(<Harness onReorder={onReorder} />);
    const handle = screen.getByRole('button', { name: 'Reorder alpha, position 1' });
    // jsdom has no layout; give rows geometry so dnd-kit's keyboard coordinates work.
    screen.getAllByRole('listitem').forEach((li, i) => {
      li.getBoundingClientRect = () => ({
        x: 0,
        y: i * 50,
        top: i * 50,
        left: 0,
        bottom: i * 50 + 50,
        right: 300,
        width: 300,
        height: 50,
        toJSON: () => ({}),
      });
    });
    handle.focus();
    await user.keyboard(' ');
    await act(async () => {
      await user.keyboard('{ArrowDown}');
    });
    await user.keyboard(' ');
    expect(onReorder).toHaveBeenLastCalledWith(['b', 'a', 'c']);
  });
});
