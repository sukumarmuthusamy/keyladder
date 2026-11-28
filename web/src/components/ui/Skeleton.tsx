import { cx } from '@/lib/cx';
import styles from './Skeleton.module.css';

export interface SkeletonProps {
  width?: number | string;
  height?: number | string;
  /** Render N stacked text lines (the last one shorter). */
  lines?: number;
  className?: string;
}

/**
 * Loading placeholder. Purely visual (aria-hidden): the surrounding region must expose the
 * loading state (aria-busy + a status text), as DataTable and LoadingBlock do.
 */
export function Skeleton({ width, height = 12, lines, className }: SkeletonProps) {
  if (lines && lines > 1) {
    return (
      <span className={styles.stack} aria-hidden="true">
        {Array.from({ length: lines }, (_, i) => (
          <span
            key={i}
            className={cx(styles.skeleton, className)}
            style={{ height, width: i === lines - 1 ? '60%' : (width ?? '100%') }}
          />
        ))}
      </span>
    );
  }
  return (
    <span
      aria-hidden="true"
      className={cx(styles.skeleton, className)}
      style={{ width: width ?? '100%', height }}
    />
  );
}

/** Accessible loading region: announces `label` once and shows skeleton lines. */
export function LoadingBlock({ label = 'Loading', lines = 3 }: { label?: string; lines?: number }) {
  return (
    <div role="status" aria-busy="true" className={styles.block}>
      <span className="sr-only">{label}…</span>
      <Skeleton lines={lines} />
    </div>
  );
}
