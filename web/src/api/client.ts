/**
 * Typed fetch wrapper for the Keyladder admin API (same origin, cookie session).
 *
 * - JSON in/out, `credentials: 'same-origin'`, never sends secrets anywhere but our origin.
 * - CSRF / request token (F14): EVERY /admin/api request carries `X-CSRF-Token` from a pluggable
 *   source. The default source is `csrfStore` (memory + tab-scoped sessionStorage), filled by the
 *   login and setup responses.
 * - Errors: every failure becomes an `ApiError` {code, message, status, requestId, retryable}.
 * - 401, or 403 `csrf_failed` → token cleared and `onUnauthorized` (default: go to /login?next=…)
 *   unless the request opts out.
 * - Cancellation via AbortSignal (TanStack Query passes one) plus an optional timeout.
 */

import { getCsrfToken, setCsrfToken as storeCsrfToken } from './csrfStore';

export const CSRF_HEADER = 'X-CSRF-Token';

/** Stable client-side codes for failures that never reached / were not understood from the server. */
export type ClientErrorCode = 'network_error' | 'timeout' | 'aborted' | 'invalid_response';

export class ApiError extends Error {
  override readonly name = 'ApiError';
  /** Stable machine code from the server envelope (or a ClientErrorCode). */
  readonly code: string;
  /** HTTP status; 0 when no response was received. */
  readonly status: number;
  /** Server request id (envelope or X-Request-Id header), for support and log correlation. */
  readonly requestId: string | undefined;
  /** Whether repeating the same request may succeed. */
  readonly retryable: boolean;
  readonly details: unknown;
  /** The request field the error is about (server `param`), e.g. "name". */
  readonly param: string | undefined;

  constructor(init: {
    code: string;
    message: string;
    status: number;
    requestId?: string | undefined;
    retryable?: boolean | undefined;
    details?: unknown;
    param?: string | undefined;
  }) {
    super(init.message);
    this.code = init.code;
    this.status = init.status;
    this.requestId = init.requestId;
    this.retryable = init.retryable ?? RETRYABLE_STATUS.has(init.status);
    this.details = init.details;
    this.param = init.param;
  }

  /** Per-field messages from a validation error (`details: [{loc, msg}]`), keyed by the last loc part. */
  get fieldErrors(): Record<string, string> {
    const out: Record<string, string> = {};
    if (Array.isArray(this.details)) {
      for (const d of this.details as unknown[]) {
        if (typeof d !== 'object' || d === null) continue;
        const { loc, msg } = d as { loc?: unknown; msg?: unknown };
        const key = Array.isArray(loc)
          ? String(loc.at(-1))
          : typeof loc === 'string'
            ? (loc.split('.').at(-1) ?? loc)
            : '';
        if (key && typeof msg === 'string' && !(key in out)) out[key] = msg;
      }
    }
    if (this.param && !(this.param in out)) out[this.param] = this.message;
    return out;
  }

  get isAbort(): boolean {
    return this.code === 'aborted';
  }
}

export function isApiError(e: unknown): e is ApiError {
  return e instanceof ApiError;
}

const RETRYABLE_STATUS = new Set([0, 408, 425, 429, 502, 503, 504]);

export type CsrfTokenSource = () => string | null | undefined | Promise<string | null | undefined>;

export interface UnauthorizedInfo {
  path: string;
  error: ApiError;
}

export interface ApiClientConfig {
  /** Prefix for every path; '' in production (same origin). */
  baseUrl: string;
  /** Where mutating requests get their CSRF token from. */
  csrfTokenSource: CsrfTokenSource;
  /** Called once per 401 response (unless the request set `redirectOn401: false`). */
  onUnauthorized: (info: UnauthorizedInfo) => void;
  /** Default per-request timeout in ms (0 = none). */
  timeoutMs: number;
  fetch: typeof fetch;
}

/** Store the request token returned by login/setup (memory + sessionStorage; see csrfStore). */
export function setCsrfToken(token: string | null | undefined): void {
  storeCsrfToken(token);
}

/** Codes meaning "the session/token is no longer valid → sign in again". */
const REAUTH_CODES = new Set([
  'authentication_required',
  'session_expired',
  'csrf_failed',
  'unauthenticated',
]);

function defaultOnUnauthorized(): void {
  const { pathname, search } = window.location;
  if (pathname === '/login' || pathname === '/setup') return;
  const next = encodeURIComponent(pathname + search);
  window.location.assign(`/login?next=${next}`);
}

const defaults: ApiClientConfig = {
  baseUrl: '',
  csrfTokenSource: getCsrfToken,
  onUnauthorized: defaultOnUnauthorized,
  timeoutMs: 30_000,
  fetch: (...args) => globalThis.fetch(...args),
};

let config: ApiClientConfig = { ...defaults };

export function configureApiClient(patch: Partial<ApiClientConfig>): void {
  config = { ...config, ...patch };
}

/** Test helper: restore defaults and clear the in-memory CSRF token. */
export function resetApiClient(): void {
  config = { ...defaults };
  storeCsrfToken(null);
}

export type QueryValue = string | number | boolean | null | undefined;

export interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  /** Serialized as JSON unless it is FormData / Blob / string. */
  body?: unknown;
  query?: Record<string, QueryValue | QueryValue[]>;
  headers?: Record<string, string>;
  signal?: AbortSignal | undefined;
  /** Overrides the client default; 0 disables. */
  timeoutMs?: number;
  /** Set false for endpoints where 401 is an expected answer (session, login, setup). */
  redirectOn401?: boolean;
}

function buildUrl(path: string, query?: RequestOptions['query']): string {
  if (!path.startsWith('/')) throw new Error(`API path must be absolute: ${path}`);
  let url = config.baseUrl + path;
  if (query) {
    const params = new URLSearchParams();
    for (const [k, v] of Object.entries(query)) {
      for (const item of Array.isArray(v) ? v : [v]) {
        if (item !== undefined && item !== null) params.append(k, String(item));
      }
    }
    const qs = params.toString();
    if (qs) url += `?${qs}`;
  }
  return url;
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function str(v: unknown): string | undefined {
  return typeof v === 'string' && v.length > 0 ? v : undefined;
}

/**
 * Parse whatever error body the server sent into an ApiError. Accepts the Keyladder envelope
 * `{error: {code, message, request_id, retryable, details}}`, OpenAI-style `{error: {type, message}}`,
 * FastAPI's `{detail}` and flat `{code, message}`.
 */
export function parseErrorBody(
  status: number,
  body: unknown,
  headerRequestId?: string | null,
): ApiError {
  const env = isRecord(body) && isRecord(body.error) ? body.error : isRecord(body) ? body : {};
  let message = str(env.message);
  let details: unknown = env.details;
  if (!message && isRecord(body) && body.detail !== undefined) {
    if (typeof body.detail === 'string') message = body.detail;
    else details = body.detail;
  }
  const param = str(env.param);
  const code =
    str(env.code) ??
    str(env.type) ??
    (status === 422 ? 'validation_error' : status === 401 ? 'unauthenticated' : `http_${status}`);
  const requestId =
    str(env.request_id) ??
    (isRecord(body) ? str(body.request_id) : undefined) ??
    headerRequestId ??
    undefined;
  return new ApiError({
    code,
    message: message ?? `Request failed with status ${status}.`,
    status,
    requestId,
    retryable: typeof env.retryable === 'boolean' ? env.retryable : undefined,
    details,
    param,
  });
}

function combineSignals(signals: (AbortSignal | undefined)[]): AbortSignal | undefined {
  const list = signals.filter((s): s is AbortSignal => Boolean(s));
  if (list.length === 0) return undefined;
  if (list.length === 1) return list[0];
  if (typeof AbortSignal.any === 'function') return AbortSignal.any(list);
  const ctrl = new AbortController();
  for (const s of list) {
    if (s.aborted) ctrl.abort(s.reason);
    else s.addEventListener('abort', () => ctrl.abort(s.reason), { once: true });
  }
  return ctrl.signal;
}

async function readBody(res: Response): Promise<unknown> {
  if (res.status === 204 || res.status === 205) return undefined;
  const text = await res.text();
  if (!text) return undefined;
  const type = res.headers.get('content-type') ?? '';
  if (type.includes('json')) {
    try {
      return JSON.parse(text) as unknown;
    } catch {
      throw new ApiError({
        code: 'invalid_response',
        message: 'The gateway sent a response that is not valid JSON.',
        status: res.status,
        requestId: res.headers.get('x-request-id') ?? undefined,
        retryable: false,
      });
    }
  }
  return text;
}

export async function apiRequest<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? (options.body === undefined ? 'GET' : 'POST');
  const headers = new Headers({ Accept: 'application/json' });
  for (const [k, v] of Object.entries(options.headers ?? {})) headers.set(k, v);

  let body: BodyInit | undefined;
  if (options.body !== undefined) {
    if (
      options.body instanceof FormData ||
      options.body instanceof Blob ||
      typeof options.body === 'string'
    ) {
      body = options.body;
    } else {
      body = JSON.stringify(options.body);
      headers.set('Content-Type', 'application/json');
    }
  }

  // F14: the request token goes on every admin request, reads included.
  const token = await config.csrfTokenSource();
  if (token) headers.set(CSRF_HEADER, token);
  if (options.signal?.aborted) {
    throw new ApiError({
      code: 'aborted',
      message: 'Request cancelled.',
      status: 0,
      retryable: false,
    });
  }

  const timeoutMs = options.timeoutMs ?? config.timeoutMs;
  const timeoutCtrl = timeoutMs > 0 ? new AbortController() : undefined;
  const timer = timeoutCtrl ? setTimeout(() => timeoutCtrl.abort(), timeoutMs) : undefined;
  const signal = combineSignals([options.signal, timeoutCtrl?.signal]);

  let res: Response;
  try {
    res = await config.fetch(buildUrl(path, options.query), {
      method,
      headers,
      body,
      signal,
      credentials: 'same-origin',
      redirect: 'error',
      cache: 'no-store',
    });
  } catch (e) {
    if (options.signal?.aborted) {
      throw new ApiError({
        code: 'aborted',
        message: 'Request cancelled.',
        status: 0,
        retryable: false,
      });
    }
    if (timeoutCtrl?.signal.aborted) {
      throw new ApiError({
        code: 'timeout',
        message: `The gateway did not answer within ${Math.round(timeoutMs / 1000)} s.`,
        status: 0,
        retryable: true,
      });
    }
    throw new ApiError({
      code: 'network_error',
      message: 'Could not reach the gateway. Check that Keyladder is running.',
      status: 0,
      retryable: true,
      details: e instanceof Error ? e.message : undefined,
    });
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }

  const data = await readBody(res);
  if (res.ok) return data as T;

  const error = parseErrorBody(res.status, data, res.headers.get('x-request-id'));
  const reauth = res.status === 401 || (res.status === 403 && REAUTH_CODES.has(error.code));
  if (reauth && options.redirectOn401 !== false) {
    storeCsrfToken(null);
    config.onUnauthorized({ path, error });
  }
  throw error;
}

/**
 * POST a JSON body and return the raw response for the caller to read as a stream (server-sent events).
 * Errors before the stream starts (non-2xx) are parsed into an ApiError exactly like apiRequest's; the
 * request token and Origin rules are the same. No timeout: the caller aborts with `signal`.
 */
export async function apiStream(
  path: string,
  body: unknown,
  signal?: AbortSignal,
): Promise<Response> {
  const headers = new Headers({
    Accept: 'text/event-stream',
    'Content-Type': 'application/json',
  });
  const token = await config.csrfTokenSource();
  if (token) headers.set(CSRF_HEADER, token);
  let res: Response;
  try {
    res = await config.fetch(buildUrl(path), {
      method: 'POST',
      headers,
      body: JSON.stringify(body),
      signal,
      credentials: 'same-origin',
      redirect: 'error',
      cache: 'no-store',
    });
  } catch (e) {
    if (signal?.aborted) {
      throw new ApiError({
        code: 'aborted',
        message: 'Request cancelled.',
        status: 0,
        retryable: false,
      });
    }
    throw new ApiError({
      code: 'network_error',
      message: 'Could not reach the gateway. Check that Keyladder is running.',
      status: 0,
      retryable: true,
      details: e instanceof Error ? e.message : undefined,
    });
  }
  if (!res.ok) {
    const data = await readBody(res).catch(() => undefined);
    const error = parseErrorBody(res.status, data, res.headers.get('x-request-id'));
    if (res.status === 401 || (res.status === 403 && REAUTH_CODES.has(error.code))) {
      storeCsrfToken(null);
      config.onUnauthorized({ path, error });
    }
    throw error;
  }
  return res;
}

/**
 * Download an attachment (e.g. an eval report) with the session's request token, as a Blob.
 * The file is handed to the browser's download machinery; its content is never inserted into the page.
 */
export async function apiDownload(
  path: string,
  query?: RequestOptions['query'],
): Promise<{ blob: Blob; filename: string | undefined }> {
  const headers = new Headers();
  const token = await config.csrfTokenSource();
  if (token) headers.set(CSRF_HEADER, token);
  let res: Response;
  try {
    res = await config.fetch(buildUrl(path, query), {
      headers,
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
    });
  } catch (e) {
    throw new ApiError({
      code: 'network_error',
      message: 'Could not reach the gateway. Check that Keyladder is running.',
      status: 0,
      retryable: true,
      details: e instanceof Error ? e.message : undefined,
    });
  }
  if (!res.ok) {
    const data = await readBody(res).catch(() => undefined);
    const error = parseErrorBody(res.status, data, res.headers.get('x-request-id'));
    if (res.status === 401 || (res.status === 403 && REAUTH_CODES.has(error.code))) {
      storeCsrfToken(null);
      config.onUnauthorized({ path, error });
    }
    throw error;
  }
  const cd = res.headers.get('content-disposition') ?? '';
  const filename = /filename="?([^";]+)"?/i.exec(cd)?.[1];
  return { blob: await res.blob(), filename };
}
