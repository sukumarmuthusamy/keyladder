/**
 * TanStack Query hooks over endpoints.ts. Query keys are grouped per resource so a mutation can
 * invalidate everything it may have changed (e.g. a reorder touches credentials, the ladder and health).
 */
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { QueryKey } from '@tanstack/react-query';
import { useToast } from '@/components/ui/Toast';
import { describeError } from '@/components/ui/errorRemedies';
import * as api from './endpoints';
import type { QueryValue } from './client';

type Q = Record<string, QueryValue | QueryValue[]>;

export const qk = {
  session: ['session'] as const,
  me: ['me'] as const,
  providers: ['providers'] as const,
  credentials: ['credentials'] as const,
  credentialModels: (id: string) => ['credentials', id, 'models'] as const,
  pools: ['pools'] as const,
  models: (q: Q = {}) => ['models', q] as const,
  modelsAll: ['models'] as const,
  routes: ['routes'] as const,
  routeVersions: (id: string) => ['routes', id, 'versions'] as const,
  projects: ['projects'] as const,
  keys: (q: Q = {}) => ['keys', q] as const,
  keysAll: ['keys'] as const,
  limits: ['limits'] as const,
  limitStatus: ['limit-status'] as const,
  usage: (q: Q) => ['usage', q] as const,
  usageAll: ['usage'] as const,
  latency: (q: Q) => ['usage', 'latency', q] as const,
  uncertain: ['uncertain'] as const,
  traces: (q: Q) => ['traces', q] as const,
  tracesAll: ['traces'] as const,
  trace: (id: string) => ['trace', id] as const,
  audit: (q: Q) => ['audit', q] as const,
  auditAll: ['audit'] as const,
  settings: ['settings'] as const,
  health: ['health-deployments'] as const,
  evalScenarios: ['evals', 'scenarios'] as const,
  evalRuns: ['evals', 'runs'] as const,
  evalRun: (id: string) => ['evals', 'run', id] as const,
  evalsAll: ['evals'] as const,
};

const ACTIVE = new Set(['queued', 'running']);
export const isRunActive = (status: string | undefined) =>
  status !== undefined && ACTIVE.has(status);

export const useProviders = () =>
  useQuery({ queryKey: qk.providers, queryFn: ({ signal }) => api.listProviders(signal) });
export const useCredentials = () =>
  useQuery({ queryKey: qk.credentials, queryFn: ({ signal }) => api.listCredentials({}, signal) });
export const useCredentialModels = (id: string | null) =>
  useQuery({
    queryKey: qk.credentialModels(id ?? ''),
    queryFn: ({ signal }) => api.getCredentialModels(id ?? '', signal),
    enabled: Boolean(id),
  });
export const usePools = () =>
  useQuery({ queryKey: qk.pools, queryFn: ({ signal }) => api.listPools(signal) });
export const useModels = (q: Q = {}) =>
  useQuery({
    queryKey: qk.models(q),
    queryFn: ({ signal }) => api.listModels(q, signal),
    placeholderData: (prev) => prev,
  });
export const useRoutes = () =>
  useQuery({ queryKey: qk.routes, queryFn: ({ signal }) => api.listRoutes(signal) });
export const useRouteVersions = (id: string | null) =>
  useQuery({
    queryKey: qk.routeVersions(id ?? ''),
    queryFn: ({ signal }) => api.listRouteVersions(id ?? '', signal),
    enabled: Boolean(id),
  });
export const useProjects = () =>
  useQuery({ queryKey: qk.projects, queryFn: ({ signal }) => api.listProjects(signal) });
export const useKeys = (q: Q = {}) =>
  useQuery({ queryKey: qk.keys(q), queryFn: ({ signal }) => api.listKeys(q, signal) });
export const useLimits = () =>
  useQuery({ queryKey: qk.limits, queryFn: ({ signal }) => api.listLimits(signal) });
export const useLimitStatus = () =>
  useQuery({
    queryKey: qk.limitStatus,
    queryFn: ({ signal }) => api.getLimitStatus({}, signal),
    refetchInterval: 30_000,
  });
export const useUsage = (q: Q) =>
  useQuery({
    queryKey: qk.usage(q),
    queryFn: ({ signal }) => api.getUsageSummary(q, signal),
    placeholderData: (p) => p,
  });
/** Latency percentiles; refreshed every minute. Lives under the usage key (invalidated with it). */
export const useLatency = (q: Q = {}) =>
  useQuery({
    queryKey: qk.latency(q),
    queryFn: ({ signal }) => api.getLatency(q, signal),
    refetchInterval: 60_000,
    placeholderData: (p) => p,
  });
export const useUncertain = () =>
  useQuery({ queryKey: qk.uncertain, queryFn: ({ signal }) => api.listUncertain(signal) });
export const useTraces = (q: Q) =>
  useQuery({
    queryKey: qk.traces(q),
    queryFn: ({ signal }) => api.listTraces(q, signal),
    placeholderData: (p) => p,
  });
export const useTrace = (id: string) =>
  useQuery({ queryKey: qk.trace(id), queryFn: ({ signal }) => api.getTrace(id, signal) });
export const useAudit = (q: Q) =>
  useQuery({
    queryKey: qk.audit(q),
    queryFn: ({ signal }) => api.listAudit(q, signal),
    placeholderData: (p) => p,
  });
export const useDeploymentHealth = () =>
  useQuery({
    queryKey: qk.health,
    queryFn: ({ signal }) => api.getDeploymentHealth({}, signal),
    refetchInterval: 15_000,
  });
export const useEvalScenarios = () =>
  useQuery({
    queryKey: qk.evalScenarios,
    queryFn: ({ signal }) => api.listEvalScenarios(signal),
    staleTime: 60_000,
  });
/** Polls every 2 s while any run is queued or running. */
export const useEvalRuns = () =>
  useQuery({
    queryKey: qk.evalRuns,
    queryFn: ({ signal }) => api.listEvalRuns(signal),
    refetchInterval: (q) => (q.state.data?.items.some((r) => isRunActive(r.status)) ? 2000 : false),
  });
/** Polls every second while the run is queued or running. */
export const useEvalRun = (id: string) =>
  useQuery({
    queryKey: qk.evalRun(id),
    queryFn: ({ signal }) => api.getEvalRun(id, signal),
    refetchInterval: (q) => (isRunActive(q.state.data?.status) ? 1000 : false),
  });
export const useSettings = () =>
  useQuery({ queryKey: qk.settings, queryFn: ({ signal }) => api.getSettings(signal) });

export interface MutationOptions<TVars, TData> {
  /** Query keys (prefixes) to refetch after success. */
  invalidate?: QueryKey[];
  /** Toast title on success; a function receives the result. */
  success?: string | ((data: TData, vars: TVars) => string);
  /** Toast on failure (default true). Forms that show the error inline pass false. */
  errorToast?: boolean;
  /**
   * The variables or the result carry a secret (provider key, virtual key, password). The mutation is
   * garbage-collected as soon as no component observes it (gcTime 0) instead of after 5 minutes; callers
   * also call `reset()` once they have consumed the result (security review I4).
   */
  sensitive?: boolean;
}

/** useMutation + invalidation + success/error toasts, the pattern every write in the dashboard uses. */
export function useApiMutation<TVars, TData>(
  fn: (vars: TVars) => Promise<TData>,
  {
    invalidate = [],
    success,
    errorToast = true,
    sensitive = false,
  }: MutationOptions<TVars, TData> = {},
) {
  const qc = useQueryClient();
  const toast = useToast();
  return useMutation<TData, unknown, TVars>({
    mutationFn: fn,
    ...(sensitive ? { gcTime: 0 } : {}),
    onSuccess: async (data, vars) => {
      await Promise.all(invalidate.map((queryKey) => qc.invalidateQueries({ queryKey })));
      if (success)
        toast({
          tone: 'success',
          title: typeof success === 'function' ? success(data, vars) : success,
        });
    },
    onError: (error) => {
      if (!errorToast) return;
      const d = describeError(error);
      toast({
        tone: 'danger',
        title: d.message,
        description: [d.code, d.requestId].filter(Boolean).join(' · '),
      });
    },
  });
}
