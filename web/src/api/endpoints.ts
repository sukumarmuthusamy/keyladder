/**
 * Admin API endpoint functions, one per operation in the backend OpenAPI schema. Request/response types
 * come from schema.gen.ts via types.ts; free-form responses use untyped.ts.
 */
import { apiDownload, apiRequest, apiStream, setCsrfToken } from './client';
import type { QueryValue } from './client';
import type {
  Assignment,
  AssignmentIn,
  AuditEvent,
  BulkResult,
  Credential,
  CredentialCreate,
  CredentialTestResult,
  CredentialUpdate,
  CursorPage,
  EvalRun,
  EvalRunCreate,
  EvalRunDetail,
  EvalScenarioList,
  HealthOverview,
  LatencyReport,
  PlaygroundIn,
  PlaygroundOut,
  ProbeIn,
  ProbeOut,
  PurgeOut,
  CustomProviderCreate,
  DiscoverResult,
  DraftIn,
  KeyCreate,
  KeyUpdate,
  KeyWithToken,
  LedgerEntry,
  Limit,
  LimitCreate,
  LimitStatus,
  LimitUpdate,
  LoginRequest,
  MeOut,
  Model,
  ModelPatch,
  Page,
  Pool,
  PoolCreate,
  PoolUpdate,
  Project,
  ProjectCreate,
  ProjectUpdate,
  Provider,
  ProviderList,
  ProviderPatch,
  PublishCheckResult,
  PublishIn,
  ResolveIn,
  Route,
  RouteCreate,
  RouteUpdate,
  RouteVersion,
  SessionInfo,
  SessionOut,
  SettingsOut,
  SettingsPatch,
  SetupRequest,
  SimulateIn,
  TraceDetail,
  TraceSummary,
  UsageSummary,
  VirtualKey,
} from './types';
import type { EvalCompare, SimulateResult } from './untyped';

const A = '/admin/api';
type Q = Record<string, QueryValue | QueryValue[]>;
const enc = encodeURIComponent;

// ── auth ──────────────────────────────────────────────────────────────────────────────────────────

/** Session state. Never returns the request token (F14); a missing/stale token shows as token_required. */
export async function getSession(signal?: AbortSignal): Promise<SessionInfo> {
  const s = await apiRequest<SessionInfo>(`${A}/session`, { signal, redirectOn401: false });
  // A stored token the server no longer accepts is dropped so the login screen starts clean.
  if (!s.authenticated) setCsrfToken(null);
  return s;
}

/** Creates the owner and signs in; stores the returned request token. */
export async function setupOwner(body: SetupRequest): Promise<SessionInfo> {
  const s = await apiRequest<SessionInfo>(`${A}/setup`, {
    method: 'POST',
    body,
    redirectOn401: false,
  });
  setCsrfToken(s.csrf_token);
  return s;
}

export async function login(body: LoginRequest): Promise<SessionInfo> {
  const s = await apiRequest<SessionInfo>(`${A}/login`, {
    method: 'POST',
    body,
    redirectOn401: false,
  });
  setCsrfToken(s.csrf_token);
  return s;
}

/** Clears the stored request token whatever the outcome. */
export async function logout(): Promise<void> {
  try {
    await apiRequest(`${A}/logout`, { method: 'POST', redirectOn401: false });
  } finally {
    setCsrfToken(null);
  }
}

export const getMe = (signal?: AbortSignal) => apiRequest<MeOut>(`${A}/me`, { signal });
export const changePassword = (current: string, next: string) =>
  apiRequest(`${A}/me/password`, {
    method: 'POST',
    body: { current_password: current, new_password: next },
  });
export const listSessions = (signal?: AbortSignal) =>
  apiRequest<SessionOut[]>(`${A}/sessions`, { signal });
export const revokeSession = (id: string) =>
  apiRequest(`${A}/sessions/${enc(id)}`, { method: 'DELETE' });

// ── providers ─────────────────────────────────────────────────────────────────────────────────────

export const listProviders = (signal?: AbortSignal) =>
  apiRequest<ProviderList>(`${A}/providers`, { signal });
export const patchProvider = (slug: string, body: ProviderPatch) =>
  apiRequest<Provider>(`${A}/providers/${enc(slug)}`, { method: 'PATCH', body });
export const createCustomProvider = (body: CustomProviderCreate) =>
  apiRequest<Provider>(`${A}/providers/custom`, { method: 'POST', body });
export const deleteProvider = (slug: string) =>
  apiRequest(`${A}/providers/${enc(slug)}`, { method: 'DELETE' });

// ── credentials ───────────────────────────────────────────────────────────────────────────────────

export const listCredentials = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<Page<Credential>>(`${A}/credentials`, { query: { limit: 500, ...query }, signal });
export const createCredential = (body: CredentialCreate) =>
  apiRequest<Credential>(`${A}/credentials`, { method: 'POST', body });
export const updateCredential = (id: string, body: CredentialUpdate) =>
  apiRequest<Credential>(`${A}/credentials/${enc(id)}`, { method: 'PATCH', body });
export const deleteCredential = (id: string) =>
  apiRequest(`${A}/credentials/${enc(id)}`, { method: 'DELETE' });
export const enableCredential = (id: string) =>
  apiRequest<Credential>(`${A}/credentials/${enc(id)}/enable`, { method: 'POST' });
export const disableCredential = (id: string) =>
  apiRequest<Credential>(`${A}/credentials/${enc(id)}/disable`, { method: 'POST' });
export const rotateCredentialSecret = (id: string, secret: string) =>
  apiRequest<Credential>(`${A}/credentials/${enc(id)}/secret`, { method: 'PUT', body: { secret } });
export const testCredential = (id: string, modelId?: string | null) =>
  apiRequest<CredentialTestResult>(`${A}/credentials/${enc(id)}/test`, {
    method: 'POST',
    body: { model_id: modelId ?? null },
    timeoutMs: 60_000,
  });
export const discoverModels = (id: string) =>
  apiRequest<DiscoverResult>(`${A}/credentials/${enc(id)}/discover-models`, {
    method: 'POST',
    timeoutMs: 60_000,
  });
/** Atomic: every listed credential gets its new priority, or none does. */
export const reorderCredentials = (items: { id: string; priority: number }[]) =>
  apiRequest<Credential[]>(`${A}/credentials/reorder`, { method: 'POST', body: { items } });
export const importCredentials = (text: string, dryRun: boolean) =>
  apiRequest<BulkResult>(`${A}/credentials/import`, {
    method: 'POST',
    body: { text, dry_run: dryRun },
  });
export const getCredentialModels = (id: string, signal?: AbortSignal) =>
  apiRequest<Assignment[]>(`${A}/credentials/${enc(id)}/models`, { signal });
export const putCredentialModels = (id: string, items: AssignmentIn[]) =>
  apiRequest<Assignment[]>(`${A}/credentials/${enc(id)}/models`, {
    method: 'PUT',
    body: { items },
  });

// ── pools ─────────────────────────────────────────────────────────────────────────────────────────

export const listPools = (signal?: AbortSignal) =>
  apiRequest<Page<Pool>>(`${A}/pools`, { query: { limit: 500 }, signal });
export const createPool = (body: PoolCreate) =>
  apiRequest<Pool>(`${A}/pools`, { method: 'POST', body });
export const updatePool = (id: string, body: PoolUpdate) =>
  apiRequest<Pool>(`${A}/pools/${enc(id)}`, { method: 'PATCH', body });
export const deletePool = (id: string) => apiRequest(`${A}/pools/${enc(id)}`, { method: 'DELETE' });
export const attachToPool = (id: string, credentialIds: string[]) =>
  apiRequest(`${A}/pools/${enc(id)}/credentials`, {
    method: 'POST',
    body: { credential_ids: credentialIds },
  });
export const detachFromPool = (id: string, credentialId: string) =>
  apiRequest(`${A}/pools/${enc(id)}/credentials/${enc(credentialId)}`, { method: 'DELETE' });

// ── models ────────────────────────────────────────────────────────────────────────────────────────

export const listModels = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<Page<Model>>(`${A}/models`, { query: { limit: 500, ...query }, signal });
export const patchModel = (id: string, body: ModelPatch) =>
  apiRequest<Model>(`${A}/models/${enc(id)}`, { method: 'PATCH', body });
/**
 * Capability probes (same engine as `keyladder live-check --probe`). `dry_run` returns the plan without
 * any probe; running needs `consent: true`. Paid targets are refused server-side.
 */
export const probeModel = (id: string, body: ProbeIn) =>
  apiRequest<ProbeOut>(`${A}/models/${enc(id)}/probe`, {
    method: 'POST',
    body,
    timeoutMs: 300_000,
  });

// ── routes ────────────────────────────────────────────────────────────────────────────────────────

export const listRoutes = (signal?: AbortSignal) =>
  apiRequest<Page<Route>>(`${A}/routes`, { query: { limit: 500 }, signal });
export const createRoute = (body: RouteCreate) =>
  apiRequest<Route>(`${A}/routes`, { method: 'POST', body });
export const updateRoute = (id: string, body: RouteUpdate) =>
  apiRequest<Route>(`${A}/routes/${enc(id)}`, { method: 'PATCH', body });
export const deleteRoute = (id: string) =>
  apiRequest(`${A}/routes/${enc(id)}`, { method: 'DELETE' });
export const listRouteVersions = (id: string, signal?: AbortSignal) =>
  apiRequest<RouteVersion[]>(`${A}/routes/${enc(id)}/versions`, { signal });
/** Save the route's draft: never routed until published (ADR 0010). */
export const saveRouteDraft = (id: string, body: DraftIn) =>
  apiRequest<Route>(`${A}/routes/${enc(id)}/draft`, { method: 'PUT', body });
export const discardRouteDraft = (id: string) =>
  apiRequest<Route>(`${A}/routes/${enc(id)}/draft`, { method: 'DELETE' });
/** Publish validation + synthetic checks on the saved draft, without publishing. */
export const checkRouteDraft = (id: string, projectId?: string) =>
  apiRequest<PublishCheckResult>(`${A}/routes/${enc(id)}/draft/check`, {
    method: 'POST',
    body: projectId ? { project_id: projectId } : {},
  });
/** Publish the saved draft (comment required); 422 publish_checks_failed lists every check. */
export const publishRoute = (id: string, body: PublishIn) =>
  apiRequest<Route>(`${A}/routes/${enc(id)}/publish`, { method: 'POST', body });
export const rollbackRoute = (id: string, version: number, comment: string) =>
  apiRequest<Route>(`${A}/routes/${enc(id)}/rollback`, {
    method: 'POST',
    body: { version, comment },
  });

// ── simulate ──────────────────────────────────────────────────────────────────────────────────────

/** Dry run: same routing and read-only admission as a real request; no upstream call, no ledger write. */
export const simulate = (body: SimulateIn) =>
  apiRequest<SimulateResult>(`${A}/simulate`, { method: 'POST', body });

// ── projects & keys ───────────────────────────────────────────────────────────────────────────────

export const listProjects = (signal?: AbortSignal) =>
  apiRequest<Page<Project>>(`${A}/projects`, { query: { limit: 500 }, signal });
export const createProject = (body: ProjectCreate) =>
  apiRequest<Project>(`${A}/projects`, { method: 'POST', body });
export const updateProject = (id: string, body: ProjectUpdate) =>
  apiRequest<Project>(`${A}/projects/${enc(id)}`, { method: 'PATCH', body });
export const deleteProject = (id: string) =>
  apiRequest(`${A}/projects/${enc(id)}`, { method: 'DELETE' });

export const listKeys = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<Page<VirtualKey>>(`${A}/keys`, { query: { limit: 500, ...query }, signal });
/** The response carries the plaintext token exactly once. Never cache or store it. */
export const createKey = (body: KeyCreate) =>
  apiRequest<KeyWithToken>(`${A}/keys`, { method: 'POST', body });
export const updateKey = (id: string, body: KeyUpdate) =>
  apiRequest<VirtualKey>(`${A}/keys/${enc(id)}`, { method: 'PATCH', body });
export const revokeKey = (id: string) =>
  apiRequest<VirtualKey>(`${A}/keys/${enc(id)}/revoke`, { method: 'POST' });
export const rotateKey = (id: string, graceSeconds: number) =>
  apiRequest<KeyWithToken>(`${A}/keys/${enc(id)}/rotate`, {
    method: 'POST',
    body: { grace_seconds: graceSeconds },
  });

// ── limits & usage ────────────────────────────────────────────────────────────────────────────────

export const listLimits = (signal?: AbortSignal) =>
  apiRequest<Page<Limit>>(`${A}/limits`, { query: { limit: 500 }, signal });
export const createLimit = (body: LimitCreate) =>
  apiRequest<Limit>(`${A}/limits`, { method: 'POST', body });
export const updateLimit = (id: string, body: LimitUpdate) =>
  apiRequest<Limit>(`${A}/limits/${enc(id)}`, { method: 'PATCH', body });
export const deleteLimit = (id: string) =>
  apiRequest(`${A}/limits/${enc(id)}`, { method: 'DELETE' });
export const getLimitStatus = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<LimitStatus[]>(`${A}/usage/limits`, {
    query: { include_disabled: true, ...query },
    signal,
  });
export const getUsageSummary = (query: Q, signal?: AbortSignal) =>
  apiRequest<UsageSummary>(`${A}/usage/summary`, { query, signal });
/** p50/p95 latency, upstream time and gateway overhead (default window: the last 24 h). */
export const getLatency = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<LatencyReport>(`${A}/usage/latency`, { query, signal });
export const listUncertain = (signal?: AbortSignal) =>
  apiRequest<LedgerEntry[]>(`${A}/ledger/uncertain`, { query: { limit: 1000 }, signal });
export const resolveLedgerEntry = (id: string, body: ResolveIn) =>
  apiRequest<LedgerEntry>(`${A}/ledger/${enc(id)}/resolve`, { method: 'POST', body });
export const reconcileLedger = () =>
  apiRequest<Record<string, number>>(`${A}/ledger/reconcile`, { method: 'POST' });

// ── observe ───────────────────────────────────────────────────────────────────────────────────────

export const listTraces = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<CursorPage<TraceSummary>>(`${A}/traces`, { query, signal });
export const getTrace = (id: string, signal?: AbortSignal) =>
  apiRequest<TraceDetail>(`${A}/traces/${enc(id)}`, { signal });
export const listAudit = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<CursorPage<AuditEvent>>(`${A}/audit`, { query, signal });
/** JSON Lines, metadata only (never captured content or secrets); audited server-side. */
export const exportTraces = (query: Q = {}) => apiDownload(`${A}/traces/export`, query);
export const exportAudit = (query: Q = {}) => apiDownload(`${A}/audit/export`, query);

export const getDeploymentHealth = (query: Q = {}, signal?: AbortSignal) =>
  apiRequest<HealthOverview>(`${A}/health/deployments`, { query, signal });

/**
 * Runs a real chat completion through the /v1 pipeline as a project (no virtual key in the browser).
 * Counts against the project's limits and may reach a real provider.
 */
export const runPlayground = (body: PlaygroundIn, signal?: AbortSignal) =>
  apiRequest<PlaygroundOut>(`${A}/playground`, {
    method: 'POST',
    body: { ...body, stream: false },
    signal,
    timeoutMs: 180_000,
  });
/** The same request with `stream: true`: returns the SSE response (status already checked). */
export const streamPlayground = (body: PlaygroundIn, signal?: AbortSignal) =>
  apiStream(`${A}/playground`, { ...body, stream: true }, signal);

// ── settings & system ─────────────────────────────────────────────────────────────────────────────

export const getSettings = (signal?: AbortSignal) =>
  apiRequest<SettingsOut>(`${A}/settings`, { signal });
export const patchSettings = (body: SettingsPatch) =>
  apiRequest<SettingsOut>(`${A}/settings`, { method: 'PATCH', body });
/** Delete every captured-content row now (trace metadata stays). */
export const purgeContent = () => apiRequest<PurgeOut>(`${A}/content/purge`, { method: 'POST' });
export const removeDemo = () =>
  apiRequest<Record<string, unknown>>(`${A}/demo`, { method: 'DELETE' });

// ── eval lab ──────────────────────────────────────────────────────────────────────────────────────

const E = `${A}/evals`;
export const listEvalScenarios = (signal?: AbortSignal) =>
  apiRequest<EvalScenarioList>(`${E}/scenarios`, { signal });
/** 202; 409 while another run is active; 400 when nothing matches or the load cap is exceeded. */
export const startEvalRun = (body: EvalRunCreate) =>
  apiRequest<EvalRun>(`${E}/runs`, { method: 'POST', body });
export const listEvalRuns = (signal?: AbortSignal) =>
  apiRequest<Page<EvalRun>>(`${E}/runs`, { query: { limit: 50, offset: 0 }, signal });
export const getEvalRun = (id: string, signal?: AbortSignal) =>
  apiRequest<EvalRunDetail>(`${E}/runs/${enc(id)}`, { signal });
export const cancelEvalRun = (id: string) =>
  apiRequest<EvalRun>(`${E}/runs/${enc(id)}/cancel`, { method: 'POST' });
export const deleteEvalRun = (id: string) =>
  apiRequest(`${E}/runs/${enc(id)}`, { method: 'DELETE' });
export const compareEvalRuns = (a: string, b: string, signal?: AbortSignal) =>
  apiRequest<EvalCompare>(`${E}/compare`, { query: { a, b }, signal });
/** Report as a file (json | md | html). The HTML is only ever saved, never rendered in the dashboard. */
export const downloadEvalReport = (id: string, format: 'json' | 'md' | 'html') =>
  apiDownload(`${E}/runs/${enc(id)}/report`, { format });
