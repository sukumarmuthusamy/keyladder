import { screen, waitFor } from '@testing-library/react';
import { expectNoAxeViolations } from '@/test/axe';
import { authed, fakeGateway, jsonResponse, renderApp } from '@/test/app';

const anon = { authenticated: false, needs_setup: false, csrf_token: null, token_required: false };
const firstRun = {
  authenticated: false,
  needs_setup: true,
  csrf_token: null,
  token_required: false,
};
const signedIn = { ...authed, csrf_token: 'csrf-new' };

describe('LoginPage', () => {
  it('validates, stores the request token from the login response, then goes to the safe next path', async () => {
    let loggedIn = false;
    const { user, router, fetchMock, container } = renderApp(
      '/login?next=%2Fusage',
      fakeGateway({
        '/admin/api/session': () => jsonResponse(200, loggedIn ? authed : anon),
        '/admin/api/login': () => {
          loggedIn = true;
          return jsonResponse(200, signedIn);
        },
      }),
    );
    const submit = await screen.findByRole('button', { name: 'Sign in' });
    await expectNoAxeViolations(container);
    await user.click(submit);
    expect(screen.getByText('Enter your username.')).toBeInTheDocument();
    expect(screen.getByRole('textbox', { name: /username/i })).toHaveFocus();

    await user.type(screen.getByRole('textbox', { name: /username/i }), 'ada');
    await user.type(
      screen.getByLabelText(/password/i, { selector: 'input' }),
      'correct horse battery',
    );
    await user.click(submit);
    await waitFor(() => expect(router.state.location.pathname).toBe('/usage'));
    const loginCall = fetchMock.mock.calls.find(([u]) => u === '/admin/api/login')!;
    expect(JSON.parse(loginCall[1]!.body as string)).toEqual({
      username: 'ada',
      password: 'correct horse battery',
    });
    // Every later admin request (reads included) carries the token from the login response.
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u]) => (u as string).startsWith('/admin/api/usage/summary')),
      ).toBe(true),
    );
    const usageCall = fetchMock.mock.calls.find(([u]) =>
      (u as string).startsWith('/admin/api/usage/summary'),
    )!;
    expect(new Headers(usageCall[1]!.headers).get('X-CSRF-Token')).toBe('csrf-new');
    expect(sessionStorage.getItem('keyladder.csrf')).toBe('csrf-new');
    expect(localStorage.getItem('keyladder.csrf')).toBeNull();
  });

  it('shows a clear message on bad credentials and clears the password', async () => {
    const { user } = renderApp(
      '/login',
      fakeGateway({
        '/admin/api/session': anon,
        '/admin/api/login': () =>
          jsonResponse(401, { error: { code: 'invalid_credentials', message: 'bad' } }),
      }),
    );
    await user.type(await screen.findByRole('textbox', { name: /username/i }), 'ada');
    const pw = screen.getByLabelText(/password/i, { selector: 'input' });
    await user.type(pw, 'wrong');
    await user.click(screen.getByRole('button', { name: 'Sign in' }));
    expect(await screen.findByText('Username or password is incorrect.')).toBeInTheDocument();
    expect(pw).toHaveValue('');
  });

  it('ignores an unsafe next parameter', async () => {
    const { router } = renderApp('/login?next=%2F%2Fevil.example', fakeGateway());
    await waitFor(() => expect(router.state.location.pathname).toBe('/'));
  });
});

describe('SetupPage', () => {
  it('prefills the token from the URL, strips it from the address bar, and guides the password', async () => {
    window.history.replaceState(null, '', '/setup?token=tok-123');
    let done = false;
    const { user, fetchMock, container, router } = renderApp(
      '/setup?token=tok-123',
      fakeGateway({
        '/admin/api/session': () => jsonResponse(200, done ? authed : firstRun),
        '/admin/api/setup': () => {
          done = true;
          return jsonResponse(201, signedIn);
        },
      }),
    );
    const token = await screen.findByLabelText(/setup token/i, { selector: 'input' });
    expect(token).toHaveValue('tok-123');
    expect(token).toHaveAttribute('autocomplete', 'off');
    expect(window.location.search).toBe('');
    await expectNoAxeViolations(container);

    // Submit empty-ish → error summary gets focus.
    await user.click(screen.getByRole('button', { name: 'Create owner account' }));
    expect(screen.getByText('3 fields need attention').closest('[tabindex="-1"]')).toHaveFocus();

    await user.type(screen.getByRole('textbox', { name: /username/i }), 'ada');
    const pw = screen.getByLabelText(/^password/i, { selector: 'input' });
    await user.type(pw, 'short');
    expect(screen.getByText('Strength: Too short')).toBeInTheDocument();
    await user.clear(pw);
    await user.type(pw, 'Ladder-rungs-9-copper');
    expect(screen.getByText('Strength: Strong')).toBeInTheDocument();
    const confirm = screen.getByLabelText(/confirm password/i, { selector: 'input' });
    await user.type(confirm, 'Ladder-rungs-9-coppeR');
    expect(screen.getByText('Passwords do not match.')).toBeInTheDocument();
    await user.clear(confirm);
    await user.type(confirm, 'Ladder-rungs-9-copper');
    await user.click(screen.getByRole('button', { name: 'Create owner account' }));
    await waitFor(() =>
      expect(fetchMock.mock.calls.some(([u]) => u === '/admin/api/setup')).toBe(true),
    );
    const call = fetchMock.mock.calls.find(([u]) => u === '/admin/api/setup')!;
    expect(JSON.parse(call[1]!.body as string)).toEqual({
      token: 'tok-123',
      username: 'ada',
      password: 'Ladder-rungs-9-copper',
    });
    // Setup signs in: straight to the onboarding overview with the new request token.
    await waitFor(() => expect(router.state.location.pathname).toBe('/'));
    expect(sessionStorage.getItem('keyladder.csrf')).toBe('csrf-new');
  });

  it('explains a rejected token', async () => {
    const { user } = renderApp('/setup', (url) =>
      url === '/admin/api/setup'
        ? jsonResponse(403, {
            error: { code: 'invalid_setup_token', message: 'Token invalid', request_id: 'req_s' },
          })
        : jsonResponse(200, firstRun),
    );
    await user.type(await screen.findByLabelText(/setup token/i, { selector: 'input' }), 'bad');
    await user.type(screen.getByRole('textbox', { name: /username/i }), 'ada');
    await user.type(
      screen.getByLabelText(/^password/i, { selector: 'input' }),
      'Ladder-rungs-9-copper',
    );
    await user.type(
      screen.getByLabelText(/confirm password/i, { selector: 'input' }),
      'Ladder-rungs-9-copper',
    );
    await user.click(screen.getByRole('button', { name: 'Create owner account' }));
    expect(await screen.findByText('The setup token was not accepted')).toBeInTheDocument();
    expect(screen.getByText('req_s')).toBeInTheDocument();
  });
});
