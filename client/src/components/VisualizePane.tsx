import { useEffect, useRef, useState } from 'react';
import { apiUrl } from '../config';
import type { ProviderDescriptor, VisualizationMeta } from '../types';
import { localAgentMeta } from '../utils/providerMeta';

interface Props {
  sessionId: string;
  versions: VisualizationMeta[];
  providers?: ProviderDescriptor[];
  onRefresh: () => Promise<void>;
  onChatPromptFromViz: (prompt: string, target?: string | null) => void;
}

export function VisualizePane({
  sessionId,
  versions,
  providers,
  onRefresh,
  onChatPromptFromViz,
}: Props) {
  const localAgent = localAgentMeta(providers);
  const latestVersion = versions[0]?.version ?? null;
  const [selectedVersion, setSelectedVersion] = useState<number | 'latest'>('latest');
  const [theme, setTheme] = useState<'dark' | 'light'>('dark');
  const [refreshing, setRefreshing] = useState(false);
  const [reloadNonce, setReloadNonce] = useState(0);
  const prevLatestRef = useRef<number | null>(latestVersion);
  const iframeRef = useRef<HTMLIFrameElement | null>(null);

  // Reset to latest when switching sessions
  useEffect(() => {
    setSelectedVersion('latest');
    prevLatestRef.current = null;
  }, [sessionId]);

  // Reload iframe smoothly ONLY when a newer revision arrives (avoids double fetch on initial mount)
  useEffect(() => {
    if (selectedVersion === 'latest' && latestVersion !== null) {
      if (prevLatestRef.current !== null && latestVersion !== prevLatestRef.current) {
        setReloadNonce((n) => n + 1);
      }
      prevLatestRef.current = latestVersion;
    }
  }, [latestVersion, selectedVersion]);

  // Push live theme toggle into iframe via postMessage without full reload
  useEffect(() => {
    try {
      iframeRef.current?.contentWindow?.postMessage(
        { type: 'agent-tunnel:set-theme', theme },
        window.location.origin
      );
    } catch {
      // Ignore while iframe is loading
    }
  }, [theme]);

  // Listen for interactive data-chat-prompt clicks from inside the Visualize iframe
  useEffect(() => {
    const onMessage = (ev: MessageEvent) => {
      if (ev.origin !== window.location.origin) return;
      const data = ev.data;
      if (!data || typeof data !== 'object') return;
      if (data.type === 'agent-tunnel:chat-prompt' && typeof data.prompt === 'string') {
        onChatPromptFromViz(data.prompt, typeof data.target === 'string' ? data.target : null);
      }
    };
    window.addEventListener('message', onMessage);
    return () => window.removeEventListener('message', onMessage);
  }, [onChatPromptFromViz]);

  const activeMeta =
    selectedVersion === 'latest'
      ? versions[0] || null
      : versions.find((v) => v.version === selectedVersion) || versions[0] || null;

  const queryParams = new URLSearchParams();
  if (selectedVersion !== 'latest') {
    queryParams.set('v', String(selectedVersion));
  }
  queryParams.set('theme', theme);
  queryParams.set('_', String(reloadNonce));
  const iframeSrc = apiUrl(`/s/${sessionId}/viz/?${queryParams.toString()}`);
  const standaloneHref =
    selectedVersion === 'latest'
      ? apiUrl(`/s/${sessionId}/viz/?theme=${theme}`)
      : apiUrl(`/s/${sessionId}/viz/?v=${selectedVersion}&theme=${theme}`);

  const handleRefresh = async () => {
    setRefreshing(true);
    try {
      await onRefresh();
      setSelectedVersion('latest');
      setReloadNonce((n) => n + 1);
    } finally {
      setRefreshing(false);
    }
  };

  const authorBadge = activeMeta
    ? activeMeta.author.endsWith('-slot0')
      ? `✦ ${activeMeta.author.slice(0, -'-slot0'.length).replace(/^\w/, (c) => c.toUpperCase())} (Slot 0)`
      : activeMeta.author === 'snapshot'
        ? 'Snapshot'
        : `★ @${activeMeta.author}`
    : 'Loading';

  return (
    <div className="flex flex-col h-full min-h-0 bg-slate-950">
      {/* Compact Visualize Toolbar */}
      <div className="shrink-0 border-b border-slate-800 bg-slate-900/80 px-3 py-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <select
            aria-label="Visualize revision"
            value={selectedVersion === 'latest' ? 'latest' : String(selectedVersion)}
            onChange={(e) => {
              const val = e.target.value;
              setSelectedVersion(val === 'latest' ? 'latest' : Number(val));
            }}
            className="h-8 px-2.5 py-1 leading-5 rounded-lg bg-slate-950 border border-slate-700 text-xs font-mono text-slate-100"
          >
            <option value="latest">
              {latestVersion ? `v${latestVersion} (Latest)` : 'v1 (Latest)'}
            </option>
            {versions.slice(1).map((v) => (
              <option key={v.version} value={String(v.version)}>
                v{v.version} · {v.author}
              </option>
            ))}
          </select>

          <span className="px-2 py-0.5 rounded-full bg-indigo-500/15 border border-indigo-500/35 text-[11px] font-medium text-indigo-200 whitespace-nowrap">
            {activeMeta?.mode === 'report' ? 'Report' : 'Progress'} · {authorBadge}
          </span>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setTheme((t) => (t === 'dark' ? 'light' : 'dark'))}
            className="h-8 px-2.5 rounded-lg bg-slate-950 border border-slate-700 hover:border-slate-500 text-xs text-slate-200"
            title="Toggle Light / Dark theme inside Visualize"
          >
            {theme === 'dark' ? '☀ Light' : '☾ Dark'}
          </button>
          <button
            type="button"
            disabled={refreshing}
            onClick={() => void handleRefresh()}
            className="h-8 px-2.5 rounded-lg bg-indigo-600/25 border border-indigo-500/50 hover:bg-indigo-600/40 text-xs font-medium text-indigo-100 disabled:opacity-50"
            title={`Synthesize a fresh Visualize revision with local ${localAgent.label}`}
          >
            {refreshing ? 'Updating…' : '↻ Refresh'}
          </button>
          <a
            href={standaloneHref}
            target="_blank"
            rel="noreferrer"
            className="h-8 px-2.5 rounded-lg bg-slate-950 border border-slate-700 hover:border-slate-500 text-xs text-slate-200 inline-flex items-center"
            title="Open standalone HTML in a new tab"
          >
            ↗
          </a>
        </div>
      </div>

      {/* Revision Metadata Strip */}
      {activeMeta && (
        <div className="shrink-0 border-b border-slate-800/80 bg-slate-950/80 px-3 py-1.5 flex items-center justify-between gap-2 text-[11px] text-slate-400">
          <span className="truncate">
            {activeMeta.summary || activeMeta.title}
          </span>
          <span className="font-mono shrink-0 text-slate-500">
            {activeMeta.commit_sha ? `git:${activeMeta.commit_sha.slice(0, 7)}` : ''}
            {activeMeta.files && activeMeta.files.length > 0 ? ` · ${activeMeta.files.length} files` : ''}
          </span>
        </div>
      )}

      {/* Sandboxed Interactive HTML Frame */}
      <div className="flex-1 min-h-0 relative bg-slate-950">
        <iframe
          ref={iframeRef}
          title={`Visualize ${sessionId}`}
          src={iframeSrc}
          sandbox="allow-scripts allow-same-origin allow-downloads"
          className="w-full h-full border-0 block"
        />
      </div>
    </div>
  );
}
