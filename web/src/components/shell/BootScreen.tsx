import { LogoMark } from '@/components/brand/Logo';
import { Spinner } from '@/components/ui/Spinner';
import styles from './BootScreen.module.css';

export function BootScreen({ label = 'Connecting to the gateway' }: { label?: string }) {
  return (
    <div className={styles.boot} role="status">
      <LogoMark size={32} />
      <p className={styles.text}>
        <Spinner /> {label}…
      </p>
    </div>
  );
}
