import type { ReactNode } from 'react';
import styles from './Kbd.module.css';

/** Keyboard key. Use one <Kbd> per key: <Kbd>Ctrl</Kbd>+<Kbd>K</Kbd>. */
export function Kbd({ children }: { children: ReactNode }) {
  return <kbd className={styles.kbd}>{children}</kbd>;
}
