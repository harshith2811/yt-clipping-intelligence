/**
 * Cloud control-plane client: Supabase sign-in plus authenticated API calls.
 *
 * Only public values are compiled in. The access token lives in memory and the refresh
 * token in sessionStorage, so closing the tab signs out.
 */

const API = (process.env.NEXT_PUBLIC_CLOUD_API_URL || '').replace(/\/$/, '');
const SUPABASE = (process.env.NEXT_PUBLIC_SUPABASE_URL || '').replace(/\/$/, '');
const ANON = process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY || '';
const STORAGE_KEY = 'ytc.cloud.refresh';

export const cloudConfigured = Boolean(API && SUPABASE && ANON);
export const cloudApiUrl = API;

export class CloudError extends Error {
  constructor(
    public readonly status: number,
    public readonly code: string,
    message: string
  ) {
    super(message);
    this.name = 'CloudError';
  }
}

interface Session {
  accessToken: string;
  refreshToken: string;
  expiresAt: number;
  email: string;
}

let session: Session | null = null;
let refreshing: Promise<boolean> | null = null;
const listeners = new Set<() => void>();

export function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

export function currentEmail(): string | null {
  return session?.email ?? null;
}

function setSession(next: Session | null): void {
  session = next;
  try {
    if (next) sessionStorage.setItem(STORAGE_KEY, next.refreshToken);
    else sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Private mode: the session simply lasts until reload.
  }
  listeners.forEach((l) => l());
}

async function tokenRequest(grant: 'password' | 'refresh_token', body: Record<string, string>): Promise<void> {
  const res = await fetch(`${SUPABASE}/auth/v1/token?grant_type=${grant}`, {
    method: 'POST',
    headers: { apikey: ANON, 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new CloudError(res.status, 'AUTH_FAILED', data.error_description || data.msg || 'Sign-in failed');
  }
  setSession({
    accessToken: data.access_token,
    refreshToken: data.refresh_token,
    expiresAt: Date.now() + (data.expires_in - 60) * 1000,
    email: data.user?.email ?? '',
  });
}

export async function signIn(email: string, password: string): Promise<void> {
  await tokenRequest('password', { email, password });
}

export function signOut(): void {
  setSession(null);
}

/** Restore or renew the session. Concurrent callers share one request: refresh tokens are single-use. */
export function restore(): Promise<boolean> {
  if (session && session.expiresAt > Date.now()) return Promise.resolve(true);
  if (!cloudConfigured) return Promise.resolve(false);
  refreshing ??= (async () => {
    let refreshToken = session?.refreshToken ?? null;
    try {
      refreshToken ??= sessionStorage.getItem(STORAGE_KEY);
    } catch {
      // unavailable storage means no saved session
    }
    if (!refreshToken) return false;
    try {
      await tokenRequest('refresh_token', { refresh_token: refreshToken });
      return true;
    } catch (err) {
      // A network failure must not sign the user out; a refusal must.
      if (err instanceof CloudError) setSession(null);
      return false;
    }
  })().finally(() => {
    refreshing = null;
  });
  return refreshing;
}

async function request<T>(method: 'GET' | 'POST', path: string, body?: unknown): Promise<T> {
  if (!(await restore()) || !session) throw new CloudError(401, 'UNAUTHENTICATED', 'Please sign in');
  const res = await fetch(`${API}${path}`, {
    method,
    headers: {
      Authorization: `Bearer ${session.accessToken}`,
      ...(body === undefined ? {} : { 'Content-Type': 'application/json' }),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    if (res.status === 401) setSession(null);
    throw new CloudError(res.status, data?.error?.code ?? 'ERROR', data?.error?.message ?? `HTTP ${res.status}`);
  }
  return data as T;
}

export interface CloudWorkspace {
  id: string;
  name: string;
  role: 'owner' | 'admin' | 'editor' | 'viewer';
}

export interface CloudDevice {
  id: string;
  workspace_id: string;
  hostname: string;
  label: string | null;
  profile: string;
  capabilities: string[];
  lastSeenAt: string | null;
  isOnline: boolean;
  realtimeConnected: boolean;
  cpu: string | null;
  threads: number | null;
  ramGb: number | null;
  gpuName: string | null;
  vramMb: number | null;
  encoder: string | null;
  freeDiskGb: number | null;
}

export type CloudJobState =
  | 'QUEUED'
  | 'LEASED'
  | 'RUNNING'
  | 'SUCCEEDED'
  | 'FAILED'
  | 'RETRY_WAIT'
  | 'BLOCKED_RESOURCE'
  | 'BLOCKED_NETWORK'
  | 'BLOCKED_POLICY'
  | 'CANCELED';

export interface CloudJob {
  id: string;
  workspace_id: string;
  type: string;
  state: CloudJobState;
  stageMessage: string;
  priority: number;
  progressPercent: number;
  fenceSeq: number;
  requiredCapabilities: string[];
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
}

export interface PairStart {
  pairing_code: string;
  expires_at: string;
  api_base_url: string;
}

export const cloud = {
  workspaces: () => request<CloudWorkspace[]>('GET', '/api/v1/workspaces'),
  devices: () => request<CloudDevice[]>('GET', '/api/v1/devices'),
  jobs: () => request<CloudJob[]>('GET', '/api/v1/jobs'),
  startPairing: (workspaceId: string) =>
    request<PairStart>('POST', '/api/v1/devices/pair/start', { workspace_id: workspaceId }),
  cancelJob: (id: string) => request<{ status: string; state: CloudJobState }>('POST', `/api/v1/jobs/${id}/cancel`),
  createJob: (workspaceId: string, payload: unknown, priority = 5) =>
    request<{ job_id: string }>('POST', '/api/v1/jobs', { workspace_id: workspaceId, priority, payload }),
};
