import { MoreHorizontal } from 'lucide-react';
import { DropdownMenu } from 'radix-ui';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import { IconButton } from './IconButton';
import { usePortalContainer } from './PortalContainer';
import styles from '@/components/shell/menu.module.css';

export interface ActionItem {
  label: string;
  icon?: ReactNode;
  onSelect: () => void;
  destructive?: boolean;
  disabled?: boolean;
  /** Draw a separator above this item. */
  separated?: boolean;
}

export interface ActionMenuProps {
  /** Accessible name of the trigger, e.g. "Actions for groq-main". */
  label: string;
  items: ActionItem[];
}

/** Row-level "⋯" menu. Non-modal (no scroll lock, no injected styles); arrow keys move, Esc closes. */
export function ActionMenu({ label, items }: ActionMenuProps) {
  const container = usePortalContainer();
  return (
    <DropdownMenu.Root modal={false}>
      <DropdownMenu.Trigger asChild>
        <IconButton label={label} icon={<MoreHorizontal />} size="sm" tooltip={false} />
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal container={container}>
        <DropdownMenu.Content className={styles.content} align="end" sideOffset={4}>
          {items.map((item) => (
            <div key={item.label}>
              {item.separated ? <DropdownMenu.Separator className={styles.separator} /> : null}
              <DropdownMenu.Item
                className={cx(styles.item, item.destructive && styles.destructive)}
                onSelect={item.onSelect}
                disabled={item.disabled}
              >
                {item.icon ? <span aria-hidden="true">{item.icon}</span> : null}
                {item.label}
              </DropdownMenu.Item>
            </div>
          ))}
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  );
}
