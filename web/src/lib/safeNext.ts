/**
 * Validate a post-login redirect target. Only same-origin absolute paths are allowed;
 * protocol-relative (`//evil`), backslash tricks and auth pages fall back to "/".
 */
export function safeNext(raw: string | null | undefined): string {
  if (!raw) return '/';
  if (!raw.startsWith('/') || raw.startsWith('//') || raw.startsWith('/\\')) return '/';
  // eslint-disable-next-line no-control-regex -- rejecting control characters is the point
  if (/[\u0000-\u001f]/.test(raw)) return '/';
  try {
    const url = new URL(raw, 'http://keyladder.invalid');
    if (url.origin !== 'http://keyladder.invalid') return '/';
    if (url.pathname === '/login' || url.pathname === '/setup') return '/';
    return url.pathname + url.search + url.hash;
  } catch {
    return '/';
  }
}
