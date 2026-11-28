import type { Ref, TextareaHTMLAttributes } from 'react';
import { cx } from '@/lib/cx';
import { useFieldControl } from './FormField';
import styles from './controls.module.css';

export interface TextareaProps extends TextareaHTMLAttributes<HTMLTextAreaElement> {
  invalid?: boolean;
  mono?: boolean;
  ref?: Ref<HTMLTextAreaElement>;
}

export function Textarea({ invalid, mono, className, rows = 4, ref, ...rest }: TextareaProps) {
  const wiring = useFieldControl({ ...rest, invalid });
  return (
    <textarea
      ref={ref}
      rows={rows}
      className={cx(styles.control, styles.textarea, mono && styles.mono, className)}
      {...rest}
      {...wiring}
    />
  );
}
