import { cx } from '@/lib/cx';
import styles from './Logo.module.css';

/**
 * The Keyladder mark: two rails, three rungs; the top rung — the credential tried first —
 * is lit and extends past the rail like a key's bit. Drawn on a 16-unit grid so it stays
 * crisp at 16 px. Same geometry as public/favicon.svg.
 */
export function LogoMark({
  size = 20,
  className,
  title,
}: {
  size?: number;
  className?: string;
  title?: string;
}) {
  return (
    <svg
      className={cx(styles.mark, className)}
      width={size}
      height={size}
      viewBox="0 0 16 16"
      role={title ? 'img' : undefined}
      aria-hidden={title ? undefined : true}
      aria-label={title}
      focusable="false"
    >
      <rect width="16" height="16" rx="3.5" className={styles.tile} />
      <g className={styles.rails}>
        <rect x="3" y="2" width="2" height="12" />
        <rect x="9" y="2" width="2" height="12" />
        <rect x="5" y="7" width="4" height="2" />
        <rect x="5" y="11" width="4" height="2" />
      </g>
      <rect x="5" y="3" width="8" height="2" className={styles.lit} />
    </svg>
  );
}

export function Wordmark({ className }: { className?: string }) {
  return (
    <span className={cx(styles.wordmark, className)}>
      <LogoMark size={22} />
      <span className={styles.name}>keyladder</span>
    </span>
  );
}
