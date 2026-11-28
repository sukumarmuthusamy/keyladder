import { Switch as RSwitch } from 'radix-ui';
import { useId } from 'react';
import type { ReactNode } from 'react';
import styles from './Switch.module.css';

export interface SwitchProps {
  checked: boolean;
  onCheckedChange: (checked: boolean) => void;
  label: ReactNode;
  description?: ReactNode;
  disabled?: boolean;
  /** Shows a spinner-free "busy" state while a toggle is being saved. */
  pending?: boolean;
  id?: string;
}

/** On/off setting that takes effect immediately (use Checkbox inside forms that submit). */
export function Switch({
  checked,
  onCheckedChange,
  label,
  description,
  disabled,
  pending,
  id: idProp,
}: SwitchProps) {
  const auto = useId();
  const id = idProp ?? `sw${auto}`;
  const descId = description ? `${id}-desc` : undefined;
  return (
    <div className={styles.row}>
      <RSwitch.Root
        id={id}
        className={styles.root}
        checked={checked}
        onCheckedChange={onCheckedChange}
        disabled={disabled || pending}
        aria-describedby={descId}
        aria-busy={pending || undefined}
      >
        <RSwitch.Thumb className={styles.thumb} />
      </RSwitch.Root>
      <div className={styles.text}>
        <label htmlFor={id} className={styles.label}>
          {label}
        </label>
        {description ? (
          <p id={descId} className={styles.description}>
            {description}
          </p>
        ) : null}
      </div>
    </div>
  );
}
