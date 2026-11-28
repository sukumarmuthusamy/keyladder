import { CircleAlert, RefreshCw } from 'lucide-react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { Button } from './Button';
import { CopyButton } from './CopyButton';
import { describeError, remedyFor } from './errorRemedies';
import styles from './ErrorState.module.css';

export interface ErrorStateProps {
  error: unknown;
  title?: ReactNode;
  /** Overrides the code-derived remedy. */
  remedy?: ReactNode;
  onRetry?: () => void;
  retrying?: boolean;
  compact?: boolean;
  /** Announce on appearance (role=alert). Default true. */
  live?: boolean;
  className?: string;
}

/** Failure with the stable error code, the request id (copyable) and what to do next. */
export function ErrorState({
  error,
  title,
  remedy,
  onRetry,
  retrying,
  compact,
  live = true,
  className,
}: ErrorStateProps) {
  const d = describeError(error);
  return (
    <div
      className={cx(styles.error, compact && styles.compact, className)}
      role={live ? 'alert' : undefined}
    >
      <CircleAlert className={styles.icon} aria-hidden="true" />
      <div className={styles.body}>
        <p className={styles.title}>{title ?? 'Request failed'}</p>
        <p className={styles.message}>{d.message}</p>
        <p className={styles.remedy}>{remedy ?? remedyFor(d.code, d.status)}</p>
        <dl className={styles.meta}>
          <div>
            <dt>Code</dt>
            <dd>
              <code>{d.code}</code>
            </dd>
          </div>
          {d.status ? (
            <div>
              <dt>HTTP</dt>
              <dd>
                <code>{d.status}</code>
              </dd>
            </div>
          ) : null}
          {d.requestId ? (
            <div>
              <dt>Request id</dt>
              <dd>
                <code>{d.requestId}</code>
                <CopyButton value={d.requestId} what="request id" />
              </dd>
            </div>
          ) : null}
        </dl>
        {onRetry ? (
          <div className={styles.actions}>
            <Button
              size="sm"
              iconStart={<RefreshCw size={14} />}
              onClick={onRetry}
              pending={retrying}
              pendingLabel="Retrying…"
            >
              Retry
            </Button>
          </div>
        ) : null}
      </div>
    </div>
  );
}
