import { screen, waitFor } from '@testing-library/react';
import { Button } from './Button';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { OneTimeSecretReveal, useOneTimeSecret } from './OneTimeSecretReveal';

const SECRET = 'kl-abc123-thisIsTheOnlyTimeYouSeeIt';

function Harness() {
  const reveal = useOneTimeSecret();
  return (
    <>
      <Button onClick={() => reveal.show(SECRET)}>Create</Button>
      <OneTimeSecretReveal secret={reveal.secret} onClose={reveal.clear} subject="Virtual key ci" />
      <output data-testid="held">{reveal.secret === null ? 'cleared' : 'held'}</output>
    </>
  );
}

describe('OneTimeSecretReveal', () => {
  it('shows once, requires acknowledgement, copies, and wipes state on close', async () => {
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    const { user } = renderUi(<Harness />);
    const writeText = vi.spyOn(navigator.clipboard, 'writeText');
    await user.click(screen.getByRole('button', { name: 'Create' }));
    const dialog = screen.getByRole('dialog', { name: /copy your new key now/i });
    expect(dialog).toHaveTextContent(SECRET);
    await expectNoAxeViolations(document.body);

    // Cannot dismiss before acknowledging.
    await user.keyboard('{Escape}');
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    const done = screen.getByRole('button', { name: 'Done' });
    expect(done).toBeDisabled();

    await user.click(screen.getByRole('button', { name: 'Copy secret' }));
    expect(writeText).toHaveBeenCalledWith(SECRET);
    expect(await screen.findByText('Copied to clipboard')).toBeInTheDocument();

    await user.click(screen.getByRole('checkbox', { name: /stored it/i }));
    await user.click(done);
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    expect(screen.getByTestId('held')).toHaveTextContent('cleared');
    expect(document.body.textContent).not.toContain(SECRET);
    expect(setItem).not.toHaveBeenCalled();
  });

  it('a new secret needs a fresh acknowledgement', async () => {
    const { user } = renderUi(<Harness />);
    await user.click(screen.getByRole('button', { name: 'Create' }));
    expect(screen.getByRole('checkbox', { name: /stored it/i })).not.toBeChecked();
  });
});
