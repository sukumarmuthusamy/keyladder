import { Check, Copy, X } from 'lucide-react';
import { useCopy } from '@/lib/useCopy';
import { Button } from './Button';
import { IconButton } from './IconButton';

export interface CopyButtonProps {
  value: string;
  /** What is being copied, e.g. "request id" → "Copy request id". */
  what?: string;
  /** `icon` (default) or `button` with a visible label. */
  appearance?: 'icon' | 'button';
  size?: 'sm' | 'md';
}

/** Copies `value`; announces the result politely without ever reading the value aloud. */
export function CopyButton({
  value,
  what = 'value',
  appearance = 'icon',
  size = 'sm',
}: CopyButtonProps) {
  const { state, copy } = useCopy();
  const icon = state === 'copied' ? <Check /> : state === 'failed' ? <X /> : <Copy />;
  const status =
    state === 'copied'
      ? 'Copied to clipboard'
      : state === 'failed'
        ? 'Copy failed — select the text and copy it manually'
        : '';
  return (
    <>
      {appearance === 'icon' ? (
        <IconButton
          size={size}
          label={`Copy ${what}`}
          icon={icon}
          onClick={() => void copy(value)}
        />
      ) : (
        <Button size={size} iconStart={icon} onClick={() => void copy(value)}>
          {state === 'copied' ? 'Copied' : `Copy ${what}`}
        </Button>
      )}
      <span role="status" className="sr-only">
        {status}
      </span>
    </>
  );
}
