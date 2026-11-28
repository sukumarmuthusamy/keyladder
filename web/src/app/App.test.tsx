import { screen, waitFor, within } from '@testing-library/react';
import { NAV } from '@/app/nav';
import { expectNoAxeViolations } from '@/test/axe';
import { authed, fakeGateway, renderApp } from '@/test/app';

const session = (body: unknown) => fakeGateway({ '/admin/api/session': body });

describe('app shell', () => {
  it('renders the shell with skip link, nav and breadcrumbs', async () => {
    const { container } = renderApp('/providers', session(authed));
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Providers & Credentials' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Skip to content' })).toHaveAttribute('href', '#main');
    expect(screen.getByRole('main')).toHaveAttribute('id', 'main');
    const nav = screen.getByRole('navigation', { name: 'Main' });
    expect(within(nav).getByRole('link', { name: 'Providers & Credentials' })).toHaveAttribute(
      'aria-current',
      'page',
    );
    const crumbs = screen.getByRole('navigation', { name: 'Breadcrumb' });
    expect(crumbs).toHaveTextContent('Configure');
    expect(within(crumbs).getByText('Providers & Credentials')).toHaveAttribute(
      'aria-current',
      'page',
    );
    expect(await screen.findByText('No credentials yet')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Account: ada' })).toBeInTheDocument();
    expect(screen.getByRole('status', { name: '' })).toBeDefined();
    await waitFor(() => expect(document.title).toBe('Providers & Credentials · Keyladder'));
    await expectNoAxeViolations(container);
  });

  it('every nav entry renders its page against an empty gateway, without a11y violations', async () => {
    for (const item of NAV.flatMap((g) => g.items)) {
      const { unmount, container } = renderApp(item.path, session(authed));
      expect(
        await screen.findByRole('heading', { level: 1, name: item.label }),
      ).toBeInTheDocument();
      await waitFor(() => expect(container.querySelector('[aria-busy="true"]')).toBeNull());
      expect(screen.queryByText(/Could not load/i)).toBeNull();
      await expectNoAxeViolations(container);
      unmount();
    }
  }, 60_000);

  it('shows a 404 inside the shell', async () => {
    renderApp('/nope', session(authed));
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Page not found' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Go to the overview' })).toBeInTheDocument();
  });

  it('redirects to login (keeping next) when unauthenticated', async () => {
    const { router } = renderApp(
      '/traces?id=1',
      session({
        authenticated: false,
        needs_setup: false,
        csrf_token: null,
        token_required: false,
      }),
    );
    expect(await screen.findByRole('heading', { level: 1, name: 'Sign in' })).toBeInTheDocument();
    expect(router.state.location.search).toBe('?next=%2Ftraces%3Fid%3D1');
  });

  it('redirects to setup on first run', async () => {
    renderApp(
      '/',
      session({ authenticated: false, needs_setup: true, csrf_token: null, token_required: false }),
    );
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Set up Keyladder' }),
    ).toBeInTheDocument();
  });

  it('shows a stable error with retry when the gateway is unreachable', async () => {
    renderApp('/', () => {
      throw new TypeError('Failed to fetch');
    });
    expect(
      await screen.findByRole('heading', { name: 'Can’t reach the gateway' }),
    ).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent('network_error');
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });

  it('serves the dev-only gallery in dev/test builds', async () => {
    renderApp('/__gallery', session(authed));
    expect(
      await screen.findByRole('heading', { level: 1, name: 'Component gallery' }),
    ).toBeInTheDocument();
  });
});
