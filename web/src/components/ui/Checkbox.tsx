import { Check, Minus } from 'lucide-react';
import { useEffect, useId, useRef } from 'react';
import type { InputHTMLAttributes, ReactNode } from 'react';
import { cx } from '@/lib/cx';
import styles from './Checkbox.module.css';

export interface CheckboxProps extends Omit<InputHTMLAttributes<HTMLInputElement>, 'type'> {
  label: ReactNode;
  description?: ReactNode;
  indeterminate?: boolean;
  invalid?: boolean;
}

/** Native checkbox (form-friendly) with a custom box. */
export function Checkbox({
  label,
  description,
  indeterminate = false,
  invalid,
  id: idProp,
  className,
  ...rest
}: CheckboxProps) {
  const auto = useId();
  const id = idProp ?? `cb${auto}`;
  const descId = description ? `${id}-desc` : undefined;
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = indeterminate;
  }, [indeterminate]);
  return (
    <div className={cx(styles.row, className)}>
      <span className={styles.boxWrap}>
        <input
          ref={ref}
          id={id}
          type="checkbox"
          className={styles.input}
          aria-describedby={descId}
          aria-invalid={invalid || undefined}
          {...rest}
        />
        <span className={styles.box} aria-hidden="true">
          {indeterminate ? (
            <Minus size={12} strokeWidth={3} />
          ) : (
            <Check size={12} strokeWidth={3} />
          )}
        </span>
      </span>
      <span className={styles.text}>
        <label htmlFor={id} className={styles.label}>
          {label}
        </label>
        {description ? (
          <span id={descId} className={styles.description}>
            {description}
          </span>
        ) : null}
      </span>
    </div>
  );
}
