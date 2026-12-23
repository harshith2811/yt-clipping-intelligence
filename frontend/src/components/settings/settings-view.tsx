'use client';

import * as React from 'react';
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { ThemeToggle } from '@/components/layout/theme-toggle';
import {
  Settings,
  HardDrive,
  Cpu,
  Sliders,
  CheckCircle2,
  Save,
  Shield,
  Zap,
  Globe,
  Keyboard,
  Activity,
  AlertCircle,
  RefreshCw,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { api, httpClient } from '@/lib/api';

export function SettingsView() {
  // Requests go to the same origin (proxied in dev) unless NEXT_PUBLIC_CLIPPER_API_URL is set.
  const backendUrl = (process.env.NEXT_PUBLIC_CLIPPER_API_URL || '').replace(/\/$/, '') || 'Same origin (proxied to the FastAPI backend)';
  const [nvencEnabled, setNvencEnabled] = React.useState(true);
  const [geminiModel, setGeminiModel] = React.useState('');
  const [subtitlePreset, setSubtitlePreset] = React.useState('hormozi');
  const [layoutMode, setLayoutMode] = React.useState('active_speaker');
  const [savedToast, setSavedToast] = React.useState(false);
  const [saveError, setSaveError] = React.useState(false);
  const [isSaving, setIsSaving] = React.useState(false);
  const [pingStatus, setPingStatus] = React.useState<'idle' | 'checking' | 'online' | 'offline'>('idle');

  // Load genuine settings from backend API
  React.useEffect(() => {
    async function loadSettings() {
      try {
        const data = await api.settings.get();
        if (data) {
          if (data.gemini_model) setGeminiModel(data.gemini_model);
          if (data.subtitle_preset) setSubtitlePreset(data.subtitle_preset);
          if (data.layout_mode) setLayoutMode(data.layout_mode);
          if (typeof data.gpu_acceleration === 'boolean') setNvencEnabled(data.gpu_acceleration);
        }
      } catch {
        // Fallback to active runtime state
      }
    }
    loadSettings();
  }, []);

  const handleSave = async () => {
    setIsSaving(true);
    setSaveError(false);
    try {
      await api.settings.update({
        subtitle_preset: subtitlePreset,
        layout_mode: layoutMode,
        gpu_acceleration: nvencEnabled,
      });
      setSavedToast(true);
    } catch {
      setSaveError(true);
    } finally {
      setIsSaving(false);
      setTimeout(() => setSavedToast(false), 3000);
    }
  };

  const handleTestConnection = async () => {
    setPingStatus('checking');
    try {
      // Same client and route as every other studio request, so the result means the app works.
      await httpClient.get('/api/v1/health');
      setPingStatus('online');
    } catch {
      setPingStatus('offline');
    }
    setTimeout(() => setPingStatus('idle'), 4000);
  };

  return (
    <div className="space-y-6">
      {savedToast && (
        <div className="fixed bottom-6 right-6 z-50 flex items-center gap-2 px-4 py-3 rounded-lg bg-popover text-popover-foreground border border-border shadow-2xl animate-in slide-in-from-bottom-4">
          <CheckCircle2 className="w-4 h-4 text-emerald-500 shrink-0" />
          <span className="text-xs font-medium">Saved. New renders use these defaults.</span>
        </div>
      )}
      {saveError && <p role="alert" className="rounded-md border border-rose-500/30 bg-rose-500/10 p-3 text-xs text-rose-500">Settings could not be saved. Check the backend connection and try again.</p>}

      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl sm:text-3xl font-bold tracking-tight text-foreground">
            System Preferences & Configurations
          </h1>
          <p className="text-xs sm:text-sm text-muted-foreground mt-1">
            Render defaults, backend connection and hardware acceleration. Saved on the backend.
          </p>
        </div>

        <Button
          onClick={handleSave}
          disabled={isSaving}
          className="h-8 gap-1.5 text-xs font-semibold cursor-pointer shadow-xs"
        >
          {isSaving ? <RefreshCw className="w-3.5 h-3.5 animate-spin" /> : <Save className="w-3.5 h-3.5" />}
          {isSaving ? 'Saving...' : 'Save Preferences'}
        </Button>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        {/* Backend Endpoints */}
        <Card className="bg-card/70 backdrop-blur-xs border-border/80 tactile-panel">
          <CardHeader className="py-3 px-4 border-b border-border/50 flex flex-row items-center justify-between">
            <div>
              <CardTitle className="text-sm font-bold flex items-center gap-2">
                <Globe className="w-4 h-4 text-primary" />
                Service Endpoint Connections
              </CardTitle>
              <CardDescription className="text-xs mt-0.5">
                FastAPI backend connection and server-managed OmniPost configuration.
              </CardDescription>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={handleTestConnection}
              disabled={pingStatus === 'checking'}
              className="h-7 text-xs px-2 gap-1"
            >
              <Activity className="w-3 h-3 text-primary" />
              {pingStatus === 'checking' ? 'Testing...' : 'Ping Test'}
            </Button>
          </CardHeader>
          <CardContent className="p-4 space-y-4">
            {pingStatus === 'online' && (
              <div className="p-2.5 rounded bg-emerald-500/10 border border-emerald-500/30 text-emerald-600 dark:text-emerald-400 text-xs flex items-center gap-2 font-mono">
                <CheckCircle2 className="w-4 h-4" />
                FastAPI backend reached successfully.
              </div>
            )}
            {pingStatus === 'offline' && (
              <div className="p-2.5 rounded bg-rose-500/10 border border-rose-500/30 text-rose-600 dark:text-rose-400 text-xs flex items-center gap-2 font-mono">
                <AlertCircle className="w-4 h-4" />
                FastAPI backend unreachable. Check that the server is running.
              </div>
            )}

            <div>
              <label className="text-xs font-semibold text-foreground block mb-1">
                FastAPI Clipping Intelligence Backend:
              </label>
              <Input value={backendUrl} readOnly className="h-8 text-xs font-mono bg-muted/40" />
              <span className="text-[10px] text-muted-foreground mt-1 block">
                Set NEXT_PUBLIC_CLIPPER_API_URL at build time to use another backend.
              </span>
            </div>

            <div>
              <p className="text-xs font-semibold text-foreground">OmniPost publishing gateway</p>
              <p className="mt-1 text-xs text-muted-foreground">Set OMNIPOST_BASE_URL and OMNIPOST_API_KEY on the clipping backend. Connection status appears on the Publishing screen; secrets stay off the browser.</p>
            </div>
          </CardContent>
        </Card>

        {/* Video & Hardware Settings */}
        <Card className="bg-card/70 backdrop-blur-xs border-border/80 tactile-panel">
          <CardHeader className="py-3 px-4 border-b border-border/50">
            <CardTitle className="text-sm font-bold flex items-center gap-2">
              <Zap className="w-4 h-4 text-amber-500" />
              Hardware & Rendering Configuration
            </CardTitle>
            <CardDescription className="text-xs">
              Encoder used by new renders.
            </CardDescription>
          </CardHeader>
          <CardContent className="p-4 space-y-4">
            <div className="flex items-center justify-between">
              <div>
                <span className="text-xs font-semibold text-foreground block">
                  Hardware Acceleration (NVENC)
                </span>
                <span className="text-[10px] text-muted-foreground">
                  GPU H.264 encoding; falls back to CPU if NVENC fails
                </span>
              </div>
              <input
                type="checkbox"
                checked={nvencEnabled}
                onChange={(e) => setNvencEnabled(e.target.checked)}
                className="w-4 h-4 rounded text-primary accent-primary cursor-pointer"
              />
            </div>

          </CardContent>
        </Card>

        {/* AI & Subtitle Configuration */}
        <Card className="bg-card/70 backdrop-blur-xs border-border/80 tactile-panel">
          <CardHeader className="py-3 px-4 border-b border-border/50">
            <CardTitle className="text-sm font-bold flex items-center gap-2">
              <Cpu className="w-4 h-4 text-primary" />
              Intelligence & Layout Parameters
            </CardTitle>
            <CardDescription className="text-xs">
              Defaults for renders that do not set their own.
            </CardDescription>
          </CardHeader>
          <CardContent className="p-4 space-y-4">
            <div>
              <label className="text-xs font-semibold text-foreground block mb-1">
                Gemini model:
              </label>
              <Input value={geminiModel || 'Not reported by the backend'} readOnly className="h-8 text-xs font-mono bg-muted/40" />
              <span className="text-[10px] text-muted-foreground mt-1 block">
                Set GEMINI_MODEL in the backend environment to change it.
              </span>
            </div>

            <div>
              <label htmlFor="settings-layout" className="text-xs font-semibold text-foreground block mb-1">
                Default layout:
              </label>
              <select
                id="settings-layout"
                value={layoutMode}
                onChange={(e) => setLayoutMode(e.target.value)}
                className="w-full h-8 text-xs bg-background border border-border/80 rounded-md px-2 text-foreground font-mono cursor-pointer"
              >
                <option value="auto">Auto (face tracking picks per clip)</option>
                <option value="active_speaker">Active speaker crop</option>
                <option value="blur_background">Blurred background</option>
                <option value="split_screen">Split screen</option>
                <option value="crop_center">Center crop</option>
              </select>
            </div>

            <div>
              <label htmlFor="settings-preset" className="text-xs font-semibold text-foreground block mb-1">
                Default caption preset:
              </label>
              <select
                id="settings-preset"
                value={subtitlePreset}
                onChange={(e) => setSubtitlePreset(e.target.value)}
                className="w-full h-8 text-xs bg-background border border-border/80 rounded-md px-2 text-foreground font-mono cursor-pointer"
              >
                <option value="hormozi">Hormozi (bold highlight pop)</option>
                <option value="beast_bounce">Beast bounce</option>
                <option value="neon_cyber">Neon cyber</option>
                <option value="karaoke_gold">Karaoke gold</option>
                <option value="podcast">Podcast</option>
                <option value="bold_social">Bold social</option>
                <option value="karaoke">Karaoke</option>
                <option value="clean_editorial">Clean editorial</option>
                <option value="classic">Classic</option>
              </select>
            </div>
          </CardContent>
        </Card>

        {/* UI & Theme Preferences */}
        <Card className="bg-card/70 backdrop-blur-xs border-border/80 tactile-panel">
          <CardHeader className="py-3 px-4 border-b border-border/50">
            <CardTitle className="text-sm font-bold flex items-center gap-2">
              <Sliders className="w-4 h-4 text-primary" />
              Theme & Visual Experience
            </CardTitle>
            <CardDescription className="text-xs">
              High-contrast accessible theme toggling.
            </CardDescription>
          </CardHeader>
          <CardContent className="p-4 flex items-center justify-between">
            <div>
              <span className="text-xs font-semibold text-foreground block">Workspace Theme</span>
              <span className="text-[10px] text-muted-foreground">
                WCAG 2.2 AAA calibrated color palette
              </span>
            </div>
            <ThemeToggle />
          </CardContent>
        </Card>
      </div>
    </div>
  );
}
