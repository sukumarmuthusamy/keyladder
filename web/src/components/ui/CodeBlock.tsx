import { cx } from '@/lib/cx';
import { CopyButton } from './CopyButton';
import styles from './CodeBlock.module.css';

export interface CodeBlockProps {
  code: string;
  /** Shown in the header, e.g. "bash", "python". */
  language?: string;
  /** Accessible name of the scrollable region, e.g. "curl example". */
  label?: string;
  copyable?: boolean;
  wrap?: boolean;
  className?: string;
}

export function CodeBlock({
  code,
  language,
  label,
  copyable = true,
  wrap = false,
  className,
}: CodeBlockProps) {
  const name = label ?? (language ? `${language} code` : 'Code');
  return (
    <figure className={cx(styles.block, className)}>
      <figcaption className={styles.header}>
        <span className={styles.lang}>{language ?? 'text'}</span>
        {copyable ? <CopyButton value={code} what={label ?? 'code'} /> : null}
      </figcaption>
      {/* Focusable so keyboard users can scroll long lines. */}
      {/* eslint-disable-next-line jsx-a11y/no-noninteractive-tabindex -- scrollable region */}
      <pre className={cx(styles.pre, wrap && styles.wrap)} tabIndex={0} aria-label={name}>
        <code>{code}</code>
      </pre>
    </figure>
  );
}
