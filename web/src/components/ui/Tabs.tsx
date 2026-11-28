import { Tabs as RTabs } from 'radix-ui';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import styles from './Tabs.module.css';

export interface TabItem {
  value: string;
  label: ReactNode;
  /** Small count shown after the label (e.g. number of rejections). */
  count?: number;
  content: ReactNode;
  disabled?: boolean;
}

export interface TabsProps {
  items: TabItem[];
  /** Accessible name of the tab list. */
  label: string;
  value?: string;
  defaultValue?: string;
  onValueChange?: (value: string) => void;
  className?: string;
}

/** Arrow keys move between tabs (automatic activation), Home/End jump. */
export function Tabs({ items, label, value, defaultValue, onValueChange, className }: TabsProps) {
  return (
    <RTabs.Root
      className={cx(styles.root, className)}
      {...(value !== undefined ? { value } : { defaultValue: defaultValue ?? items[0]?.value })}
      onValueChange={onValueChange}
    >
      <RTabs.List className={styles.list} aria-label={label}>
        {items.map((t) => (
          <RTabs.Trigger
            key={t.value}
            value={t.value}
            className={styles.trigger}
            disabled={t.disabled}
          >
            {t.label}
            {t.count !== undefined ? <span className={styles.count}>{t.count}</span> : null}
          </RTabs.Trigger>
        ))}
      </RTabs.List>
      {items.map((t) => (
        <RTabs.Content key={t.value} value={t.value} className={styles.panel}>
          {t.content}
        </RTabs.Content>
      ))}
    </RTabs.Root>
  );
}
