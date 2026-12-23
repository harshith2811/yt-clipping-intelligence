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

export type PublishState =
  | 'REVIEW_REQUIRED'
  | 'APPROVED'
  | 'PUBLISHING'
  | 'PUBLISHED'
  | 'RECONCILE_REQUIRED'
  | 'FAILED'
  | 'CANCELED';

export interface RenderedArtifact {
  sha256: string;
  duration_s: number | null;
  width: number | null;
  height: number | null;
  byte_size: number | null;
}

export interface PublishIntent {
  intent_id: string;
  workspace_id: string;
  job_id: string | null;
  clip_id: string;
  platform: 'youtube' | 'instagram' | 'facebook';
  destination_ref: string;
  state: PublishState;
  metadata: { title?: string; description?: string; caption?: string; tags?: string[]; privacy?: string };
  /** Hash of exactly the metadata above; approval sends it back unchanged. */
  metadata_hash: string;
  artifacts: RenderedArtifact[];
  approved_sha256: string | null;
  approved_by: string | null;
  approved_at: string | null;
  provider_video_id: string | null;
  last_error: { code?: string; message?: string } | null;
  has_preview: boolean;
  can_edit: boolean;
  created_at: string;
  updated_at: string;
}

export interface PreviewMedia {
  url: string;
  width: number;
  height: number;
  duration_s: number | null;
  sha256: string;
}

export interface ClipPreview {
  expires_in: number;
  video: PreviewMedia;
  poster?: PreviewMedia;
}

export interface RenderedClip {
  clip_id: string;
  job_id: string;
  finished_at: string | null;
  sha256: string | null;
  duration_s: number | null;
  width: number | null;
  height: number | null;
  byte_size: number | null;
  has_preview: boolean;
  live_intents: { platform: PublishIntent['platform']; destination_ref: string; state: PublishState }[];
}

export interface NewIntent {
  platform: PublishIntent['platform'];
  destination_ref: string;
  metadata: PublishIntent['metadata'];
}

const clipPath = (clipId: string) => `/api/v1/clips/${encodeURIComponent(clipId)}`;

export const cloud = {
  workspaces: () => request<CloudWorkspace[]>('GET', '/api/v1/workspaces'),
  devices: () => request<CloudDevice[]>('GET', '/api/v1/devices'),
  jobs: () => request<CloudJob[]>('GET', '/api/v1/jobs'),
  startPairing: (workspaceId: string) =>
    request<PairStart>('POST', '/api/v1/devices/pair/start', { workspace_id: workspaceId }),
  cancelJob: (id: string) => request<{ status: string; state: CloudJobState }>('POST', `/api/v1/jobs/${id}/cancel`),
  createJob: (workspaceId: string, payload: unknown, priority = 5) =>
    request<{ job_id: string }>('POST', '/api/v1/jobs', { workspace_id: workspaceId, priority, payload }),
  clips: (workspaceId: string) =>
    request<RenderedClip[]>('GET', `/api/v1/clips?workspace_id=${encodeURIComponent(workspaceId)}`),
  createIntent: (workspaceId: string, clipId: string, intent: NewIntent) =>
    request<{ intent_id: string; metadata_hash: string }>('POST', `${clipPath(clipId)}/intents`, {
      workspace_id: workspaceId,
      ...intent,
    }),
  intents: (workspaceId: string) =>
    request<PublishIntent[]>('GET', `/api/v1/clips/intents?workspace_id=${encodeURIComponent(workspaceId)}`),
  clipPreview: (workspaceId: string, clipId: string) =>
    request<ClipPreview>('GET', `${clipPath(clipId)}/preview?workspace_id=${encodeURIComponent(workspaceId)}`),
  approveIntent: (intent: PublishIntent, artifactSha256: string) =>
    request<{ approved: boolean }>('POST', `${clipPath(intent.clip_id)}/approve`, {
      intent_id: intent.intent_id,
      artifact_sha256: artifactSha256,
      metadata_hash: intent.metadata_hash,
    }),
  cancelIntent: (intent: PublishIntent) =>
    request<{ state: PublishState }>('POST', `${clipPath(intent.clip_id)}/cancel`, { intent_id: intent.intent_id }),
  resolveIntent: (intent: PublishIntent, outcome: 'PUBLISHED' | 'FAILED', providerVideoId?: string) =>
    request<{ state: PublishState }>('POST', `${clipPath(intent.clip_id)}/resolve`, {
      intent_id: intent.intent_id,
      outcome,
      ...(providerVideoId ? { provider_video_id: providerVideoId } : {}),
    }),
};
