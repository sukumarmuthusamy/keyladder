import type { UseQueryResult } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { ErrorState } from './ErrorState';
import { LoadingBlock } from './Skeleton';

export interface QueryViewProps<T> {
  query: UseQueryResult<T>;
  /** Screen-reader text while loading, e.g. "Loading credentials". */
  loadingLabel: string;
  errorTitle?: string;
  children: (data: T) => ReactNode;
}

/** Loading → skeleton, error → ErrorState with retry, data → children. Keeps stale data on refetch. */
export function QueryView<T>({ query, loadingLabel, errorTitle, children }: QueryViewProps<T>) {
  if (query.data !== undefined) return <>{children(query.data)}</>;
  if (query.isError) {
    return (
      <ErrorState
        error={query.error}
        title={errorTitle ?? 'Could not load this section'}
        onRetry={() => void query.refetch()}
        retrying={query.isFetching}
      />
    );
  }
  return <LoadingBlock label={loadingLabel} />;
}
