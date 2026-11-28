import { setNonce } from 'get-nonce';

/**
 * Radix's modal dialogs lock page scroll by inserting a small <style> element
 * (react-remove-scroll-bar). Under `style-src 'self'` that element is refused; the only effect is
 * that the page behind a dialog can still scroll. If the gateway serves index.html with
 * `<meta name="csp-nonce" content="…">` and the same per-response nonce in
 * `style-src 'self' 'nonce-…'`, we hand it to the style injector here so nothing is refused.
 */
export function applyCspNonce(doc: Document = document): string | undefined {
  const nonce = doc.querySelector<HTMLMetaElement>('meta[name="csp-nonce"]')?.content;
  if (nonce) setNonce(nonce);
  return nonce || undefined;
}
