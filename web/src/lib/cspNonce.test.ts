import { getNonce } from 'get-nonce';
import { applyCspNonce } from './cspNonce';

it('passes a server-provided CSP nonce to the style injector', () => {
  expect(applyCspNonce()).toBeUndefined();
  const meta = document.createElement('meta');
  meta.name = 'csp-nonce';
  meta.content = 'n0nce';
  document.head.append(meta);
  expect(applyCspNonce()).toBe('n0nce');
  expect(getNonce()).toBe('n0nce');
  meta.remove();
});
