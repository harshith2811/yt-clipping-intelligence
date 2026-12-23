'use client';

import * as React from 'react';
import { Card, CardContent } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import {
  ShieldCheck,
  CheckCircle2,
  AlertTriangle,
  XCircle,
  PlayCircle,
  Clock,
  RotateCw,
  UploadCloud,
  Plus,
} from 'lucide-react';
import { CloudGate } from '@/components/cloud/cloud-gate';
import {
  cloud,
  type ClipPreview,
  type CloudWorkspace,
  type PublishIntent,
  type PublishState,
} from '@/lib/cloud/client';
import { cn } from '@/lib/utils';
import { NewRequestDialog } from './new-request-dialog';

type Filter = 'action' | 'approved' | 'done' | 'all';

const FILTERS: { id: Filter; label: string; states: PublishState[] | null }[] = [
  { id: 'action', label: 'Needs a decision', states: ['REVIEW_REQUIRED', 'RECONCILE_REQUIRED'] },
  { id: 'approved', label: 'Approved / posting', states: ['APPROVED', 'PUBLISHING'] },
  { id: 'done', label: 'Finished', states: ['PUBLISHED', 'FAILED', 'CANCELED'] },
  { id: 'all', label: 'All', states: null },
];

const PLATFORM_LABEL: Record<PublishIntent['platform'], string> = {
  youtube: 'YouTube',
  instagram: 'Instagram',
  facebook: 'Facebook',
};

function formatBytes(n: number | null): string {
  if (!n) return '—';
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function StateBadge({ state }: { state: PublishState }) {
  switch (state) {
    case 'REVIEW_REQUIRED':
      return (
        <Badge variant="outline" className="text-[10px] text-amber-500 border-amber-500/40 bg-amber-500/10">
          <Clock className="w-3 h-3 mr-1 inline" /> NEEDS REVIEW
        </Badge>
      );
    case 'RECONCILE_REQUIRED':
      return (
        <Badge variant="outline" className="text-[10px] text-orange-400 border-orange-400/40 bg-orange-400/10">
          <AlertTriangle className="w-3 h-3 mr-1 inline" /> OUTCOME UNKNOWN
        </Badge>
      );
    case 'APPROVED':
      return (
        <Badge variant="outline" className="text-[10px] text-sky-400 border-sky-400/40 bg-sky-400/10">
          <ShieldCheck className="w-3 h-3 mr-1 inline" /> APPROVED
        </Badge>
      );
    case 'PUBLISHING':
      return (
        <Badge variant="default" className="text-[10px] bg-primary text-primary-foreground animate-pulse">
          <UploadCloud className="w-3 h-3 mr-1 inline" /> POSTING
        </Badge>
      );
    case 'PUBLISHED':
      return (
        <Badge variant="success" className="text-[10px]">
          <CheckCircle2 className="w-3 h-3 mr-1 inline" /> PUBLISHED
        </Badge>
      );
    case 'FAILED':
      return (
        <Badge variant="outline" className="text-[10px] text-rose-500 border-rose-500/40 bg-rose-500/10">
          <XCircle className="w-3 h-3 mr-1 inline" /> FAILED
        </Badge>
      );
    default:
      return (
        <Badge variant="outline" className="text-[10px] text-muted-foreground">
          <XCircle className="w-3 h-3 mr-1 inline" /> CANCELED
        </Badge>
      );
  }
}

export function ReviewView() {
  return <CloudGate>{({ workspace }) => <Review key={workspace.id} workspace={workspace} />}</CloudGate>;
}

function Review({ workspace }: { workspace: CloudWorkspace }) {
  const [intents, setIntents] = React.useState<PublishIntent[]>([]);
  const [loaded, setLoaded] = React.useState(false);
  const [filter, setFilter] = React.useState<Filter>('action');
  const [error, setError] = React.useState<string | null>(null);
  const [creating, setCreating] = React.useState(false);
  const canEdit = workspace.role !== 'viewer';

  const refresh = React.useCallback(async () => {
    try {
      setIntents(await cloud.intents(workspace.id));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load the review queue');
    } finally {
      setLoaded(true);
    }
  }, [workspace.id]);

  React.useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 10000);
    return () => clearInterval(timer);
  }, [refresh]);

  const wanted = FILTERS.find((f) => f.id === filter)?.states ?? null;
  const shown = wanted ? intents.filter((i) => wanted.includes(i.state)) : intents;
  const pending = intents.filter((i) => i.state === 'REVIEW_REQUIRED' || i.state === 'RECONCILE_REQUIRED').length;

  return (
    <div className="space-y-6">
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-foreground flex items-center gap-2.5">
            <ShieldCheck className="w-7 h-7 text-primary" />
            Publish Review
          </h1>
          <p className="text-xs sm:text-sm text-muted-foreground mt-1">
            Nothing is posted until someone here approves the exact rendered file and its title and description.
          </p>
        </div>
        <div className="flex items-center gap-2 self-start sm:self-auto">
          <Button variant="ghost" onClick={refresh} className="cursor-pointer gap-2">
            <RotateCw className="w-4 h-4" /> Refresh
          </Button>
          {canEdit && (
            <Button
              onClick={() => setCreating(true)}
              className="cursor-pointer gap-2 bg-primary hover:bg-primary/90 text-primary-foreground font-semibold"
            >
              <Plus className="w-4 h-4" /> New publish request
            </Button>
          )}
        </div>
      </div>

      {creating && (
        <NewRequestDialog workspaceId={workspace.id} onClose={() => setCreating(false)} onCreated={refresh} />
      )}

      {error && (
        <div role="alert" className="p-3 rounded-lg bg-destructive/10 border border-destructive/30 text-destructive text-sm">
          {error}
        </div>
      )}

      <div className="flex items-center gap-1.5 overflow-x-auto pb-1 text-xs" role="tablist" aria-label="Filter intents">
        {FILTERS.map((f) => (
          <button
            key={f.id}
            type="button"
            role="tab"
            aria-selected={filter === f.id}
            onClick={() => setFilter(f.id)}
            className={cn(
              'px-3 py-1 rounded-lg font-medium cursor-pointer transition-colors',
              filter === f.id
                ? 'bg-primary text-primary-foreground font-bold shadow-xs'
                : 'bg-muted/60 text-muted-foreground hover:bg-muted hover:text-foreground'
            )}
          >
            {f.label}
            {f.id === 'action' && pending > 0 && <span className="ml-1.5 font-mono">({pending})</span>}
          </button>
        ))}
      </div>

      <div className="space-y-3">
        {!loaded ? (
          <Card className="p-8 text-center text-muted-foreground border-dashed">
            <p className="text-sm">Loading the review queue…</p>
          </Card>
        ) : shown.length === 0 ? (
          <Card className="p-8 text-center text-muted-foreground border-dashed">
            <p className="text-sm">
              {filter === 'action' ? 'Nothing is waiting for a decision.' : 'No publish intents in this view.'}
            </p>
          </Card>
        ) : (
          shown.map((intent) => (
            <IntentCard key={intent.intent_id} intent={intent} workspaceId={workspace.id} onChanged={refresh} onError={setError} />
          ))
        )}
      </div>
    </div>
  );
}

function IntentCard({
  intent,
  workspaceId,
  onChanged,
  onError,
}: {
  intent: PublishIntent;
  workspaceId: string;
  onChanged: () => Promise<void>;
  onError: (message: string) => void;
}) {
  const [preview, setPreview] = React.useState<ClipPreview | null>(null);
  const [previewError, setPreviewError] = React.useState<string | null>(null);
  const [chosenSha, setChosenSha] = React.useState<string>(intent.artifacts[0]?.sha256 ?? '');
  const [checked, setChecked] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [videoId, setVideoId] = React.useState('');

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      await onChanged();
    } catch (err) {
      onError(err instanceof Error ? err.message : 'The action failed');
    } finally {
      setBusy(false);
    }
  };

  const loadPreview = async () => {
    setPreviewError(null);
    try {
      setPreview(await cloud.clipPreview(workspaceId, intent.clip_id));
    } catch (err) {
      setPreviewError(err instanceof Error ? err.message : 'Preview unavailable');
    }
  };

  const meta = intent.metadata;
  const artifact = intent.artifacts.find((a) => a.sha256 === chosenSha) ?? intent.artifacts[0];

  return (
    <Card className="bg-card/70 border-border/80 hover:border-border transition-all">
      <CardContent className="p-4 sm:p-5 space-y-4">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Badge variant="outline" className="text-[10px] font-semibold">
              {PLATFORM_LABEL[intent.platform]}
            </Badge>
            <span className="font-mono text-xs font-bold text-foreground">{intent.clip_id}</span>
            <span className="text-[11px] text-muted-foreground font-mono">→ {intent.destination_ref}</span>
          </div>
          <StateBadge state={intent.state} />
        </div>

        <div className="grid gap-4 md:grid-cols-[180px_1fr]">
          <div
            className={cn(
              'w-full max-w-[180px] rounded-lg overflow-hidden bg-muted border border-border flex items-center justify-center',
              preview || intent.has_preview ? 'aspect-[9/16]' : 'min-h-20'
            )}
          >
            {preview ? (
              <video
                src={preview.video.url}
                poster={preview.poster?.url}
                controls
                playsInline
                preload="metadata"
                className="w-full h-full object-contain bg-black"
                onError={() => {
                  // Signed links expire after a few minutes; ask for a fresh one.
                  setPreview(null);
                  setPreviewError('The preview link expired. Load it again.');
                }}
              />
            ) : intent.has_preview ? (
              <button
                type="button"
                onClick={loadPreview}
                className="flex flex-col items-center gap-1.5 text-muted-foreground hover:text-foreground cursor-pointer p-4 text-xs"
              >
                <PlayCircle className="w-9 h-9" />
                Watch preview
              </button>
            ) : (
              <p className="text-[11px] text-muted-foreground text-center p-3">
                No preview uploaded. Previews are kept for 24 hours.
              </p>
            )}
          </div>

          <div className="space-y-3 min-w-0">
            {previewError && <p className="text-xs text-rose-500">{previewError}</p>}
            <div>
              <p className="text-[10px] uppercase font-mono text-muted-foreground">Title</p>
              <p className="text-sm font-semibold text-foreground break-words">{meta.title || <em className="text-muted-foreground">none</em>}</p>
            </div>
            {(meta.description || meta.caption) && (
              <div>
                <p className="text-[10px] uppercase font-mono text-muted-foreground">{meta.caption ? 'Caption' : 'Description'}</p>
                <p className="text-xs text-foreground whitespace-pre-wrap break-words max-h-32 overflow-y-auto">
                  {meta.caption || meta.description}
                </p>
              </div>
            )}
            {(meta.tags?.length || meta.privacy) && (
              <div className="flex flex-wrap gap-1.5 items-center">
                {meta.privacy && (
                  <span className="px-2 py-0.5 rounded text-[10px] font-mono bg-muted border border-border/70">{meta.privacy}</span>
                )}
                {meta.tags?.map((t) => (
                  <span key={t} className="px-2 py-0.5 rounded text-[10px] bg-muted text-muted-foreground border border-border/70">
                    #{t}
                  </span>
                ))}
              </div>
            )}

            <div className="text-[11px] font-mono text-muted-foreground space-y-1">
              {intent.artifacts.length > 1 && intent.state === 'REVIEW_REQUIRED' ? (
                <fieldset className="space-y-1">
                  <legend className="mb-1">This clip was rendered more than once. Pick the file to post:</legend>
                  {intent.artifacts.map((a) => (
                    <label key={a.sha256} className="flex items-center gap-2 cursor-pointer">
                      <input
                        type="radio"
                        name={`sha-${intent.intent_id}`}
                        checked={chosenSha === a.sha256}
                        onChange={() => setChosenSha(a.sha256)}
                      />
                      {a.width}×{a.height} · {a.duration_s?.toFixed(1)} s · {formatBytes(a.byte_size)} · {a.sha256.slice(0, 12)}…
                    </label>
                  ))}
                </fieldset>
              ) : artifact ? (
                <p>
                  File: {artifact.width}×{artifact.height} · {artifact.duration_s?.toFixed(1)} s · {formatBytes(artifact.byte_size)} ·{' '}
                  <span title={intent.approved_sha256 ?? artifact.sha256}>{(intent.approved_sha256 ?? artifact.sha256).slice(0, 12)}…</span>
                </p>
              ) : (
                <p className="text-rose-500">The rendered file for this clip is no longer recorded; it cannot be approved.</p>
              )}
              {intent.approved_at && <p>Approved {new Date(intent.approved_at).toLocaleString()}</p>}
              {intent.provider_video_id && <p>Posted as {intent.provider_video_id}</p>}
              {intent.last_error?.message && <p className="text-orange-400">{intent.last_error.message}</p>}
            </div>
          </div>
        </div>

        {intent.can_edit && intent.state === 'REVIEW_REQUIRED' && (
          <div className="flex flex-col sm:flex-row sm:items-center gap-3 pt-1 border-t border-border/60">
            <label className="flex items-center gap-2 text-xs text-foreground cursor-pointer pt-3 sm:pt-3 flex-1">
              <input type="checkbox" checked={checked} onChange={(e) => setChecked(e.target.checked)} />
              I have checked this clip, its title and its description, and we have the right to post it.
            </label>
            <div className="flex gap-2 sm:pt-3">
              <Button
                variant="ghost"
                disabled={busy}
                onClick={() => act(() => cloud.cancelIntent(intent))}
                className="cursor-pointer text-rose-500 hover:text-rose-600 hover:bg-rose-500/10"
              >
                Reject
              </Button>
              <Button
                disabled={busy || !checked || !artifact}
                onClick={() => artifact && act(() => cloud.approveIntent(intent, artifact.sha256))}
                className="cursor-pointer bg-primary text-primary-foreground font-semibold"
              >
                Approve for {PLATFORM_LABEL[intent.platform]}
              </Button>
            </div>
          </div>
        )}

        {intent.can_edit && intent.state === 'APPROVED' && (
          <div className="flex justify-end pt-3 border-t border-border/60">
            <Button
              variant="ghost"
              disabled={busy}
              onClick={() => act(() => cloud.cancelIntent(intent))}
              className="cursor-pointer text-rose-500 hover:text-rose-600 hover:bg-rose-500/10"
            >
              Withdraw approval
            </Button>
          </div>
        )}

        {intent.can_edit && intent.state === 'RECONCILE_REQUIRED' && (
          <div className="space-y-3 pt-3 border-t border-border/60">
            <p className="text-xs text-foreground">
              Posting stopped before the platform confirmed the result, so the clip may or may not be live. Check{' '}
              {PLATFORM_LABEL[intent.platform]} and record what you find. Nothing is retried automatically.
            </p>
            <div className="flex flex-col sm:flex-row gap-2">
              <input
                value={videoId}
                onChange={(e) => setVideoId(e.target.value)}
                maxLength={128}
                placeholder="Post or video ID, if it is live"
                aria-label="Post or video ID"
                className="flex-1 px-3 py-2 rounded-lg bg-muted border border-border text-foreground text-xs font-mono"
              />
              <Button
                disabled={busy}
                onClick={() => act(() => cloud.resolveIntent(intent, 'PUBLISHED', videoId.trim() || undefined))}
                className="cursor-pointer bg-primary text-primary-foreground font-semibold"
              >
                It is live
              </Button>
              <Button
                variant="ghost"
                disabled={busy}
                onClick={() => act(() => cloud.resolveIntent(intent, 'FAILED'))}
                className="cursor-pointer"
              >
                It did not post
              </Button>
            </div>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
