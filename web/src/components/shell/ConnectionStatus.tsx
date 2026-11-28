import { useSyncExternalStore } from 'react';
import { isApiError } from '@/api/client';
import { useSession } from '@/api/session';
import { cx } from '@/lib/cx';
import styles from './ConnectionStatus.module.css';

function subscribe(cb: () => void) {
  window.addEventListener('online', cb);
  window.addEventListener('offline', cb);
  return () => {
    window.removeEventListener('online', cb);
    window.removeEventListener('offline', cb);
  };
}

type Conn = 'connected' | 'reconnecting' | 'unreachable' | 'offline';

const TEXT: Record<Conn, string> = {
  connected: 'Connected',
  reconnecting: 'Reconnecting…',
  unreachable: 'Gateway unreachable',
  offline: 'Browser offline',
};

/** Derived from the session poll (every 60 s and on focus) plus navigator.onLine. */
export function ConnectionStatus() {
  const online = useSyncExternalStore(subscribe, () => navigator.onLine);
  const { isError, error, isFetching } = useSession();
  let state: Conn = 'connected';
  if (!online) state = 'offline';
  else if (isError && isApiError(error) && error.status === 0)
    state = isFetching ? 'reconnecting' : 'unreachable';
  return (
    <span className={cx(styles.status, styles[state])} role="status">
      <span className={styles.dot} aria-hidden="true" />
      <span className={styles.text}>{TEXT[state]}</span>
    </span>
  );
}
