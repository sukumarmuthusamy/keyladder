import { QueryClientProvider } from '@tanstack/react-query';
import { useState } from 'react';
import { createBrowserRouter, RouterProvider } from 'react-router';
import { configureApiClient } from '@/api/client';
import { sessionKey } from '@/api/session';
import { RootErrorBoundary } from '@/components/shell/RootErrorBoundary';
import { ToastProvider } from '@/components/ui/Toast';
import { TooltipProvider } from '@/components/ui/Tooltip';
import { safeNext } from '@/lib/safeNext';
import { ThemeProvider } from '@/theme/ThemeProvider';
import { createQueryClient } from './queryClient';
import { routes } from './routes';

function createApp() {
  const queryClient = createQueryClient();
  const router = createBrowserRouter(routes);
  configureApiClient({
    // Any 401 from an admin call: refresh the session and go to login, remembering where we were.
    onUnauthorized: () => {
      const { pathname, search } = router.state.location;
      if (pathname === '/login' || pathname === '/setup') return;
      void queryClient.invalidateQueries({ queryKey: sessionKey });
      void router.navigate(`/login?next=${encodeURIComponent(safeNext(pathname + search))}`, {
        replace: true,
      });
    },
  });
  return { queryClient, router };
}

export function App() {
  const [{ queryClient, router }] = useState(createApp);
  return (
    <RootErrorBoundary>
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          <TooltipProvider delayDuration={300}>
            <ToastProvider>
              <RouterProvider router={router} />
            </ToastProvider>
          </TooltipProvider>
        </QueryClientProvider>
      </ThemeProvider>
    </RootErrorBoundary>
  );
}
