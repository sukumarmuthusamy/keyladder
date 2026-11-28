import { createContext, useContext } from 'react';

/**
 * Native modal <dialog>s live in the browser's top layer and make everything outside them inert, so
 * popovers (tooltips, menus) opened from inside a dialog must portal into the dialog, not <body>.
 */
export const PortalContainerContext = createContext<HTMLElement | null>(null);

export function usePortalContainer(): HTMLElement | undefined {
  return useContext(PortalContainerContext) ?? undefined;
}
