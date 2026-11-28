import { ChevronRight } from 'lucide-react';
import { Link, useMatches } from 'react-router';
import type { RouteHandle } from '@/app/nav';
import styles from './Breadcrumbs.module.css';

interface Crumb {
  label: string;
  to?: string;
}

// eslint-disable-next-line react-refresh/only-export-components -- shared with the shell for document titles
export function useCrumbs(): Crumb[] {
  const matches = useMatches();
  const crumbs: Crumb[] = [];
  for (const m of matches) {
    const h = m.handle as RouteHandle | undefined;
    if (h?.section && !crumbs.some((c) => c.label === h.section)) crumbs.push({ label: h.section });
    if (h?.crumb) crumbs.push({ label: h.crumb, to: m.pathname });
  }
  return crumbs;
}

export function Breadcrumbs() {
  const crumbs = useCrumbs();
  if (crumbs.length === 0) return null;
  return (
    <nav aria-label="Breadcrumb" className={styles.nav}>
      <ol className={styles.list}>
        {crumbs.map((c, i) => {
          const last = i === crumbs.length - 1;
          return (
            <li key={`${c.label}-${i}`} className={styles.item}>
              {i > 0 ? <ChevronRight size={14} aria-hidden="true" className={styles.sep} /> : null}
              {last ? (
                <span aria-current="page" className={styles.current}>
                  {c.label}
                </span>
              ) : c.to ? (
                <Link to={c.to}>{c.label}</Link>
              ) : (
                <span className={styles.section}>{c.label}</span>
              )}
            </li>
          );
        })}
      </ol>
    </nav>
  );
}
