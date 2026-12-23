'use client';

import * as React from 'react';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import {
  cloud,
  cloudConfigured,
  currentEmail,
  restore,
  signIn,
  signOut,
  subscribe,
  type CloudWorkspace,
} from '@/lib/cloud/client';

interface CloudContext {
  workspace: CloudWorkspace;
}

/** Renders children only for a signed-in member, with the workspace they chose. */
export function CloudGate({ children }: { children: (ctx: CloudContext) => React.ReactNode }) {
  const email = React.useSyncExternalStore(subscribe, currentEmail, () => null);
  const [ready, setReady] = React.useState(false);
  const [workspaces, setWorkspaces] = React.useState<CloudWorkspace[] | null>(null);
  const [selected, setSelected] = React.useState<string | null>(null);
  const [error, setError] = React.useState<string | null>(null);

  React.useEffect(() => {
    restore().finally(() => setReady(true));
  }, []);

  React.useEffect(() => {
    if (email === null) {
      setWorkspaces(null);
      return;
    }
    let active = true;
    cloud
      .workspaces()
      .then((list) => {
        if (!active) return;
        setWorkspaces(list);
        setSelected((prev) => (prev && list.some((w) => w.id === prev) ? prev : (list[0]?.id ?? null)));
        setError(null);
      })
      .catch((err: Error) => active && setError(err.message));
    return () => {
      active = false;
    };
  }, [email]);

  if (!cloudConfigured) {
    return (
      <Notice title="Cloud workspace not connected">
        This studio runs locally, so remote compute nodes, the shared job queue and publish review are off. To use them,
        set NEXT_PUBLIC_CLOUD_API_URL, NEXT_PUBLIC_SUPABASE_URL and NEXT_PUBLIC_SUPABASE_ANON_KEY and rebuild the studio.
      </Notice>
    );
  }
  if (!ready) return <Notice title="Loading…">Restoring your session.</Notice>;
  if (email === null) return <SignIn />;
  if (error) return <Notice title="Could not reach the cloud API">{error}</Notice>;
  if (!workspaces) return <Notice title="Loading…">Fetching your workspaces.</Notice>;
  const workspace = workspaces.find((w) => w.id === selected);
  if (!workspace) return <Notice title="No workspace">Your account is not a member of any workspace yet.</Notice>;

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-end gap-2 text-xs text-muted-foreground">
        <label className="flex items-center gap-2">
          Workspace
          <select
            value={workspace.id}
            onChange={(e) => setSelected(e.target.value)}
            className="px-2 py-1 rounded-lg bg-muted border border-border text-foreground"
          >
            {workspaces.map((w) => (
              <option key={w.id} value={w.id}>
                {w.name} ({w.role})
              </option>
            ))}
          </select>
        </label>
        <span>{email}</span>
        <Button size="sm" variant="ghost" onClick={signOut} className="cursor-pointer h-7 text-xs">
          Sign out
        </Button>
      </div>
      {children({ workspace })}
    </div>
  );
}

function Notice({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <Card className="p-8 text-center border-dashed">
      <p className="font-semibold text-foreground">{title}</p>
      <p className="text-sm text-muted-foreground mt-1">{children}</p>
    </Card>
  );
}

function SignIn() {
  const [email, setEmail] = React.useState('');
  const [password, setPassword] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await signIn(email, password);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Sign-in failed');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card className="max-w-sm mx-auto">
      <CardHeader>
        <CardTitle className="text-lg">Sign in</CardTitle>
        <CardDescription>Use your workspace account to manage compute nodes and jobs.</CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="space-y-3">
          <Input type="email" required autoComplete="username" placeholder="Email" aria-label="Email" value={email}
            onChange={(e) => setEmail(e.target.value)} />
          <Input type="password" required autoComplete="current-password" placeholder="Password" aria-label="Password"
            value={password} onChange={(e) => setPassword(e.target.value)} />
          {error && <p role="alert" className="text-xs text-rose-500">{error}</p>}
          <Button type="submit" disabled={busy} className="w-full cursor-pointer">
            {busy ? 'Signing in…' : 'Sign in'}
          </Button>
        </form>
      </CardContent>
    </Card>
  );
}
