import { NavLink } from 'react-router';
import { NAV } from '@/app/nav';
import { Wordmark } from '@/components/brand/Logo';
import styles from './Sidebar.module.css';

export function Sidebar({ onNavigate }: { onNavigate?: () => void }) {
  return (
    <div className={styles.sidebar}>
      <NavLink to="/" className={styles.brand} aria-label="Keyladder overview" onClick={onNavigate}>
        <Wordmark />
      </NavLink>
      <nav aria-label="Main" className={styles.nav}>
        {NAV.map((group, gi) => (
          <div key={group.label ?? gi} className={styles.group}>
            {group.label ? (
              <h2 className={styles.groupLabel} id={`nav-${group.label}`}>
                {group.label}
              </h2>
            ) : null}
            <ul aria-labelledby={group.label ? `nav-${group.label}` : undefined}>
              {group.items.map((item) => (
                <li key={item.path}>
                  <NavLink
                    to={item.path}
                    end={item.path === '/'}
                    className={({ isActive }) =>
                      isActive ? `${styles.link} ${styles.active}` : styles.link
                    }
                    onClick={onNavigate}
                  >
                    <item.icon size={16} aria-hidden="true" className={styles.icon} />
                    <span>{item.label}</span>
                  </NavLink>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </nav>
      <p className={styles.footer}>
        Serving at <code>{window.location.host}</code>
      </p>
    </div>
  );
}
