'use client';

import * as React from 'react';
import { createPortal } from 'react-dom';
import { Button } from '@/components/ui/button';
import { Plus } from 'lucide-react';
import { cloud, type NewIntent, type PublishIntent, type RenderedClip } from '@/lib/cloud/client';

type Platform = PublishIntent['platform'];

/** What each edge uploader reads (packages/ytc_backends/.../publishing/backend.py). */
const PLATFORMS: { id: Platform; label: string; destinationHelp: string; destinationDefault: string }[] = [
  {
    id: 'youtube',
    label: 'YouTube Shorts',
    destinationHelp: 'The channel credential name on the edge device; "default" uses the youtube_token secret.',
    destinationDefault: 'default',
  },
  {
    id: 'instagram',
    label: 'Instagram Reels',
    destinationHelp: 'The Instagram business account ID to post to.',
    destinationDefault: '',
  },
  {
    id: 'facebook',
    label: 'Facebook Reels',
    destinationHelp: 'The Facebook Page ID to post to.',
    destinationDefault: '',
  },
];

const field = 'w-full px-3 py-2 rounded-lg bg-muted border border-border text-foreground text-xs';

function describe(c: RenderedClip): string {
  const size = c.width && c.height ? `${c.width}×${c.height}` : 'unknown size';
  const length = c.duration_s ? `${c.duration_s.toFixed(1)} s` : '';
  const when = c.finished_at ? new Date(c.finished_at).toLocaleString() : '';
  return [c.clip_id, size, length, when].filter(Boolean).join(' · ');
}

export function NewRequestDialog({
  workspaceId,
  onClose,
  onCreated,
}: {
  workspaceId: string;
  onClose: () => void;
  onCreated: () => Promise<void>;
}) {
  const [clips, setClips] = React.useState<RenderedClip[] | null>(null);
  const [clipId, setClipId] = React.useState('');
  const [platform, setPlatform] = React.useState<Platform>('youtube');
  const [destination, setDestination] = React.useState('default');
  const [title, setTitle] = React.useState('');
  const [description, setDescription] = React.useState('');
  const [caption, setCaption] = React.useState('');
  const [tags, setTags] = React.useState('');
  const [privacy, setPrivacy] = React.useState('private');
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  React.useEffect(() => {
    cloud
      .clips(workspaceId)
      .then((list) => {
        // One entry per clip: the newest render.
        const seen = new Set<string>();
        const unique = list.filter((c) => (seen.has(c.clip_id) ? false : (seen.add(c.clip_id), true)));
        setClips(unique);
        if (unique[0]) setClipId(unique[0].clip_id);
      })
      .catch((err) => setError(err instanceof Error ? err.message : 'Could not load rendered clips'));
  }, [workspaceId]);

  const spec = PLATFORMS.find((p) => p.id === platform)!;
  const clip = clips?.find((c) => c.clip_id === clipId);
  const taken = clip?.live_intents.some((i) => i.platform === platform && i.destination_ref === destination.trim());

  const metadata = (): NewIntent['metadata'] => {
    if (platform === 'instagram') return { caption: caption.trim() };
    const base = { title: title.trim(), description: description.trim() };
    if (platform === 'facebook') return base;
    const tagList = tags
      .split(',')
      .map((t) => t.trim().replace(/^#/, ''))
      .filter(Boolean);
    return { ...base, privacy, ...(tagList.length ? { tags: tagList } : {}) };
  };

  const complete =
    Boolean(clipId) &&
    destination.trim().length > 0 &&
    (platform === 'instagram' ? caption.trim().length > 0 : title.trim().length > 0);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await cloud.createIntent(workspaceId, clipId, { platform, destination_ref: destination.trim(), metadata: metadata() });
      await onCreated();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not create the request');
    } finally {
      setBusy(false);
    }
  };

  // Portal to <body>: the page content forms its own stacking context below the sticky header.
  return createPortal(
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="new-request-title"
      className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm"
    >
      <div className="w-full max-w-lg max-h-[90vh] overflow-y-auto bg-card border border-border rounded-2xl shadow-2xl p-6 space-y-4">
        <h3 id="new-request-title" className="font-bold text-lg text-foreground flex items-center gap-2">
          <Plus className="w-5 h-5 text-primary" /> New publish request
        </h3>
        <p className="text-xs text-muted-foreground">
          This only queues the clip for review. Nothing is posted until someone approves it.
        </p>

        {error && (
          <div role="alert" className="p-2.5 rounded-lg bg-destructive/10 border border-destructive/30 text-destructive text-xs">
            {error}
          </div>
        )}

        {clips === null && !error ? (
          <p className="text-xs text-muted-foreground">Loading rendered clips…</p>
        ) : clips && clips.length === 0 ? (
          <p className="text-xs text-muted-foreground">
            No rendered clips in this workspace yet. Clips appear here once a render job on an edge device succeeds.
          </p>
        ) : (
          <div className="space-y-3">
            <div>
              <label htmlFor="nr-clip" className="text-xs font-medium text-foreground block mb-1">Clip</label>
              <select id="nr-clip" value={clipId} onChange={(e) => setClipId(e.target.value)} className={`${field} font-mono`}>
                {clips?.map((c) => (
                  <option key={c.clip_id} value={c.clip_id}>
                    {describe(c)}
                  </option>
                ))}
              </select>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label htmlFor="nr-platform" className="text-xs font-medium text-foreground block mb-1">Platform</label>
                <select
                  id="nr-platform"
                  value={platform}
                  onChange={(e) => {
                    const next = e.target.value as Platform;
                    setPlatform(next);
                    setDestination(PLATFORMS.find((p) => p.id === next)!.destinationDefault);
                  }}
                  className={field}
                >
                  {PLATFORMS.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.label}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label htmlFor="nr-dest" className="text-xs font-medium text-foreground block mb-1">Destination</label>
                <input
                  id="nr-dest"
                  value={destination}
                  maxLength={128}
                  onChange={(e) => setDestination(e.target.value)}
                  className={`${field} font-mono`}
                />
              </div>
            </div>
            <p className="text-[11px] text-muted-foreground -mt-1">{spec.destinationHelp}</p>
            {taken && (
              <p className="text-[11px] text-amber-500">
                This clip already has an open request for that destination. Reject it first to replace it.
              </p>
            )}

            {platform === 'instagram' ? (
              <div>
                <label htmlFor="nr-caption" className="text-xs font-medium text-foreground block mb-1">Caption</label>
                <textarea
                  id="nr-caption"
                  value={caption}
                  maxLength={2200}
                  rows={4}
                  onChange={(e) => setCaption(e.target.value)}
                  className={field}
                />
              </div>
            ) : (
              <>
                <div>
                  <label htmlFor="nr-title" className="text-xs font-medium text-foreground block mb-1">Title</label>
                  <input
                    id="nr-title"
                    value={title}
                    maxLength={100}
                    onChange={(e) => setTitle(e.target.value)}
                    className={field}
                  />
                </div>
                <div>
                  <label htmlFor="nr-desc" className="text-xs font-medium text-foreground block mb-1">Description</label>
                  <textarea
                    id="nr-desc"
                    value={description}
                    maxLength={5000}
                    rows={3}
                    onChange={(e) => setDescription(e.target.value)}
                    className={field}
                  />
                </div>
              </>
            )}

            {platform === 'youtube' && (
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label htmlFor="nr-tags" className="text-xs font-medium text-foreground block mb-1">Tags (comma separated)</label>
                  <input id="nr-tags" value={tags} onChange={(e) => setTags(e.target.value)} className={field} />
                </div>
                <div>
                  <label htmlFor="nr-privacy" className="text-xs font-medium text-foreground block mb-1">Visibility</label>
                  <select id="nr-privacy" value={privacy} onChange={(e) => setPrivacy(e.target.value)} className={field}>
                    <option value="private">Private</option>
                    <option value="unlisted">Unlisted</option>
                    <option value="public">Public</option>
                  </select>
                </div>
              </div>
            )}
          </div>
        )}

        <div className="flex justify-end gap-2 pt-2">
          <Button variant="ghost" onClick={onClose} className="cursor-pointer">
            Close
          </Button>
          <Button
            onClick={submit}
            disabled={busy || !complete || taken}
            className="cursor-pointer bg-primary text-primary-foreground font-semibold"
          >
            Send for review
          </Button>
        </div>
      </div>
    </div>,
    document.body
  );
}
