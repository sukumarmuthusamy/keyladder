import { Tooltip as RTooltip } from 'radix-ui';
import type { ReactElement, ReactNode } from 'react';
import { usePortalContainer } from './PortalContainer';
import styles from './Tooltip.module.css';

export const TooltipProvider = RTooltip.Provider;

export interface TooltipProps {
  content: ReactNode;
  /** A single focusable element. */
  children: ReactElement;
  side?: 'top' | 'right' | 'bottom' | 'left';
  /**
   * When true (default) the tooltip only supplements an existing accessible name.
   * Tooltips never carry information that is not otherwise available.
   */
  delayDuration?: number;
}

/** Hover/focus hint. Requires a <TooltipProvider> ancestor (mounted in App). */
export function Tooltip({ content, children, side = 'top', delayDuration = 300 }: TooltipProps) {
  const container = usePortalContainer();
  return (
    <RTooltip.Root delayDuration={delayDuration}>
      <RTooltip.Trigger asChild>{children}</RTooltip.Trigger>
      <RTooltip.Portal container={container}>
        <RTooltip.Content
          className={styles.content}
          side={side}
          sideOffset={6}
          collisionPadding={8}
        >
          {content}
          <RTooltip.Arrow className={styles.arrow} width={10} height={5} />
        </RTooltip.Content>
      </RTooltip.Portal>
    </RTooltip.Root>
  );
}
