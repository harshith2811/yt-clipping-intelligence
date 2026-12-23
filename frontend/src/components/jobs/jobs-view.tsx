'use client';

import * as React from 'react';
import { Card, CardContent } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import {
  ListOrdered,
  Plus,
  CheckCircle2,
  AlertCircle,
  Clock,
  RotateCw,
  XCircle,
  Filter,
} from 'lucide-react';
import { CloudGate } from '@/components/cloud/cloud-gate';
import { cloud, type CloudJob, type CloudJobState, type CloudWorkspace } from '@/lib/cloud/client';
import { cn } from '@/lib/utils';

const TERMINAL: CloudJobState[] = ['SUCCEEDED', 'FAILED', 'CANCELED'];

/** A complete JobSpec: every step reads the downloaded source. */
function buildJobSpec(url: string, capability: string) {
  const steps: Record<string, unknown>[] = [
    { id: 'probe', capability: 'media.probe', inputs: { video_path: '@source' } },
  ];
  if (capability.startsWith('asr.')) {
    steps.push({ id: 'work', capability, inputs: { audio_path: '@source' }, depends_on: ['probe'], timeout_s: 7200, gpu_exclusive: capability.endsWith('cuda') });
  } else if (capability.startsWith('vision.')) {
    steps.push({ id: 'work', capability, inputs: { video_path: '@source' }, depends_on: ['probe'], timeout_s: 3600 });
  } else if (capability.startsWith('render.')) {
    steps.push({ id: 'work', capability, inputs: { video_path: '@source', duration_s: 60 }, depends_on: ['probe'], timeout_s: 3600, gpu_exclusive: capability.endsWith('nvenc') });
  }
  return { spec_version: 1, source: { kind: 'url', uri: url }, steps };
}

export function JobsView() {
  return <CloudGate>{({ workspace }) => <Jobs key={workspace.id} workspace={workspace} />}</CloudGate>;
}

function Jobs({ workspace }: { workspace: CloudWorkspace }) {
  const [filterState, setFilterState] = React.useState<string>('all');
  const [isEnqueueModalOpen, setIsEnqueueModalOpen] = React.useState(false);
  const [customCapability, setCustomCapability] = React.useState('render.h264.nvenc');
  const [sourceUrl, setSourceUrl] = React.useState('');
  const [jobs, setJobs] = React.useState<CloudJob[]>([]);
  const [error, setError] = React.useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = React.useState(false);
  const canEdit = workspace.role !== 'viewer';

  const fetchJobs = React.useCallback(async () => {
    try {
      const list = await cloud.jobs();
      setJobs(list.filter((j) => j.workspace_id === workspace.id));
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load jobs');
    }
  }, [workspace.id]);

  React.useEffect(() => {
    fetchJobs();
    const interval = setInterval(fetchJobs, 5000);
    return () => clearInterval(interval);
  }, [fetchJobs]);

  const filteredJobs = jobs.filter((j) => {
    if (filterState === 'all') return true;
    if (filterState === 'running') return j.state === 'RUNNING' || j.state === 'LEASED';
    if (filterState === 'blocked') return j.state.startsWith('BLOCKED_');
    return j.state.toLowerCase() === filterState;
  });

  const handleCancelJob = async (jobId: string) => {
    try {
      await cloud.cancelJob(jobId);
      // Show what the server says: a running job is canceled only once the node has stopped it.
      await fetchJobs();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not cancel the job');
    }
  };

  const handleEnqueue = async () => {
    setIsSubmitting(true);
    try {
      await cloud.createJob(workspace.id, buildJobSpec(sourceUrl.trim(), customCapability));
      setIsEnqueueModalOpen(false);
      setSourceUrl('');
      await fetchJobs();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not create the job');
    } finally {
      setIsSubmitting(false);
    }
  };

  const getStateBadge = (state: CloudJobState) => {
    switch (state) {
      case 'RUNNING':
        return (
          <Badge variant="default" className="bg-primary text-primary-foreground animate-pulse text-[10px]">
            <RotateCw className="w-3 h-3 mr-1 inline animate-spin" /> RUNNING
          </Badge>
        );
      case 'SUCCEEDED':
        return (
          <Badge variant="success" className="text-[10px]">
            <CheckCircle2 className="w-3 h-3 mr-1 inline" /> SUCCEEDED
          </Badge>
        );
      case 'QUEUED':
        return (
          <Badge variant="outline" className="text-[10px] text-amber-500 border-amber-500/40 bg-amber-500/10">
            <Clock className="w-3 h-3 mr-1 inline" /> QUEUED
          </Badge>
        );
      case 'RETRY_WAIT':
        return (
          <Badge variant="outline" className="text-[10px] text-orange-400 border-orange-400/40 bg-orange-400/10">
            <AlertCircle className="w-3 h-3 mr-1 inline" /> RETRY_WAIT
          </Badge>
        );
      case 'CANCELED':
        return (
          <Badge variant="outline" className="text-[10px] text-muted-foreground">
            <XCircle className="w-3 h-3 mr-1 inline" /> CANCELED
          </Badge>
        );
      default:
        return <Badge variant="outline">{state}</Badge>;
    }
  };

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-foreground flex items-center gap-2.5">
            <ListOrdered className="w-7 h-7 text-primary" />
            Distributed Job Queue
          </h1>
          <p className="text-xs sm:text-sm text-muted-foreground mt-1">
            Real-time status of pluggable compute tasks, capability routing, and monotonic fence sequencing.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <Button
            onClick={() => setIsEnqueueModalOpen(true)}
            disabled={!canEdit}
            className="cursor-pointer gap-2 bg-primary hover:bg-primary/90 text-primary-foreground font-semibold shadow-xs"
          >
            <Plus className="w-4 h-4" />
            Enqueue Custom Job
          </Button>
        </div>
      </div>

      {error && (
        <div role="alert" className="p-3 rounded-lg bg-destructive/10 border border-destructive/30 text-destructive text-sm">
          {error}
        </div>
      )}

      {/* Filter Tabs */}
      <div className="flex items-center gap-1.5 overflow-x-auto pb-1 text-xs">
        <span className="text-muted-foreground font-mono text-[11px] uppercase mr-1 flex items-center gap-1">
          <Filter className="w-3 h-3" /> Filter:
        </span>
        {['all', 'running', 'queued', 'succeeded', 'failed', 'retry_wait', 'blocked', 'canceled'].map((st) => (
          <button
            key={st}
            type="button"
            onClick={() => setFilterState(st)}
            className={cn(
              'px-3 py-1 rounded-lg font-medium capitalize cursor-pointer transition-colors font-mono',
              filterState === st
                ? 'bg-primary text-primary-foreground font-bold shadow-xs'
                : 'bg-muted/60 text-muted-foreground hover:bg-muted hover:text-foreground'
            )}
          >
            {st.replace('_', ' ')}
          </button>
        ))}
      </div>

      {/* Jobs List */}
      <div className="space-y-3">
        {filteredJobs.length === 0 ? (
          <Card className="p-8 text-center text-muted-foreground border-dashed">
            <p className="text-sm">No jobs match the selected filter state.</p>
          </Card>
        ) : (
          filteredJobs.map((job) => (
            <Card key={job.id} className="bg-card/70 border-border/80 hover:border-border transition-all">
              <CardContent className="p-4 sm:p-5 space-y-3">
                <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
                  <div className="flex items-center gap-2.5">
                    <span className="font-mono text-xs font-bold text-foreground">{job.id}</span>
                    <Badge variant="outline" className="font-mono text-[10px]">
                      {job.type}
                    </Badge>
                    <span className="text-[11px] font-mono text-muted-foreground">
                      Priority: <b className="text-foreground">{job.priority}</b> &bull; Fence: <b className="text-foreground">{job.fenceSeq}</b>
                    </span>
                  </div>

                  <div className="flex items-center gap-2">
                    {getStateBadge(job.state)}
                    {canEdit && !TERMINAL.includes(job.state) && (
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => handleCancelJob(job.id)}
                        className="cursor-pointer text-xs h-7 text-rose-500 hover:text-rose-600 hover:bg-rose-500/10 px-2"
                      >
                        Cancel
                      </Button>
                    )}
                  </div>
                </div>

                {/* Progress bar & Message */}
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between text-xs text-muted-foreground">
                    <span className="truncate">{job.stageMessage}</span>
                    <span className="font-mono font-semibold text-foreground">{job.progressPercent}%</span>
                  </div>
                  <div className="w-full h-1.5 bg-muted rounded-full overflow-hidden">
                    <div
                      className={cn(
                        'h-full transition-all duration-300',
                        job.state === 'FAILED' ? 'bg-rose-500' : 'bg-primary'
                      )}
                      style={{ width: `${job.progressPercent}%` }}
                    />
                  </div>
                </div>

                {/* Required Capabilities Routing Tags */}
                <div className="flex flex-wrap items-center gap-1.5 pt-1">
                  <span className="text-[10px] uppercase font-mono text-muted-foreground mr-1">Required:</span>
                  {job.requiredCapabilities.map((cap) => (
                    <span
                      key={cap}
                      className="px-2 py-0.5 rounded text-[10px] font-mono bg-muted text-muted-foreground border border-border/70 font-medium"
                    >
                      {cap}
                    </span>
                  ))}
                  <span className="text-[10px] text-muted-foreground ml-auto font-mono">
                    Created: {new Date(job.createdAt).toLocaleTimeString()}
                  </span>
                </div>
              </CardContent>
            </Card>
          ))
        )}
      </div>

      {/* Enqueue Modal */}
      {isEnqueueModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm animate-in fade-in duration-200">
          <div className="w-full max-w-lg bg-card border border-border rounded-2xl shadow-2xl p-6 space-y-4">
            <h3 className="font-bold text-lg text-foreground flex items-center gap-2">
              <Plus className="w-5 h-5 text-primary" /> Enqueue Custom Job
            </h3>
            <p className="text-xs text-muted-foreground">
              Submit a capability-routed compute job to the workspace queue.
            </p>

            <div className="space-y-3">
              <div>
                <label className="text-xs font-medium text-foreground block mb-1">Required Capability Target</label>
                <select
                  value={customCapability}
                  onChange={(e) => setCustomCapability(e.target.value)}
                  className="w-full px-3 py-2 rounded-lg bg-muted border border-border text-foreground text-xs font-mono"
                >
                  <option value="render.h264.nvenc">render.h264.nvenc (Hardware NVENC GPU)</option>
                  <option value="render.h264.libx264">render.h264.libx264 (CPU libx264)</option>
                  <option value="asr.whisper.cuda">asr.whisper.cuda (Whisper CUDA)</option>
                  <option value="vision.face.yunet">vision.face.yunet (YuNet Face Detection)</option>
                  <option value="media.probe">media.probe (Inspect only)</option>
                </select>
              </div>

              <div>
                <label htmlFor="job-source" className="text-xs font-medium text-foreground block mb-1">Source video URL</label>
                <input
                  id="job-source"
                  type="url"
                  value={sourceUrl}
                  onChange={(e) => setSourceUrl(e.target.value)}
                  placeholder="https://…"
                  className="w-full px-3 py-2 rounded-lg bg-muted border border-border text-foreground text-xs font-mono"
                />
              </div>
            </div>

            <div className="flex justify-end gap-2 pt-2">
              <Button variant="ghost" onClick={() => setIsEnqueueModalOpen(false)} className="cursor-pointer">
                Cancel
              </Button>
              <Button onClick={handleEnqueue} disabled={isSubmitting || !/^https?:\/\//.test(sourceUrl.trim())} className="cursor-pointer bg-primary text-primary-foreground font-semibold">
                Submit Job
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
