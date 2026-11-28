import { isApiError } from '@/api/client';

export interface DescribedError {
  code: string;
  message: string;
  requestId: string | undefined;
  retryable: boolean;
  status: number;
}

/** Normalize anything thrown into the fields ErrorState displays. */
export function describeError(error: unknown): DescribedError {
  if (isApiError(error)) {
    return {
      code: error.code,
      message: error.message,
      requestId: error.requestId,
      retryable: error.retryable,
      status: error.status,
    };
  }
  if (
    error instanceof Error &&
    /dynamically imported module|Loading chunk|Importing a module script failed/i.test(
      error.message,
    )
  ) {
    return {
      code: 'asset_load_failed',
      message: 'Part of the dashboard failed to load.',
      requestId: undefined,
      retryable: true,
      status: 0,
    };
  }
  return {
    code: 'client_error',
    message: error instanceof Error ? error.message : 'Something went wrong in the dashboard.',
    requestId: undefined,
    retryable: false,
    status: 0,
  };
}

/** Human next step per stable code. Unknown codes fall back by status class. */
const REMEDIES: Record<string, string> = {
  network_error:
    'Check that the Keyladder gateway is running and reachable from this browser, then retry.',
  timeout: 'The gateway is slow to answer. Retry; if it persists, check the gateway logs.',
  invalid_response:
    'The gateway answered with something unexpected. Check that the dashboard and gateway versions match.',
  unauthenticated: 'Your session ended. Sign in again.',
  session_expired: 'Your session expired. Sign in again.',
  csrf_failed: 'The security token expired. Reload the page and try again.',
  rate_limited: 'Too many attempts. Wait a moment before retrying.',
  validation_error: 'Some fields are invalid. Fix them and submit again.',
  admission_unavailable:
    'The gateway database is unavailable, so it is failing closed. Check its storage.',
  master_key_rotated:
    'The master key was rotated while the gateway was running. Restart Keyladder to load the new key.',
  asset_load_failed: 'The dashboard was probably updated. Reload the page.',
  client_error: 'Reload the page. If it keeps happening, report it with the details below.',
};

export function remedyFor(code: string, status: number): string {
  const known = REMEDIES[code];
  if (known) return known;
  if (status >= 500)
    return 'The gateway hit an internal error. Retry, and check its logs for this request id.';
  if (status === 403) return 'This action is not allowed for the current session.';
  if (status === 404) return 'It may have been deleted or renamed. Go back and refresh the list.';
  if (status === 409) return 'Something changed in the meantime. Refresh and try again.';
  return 'Retry. If it keeps failing, check the gateway logs for this request id.';
}
