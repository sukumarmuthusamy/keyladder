import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

afterEach(() => {
  cleanup();
});

// jsdom gaps that Radix / dnd-kit / our components touch (skipped in node-environment tests).
if (typeof window !== 'undefined') {
  if (!window.matchMedia) {
    Object.defineProperty(window, 'matchMedia', {
      writable: true,
      value: (query: string) => ({
        matches: false,
        media: query,
        onchange: null,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        addListener: () => undefined,
        removeListener: () => undefined,
        dispatchEvent: () => false,
      }),
    });
  }

  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  globalThis.ResizeObserver ??= ResizeObserverStub as unknown as typeof ResizeObserver;

  Element.prototype.scrollIntoView ??= function scrollIntoView() {};

  // jsdom has no HTMLDialogElement.showModal/close or Escape → cancel; emulate the parts we use.
  const proto = HTMLDialogElement.prototype as HTMLDialogElement & { __kl?: boolean };
  if (!proto.__kl) {
    proto.__kl = true;
    proto.showModal = function showModal(this: HTMLDialogElement) {
      this.setAttribute('open', '');
      const first = this.querySelector<HTMLElement>(
        '[autofocus], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled]), [href], [tabindex]:not([tabindex="-1"])',
      );
      first?.focus();
    };
    proto.close = function close(this: HTMLDialogElement) {
      if (!this.hasAttribute('open')) return;
      this.removeAttribute('open');
      this.dispatchEvent(new Event('close'));
    };
    document.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      const open = [...document.querySelectorAll('dialog[open]')].at(-1) as
        HTMLDialogElement | undefined;
      if (!open) return;
      const cancel = new Event('cancel', { cancelable: true });
      if (open.dispatchEvent(cancel)) open.close();
    });
  }
  Element.prototype.hasPointerCapture ??= () => false;
  Element.prototype.releasePointerCapture ??= () => undefined;
}
