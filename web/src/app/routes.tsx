import type { ComponentType } from 'react';
import type { RouteObject } from 'react-router';
import { Outlet } from 'react-router';
import { AppShell } from '@/components/shell/AppShell';
import { BootScreen } from '@/components/shell/BootScreen';
import { NotFound } from '@/components/shell/NotFound';
import { RouteError } from '@/components/shell/RouteError';
import { SessionGate } from '@/components/shell/SessionGate';
import type { RouteHandle } from './nav';

type PageModule = { default: ComponentType };

/** Route-level code splitting: each page is its own chunk, loaded on first visit. */
function page(load: () => Promise<PageModule>): RouteObject['lazy'] {
  return async () => ({ Component: (await load()).default });
}

function h(crumb: string, section?: string): RouteHandle {
  return section ? { crumb, section } : { crumb };
}

const appPages: RouteObject[] = [
  { index: true, handle: h('Overview'), lazy: page(() => import('@/pages/overview/OverviewPage')) },
  {
    path: 'providers',
    handle: h('Providers & Credentials', 'Configure'),
    lazy: page(() => import('@/pages/providers/ProvidersPage')),
  },
  {
    path: 'pools',
    handle: h('Quota Pools', 'Configure'),
    lazy: page(() => import('@/pages/pools/PoolsPage')),
  },
  {
    path: 'models',
    handle: h('Models', 'Configure'),
    lazy: page(() => import('@/pages/models/ModelsPage')),
  },
  {
    path: 'routes',
    handle: h('Routes', 'Configure'),
    lazy: page(() => import('@/pages/routes/RoutesPage')),
  },
  {
    path: 'limits',
    handle: h('Limits & Reserves', 'Configure'),
    lazy: page(() => import('@/pages/limits/LimitsPage')),
  },
  {
    path: 'projects',
    handle: h('Projects & Keys', 'Configure'),
    lazy: page(() => import('@/pages/projects/ProjectsPage')),
  },
  {
    path: 'simulator',
    handle: h('Simulator', 'Test'),
    lazy: page(() => import('@/pages/simulator/SimulatorPage')),
  },
  {
    path: 'playground',
    handle: h('Playground', 'Test'),
    lazy: page(() => import('@/pages/playground/PlaygroundPage')),
  },
  {
    path: 'evals',
    handle: h('Eval Lab', 'Test'),
    lazy: page(() => import('@/pages/evals/EvalsPage')),
  },
  {
    path: 'evals/runs/:id',
    handle: h('Eval run', 'Test'),
    lazy: page(() => import('@/pages/evals/EvalRunPage')),
  },
  {
    path: 'evals/compare',
    handle: h('Compare runs', 'Test'),
    lazy: page(() => import('@/pages/evals/EvalComparePage')),
  },
  {
    path: 'usage',
    handle: h('Usage', 'Observe'),
    lazy: page(() => import('@/pages/usage/UsagePage')),
  },
  {
    path: 'traces',
    handle: h('Traces', 'Observe'),
    lazy: page(() => import('@/pages/traces/TracesPage')),
  },
  {
    path: 'traces/:id',
    handle: h('Trace detail', 'Observe'),
    lazy: page(() => import('@/pages/traces/TraceDetailPage')),
  },
  {
    path: 'status',
    handle: h('Health', 'Observe'),
    lazy: page(() => import('@/pages/health/HealthPage')),
  },
  {
    path: 'audit',
    handle: h('Audit', 'Observe'),
    lazy: page(() => import('@/pages/audit/AuditPage')),
  },
  {
    path: 'settings',
    handle: h('Settings', 'System'),
    lazy: page(() => import('@/pages/settings/SettingsPage')),
  },
  {
    path: 'backup',
    handle: h('Backup', 'System'),
    lazy: page(() => import('@/pages/backup/BackupPage')),
  },
  { path: '*', handle: h('Not found'), element: <NotFound /> },
];

// Dev-only component gallery. `import.meta.env.DEV` is statically false in production builds,
// so this branch — and the gallery chunk — is removed from the bundle entirely.
const devRoutes: RouteObject[] = import.meta.env.DEV
  ? [{ path: '__gallery', lazy: page(() => import('@/gallery/Gallery')) }]
  : [];

export const routes: RouteObject[] = [
  {
    id: 'root',
    element: <Outlet />,
    errorElement: <RouteError />,
    HydrateFallback: () => <BootScreen label="Loading" />,
    children: [
      { path: 'setup', lazy: page(() => import('@/pages/auth/SetupPage')) },
      { path: 'login', lazy: page(() => import('@/pages/auth/LoginPage')) },
      ...devRoutes,
      {
        element: (
          <SessionGate>
            <AppShell />
          </SessionGate>
        ),
        children: [{ errorElement: <RouteError />, children: appPages }],
      },
    ],
  },
];
