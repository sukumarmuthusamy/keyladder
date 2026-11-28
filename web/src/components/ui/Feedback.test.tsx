import { screen } from '@testing-library/react';
import { Inbox } from 'lucide-react';
import { ApiError } from '@/api/client';
import { expectNoAxeViolations } from '@/test/axe';
import { renderUi } from '@/test/render';
import { Button } from './Button';
import { CodeBlock } from './CodeBlock';
import { EmptyState } from './EmptyState';
import { ErrorState } from './ErrorState';
import { Kbd } from './Kbd';
import { KeyValue } from './KeyValue';
import { Panel } from './Panel';
import { LoadingBlock, Skeleton } from './Skeleton';
import { useToast } from './Toast';

describe('ErrorState', () => {
  it('shows stable code, status, copyable request id and a remedy', async () => {
    const onRetry = vi.fn();
    const { user, container } = renderUi(
      <ErrorState
        error={
          new ApiError({
            code: 'upstream_unavailable',
            message: 'All failed',
            status: 503,
            requestId: 'req_1',
          })
        }
        onRetry={onRetry}
      />,
    );
    const alert = screen.getByRole('alert');
    expect(alert).toHaveTextContent('upstream_unavailable');
    expect(alert).toHaveTextContent('503');
    expect(alert).toHaveTextContent('req_1');
    expect(alert).toHaveTextContent(/check its logs/i);
    expect(screen.getByRole('button', { name: 'Copy request id' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Retry' }));
    expect(onRetry).toHaveBeenCalled();
    await expectNoAxeViolations(container);
  });

  it('handles network errors and non-API errors', () => {
    renderUi(
      <>
        <ErrorState
          error={new ApiError({ code: 'network_error', message: 'down', status: 0 })}
          live={false}
        />
        <ErrorState error={new Error('boom')} live={false} />
      </>,
    );
    expect(screen.getByText(/gateway is running/i)).toBeInTheDocument();
    expect(screen.getByText('client_error')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });
});

describe('EmptyState, Panel, KeyValue, Kbd, Skeleton', () => {
  it('render semantic structure', async () => {
    const { container } = renderUi(
      <main>
        <Panel title="Credential" description="d" actions={<Button size="sm">Edit</Button>}>
          <KeyValue
            items={[
              {
                label: 'Id',
                value: 'cred_1',
                mono: true,
                copyValue: 'cred_1',
                copyWhat: 'credential id',
              },
            ]}
          />
        </Panel>
        <EmptyState
          icon={<Inbox />}
          title="No credentials"
          description="Add one"
          action={<Button variant="primary">Add credential</Button>}
        />
        <Kbd>Esc</Kbd>
        <Skeleton lines={3} />
        <LoadingBlock label="Loading providers" />
      </main>,
    );
    expect(screen.getByRole('region', { name: 'Credential' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'No credentials' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Add credential' })).toBeInTheDocument();
    expect(screen.getByRole('term')).toHaveTextContent('Id');
    expect(screen.getByRole('button', { name: 'Copy credential id' })).toBeInTheDocument();
    expect(screen.getByText('Loading providers…').closest('[role=status]')).toHaveAttribute(
      'aria-busy',
      'true',
    );
    expect(container.querySelector('kbd')).toHaveTextContent('Esc');
    await expectNoAxeViolations(container);
  });
});

describe('CodeBlock', () => {
  it('copies code and gives feedback', async () => {
    const { user, container } = renderUi(
      <CodeBlock code="echo hi" language="bash" label="example" />,
    );
    // userEvent installs a clipboard stub; spy on it.
    const writeText = vi.spyOn(navigator.clipboard, 'writeText');
    expect(screen.getByLabelText('example')).toHaveAttribute('tabindex', '0');
    await user.click(screen.getByRole('button', { name: 'Copy example' }));
    expect(writeText).toHaveBeenCalledWith('echo hi');
    expect(await screen.findByText('Copied to clipboard')).toBeInTheDocument();
    await expectNoAxeViolations(container);
  });

  it('reports copy failure', async () => {
    const { user } = renderUi(<CodeBlock code="x" />);
    vi.spyOn(navigator.clipboard, 'writeText').mockRejectedValue(new Error('denied'));
    await user.click(screen.getByRole('button', { name: 'Copy code' }));
    expect(await screen.findByText(/copy failed/i)).toBeInTheDocument();
  });
});

describe('Toast', () => {
  it('shows a notification in a labelled region', async () => {
    function H() {
      const toast = useToast();
      return (
        <Button onClick={() => toast({ title: 'Credential saved', tone: 'success' })}>Save</Button>
      );
    }
    const { user } = renderUi(<H />);
    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(await screen.findByText('Credential saved')).toBeInTheDocument();
    expect(screen.getByRole('region', { name: /notifications/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Dismiss notification' })).toBeInTheDocument();
  });
});
