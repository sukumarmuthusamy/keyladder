import { ChevronDown } from 'lucide-react';
import type { Ref, SelectHTMLAttributes } from 'react';
import { cx } from '@/lib/cx';
import { useFieldControl } from './FormField';
import styles from './controls.module.css';

export interface SelectOption {
  value: string;
  label: string;
  disabled?: boolean;
}

export interface SelectProps extends SelectHTMLAttributes<HTMLSelectElement> {
  options: SelectOption[];
  /** Adds a first, empty option (e.g. "Choose a provider…"). */
  placeholder?: string;
  invalid?: boolean;
  ref?: Ref<HTMLSelectElement>;
}

/**
 * Styled native <select>. Deliberately not a custom listbox: native selects are fully
 * accessible, keyboard/typeahead-complete, use the OS picker on mobile and inject no styles
 * (Radix Select writes an inline <style> element, which our CSP forbids).
 */
export function Select({ options, placeholder, invalid, className, ref, ...rest }: SelectProps) {
  const wiring = useFieldControl({ ...rest, invalid });
  return (
    <span className={styles.selectWrap}>
      <select
        ref={ref}
        className={cx(styles.control, styles.select, className)}
        {...rest}
        {...wiring}
      >
        {placeholder !== undefined ? (
          <option value="" disabled={wiring.required}>
            {placeholder}
          </option>
        ) : null}
        {options.map((o) => (
          <option key={o.value} value={o.value} disabled={o.disabled}>
            {o.label}
          </option>
        ))}
      </select>
      <ChevronDown className={styles.selectChevron} size={16} aria-hidden="true" />
    </span>
  );
}
