import type { InputHTMLAttributes, Ref } from 'react';
import { cx } from '@/lib/cx';
import { useFieldControl } from './FormField';
import styles from './controls.module.css';

export interface InputProps extends InputHTMLAttributes<HTMLInputElement> {
  invalid?: boolean;
  mono?: boolean;
  ref?: Ref<HTMLInputElement>;
}

export function Input({ invalid, mono, className, ref, ...rest }: InputProps) {
  const wiring = useFieldControl({ ...rest, invalid });
  return (
    <input
      ref={ref}
      className={cx(styles.control, mono && styles.mono, className)}
      {...rest}
      {...wiring}
    />
  );
}
