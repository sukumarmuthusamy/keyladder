/**
 * Protocol types. Everything here comes from the backend's OpenAPI schema (schema.gen.ts, regenerated with
 * `npm run gen:api` after `uv run python scripts/export_openapi.py`). The only hand-written shapes are in
 * untyped.ts, for endpoints whose OpenAPI response is a free-form object.
 */
import type { components } from './schema.gen';

type S = components['schemas'];

export type SessionInfo = S['SessionInfo'];
export type SetupRequest = S['SetupRequest'];
export type LoginRequest = S['LoginRequest'];
export type MeOut = S['MeOut'];
export type SessionOut = S['SessionOut'];

export type Provider = S['ProviderOut'];
export type ProviderList = S['ProviderList'];
export type ProviderPatch = S['ProviderPatch'];
export type CustomProviderCreate = S['CustomProviderCreate'];

export type Credential = S['CredentialOut'];
export type CredentialCreate = S['CredentialCreate'];
export type CredentialUpdate = S['CredentialUpdate'];
export type CredentialTestResult = S['TestOut'];
export type DiscoverResult = S['DiscoverOut'];
export type BulkResult = S['BulkResult'];
export type BulkLineResult = S['BulkLineResult'];
export type Assignment = S['AssignmentOut'];
export type AssignmentIn = S['AssignmentIn'];

export type Pool = S['PoolOut'];
export type PoolCreate = S['PoolCreate'];
export type PoolUpdate = S['PoolUpdate'];

export type Model = S['ModelOut'];
export type ModelPatch = S['ModelPatch'];
export type ModelOverrides = S['ModelOverrides'];
export type PricingIn = S['PricingIn'];
export type CapabilityIn = S['CapabilityIn'];

export type Route = S['RouteOut'];
export type RouteCreate = S['RouteCreate'];
export type RouteUpdate = S['RouteUpdate'];
export type RouteVersion = S['VersionOut'];

export type Project = S['ProjectOut'];
export type ProjectCreate = S['ProjectCreate'];
export type ProjectUpdate = S['ProjectUpdate'];

export type VirtualKey = S['KeyOut'];
export type KeyCreate = S['KeyCreate'];
export type KeyUpdate = S['KeyUpdate'];
export type KeyWithToken = S['KeyWithToken'];

export type Limit = S['LimitOut'];
export type LimitCreate = S['LimitCreate'];
export type LimitUpdate = S['LimitUpdate'];
export type LimitStatus = S['LimitStatusOut'];
export type LimitScope = LimitCreate['scope_type'];
export type LimitMetric = LimitCreate['metric'];
export type LimitWindow = LimitCreate['window_kind'];

export type UsageSummary = S['UsageSummaryOut'];
export type UsageGroup = S['UsageGroupOut'];
export type LedgerEntry = S['LedgerEntryOut'];
export type ResolveIn = S['ResolveIn'];

export type TraceSummary = S['TraceSummary'];
export type TraceDetail = S['TraceDetail'];
export type Attempt = S['AttemptOut'];
export type AuditEvent = S['AuditOut'];
export type CursorPage<T> = { items: T[]; next_cursor: string | null };
export type Page<T> = { items: T[]; total: number; limit: number; offset: number };

export type SettingsOut = S['SettingsOut'];
export type SettingsPatch = S['SettingsPatch'];
export type SimulateIn = S['SimulateIn'];
export type ImportResult = S['ImportResult'];

export type HealthOverview = S['HealthOverview'];
export type DeploymentHealth = S['DeploymentHealthOut'];
export type PoolHealth = S['PoolHealthOut'];
export type ProviderHealth = S['ProviderHealthOut'];
export type PlaygroundIn = S['PlaygroundIn'];
export type PlaygroundOut = S['PlaygroundOut'];

export type EvalScenario = S['ScenarioOut'];
export type EvalScenarioList = S['ScenarioList'];
export type EvalRunCreate = S['RunCreate'];
export type EvalRun = S['RunSummary'];
export type EvalRunDetail = S['RunDetail'];
export type EvalRunStatus = EvalRun['status'];
