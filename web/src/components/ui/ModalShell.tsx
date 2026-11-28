import { useLayoutEffect, useRef, useState } from 'react';
import type { MouseEvent, ReactNode, SyntheticEvent } from 'react';
import { PortalContainerContext } from './PortalContainer';

export interface ModalShellProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** false: Escape and backdrop clicks do nothing; the content must offer an explicit action. */
  dismissible?: boolean;
  labelledBy: string;
  describedBy?: string | undefined;
  className?: string | undefined;
  children: ReactNode;
}

/**
 * Modal built on the native <dialog> element (`showModal()`): the browser provides the top layer,
 * inert background, Escape handling and focus containment. Unlike Radix Dialog it injects no <style>
 * element for scroll locking (that would need `style-src 'unsafe-inline'`); scroll is locked with a
 * stylesheet rule instead (`html:has(dialog[open])` in base.css).
 *
 * Content is mounted only while open, so form state resets on every open. Focus returns to whatever
 * had it before opening.
 */
export function ModalShell({
  open,
  onOpenChange,
  dismissible = true,
  labelledBy,
  describedBy,
  className,
  children,
}: ModalShellProps) {
  if (!open) return null;
  return (
    <OpenModal
      onOpenChange={onOpenChange}
      dismissible={dismissible}
      labelledBy={labelledBy}
      describedBy={describedBy}
      className={className}
    >
      {children}
    </OpenModal>
  );
}

function OpenModal({
  onOpenChange,
  dismissible,
  labelledBy,
  describedBy,
  className,
  children,
}: Omit<ModalShellProps, 'open'>) {
  const ref = useRef<HTMLDialogElement>(null);
  const [container, setContainer] = useState<HTMLElement | null>(null);
  const pressedOnBackdrop = useRef(false);

  useLayoutEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    const previous = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!dialog.open) dialog.showModal();
    setContainer(dialog);
    return () => {
      if (dialog.open) dialog.close();
      if (previous?.isConnected) previous.focus();
    };
  }, []);

  function onCancel(e: SyntheticEvent<HTMLDialogElement>) {
    e.preventDefault();
    if (dismissible) onOpenChange(false);
  }

  // Browsers may force-close a dialog (e.g. repeated Escape). Keep React the source of truth.
  function onClose() {
    const dialog = ref.current;
    if (!dialog) return;
    if (dismissible) onOpenChange(false);
    else if (!dialog.open && dialog.isConnected) dialog.showModal();
  }

  // The dialog element has no padding, so a click whose target is the element itself hit the backdrop.
  function onMouseDown(e: MouseEvent<HTMLDialogElement>) {
    pressedOnBackdrop.current = e.target === e.currentTarget;
  }
  function onClick(e: MouseEvent<HTMLDialogElement>) {
    if (dismissible && pressedOnBackdrop.current && e.target === e.currentTarget)
      onOpenChange(false);
  }

  return (
    // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions, jsx-a11y/click-events-have-key-events -- backdrop click; Escape (native cancel) is the keyboard path
    <dialog
      ref={ref}
      className={className}
      aria-labelledby={labelledBy}
      aria-describedby={describedBy}
      onCancel={onCancel}
      onClose={onClose}
      onMouseDown={onMouseDown}
      onClick={onClick}
    >
      <PortalContainerContext.Provider value={container}>
        {children}
      </PortalContainerContext.Provider>
    </dialog>
  );
}
