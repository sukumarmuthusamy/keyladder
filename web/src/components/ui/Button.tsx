import type { ButtonHTMLAttributes, MouseEvent, ReactNode, Ref } from 'react';
import { cx } from '@/lib/cx';
import { Spinner } from './Spinner';
import styles from './Button.module.css';

export type ButtonVariant = 'primary' | 'secondary' | 'ghost' | 'destructive';
export type ButtonSize = 'sm' | 'md';

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  size?: ButtonSize;
  /** Shows a spinner, sets aria-busy and blocks activation while keeping focus in place. */
  pending?: boolean;
  /** Visible label while pending, e.g. "Saving…". Defaults to the normal label. */
  pendingLabel?: ReactNode;
  iconStart?: ReactNode;
  iconEnd?: ReactNode;
  fullWidth?: boolean;
  ref?: Ref<HTMLButtonElement>;
}

export function Button({
  variant = 'secondary',
  size = 'md',
  pending = false,
  pendingLabel,
  iconStart,
  iconEnd,
  fullWidth,
  className,
  children,
  type = 'button',
  disabled,
  onClick,
  ref,
  ...rest
}: ButtonProps) {
  const blocked = pending || disabled;
  function handleClick(e: MouseEvent<HTMLButtonElement>) {
    if (pending) {
      e.preventDefault();
      return;
    }
    onClick?.(e);
  }
  return (
    <button
      ref={ref}
      type={type}
      className={cx(
        styles.button,
        styles[variant],
        styles[size],
        fullWidth && styles.full,
        pending && styles.pending,
        className,
      )}
      disabled={disabled}
      aria-disabled={blocked ? true : undefined}
      aria-busy={pending || undefined}
      onClick={handleClick}
      {...rest}
    >
      {pending ? <Spinner /> : iconStart}
      <span className={styles.label}>{pending && pendingLabel ? pendingLabel : children}</span>
      {pending && !pendingLabel ? <span className="sr-only">, in progress</span> : null}
      {!pending && iconEnd}
    </button>
  );
}
