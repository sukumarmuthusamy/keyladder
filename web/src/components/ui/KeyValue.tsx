import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { CopyButton } from './CopyButton';
import styles from './KeyValue.module.css';

export interface KeyValueItem {
  label: ReactNode;
  value: ReactNode;
  /** Monospace value (ids, hashes, URLs). */
  mono?: boolean;
  /** When set, shows a copy button for this raw string. */
  copyValue?: string;
  /** Used in the copy button's name ("Copy request id"). */
  copyWhat?: string;
}

export interface KeyValueProps {
  items: KeyValueItem[];
  /** `stacked` puts labels above values; `inline` uses a two-column grid. */
  layout?: 'inline' | 'stacked';
  className?: string;
}

export function KeyValue({ items, layout = 'inline', className }: KeyValueProps) {
  return (
    <dl className={cx(styles.list, styles[layout], className)}>
      {items.map((item, i) => (
        <div className={styles.row} key={i}>
          <dt className={styles.label}>{item.label}</dt>
          <dd className={cx(styles.value, item.mono && styles.mono)}>
            <span className={styles.valueText}>{item.value}</span>
            {item.copyValue ? (
              <CopyButton value={item.copyValue} what={item.copyWhat ?? 'value'} />
            ) : null}
          </dd>
        </div>
      ))}
    </dl>
  );
}
