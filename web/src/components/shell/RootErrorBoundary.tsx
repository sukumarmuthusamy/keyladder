import { Component } from 'react';
import type { ErrorInfo, ReactNode } from 'react';
import { ErrorState } from '@/components/ui/ErrorState';
import styles from './RouteError.module.css';

interface State {
  error: unknown;
}

/** Last-resort boundary around the whole app (providers included). */
export class RootErrorBoundary extends Component<{ children: ReactNode }, State> {
  override state: State = { error: null };

  static getDerivedStateFromError(error: unknown): State {
    return { error };
  }

  override componentDidCatch(error: unknown, info: ErrorInfo) {
    // Console only: no telemetry leaves the browser.
    console.error('Keyladder dashboard crashed', error, info.componentStack);
  }

  override render() {
    if (this.state.error) {
      return (
        <main className={styles.wrap} aria-labelledby="crash-title">
          <h1 id="crash-title" className={styles.title}>
            The dashboard crashed
          </h1>
          <ErrorState
            error={this.state.error}
            title="Unexpected error"
            remedy="Reload the page. The gateway itself is unaffected."
          />
          <p>
            <a href="/">Reload the dashboard</a>
          </p>
        </main>
      );
    }
    return this.props.children;
  }
}
