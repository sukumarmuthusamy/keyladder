import { screen, waitFor } from '@testing-library/react';
import { useState } from 'react';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { ApiError } from '@/api/client';
import { Button } from './Button';
import { ConfirmDialog } from './ConfirmDialog';
import { Dialog } from './Dialog';
import { Drawer } from './Drawer';

describe('Dialog', () => {
  it('is a labelled modal, traps focus and closes with Escape', async () => {
    function H() {
      const [open, setOpen] = useState(false);
      return (
        <>
          <Button onClick={() => setOpen(true)}>Open</Button>
          <Dialog
            open={open}
            onOpenChange={setOpen}
            title="Rename"
            description="Names appear in traces"
            footer={<Button>Save</Button>}
          />
        </>
      );
    }
    const { user } = renderUi(<H />);
    await user.click(screen.getByRole('button', { name: 'Open' }));
    const dialog = screen.getByRole('dialog', { name: 'Rename' });
    expect(dialog).toHaveAccessibleDescription('Names appear in traces');
    await expectNoAxeViolations(document.body);
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(screen.getByRole('button', { name: 'Open' })).toHaveFocus());
  });

  it('non-dismissible ignores Escape and hides the close button', async () => {
    const onOpenChange = vi.fn();
    const { user } = renderUi(
      <Dialog
        open
        onOpenChange={onOpenChange}
        title="Locked"
        dismissible={false}
        footer={<Button>OK</Button>}
      />,
    );
    expect(screen.queryByRole('button', { name: 'Close dialog' })).not.toBeInTheDocument();
    await user.keyboard('{Escape}');
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog', { name: 'Locked' })).toBeInTheDocument();
  });
});

describe('ConfirmDialog', () => {
  it('requires the typed phrase, shows pending, and closes on success', async () => {
    let resolve!: () => void;
    const onConfirm = vi.fn(() => new Promise<void>((r) => (resolve = r)));
    const onOpenChange = vi.fn();
    const { user } = renderUi(
      <ConfirmDialog
        open
        onOpenChange={onOpenChange}
        title="Delete groq-main?"
        description="Cannot be undone."
        consequences={['Routes stop using it']}
        confirmLabel="Delete credential"
        destructive
        confirmPhrase="groq-main"
        onConfirm={onConfirm}
      />,
    );
    const confirm = screen.getByRole('button', { name: 'Delete credential' });
    expect(confirm).toBeDisabled();
    await user.type(
      screen.getByRole('textbox', { name: /type groq-main to confirm/i }),
      'groq-mai',
    );
    expect(confirm).toBeDisabled();
    await user.type(screen.getByRole('textbox'), 'n');
    expect(confirm).toBeEnabled();
    await expectNoAxeViolations(document.body);
    await user.click(confirm);
    expect(onConfirm).toHaveBeenCalledOnce();
    expect(screen.getByRole('button', { name: /delete credential, in progress/i })).toHaveAttribute(
      'aria-busy',
      'true',
    );
    resolve();
    await waitFor(() => expect(onOpenChange).toHaveBeenCalledWith(false));
  });

  it('stays open and shows the error envelope when the action fails', async () => {
    const onOpenChange = vi.fn();
    const { user } = renderUi(
      <ConfirmDialog
        open
        onOpenChange={onOpenChange}
        title="Revoke?"
        description="x"
        confirmLabel="Revoke"
        onConfirm={() =>
          Promise.reject(
            new ApiError({
              code: 'key_in_use',
              message: 'In use',
              status: 409,
              requestId: 'req_9',
            }),
          )
        }
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Revoke' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('key_in_use');
    expect(screen.getByText('req_9')).toBeInTheDocument();
    expect(onOpenChange).not.toHaveBeenCalledWith(false);
  });
});

describe('Drawer', () => {
  it('opens as a labelled dialog with a close button', async () => {
    const onOpenChange = vi.fn();
    const { user } = renderUi(
      <Drawer open onOpenChange={onOpenChange} title="Trace" description="Detail">
        <p>Body</p>
      </Drawer>,
    );
    expect(screen.getByRole('dialog', { name: 'Trace' })).toHaveTextContent('Body');
    await expectNoAxeViolations(document.body);
    await user.click(screen.getByRole('button', { name: 'Close panel' }));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});
