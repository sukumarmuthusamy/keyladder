import { useMemo } from 'react';
import { useCredentials, useKeys, useModels, useProjects } from './queries';

/** id → display name for credentials, models, projects and keys (falls back to a short id). */
export function useNameLookups() {
  const credentials = useCredentials();
  const models = useModels();
  const projects = useProjects();
  const keys = useKeys({ include_revoked: true });
  return useMemo(
    () => ({
      credential: (id: string | null | undefined) =>
        credentials.data?.items.find((c) => c.id === id)?.name ?? (id ? id.slice(-6) : '—'),
      model: (id: string | null | undefined) => {
        const m = models.data?.items.find((x) => x.id === id);
        return m ? m.model_id : id ? id.slice(-6) : '—';
      },
      project: (id: string | null | undefined) =>
        projects.data?.items.find((p) => p.id === id)?.name ?? id ?? '—',
      key: (id: string | null | undefined) =>
        keys.data?.items.find((k) => k.id === id)?.name ?? id ?? '—',
    }),
    [credentials.data, models.data, projects.data, keys.data],
  );
}
