import { CircleAlert, CircleCheck, Info, X } from 'lucide-react';
import { Toast as RToast } from 'radix-ui';
import { createContext, useCallback, useContext, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { cx } from '@/lib/cx';
import styles from './Toast.module.css';

export type ToastTone = 'info' | 'success' | 'danger';

export interface ToastOptions {
  title: string;
  description?: string;
  tone?: ToastTone;
  /** ms; errors default to 10 s, others 5 s. Infinity keeps it until dismissed. */
  duration?: number;
}

interface ToastEntry extends ToastOptions {
  id: number;
  open: boolean;
}

const ToastContext = createContext<((t: ToastOptions) => void) | null>(null);
let nextId = 1;

const ICONS: Record<ToastTone, ReactNode> = {
  info: <Info />,
  success: <CircleCheck />,
  danger: <CircleAlert />,
};

/**
 * Transient confirmations ("Credential saved"). Never put secrets or the only copy of
 * important information in a toast: they disappear. Errors that need action belong inline.
 */
export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<ToastEntry[]>([]);

  const push = useCallback((t: ToastOptions) => {
    setToasts((list) => [...list.slice(-3), { ...t, id: nextId++, open: true }]);
  }, []);

  const close = useCallback((id: number) => {
    setToasts((list) => list.map((t) => (t.id === id ? { ...t, open: false } : t)));
    window.setTimeout(() => {
      setToasts((list) => list.filter((t) => t.id !== id));
    }, 200);
  }, []);

  const api = useMemo(() => push, [push]);

  return (
    <ToastContext.Provider value={api}>
      <RToast.Provider swipeDirection="right" label="Notifications">
        {children}
        {toasts.map((t) => {
          const tone = t.tone ?? 'info';
          return (
            <RToast.Root
              key={t.id}
              open={t.open}
              onOpenChange={(o) => {
                if (!o) close(t.id);
              }}
              duration={t.duration ?? (tone === 'danger' ? 10_000 : 5_000)}
              type={tone === 'danger' ? 'foreground' : 'background'}
              className={cx(styles.toast, styles[tone])}
            >
              <span className={styles.icon} aria-hidden="true">
                {ICONS[tone]}
              </span>
              <div className={styles.text}>
                <RToast.Title className={styles.title}>{t.title}</RToast.Title>
                {t.description ? (
                  <RToast.Description className={styles.description}>
                    {t.description}
                  </RToast.Description>
                ) : null}
              </div>
              <RToast.Close className={styles.close} aria-label="Dismiss notification">
                <X size={14} aria-hidden="true" />
              </RToast.Close>
            </RToast.Root>
          );
        })}
        <RToast.Viewport className={styles.viewport} />
      </RToast.Provider>
    </ToastContext.Provider>
  );
}

// eslint-disable-next-line react-refresh/only-export-components -- hook belongs with provider
export function useToast(): (t: ToastOptions) => void {
  const ctx = useContext(ToastContext);
  if (!ctx) throw new Error('useToast must be used inside <ToastProvider>');
  return ctx;
}
