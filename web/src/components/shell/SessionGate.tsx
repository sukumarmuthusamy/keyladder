import type { ReactNode } from 'react';
import { Navigate, useLocation } from 'react-router';
import { useSession } from '@/api/session';
import { Wordmark } from '@/components/brand/Logo';
import { ErrorState } from '@/components/ui/ErrorState';
import { BootScreen } from './BootScreen';
import styles from './AuthLayout.module.css';

/** Renders children only for an authenticated owner; otherwise routes to setup or login. */
export function SessionGate({ children }: { children: ReactNode }) {
  const session = useSession();
  const location = useLocation();

  if (session.data) {
    if (session.data.needs_setup) return <Navigate to="/setup" replace />;
    if (!session.data.authenticated) {
      const next = encodeURIComponent(location.pathname + location.search);
      return <Navigate to={`/login?next=${next}`} replace />;
    }
    return <>{children}</>;
  }
  if (session.isError) {
    return (
      <GatewayUnavailable
        error={session.error}
        onRetry={() => void session.refetch()}
        retrying={session.isFetching}
      />
    );
  }
  return <BootScreen />;
}

export function GatewayUnavailable({
  error,
  onRetry,
  retrying,
}: {
  error: unknown;
  onRetry: () => void;
  retrying: boolean;
}) {
  return (
    <div className={styles.page}>
      <main className={styles.card} aria-labelledby="unavailable-title">
        <Wordmark />
        <h1 id="unavailable-title" className={styles.title}>
          Can’t reach the gateway
        </h1>
        <ErrorState
          error={error}
          title="The dashboard could not load your session"
          onRetry={onRetry}
          retrying={retrying}
        />
        {import.meta.env.DEV ? (
          <p className={styles.footnote}>
            Dev build: start the gateway on 127.0.0.1:8787, or review components at{' '}
            <a href="/__gallery">/__gallery</a>.
          </p>
        ) : null}
      </main>
    </div>
  );
}
