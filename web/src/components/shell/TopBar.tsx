import { Menu } from 'lucide-react';
import { IconButton } from '@/components/ui/IconButton';
import { AccountMenu } from './AccountMenu';
import { Breadcrumbs } from './Breadcrumbs';
import { ConnectionStatus } from './ConnectionStatus';
import { ThemeMenu } from './ThemeMenu';
import styles from './TopBar.module.css';

export function TopBar({ onOpenNav }: { onOpenNav: () => void }) {
  return (
    <header className={styles.topbar}>
      <IconButton
        className={styles.menuButton}
        label="Open navigation"
        icon={<Menu />}
        onClick={onOpenNav}
        tooltip={false}
      />
      <Breadcrumbs />
      <div className={styles.end}>
        <ConnectionStatus />
        <ThemeMenu />
        <AccountMenu />
      </div>
    </header>
  );
}
