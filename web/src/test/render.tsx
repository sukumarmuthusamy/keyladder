import { render } from '@testing-library/react';
import type { ReactElement } from 'react';
import userEvent from '@testing-library/user-event';
import { ToastProvider } from '@/components/ui/Toast';
import { TooltipProvider } from '@/components/ui/Tooltip';

/** Render with the app-level UI providers (tooltips, toasts) and a userEvent instance. */
export function renderUi(ui: ReactElement) {
  const user = userEvent.setup();
  const wrap = (el: ReactElement) => (
    <TooltipProvider delayDuration={0}>
      <ToastProvider>{el}</ToastProvider>
    </TooltipProvider>
  );
  const result = render(wrap(ui));
  return { user, ...result, rerender: (el: ReactElement) => result.rerender(wrap(el)) };
}
