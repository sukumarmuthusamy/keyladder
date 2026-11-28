import { useCallback, useEffect, useRef, useState } from 'react';

export type CopyState = 'idle' | 'copied' | 'failed';

/** Copy text to the clipboard with a transient state for feedback. Never persists anything. */
export function useCopy(resetMs = 2000) {
  const [state, setState] = useState<CopyState>('idle');
  const timer = useRef<number | undefined>(undefined);

  useEffect(() => () => window.clearTimeout(timer.current), []);

  const copy = useCallback(
    async (text: string) => {
      window.clearTimeout(timer.current);
      try {
        await navigator.clipboard.writeText(text);
        setState('copied');
      } catch {
        setState('failed');
      }
      timer.current = window.setTimeout(() => {
        setState('idle');
      }, resetMs);
    },
    [resetMs],
  );

  return { state, copy };
}
