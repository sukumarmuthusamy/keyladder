import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { getSession, login, logout, setupOwner } from './endpoints';
import type { LoginRequest, SetupRequest } from './types';

export const sessionKey = ['session'] as const;

/**
 * Session state. `authenticated` needs both the cookie and the stored request token; a valid cookie with a
 * missing or stale token comes back as `token_required` (→ sign in again in this tab).
 */
export function useSession() {
  return useQuery({
    queryKey: sessionKey,
    queryFn: ({ signal }) => getSession(signal),
    staleTime: 30_000,
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
  });
}

export function useLogin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: LoginRequest) => login(body),
    gcTime: 0, // variables hold the password; drop the mutation when the form unmounts (I4)
    onSuccess: (session) => {
      qc.setQueryData(sessionKey, { ...session, csrf_token: null });
    },
  });
}

export function useSetupOwner() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: SetupRequest) => setupOwner(body),
    gcTime: 0, // variables hold the setup token and password (I4)
    onSuccess: (session) => {
      qc.setQueryData(sessionKey, { ...session, csrf_token: null });
    },
  });
}

export function useLogout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => logout(),
    onSettled: () => {
      // Drop every cached admin response, not just the session.
      qc.clear();
    },
  });
}
