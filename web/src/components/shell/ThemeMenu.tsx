import { Check, Monitor, Moon, Sun } from 'lucide-react';
import { DropdownMenu } from 'radix-ui';
import { IconButton } from '@/components/ui/IconButton';
import { useTheme } from '@/theme/ThemeProvider';
import type { ThemePreference } from '@/theme/storage';
import styles from './menu.module.css';

const OPTIONS: { value: ThemePreference; label: string; icon: typeof Sun }[] = [
  { value: 'system', label: 'System', icon: Monitor },
  { value: 'light', label: 'Light', icon: Sun },
  { value: 'dark', label: 'Dark', icon: Moon },
];

export function ThemeMenu() {
  const { preference, resolved, setPreference } = useTheme();
  const current = OPTIONS.find((o) => o.value === preference) ?? {
    value: 'system',
    label: 'System',
  };
  // modal={false}: menus need no scroll lock, so nothing injects a <style> element (CSP-clean).
  return (
    <DropdownMenu.Root modal={false}>
      <DropdownMenu.Trigger asChild>
        <IconButton
          label={`Theme: ${current.label}`}
          icon={resolved === 'dark' ? <Moon /> : <Sun />}
        />
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content className={styles.content} align="end" sideOffset={6}>
          <DropdownMenu.Label className={styles.label}>Theme</DropdownMenu.Label>
          <DropdownMenu.RadioGroup
            value={preference}
            onValueChange={(v) => {
              setPreference(v as ThemePreference);
            }}
          >
            {OPTIONS.map((o) => (
              <DropdownMenu.RadioItem key={o.value} value={o.value} className={styles.item}>
                <o.icon size={15} aria-hidden="true" />
                {o.label}
                <DropdownMenu.ItemIndicator className={styles.indicator}>
                  <Check size={14} aria-hidden="true" />
                </DropdownMenu.ItemIndicator>
              </DropdownMenu.RadioItem>
            ))}
          </DropdownMenu.RadioGroup>
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  );
}
