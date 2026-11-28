import {
  Boxes,
  ChartColumn,
  DatabaseBackup,
  FileClock,
  FlaskConical,
  FolderKey,
  Gauge,
  HeartPulse,
  KeyRound,
  LayoutDashboard,
  Layers,
  MessagesSquare,
  Route,
  ScrollText,
  Settings,
  Waypoints,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';

export interface NavItem {
  path: string;
  label: string;
  icon: LucideIcon;
}

export interface NavGroup {
  label: string | null;
  items: NavItem[];
}

/**
 * Sidebar structure. Order follows the setup journey: configure → test → observe → system.
 * Note: the health page lives at /status because /health/* belongs to the gateway's probes.
 */
export const NAV: NavGroup[] = [
  { label: null, items: [{ path: '/', label: 'Overview', icon: LayoutDashboard }] },
  {
    label: 'Configure',
    items: [
      { path: '/providers', label: 'Providers & Credentials', icon: KeyRound },
      { path: '/pools', label: 'Quota Pools', icon: Layers },
      { path: '/models', label: 'Models', icon: Boxes },
      { path: '/routes', label: 'Routes', icon: Route },
      { path: '/limits', label: 'Limits & Reserves', icon: Gauge },
      { path: '/projects', label: 'Projects & Keys', icon: FolderKey },
    ],
  },
  {
    label: 'Test',
    items: [
      { path: '/simulator', label: 'Simulator', icon: Waypoints },
      { path: '/playground', label: 'Playground', icon: MessagesSquare },
      { path: '/evals', label: 'Eval Lab', icon: FlaskConical },
    ],
  },
  {
    label: 'Observe',
    items: [
      { path: '/usage', label: 'Usage', icon: ChartColumn },
      { path: '/traces', label: 'Traces', icon: ScrollText },
      { path: '/status', label: 'Health', icon: HeartPulse },
      { path: '/audit', label: 'Audit', icon: FileClock },
    ],
  },
  {
    label: 'System',
    items: [
      { path: '/settings', label: 'Settings', icon: Settings },
      { path: '/backup', label: 'Backup', icon: DatabaseBackup },
    ],
  },
];

/** Route `handle` shape used by breadcrumbs and document titles. */
export interface RouteHandle {
  crumb?: string;
  section?: string;
}
