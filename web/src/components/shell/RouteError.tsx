import { RefreshCw } from 'lucide-react';
import { isRouteErrorResponse, useRouteError } from 'react-router';
import { Button } from '@/components/ui/Button';
import { ErrorState } from '@/components/ui/ErrorState';
import { NotFound } from './NotFound';
import styles from './RouteError.module.css';

/** errorElement for routes: 404 responses render NotFound, everything else an ErrorState. */
export function RouteError() {
  const error = useRouteError();
  if (isRouteErrorResponse(error) && error.status === 404) return <NotFound />;
  return (
    <div className={styles.wrap}>
      <h1 id="page-title" className={styles.title}>
        This page failed to render
      </h1>
      <ErrorState error={error} title="Unexpected error" />
      <div>
        <Button
          variant="primary"
          iconStart={<RefreshCw size={14} />}
          onClick={() => window.location.reload()}
        >
          Reload page
        </Button>
      </div>
    </div>
  );
}
