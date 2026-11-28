import type { ButtonHTMLAttributes, ReactNode, Ref } from 'react';
import { cx } from '@/lib/cx';
import { Spinner } from './Spinner';
import { Tooltip } from './Tooltip';
import styles from './IconButton.module.css';

export interface IconButtonProps extends Omit<
  ButtonHTMLAttributes<HTMLButtonElement>,
  'aria-label'
> {
  /** Required accessible name; also shown as the tooltip. */
  label: string;
  icon: ReactNode;
  size?: 'sm' | 'md';
  variant?: 'ghost' | 'secondary';
  pending?: boolean;
  /** Set false to suppress the tooltip (e.g. when the label is already visible nearby). */
  tooltip?: boolean;
  ref?: Ref<HTMLButtonElement>;
}

export function IconButton({
  label,
  icon,
  size = 'md',
  variant = 'ghost',
  pending = false,
  tooltip = true,
  className,
  disabled,
  type = 'button',
  onClick,
  ref,
  ...rest
}: IconButtonProps) {
  const button = (
    <button
      ref={ref}
      type={type}
      aria-label={label}
      className={cx(styles.iconButton, styles[size], styles[variant], className)}
      disabled={disabled}
      aria-disabled={pending || disabled ? true : undefined}
      aria-busy={pending || undefined}
      onClick={(e) => {
        if (pending) {
          e.preventDefault();
          return;
        }
        onClick?.(e);
      }}
      {...rest}
    >
      {pending ? <Spinner /> : icon}
    </button>
  );
  return tooltip && !disabled ? <Tooltip content={label}>{button}</Tooltip> : button;
}
