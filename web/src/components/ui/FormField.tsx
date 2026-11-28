import { CircleAlert } from 'lucide-react';
import { createContext, useContext, useId } from 'react';
import type { AriaAttributes, ReactNode } from 'react';
import { cx } from '@/lib/cx';
import styles from './FormField.module.css';

interface FieldContextValue {
  id: string;
  describedBy: string | undefined;
  invalid: boolean;
  required: boolean;
}

const FieldContext = createContext<FieldContextValue | null>(null);

export interface FormFieldProps {
  label: ReactNode;
  /** Persistent guidance shown under the control (linked via aria-describedby). */
  help?: ReactNode;
  /** Validation message. Presence marks the control aria-invalid. */
  error?: ReactNode;
  required?: boolean;
  /** Visually hide the label (still the accessible name). */
  hideLabel?: boolean;
  /** Right-aligned element in the label row, e.g. a "Forgot?" link or a counter. */
  labelAside?: ReactNode;
  id?: string;
  className?: string;
  children: ReactNode;
}

/**
 * Wires label → control, help/error → aria-describedby, error → aria-invalid.
 * Any Input/PasswordInput/Textarea/Select inside picks the wiring up from context.
 */
export function FormField({
  label,
  help,
  error,
  required = false,
  hideLabel,
  labelAside,
  id: idProp,
  className,
  children,
}: FormFieldProps) {
  const auto = useId();
  const id = idProp ?? `f${auto}`;
  const helpId = help ? `${id}-help` : undefined;
  const errorId = error ? `${id}-error` : undefined;
  const describedBy = [errorId, helpId].filter(Boolean).join(' ') || undefined;
  return (
    <FieldContext.Provider value={{ id, describedBy, invalid: Boolean(error), required }}>
      <div className={cx(styles.field, className)}>
        <div className={cx(styles.labelRow, hideLabel && 'sr-only')}>
          <label htmlFor={id} className={styles.label}>
            {label}
            {required ? (
              <span className={styles.required} aria-hidden="true">
                {' '}
                *
              </span>
            ) : null}
          </label>
          {labelAside ? <span className={styles.aside}>{labelAside}</span> : null}
        </div>
        {children}
        {error ? (
          <p id={errorId} className={styles.error}>
            <CircleAlert aria-hidden="true" size={14} />
            <span>{error}</span>
          </p>
        ) : null}
        {help ? (
          <p id={helpId} className={styles.help}>
            {help}
          </p>
        ) : null}
      </div>
    </FieldContext.Provider>
  );
}

export interface FieldControlProps {
  id?: string;
  'aria-describedby'?: string;
  'aria-invalid'?: AriaAttributes['aria-invalid'];
  required?: boolean;
  invalid?: boolean;
}

/** Merge a control's own props with the surrounding FormField wiring. */
// eslint-disable-next-line react-refresh/only-export-components -- hook belongs with the provider
export function useFieldControl(props: FieldControlProps) {
  const ctx = useContext(FieldContext);
  const invalid =
    props.invalid ??
    (props['aria-invalid'] === true || props['aria-invalid'] === 'true' || ctx?.invalid === true);
  const describedBy =
    [props['aria-describedby'], ctx?.describedBy].filter(Boolean).join(' ') || undefined;
  return {
    id: props.id ?? ctx?.id,
    'aria-describedby': describedBy,
    'aria-invalid': invalid || undefined,
    required: props.required ?? ctx?.required,
  };
}
