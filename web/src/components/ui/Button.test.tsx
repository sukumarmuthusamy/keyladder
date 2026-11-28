import { screen } from '@testing-library/react';
import { Plus } from 'lucide-react';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { Button } from './Button';
import { IconButton } from './IconButton';

describe('Button', () => {
  it('renders variants accessibly and defaults to type=button', async () => {
    const { container } = renderUi(
      <>
        <Button variant="primary">Save</Button>
        <Button variant="destructive">Revoke</Button>
        <Button variant="ghost" disabled>
          Off
        </Button>
      </>,
    );
    expect(screen.getByRole('button', { name: 'Save' })).toHaveAttribute('type', 'button');
    expect(screen.getByRole('button', { name: 'Off' })).toBeDisabled();
    await expectNoAxeViolations(container);
  });

  it('pending blocks clicks, stays focusable and is announced', async () => {
    const onClick = vi.fn();
    const { user } = renderUi(
      <Button pending onClick={onClick}>
        Save
      </Button>,
    );
    const btn = screen.getByRole('button', { name: /save, in progress/i });
    expect(btn).toHaveAttribute('aria-busy', 'true');
    expect(btn).toHaveAttribute('aria-disabled', 'true');
    expect(btn).not.toBeDisabled();
    await user.click(btn);
    expect(onClick).not.toHaveBeenCalled();
  });

  it('shows pendingLabel when given', () => {
    renderUi(
      <Button pending pendingLabel="Saving…">
        Save
      </Button>,
    );
    expect(screen.getByRole('button', { name: 'Saving…' })).toBeInTheDocument();
  });

  it('activates with keyboard', async () => {
    const onClick = vi.fn();
    const { user } = renderUi(<Button onClick={onClick}>Go</Button>);
    await user.tab();
    expect(screen.getByRole('button', { name: 'Go' })).toHaveFocus();
    await user.keyboard('{Enter}');
    await user.keyboard(' ');
    expect(onClick).toHaveBeenCalledTimes(2);
  });
});

describe('IconButton', () => {
  it('requires and exposes an accessible name; tooltip on focus', async () => {
    const { user, container } = renderUi(<IconButton label="Add credential" icon={<Plus />} />);
    await user.tab();
    expect(screen.getByRole('button', { name: 'Add credential' })).toHaveFocus();
    expect(await screen.findByRole('tooltip')).toHaveTextContent('Add credential');
    await expectNoAxeViolations(container);
  });

  it('pending blocks activation', async () => {
    const onClick = vi.fn();
    const { user } = renderUi(
      <IconButton label="Save" icon={<Plus />} pending onClick={onClick} tooltip={false} />,
    );
    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(onClick).not.toHaveBeenCalled();
  });
});
