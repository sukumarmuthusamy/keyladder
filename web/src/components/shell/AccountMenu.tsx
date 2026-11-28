import { LogOut, Settings, UserRound } from 'lucide-react';
import { DropdownMenu } from 'radix-ui';
import { useNavigate } from 'react-router';
import { useLogout, useSession } from '@/api/session';
import { useToast } from '@/components/ui/Toast';
import styles from './menu.module.css';
import top from './TopBar.module.css';

export function AccountMenu() {
  const { data } = useSession();
  const logout = useLogout();
  const navigate = useNavigate();
  const toast = useToast();
  const name = data?.username ?? 'Owner';

  function signOut() {
    logout.mutate(undefined, {
      onSettled: (_d, err) => {
        if (err)
          toast({
            tone: 'danger',
            title: 'Sign-out did not reach the gateway',
            description: 'Your local session data was cleared anyway.',
          });
        void navigate('/login', { replace: true });
      },
    });
  }

  // modal={false}: menus need no scroll lock, so nothing injects a <style> element (CSP-clean).
  return (
    <DropdownMenu.Root modal={false}>
      <DropdownMenu.Trigger className={top.account} aria-label={`Account: ${name}`}>
        <UserRound size={16} aria-hidden="true" />
        <span className={top.accountName}>{name}</span>
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content className={styles.content} align="end" sideOffset={6}>
          <DropdownMenu.Label className={styles.label}>
            Signed in as <strong>{name}</strong>
          </DropdownMenu.Label>
          <DropdownMenu.Separator className={styles.separator} />
          <DropdownMenu.Item className={styles.item} onSelect={() => void navigate('/settings')}>
            <Settings size={15} aria-hidden="true" />
            Settings
          </DropdownMenu.Item>
          <DropdownMenu.Item className={styles.item} onSelect={signOut} disabled={logout.isPending}>
            <LogOut size={15} aria-hidden="true" />
            {logout.isPending ? 'Signing out…' : 'Sign out'}
          </DropdownMenu.Item>
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  );
}
