import { QueryClient } from '@tanstack/react-query';
import { isApiError } from '@/api/client';

export function createQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        // Retry only what the server (or the client error mapping) marks retryable, at most twice.
        retry: (count, error) =>
          count < 2 && isApiError(error) && error.retryable && !error.isAbort,
        retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 8000),
        staleTime: 10_000,
      },
      mutations: { retry: false },
    },
  });
}
