import {
  ApiError,
  apiRequest,
  configureApiClient,
  parseErrorBody,
  resetApiClient,
  setCsrfToken,
} from './client';
import { resetCsrfMemory } from './csrfStore';
import { getSession, login, logout } from './endpoints';

function json(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', ...headers },
  });
}

describe('apiRequest', () => {
  let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>;
  beforeEach(() => {
    sessionStorage.clear();
    localStorage.clear();
    resetApiClient();
    resetCsrfMemory();
    fetchMock = vi.fn<typeof fetch>();
    configureApiClient({ fetch: fetchMock, onUnauthorized: vi.fn() });
  });

  it('sends same-origin credentials and parses JSON', async () => {
    fetchMock.mockResolvedValue(json(200, { ok: true }));
    await expect(
      apiRequest('/admin/api/x', { query: { a: 1, b: ['x', 'y'], c: undefined } }),
    ).resolves.toEqual({ ok: true });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/admin/api/x?a=1&b=x&b=y');
    expect(init?.credentials).toBe('same-origin');
    expect(new Headers(init?.headers).has('X-CSRF-Token')).toBe(false);
  });

  it('F14: stores the token from login and sends it on every request, reads included', async () => {
    fetchMock.mockResolvedValueOnce(
      json(200, {
        authenticated: true,
        needs_setup: false,
        csrf_token: 'tok-1',
        token_required: false,
      }),
    );
    await login({ username: 'u', password: 'p' });
    expect(sessionStorage.getItem('keyladder.csrf')).toBe('tok-1');
    expect(localStorage.length).toBe(0);
    fetchMock.mockResolvedValueOnce(json(200, { items: [] }));
    await apiRequest('/admin/api/credentials');
    const get = fetchMock.mock.calls[1]![1]!;
    expect(new Headers(get.headers).get('X-CSRF-Token')).toBe('tok-1');
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    await apiRequest('/admin/api/x', { method: 'POST', body: { a: 1 } });
    const post = fetchMock.mock.calls[2]![1]!;
    expect(new Headers(post.headers).get('X-CSRF-Token')).toBe('tok-1');
    expect(new Headers(post.headers).get('Content-Type')).toBe('application/json');
  });

  it('drops a token the session no longer accepts', async () => {
    setCsrfToken('stale');
    fetchMock.mockResolvedValueOnce(
      json(200, {
        authenticated: false,
        needs_setup: false,
        csrf_token: null,
        token_required: true,
      }),
    );
    const s = await getSession();
    expect(s.token_required).toBe(true);
    expect(sessionStorage.getItem('keyladder.csrf')).toBeNull();
  });

  it('403 csrf_failed clears the token and asks for login', async () => {
    const onUnauthorized = vi.fn();
    configureApiClient({ onUnauthorized });
    setCsrfToken('t');
    fetchMock.mockResolvedValueOnce(
      json(403, { error: { code: 'csrf_failed', message: 'bad token' } }),
    );
    await expect(apiRequest('/admin/api/x', { method: 'POST' })).rejects.toMatchObject({
      code: 'csrf_failed',
    });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    expect(sessionStorage.getItem('keyladder.csrf')).toBeNull();
  });

  it('exposes field errors from the validation envelope', async () => {
    fetchMock.mockResolvedValueOnce(
      json(400, {
        error: {
          code: 'invalid_request',
          message: 'name: Field required',
          param: 'name',
          request_id: 'req_v',
          details: [
            { loc: 'name', msg: 'Field required' },
            { loc: 'secret', msg: 'Field required' },
          ],
        },
      }),
    );
    const err = (await apiRequest('/admin/api/credentials', { method: 'POST', body: {} }).catch(
      (e: unknown) => e,
    )) as ApiError;
    expect(err.param).toBe('name');
    expect(err.fieldErrors).toEqual({ name: 'Field required', secret: 'Field required' });
  });

  it('uses a pluggable CSRF token source', async () => {
    configureApiClient({ csrfTokenSource: async () => 'from-source' });
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    await apiRequest('/admin/api/thing', { method: 'DELETE' });
    expect(new Headers(fetchMock.mock.calls[0]![1]!.headers).get('X-CSRF-Token')).toBe(
      'from-source',
    );
  });

  it('parses the error envelope into ApiError', async () => {
    fetchMock.mockResolvedValue(
      json(409, {
        error: {
          code: 'priority_conflict',
          message: 'Taken',
          request_id: 'req_1',
          retryable: false,
        },
      }),
    );
    const err = await apiRequest('/admin/api/x').catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({
      code: 'priority_conflict',
      message: 'Taken',
      requestId: 'req_1',
      retryable: false,
      status: 409,
    });
  });

  it('falls back to X-Request-Id and status-derived retryability', async () => {
    fetchMock.mockResolvedValue(json(503, { detail: 'down' }, { 'x-request-id': 'req_h' }));
    const err = (await apiRequest('/admin/api/x').catch((e: unknown) => e)) as ApiError;
    expect(err).toMatchObject({
      code: 'http_503',
      message: 'down',
      requestId: 'req_h',
      retryable: true,
    });
  });

  it('calls onUnauthorized on 401 unless opted out', async () => {
    const onUnauthorized = vi.fn();
    configureApiClient({ onUnauthorized });
    fetchMock.mockImplementation(async () =>
      json(401, { error: { code: 'session_expired', message: 'x' } }),
    );
    await expect(apiRequest('/admin/api/a')).rejects.toMatchObject({ code: 'session_expired' });
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
    await expect(apiRequest('/admin/api/a', { redirectOn401: false })).rejects.toBeInstanceOf(
      ApiError,
    );
    expect(onUnauthorized).toHaveBeenCalledTimes(1);
  });

  it('maps network failures, timeouts and cancellation', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await expect(apiRequest('/admin/api/a')).rejects.toMatchObject({
      code: 'network_error',
      retryable: true,
      status: 0,
    });

    fetchMock.mockImplementation(
      (_u, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () =>
            reject(new DOMException('aborted', 'AbortError')),
          );
        }),
    );
    await expect(apiRequest('/admin/api/a', { timeoutMs: 10 })).rejects.toMatchObject({
      code: 'timeout',
    });

    const ctrl = new AbortController();
    const p = apiRequest('/admin/api/a', { signal: ctrl.signal, timeoutMs: 0 });
    ctrl.abort();
    await expect(p).rejects.toMatchObject({ code: 'aborted', isAbort: true });
  });

  it('logout clears the stored request token even on failure', async () => {
    setCsrfToken('t');
    fetchMock.mockResolvedValueOnce(json(500, {}));
    await expect(logout()).rejects.toBeInstanceOf(ApiError);
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));
    await apiRequest('/admin/api/a', { method: 'POST' });
    expect(new Headers(fetchMock.mock.calls[1]![1]!.headers).has('X-CSRF-Token')).toBe(false);
  });

  it('never touches browser storage', async () => {
    const spy = vi.spyOn(Storage.prototype, 'setItem');
    fetchMock.mockResolvedValue(
      json(200, { authenticated: true, setup_required: false, csrf_token: 'secret' }),
    );
    await getSession();
    expect(spy).not.toHaveBeenCalled();
  });
});

describe('parseErrorBody', () => {
  it('handles OpenAI-style and validation bodies', () => {
    expect(
      parseErrorBody(429, { error: { type: 'rate_limited', message: 'slow down' } }),
    ).toMatchObject({
      code: 'rate_limited',
      retryable: true,
    });
    expect(parseErrorBody(422, { detail: [{ loc: ['body', 'x'] }] })).toMatchObject({
      code: 'validation_error',
      retryable: false,
    });
  });
});
