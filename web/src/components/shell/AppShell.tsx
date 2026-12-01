import { useEffect, useRef, useState } from 'react';
import { Outlet, useLocation, useNavigation } from 'react-router';
import { Drawer } from '@/components/ui/Drawer';
import { useCrumbs } from './Breadcrumbs';
import { DemoBanner } from './DemoBanner';
import { Sidebar } from './Sidebar';
import { TopBar } from './TopBar';
import styles from './AppShell.module.css';

export function AppShell() {
  const [navOpen, setNavOpen] = useState(false);
  const location = useLocation();
  const navigation = useNavigation();
  const main = useRef<HTMLElement>(null);
  const first = useRef(true);
  const crumbs = useCrumbs();
  const title = crumbs.at(-1)?.label;

  // Document title per route.
  useEffect(() => {
    document.title = title ? `${title} · Keyladder` : 'Keyladder';
  }, [title]);

  // Move focus to the main region on client-side navigation (not on first load),
  // so keyboard and screen-reader users land on the new page's content.
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    // preventScroll + scroll to top: focusing with scrolling nudged short windows down and hid the title.
    main.current?.focus({ preventScroll: true });
    window.scrollTo({ top: 0 });
  }, [location.pathname]);

  return (
    <div className={styles.shell}>
      <a href="#main" className={styles.skip}>
        Skip to content
      </a>
      <aside className={styles.sidebar} aria-label="Sidebar">
        <div className={styles.sidebarInner}>
          <Sidebar />
        </div>
      </aside>
      <Drawer
        open={navOpen}
        onOpenChange={setNavOpen}
        title="Navigation"
        hideTitle
        side="left"
        width="sm"
        className={styles.mobileNav}
      >
        <Sidebar onNavigate={() => setNavOpen(false)} />
      </Drawer>
      <div className={styles.column}>
        <TopBar onOpenNav={() => setNavOpen(true)} />
        <DemoBanner />
        {navigation.state === 'loading' ? (
          <div className={styles.progress} aria-hidden="true" />
        ) : null}
        <main
          id="main"
          ref={main}
          tabIndex={-1}
          className={styles.main}
          aria-labelledby="page-title"
        >
          <Outlet />
        </main>
      </div>
    </div>
  );
}
