/**
 * The dashboard's request token (F14). The backend returns it once, from login or setup, and requires
 * it as `X-CSRF-Token` on every /admin/api request.
 *
 * Where it lives: module memory (fast path) and **sessionStorage** (`keyladder.csrf`), so a page reload in
 * the same tab keeps working. sessionStorage is tab-scoped and cleared when the tab closes. The token is
 * not a bearer credential: it is useless without the HttpOnly session cookie, and the cookie is useless
 * without it (that is the F14 fix). Provider secrets and virtual keys are never stored anywhere.
 *
 * This is the only module allowed to touch sessionStorage (enforced by ESLint).
 */
const KEY = 'keyladder.csrf';
let memory: string | null | undefined;

function storage(): Storage | null {
  try {
    // eslint-disable-next-line no-restricted-properties -- sanctioned: tab-scoped request token (see module doc)
    return window.sessionStorage;
  } catch {
    return null;
  }
}

export function getCsrfToken(): string | null {
  if (memory === undefined) {
    try {
      memory = storage()?.getItem(KEY) ?? null;
    } catch {
      memory = null;
    }
  }
  return memory;
}

export function setCsrfToken(token: string | null | undefined): void {
  memory = token ?? null;
  try {
    const s = storage();
    if (!s) return;
    if (memory) s.setItem(KEY, memory);
    else s.removeItem(KEY);
  } catch {
    /* storage blocked: memory only (a reload will require signing in again) */
  }
}

/** Test helper. */
export function resetCsrfMemory(): void {
  memory = undefined;
}
