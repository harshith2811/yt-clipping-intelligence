'use client';

import * as React from 'react';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import {
  Server,
  Plus,
  Copy,
  Check,
  RefreshCw,
  Cpu,
  Wifi,
  WifiOff,
  Zap,
  Activity,
  Terminal,
  AlertTriangle,
} from 'lucide-react';
import { CloudGate } from '@/components/cloud/cloud-gate';
import { cloud, cloudApiUrl, type CloudDevice, type CloudWorkspace, type PairStart } from '@/lib/cloud/client';

export function DevicesView() {
  return <CloudGate>{({ workspace }) => <Devices key={workspace.id} workspace={workspace} />}</CloudGate>;
}

function Devices({ workspace }: { workspace: CloudWorkspace }) {
  const [isPairModalOpen, setIsPairModalOpen] = React.useState(false);
  const [pairing, setPairing] = React.useState<PairStart | null>(null);
  const [copiedCode, setCopiedCode] = React.useState(false);
  const [copiedCmd, setCopiedCmd] = React.useState(false);
  const [isLoadingPair, setIsLoadingPair] = React.useState(false);
  const [pairError, setPairError] = React.useState<string | null>(null);
  const [devices, setDevices] = React.useState<CloudDevice[]>([]);
  const [isLoadingDevices, setIsLoadingDevices] = React.useState(true);
  const [loadError, setLoadError] = React.useState<string | null>(null);
  const pairingCode = pairing?.pairing_code ?? null;
  const canPair = workspace.role === 'owner' || workspace.role === 'admin';

  React.useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const list = await cloud.devices();
        if (!active) return;
        setDevices(list.filter((d) => d.workspace_id === workspace.id));
        setLoadError(null);
      } catch (err) {
        if (active) setLoadError(err instanceof Error ? err.message : 'Could not load compute nodes');
      } finally {
        if (active) setIsLoadingDevices(false);
      }
    };
    load();
    const interval = setInterval(load, 10000);
    return () => {
      active = false;
      clearInterval(interval);
    };
  }, [workspace.id]);

  const handleStartPairing = async () => {
    setIsLoadingPair(true);
    setPairError(null);
    try {
      setPairing(await cloud.startPairing(workspace.id));
      setIsPairModalOpen(true);
    } catch (err) {
      // Never show a code the server did not issue.
      setPairError(err instanceof Error ? err.message : 'Could not start pairing');
    } finally {
      setIsLoadingPair(false);
    }
  };

  // The installer is served by the API, not by this static site.
  const getJoinCommand = (code: string) => `irm ${pairing?.api_base_url ?? cloudApiUrl}/join/${code} | iex`;

  const handleCopyCode = () => {
    if (!pairingCode) return;
    navigator.clipboard.writeText(pairingCode);
    setCopiedCode(true);
    setTimeout(() => setCopiedCode(false), 2000);
  };

  const handleCopyCmd = () => {
    if (!pairingCode) return;
    navigator.clipboard.writeText(getJoinCommand(pairingCode));
    setCopiedCmd(true);
    setTimeout(() => setCopiedCmd(false), 2000);
  };

  return (
    <div className="space-y-6">
      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-foreground flex items-center gap-2.5">
            <Server className="w-7 h-7 text-primary" />
            Compute Nodes & Distributed Hardware
          </h1>
          <p className="text-xs sm:text-sm text-muted-foreground mt-1">
            Offload intensive video rendering, Whisper ASR, and face tracking to external laptops, local GPUs, or LAN nodes.
          </p>
        </div>

        <div className="flex items-center gap-2">
          <Button
            onClick={handleStartPairing}
            disabled={isLoadingPair || !canPair}
            className="cursor-pointer gap-2 bg-primary hover:bg-primary/90 text-primary-foreground font-semibold shadow-xs"
          >
            <Plus className="w-4 h-4" />
            Connect Compute Node
          </Button>
        </div>
      </div>

      {/* Node Metrics Summary Cards */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <Card className="bg-card/70 border-border/80">
          <CardHeader className="p-4 pb-2">
            <CardDescription className="text-xs font-medium">Active Compute Nodes</CardDescription>
            <CardTitle className="text-2xl font-bold flex items-center justify-between">
              <span>{devices.filter((d) => d.isOnline).length} / {devices.length}</span>
              <Activity className="w-5 h-5 text-emerald-500" />
            </CardTitle>
          </CardHeader>
          <CardContent className="p-4 pt-0">
            <p className="text-[11px] text-muted-foreground">Seen by the control plane in the last 2 minutes</p>
          </CardContent>
        </Card>

        <Card className="bg-card/70 border-border/80">
          <CardHeader className="p-4 pb-2">
            <CardDescription className="text-xs font-medium">Total GPU VRAM Available</CardDescription>
            <CardTitle className="text-2xl font-bold flex items-center justify-between">
              <span>{(devices.reduce((acc, d) => acc + (d.vramMb || 0), 0) / 1024).toFixed(1)} GB</span>
              <Zap className="w-5 h-5 text-amber-500" />
            </CardTitle>
          </CardHeader>
          <CardContent className="p-4 pt-0">
            <p className="text-[11px] text-muted-foreground">Sum across registered nodes</p>
          </CardContent>
        </Card>

        <Card className="bg-card/70 border-border/80">
          <CardHeader className="p-4 pb-2">
            <CardDescription className="text-xs font-medium">Distinct Capabilities</CardDescription>
            <CardTitle className="text-2xl font-bold flex items-center justify-between">
              <span>{new Set(devices.flatMap((d) => d.capabilities)).size}</span>
              <Cpu className="w-5 h-5 text-sky-500" />
            </CardTitle>
          </CardHeader>
          <CardContent className="p-4 pt-0">
            <p className="text-[11px] text-muted-foreground">Reported by the registered nodes</p>
          </CardContent>
        </Card>

        <Card className="bg-card/70 border-border/80">
          <CardHeader className="p-4 pb-2">
            <CardDescription className="text-xs font-medium">Realtime Connections</CardDescription>
            <CardTitle className="text-2xl font-bold flex items-center justify-between">
              <span>{devices.filter((d) => d.isOnline && d.realtimeConnected).length}</span>
              <Wifi className="w-5 h-5 text-emerald-500" />
            </CardTitle>
          </CardHeader>
          <CardContent className="p-4 pt-0">
            <p className="text-[11px] text-muted-foreground">Others pick up jobs by polling</p>
          </CardContent>
        </Card>
      </div>

      {(pairError || loadError) && (
        <div className="p-4 rounded-lg bg-destructive/10 border border-destructive/30 text-destructive text-sm flex items-center gap-2">
          <AlertTriangle className="w-4 h-4 shrink-0" />
          <span>{pairError ?? loadError}</span>
        </div>
      )}

      {/* Connected Nodes List */}
      <div className="space-y-4">
        <h2 className="text-sm font-semibold uppercase tracking-wider text-muted-foreground font-mono">
          Registered Edge Compute Devices ({devices.length})
        </h2>

        {isLoadingDevices ? (
          <div className="p-8 text-center text-sm text-muted-foreground flex items-center justify-center gap-2">
            <RefreshCw className="w-4 h-4 animate-spin text-primary" />
            Loading compute nodes...
          </div>
        ) : devices.length === 0 ? (
          <Card className="bg-card/40 border-dashed border-border/80 p-8 text-center">
            <Server className="w-12 h-12 mx-auto text-muted-foreground/50 mb-3" />
            <h3 className="text-base font-semibold">No Compute Nodes Connected</h3>
            <p className="text-xs text-muted-foreground mt-1 max-w-sm mx-auto">
              Connect external workstations, GPU nodes, or local background workers to run distributed pipelines.
            </p>
            <Button onClick={handleStartPairing} disabled={isLoadingPair || !canPair} className="mt-4 cursor-pointer" size="sm">
              <Plus className="w-4 h-4 mr-1.5" /> Connect Compute Node
            </Button>
          </Card>
        ) : (
          devices.map((device) => (
          <Card key={device.id} className="bg-card/60 border-border/70 hover:border-border transition-all">
            <CardHeader className="p-5 pb-3">
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="flex items-center gap-3">
                  <div className="relative">
                    <div className="w-10 h-10 rounded-xl bg-primary/10 border border-primary/20 flex items-center justify-center text-primary font-bold">
                      <Server className="w-5 h-5" />
                    </div>
                    {device.isOnline ? (
                      <span className="absolute -top-1 -right-1 w-3 h-3 rounded-full bg-emerald-500 ring-2 ring-background animate-pulse" />
                    ) : (
                      <span className="absolute -top-1 -right-1 w-3 h-3 rounded-full bg-muted-foreground ring-2 ring-background" />
                    )}
                  </div>
                  <div>
                    <div className="flex items-center gap-2">
                      <CardTitle className="text-base font-bold">{device.hostname}</CardTitle>
                      <Badge variant="outline" className="font-mono text-[10px] uppercase">
                        {device.profile}
                      </Badge>
                      {device.isOnline ? (
                        <Badge variant="success" className="text-[10px] px-2 py-0.5">
                          <Wifi className="w-3 h-3 mr-1 inline" /> Online
                        </Badge>
                      ) : (
                        <Badge variant="outline" className="text-[10px] px-2 py-0.5 text-muted-foreground">
                          <WifiOff className="w-3 h-3 mr-1 inline" /> Offline
                        </Badge>
                      )}
                    </div>
                    <CardDescription className="text-xs font-mono mt-0.5">
                      Node ID: {device.id} &bull; Last seen: {device.lastSeenAt ? new Date(device.lastSeenAt).toLocaleString() : 'never'}
                    </CardDescription>
                  </div>
                </div>

                <div className="flex items-center gap-2">
                  <Badge variant="outline" className="bg-muted/40 font-mono text-xs">
                    {device.encoder ?? 'unknown encoder'}
                  </Badge>
                </div>
              </div>
            </CardHeader>

            <CardContent className="p-5 pt-1 space-y-4">
              {/* Hardware Specs Grid */}
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 p-3 rounded-lg bg-muted/40 border border-border/50 text-xs">
                <div>
                  <span className="text-muted-foreground block text-[10px] uppercase font-mono">Processor</span>
                  <span className="font-medium text-foreground">{device.cpu ?? 'Unknown'}</span>
                </div>
                <div>
                  <span className="text-muted-foreground block text-[10px] uppercase font-mono">Memory</span>
                  <span className="font-medium text-foreground">{device.ramGb === null ? 'Unknown' : `${device.ramGb} GB RAM`}</span>
                </div>
                <div>
                  <span className="text-muted-foreground block text-[10px] uppercase font-mono">GPU & VRAM</span>
                  <span className="font-medium text-foreground">
                    {device.gpuName ? `${device.gpuName} (${device.vramMb ?? '?'} MB)` : 'No GPU reported'}
                  </span>
                </div>
                <div>
                  <span className="text-muted-foreground block text-[10px] uppercase font-mono">Free Disk</span>
                  <span className="font-medium text-foreground">{device.freeDiskGb === null ? 'Unknown' : `${device.freeDiskGb} GB`}</span>
                </div>
              </div>

              {/* Pluggable Dotted Capabilities Chips */}
              <div className="space-y-1.5">
                <span className="text-[11px] font-semibold text-muted-foreground uppercase tracking-wider font-mono">
                  Reported Capability Subsets ({device.capabilities.length}):
                </span>
                <div className="flex flex-wrap gap-1.5">
                  {device.capabilities.map((cap) => (
                    <span
                      key={cap}
                      className="px-2 py-0.5 rounded text-[11px] font-mono bg-primary/10 text-primary border border-primary/20 font-medium"
                    >
                      {cap}
                    </span>
                  ))}
                </div>
              </div>
            </CardContent>
          </Card>
        )))}
      </div>

      {/* Connect Compute Node Dialog / Modal */}
      {isPairModalOpen && pairingCode && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/70 backdrop-blur-sm animate-in fade-in duration-200">
          <div className="w-full max-w-xl bg-card border border-border rounded-2xl shadow-2xl overflow-hidden p-6 space-y-5">
            <div className="flex items-center justify-between border-b border-border/60 pb-3">
              <div className="flex items-center gap-2.5">
                <div className="p-2 rounded-lg bg-primary/10 text-primary">
                  <Terminal className="w-5 h-5" />
                </div>
                <div>
                  <h3 className="font-bold text-lg text-foreground">Connect External Compute Node</h3>
                  <p className="text-xs text-muted-foreground">Pair a sister laptop or external workstation on the same Wi-Fi</p>
                </div>
              </div>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => setIsPairModalOpen(false)}
                className="cursor-pointer text-muted-foreground hover:text-foreground"
              >
                &times;
              </Button>
            </div>

            {/* Pairing Code Display */}
            <div className="p-4 rounded-xl bg-muted/60 border border-border text-center space-y-2">
              <span className="text-xs uppercase font-mono font-semibold text-muted-foreground">
                One-Time Node Pairing Code (Valid for 15 min)
              </span>
              <div className="flex items-center justify-center gap-3">
                <span className="text-3xl font-black font-mono tracking-widest text-primary">
                  {pairingCode}
                </span>
                <Button
                  size="sm"
                  variant="outline"
                  onClick={handleCopyCode}
                  className="cursor-pointer gap-1.5 h-8 text-xs font-mono"
                >
                  {copiedCode ? <Check className="w-3.5 h-3.5 text-emerald-500" /> : <Copy className="w-3.5 h-3.5" />}
                  {copiedCode ? 'Copied' : 'Copy Code'}
                </Button>
              </div>
            </div>

            {/* 1-Line PowerShell Command */}
            <div className="space-y-2">
              <div className="flex items-center justify-between text-xs font-medium">
                <span className="text-foreground font-semibold flex items-center gap-1.5">
                  <Terminal className="w-4 h-4 text-primary" />
                  Run on the other laptop (PowerShell):
                </span>
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={handleCopyCmd}
                  className="cursor-pointer text-xs h-6 px-2 text-primary hover:text-primary/90"
                >
                  {copiedCmd ? 'Command Copied!' : 'Copy Script'}
                </Button>
              </div>
              <div className="p-3 rounded-lg bg-zinc-950 text-zinc-100 font-mono text-xs overflow-x-auto border border-zinc-800 flex items-center justify-between gap-2">
                <code>{getJoinCommand(pairingCode)}</code>
              </div>
            </div>

            <div className="p-3.5 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-900 dark:text-amber-200 text-xs space-y-1">
              <p className="font-semibold flex items-center gap-1">
                <AlertTriangle className="w-3.5 h-3.5 text-amber-500" />
                Cross-Laptop Wi-Fi Tip:
              </p>
              <p className="text-[11px] leading-relaxed">
                Ensure both machines are on the same Wi-Fi network and AP client isolation is disabled in router settings. The script auto-configures Python 3.11, static FFmpeg, and registers the background worker in Windows Task Scheduler.
              </p>
            </div>

            <div className="flex justify-end pt-2">
              <Button
                onClick={() => setIsPairModalOpen(false)}
                className="cursor-pointer bg-primary text-primary-foreground font-semibold"
              >
                Done
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
