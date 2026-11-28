import { Eye, EyeOff } from 'lucide-react';
import { useRef, useState } from 'react';
import type { FocusEvent, InputHTMLAttributes, Ref } from 'react';
import { cx } from '@/lib/cx';
import { useFieldControl } from './FormField';
import { IconButton } from './IconButton';
import styles from './controls.module.css';

export type SecretPurpose = 'secret' | 'current-password' | 'new-password';

export interface PasswordInputProps extends Omit<
  InputHTMLAttributes<HTMLInputElement>,
  'type' | 'defaultValue' | 'autoComplete'
> {
  /**
   * - `secret` (default): provider API keys, setup tokens. Autocomplete off and password
   *   managers asked to ignore it.
   * - `current-password` / `new-password`: the owner's login credentials.
   */
  purpose?: SecretPurpose;
  invalid?: boolean;
  /** Allow the user to reveal what they typed. Hidden again when focus leaves the field. */
  revealable?: boolean;
  ref?: Ref<HTMLInputElement>;
}

/**
 * Entry-only secret field. It never receives a stored secret from the server: there is no
 * defaultValue, and callers show "a secret is saved" as help text (e.g. a masked prefix),
 * leaving the input empty. Typing replaces; leaving it empty keeps the saved value.
 */
export function PasswordInput({
  purpose = 'secret',
  invalid,
  revealable = true,
  className,
  ref,
  ...rest
}: PasswordInputProps) {
  const [revealed, setRevealed] = useState(false);
  const wiring = useFieldControl({ ...rest, invalid });
  const isSecret = purpose === 'secret';
  const managerHints = isSecret
    ? {
        'data-1p-ignore': 'true',
        'data-lpignore': 'true',
        'data-bwignore': 'true',
        'data-form-type': 'other',
      }
    : {};

  const wrap = useRef<HTMLSpanElement>(null);
  // Re-mask when focus leaves both the input and its toggle.
  function onBlurPart(e: FocusEvent) {
    if (!wrap.current?.contains(e.relatedTarget)) setRevealed(false);
  }

  return (
    <span className={styles.affixWrap} ref={wrap}>
      <input
        ref={ref}
        type={revealed ? 'text' : 'password'}
        autoComplete={isSecret ? 'off' : purpose}
        autoCapitalize="off"
        autoCorrect="off"
        spellCheck={false}
        className={cx(styles.control, styles.mono, className)}
        {...managerHints}
        {...rest}
        {...wiring}
        onBlur={(e) => {
          onBlurPart(e);
          rest.onBlur?.(e);
        }}
      />
      {revealable ? (
        <span className={styles.affix}>
          <IconButton
            size="sm"
            label={revealed ? 'Hide value' : 'Show value'}
            aria-pressed={revealed}
            aria-controls={wiring.id}
            icon={revealed ? <EyeOff /> : <Eye />}
            onClick={() => {
              setRevealed((r) => !r);
            }}
            disabled={rest.disabled}
            tooltip={false}
            onBlur={onBlurPart}
          />
        </span>
      ) : null}
    </span>
  );
}
