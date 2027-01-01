import { useState } from 'react';
import type {
  ApprovalGateRecord,
  DesktopWakeState,
  GateDecision,
  LocalGpuSnapshot,
  PowerStatusSnapshot,
  ProviderDescriptor,
  ScheduledEventRecord,
  SessionRecord,
  WorkflowPreset,
} from '../types';
import { AttentionQueue } from './AttentionQueue';
import { ProviderQuotaDashboard } from './ProviderQuotaDashboard';
import { localAgentMeta } from '../utils/providerMeta';

interface Props {
  sessions: SessionRecord[];
  pendingGates: ApprovalGateRecord[];
  pendingSchedules?: ScheduledEventRecord[];
  connected: boolean;
  sleepInhibited?: boolean;
  power?: PowerStatusSnapshot;
  wakeState?: DesktopWakeState;
  wakeElapsedSec?: number;
  canWake?: boolean;
  localGpu?: LocalGpuSnapshot;
  providers?: ProviderDescriptor[];
  onOpenSession: (sessionId: string) => void;
  onCreateSession: (payload: {
    title?: string;
    mode: 'repo' | 'scratch';
    repo_path?: string;
    preset: WorkflowPreset;
    yolo_mode: boolean;
    prompt: string;
  }) => Promise<void>;
  onResolveGate: (gateId: string, decision: GateDecision) => Promise<void>;
  onArchiveSession: (sessionId: string) => Promise<void>;
  onDeleteSession: (sessionId: string) => Promise<void>;
  onWakeDesktop?: () => Promise<void>;
  onSleepNow?: () => Promise<void>;
  onKeepAwake?: (durationSec: number | null) => Promise<void>;
}

function relativeTime(ts?: number): string {
  if (!ts) return '';
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (diff < 60) return 'just now';
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return `${Math.floor(diff / 86400)}d ago`;
}

export function SessionsHome({
  sessions,
  pendingGates,
  pendingSchedules = [],
  connected,
  sleepInhibited,
  power,
  wakeState = 'awake',
  wakeElapsedSec = 0,
  canWake = false,
  localGpu,
  providers,
  onOpenSession,
  onCreateSession,
  onResolveGate,
  onArchiveSession,
  onDeleteSession,
  onWakeDesktop,
  onSleepNow,
  onKeepAwake,
}: Props) {
  const [showNew, setShowNew] = useState(false);
  const [showArchived, setShowArchived] = useState(false);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

  const [mode, setMode] = useState<'repo' | 'scratch'>('scratch');
  const [repoPath, setRepoPath] = useState('');
  const [preset, setPreset] = useState<WorkflowPreset>('manual');
  const [yoloMode, setYoloMode] = useState(false);
  const [prompt, setPrompt] = useState('');
  const [submitting, setSubmitting] = useState(false);

  // Preset labels follow the server-advertised local model (from [llm].model),
  // not a hard-coded qwen4/glimmer string.
  const localAgent = localAgentMeta(providers);

  const activeSessions = sessions.filter((s) => s.state !== 'ARCHIVED');
  const archivedSessions = sessions.filter((s) => s.state === 'ARCHIVED');

  const gatesBySession = new Map<string, number>();
  for (const g of pendingGates) {
    gatesBySession.set(g.session_id, (gatesBySession.get(g.session_id) || 0) + 1);
  }
  const schedulesBySession = new Map<string, number>();
  for (const sc of pendingSchedules) {
    if (sc.status === 'PENDING') {
      schedulesBySession.set(sc.session_id, (schedulesBySession.get(sc.session_id) || 0) + 1);
    }
  }

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!prompt.trim()) return;
    setSubmitting(true);
    try {
      await onCreateSession({
        mode,
        repo_path: mode === 'repo' ? repoPath.trim() : undefined,
        preset,
        yolo_mode: yoloMode,
        prompt: prompt.trim(),
      });
      setPrompt('');
      setYoloMode(false);
      setShowNew(false);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="sticky top-0 z-20 bg-slate-950/90 backdrop-blur border-b border-slate-800 px-4 py-3">
        <div className="max-w-4xl mx-auto flex items-center justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <span
              className={`w-2.5 h-2.5 rounded-full ${
                connected ? 'bg-emerald-400' : 'bg-amber-400 animate-pulse'
              }`}
            />
            <span className="text-base font-bold tracking-tight">agent-tunnel</span>
          </div>
          <div className="flex items-center gap-2 text-xs font-mono text-slate-400">
            {localGpu && (localGpu.active.length > 0 || localGpu.queued.length > 0) && (
              <span className="px-2 py-0.5 rounded-full bg-violet-500/15 text-violet-300 border border-violet-500/35">
                GPU: @{localGpu.active[0]?.agent_id || 'busy'}
                {localGpu.queued.length > 0 ? ` +${localGpu.queued.length}q` : ''}
              </span>
            )}
            {wakeState === 'waking' ? (
              <span className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/35 animate-pulse">
                waking {wakeElapsedSec}s
              </span>
            ) : !connected && canWake && onWakeDesktop ? (
              <button
                type="button"
                onClick={() => void onWakeDesktop()}
                className="px-2.5 py-1 rounded-full bg-amber-500/20 hover:bg-amber-500/30 text-amber-200 border border-amber-500/40 font-sans font-semibold"
              >
                Wake PC
              </button>
            ) : (
              <>
                {power?.keep_awake_until && onKeepAwake ? (
                  <button
                    type="button"
                    onClick={() => void onKeepAwake(null)}
                    title="Click to release Keep Awake override"
                    className="px-2 py-0.5 rounded-full bg-emerald-500/20 text-emerald-200 border border-emerald-500/40"
                  >
                    hold ✕
                  </button>
                ) : (
                  <>
                    {sleepInhibited && (
                      <span className="px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">
                        awake
                      </span>
                    )}
                    {connected && power?.auto_sleep_enabled && onKeepAwake && (
                      <button
                        type="button"
                        onClick={() => void onKeepAwake(3600)}
                        title="Keep desktop awake for 1 hour"
                        className="hidden sm:inline-flex px-2 py-0.5 rounded-full bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700"
                      >
                        +1h
                      </button>
                    )}
                  </>
                )}
                {connected && onSleepNow && (power?.auto_sleep_enabled || canWake) && (
                  <button
                    type="button"
                    onClick={() => void onSleepNow()}
                    title="Put desktop to sleep now (llama-server stays warm in RAM)"
                    className="px-2 py-0.5 rounded-full bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700"
                  >
                    Sleep
                  </button>
                )}
              </>
            )}
            <button
              type="button"
              onClick={() => setShowNew((v) => !v)}
              className="min-h-[36px] px-3.5 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white font-sans text-xs font-semibold"
            >
              {showNew ? 'Close' : '+ New Session'}
            </button>
          </div>
        </div>
      </header>

      <main className="max-w-4xl mx-auto px-4 py-5 space-y-5">
        <AttentionQueue
          gates={pendingGates}
          onResolve={(gid, d) => void onResolveGate(gid, d)}
          onJumpToSession={(sid) => onOpenSession(sid)}
        />

        {showNew && (
          <form
            onSubmit={submit}
            className="rounded-2xl border border-indigo-500/40 bg-slate-900 p-4 space-y-3 shadow-lg"
          >
            <div className="text-sm font-bold text-slate-100">Launch Dedicated Session</div>

            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                onClick={() => setMode('scratch')}
                className={`min-h-[40px] rounded-xl text-xs font-semibold border ${
                  mode === 'scratch'
                    ? 'bg-indigo-600 text-white border-indigo-500'
                    : 'bg-slate-950 text-slate-300 border-slate-800'
                }`}
              >
                Scratch Dir (Research / New Project)
              </button>
              <button
                type="button"
                onClick={() => setMode('repo')}
                className={`min-h-[40px] rounded-xl text-xs font-semibold border ${
                  mode === 'repo'
                    ? 'bg-indigo-600 text-white border-indigo-500'
                    : 'bg-slate-950 text-slate-300 border-slate-800'
                }`}
              >
                Repo Worktree (Existing Git Repo)
              </button>
            </div>

            {mode === 'repo' && (
              <input
                value={repoPath}
                onChange={(e) => setRepoPath(e.target.value)}
                placeholder="Linux repo path (e.g. /home/user/projects/my-app)"
                className="w-full min-h-[44px] px-3.5 rounded-xl bg-slate-950 border border-slate-800 focus:border-indigo-500 focus:outline-none text-xs font-mono text-slate-100"
                required
              />
            )}

            <select
              value={preset}
              onChange={(e) => setPreset(e.target.value as WorkflowPreset)}
              className="w-full h-11 px-3 py-2 rounded-xl bg-slate-950 border border-slate-800 text-xs text-slate-100"
            >
              <option value="manual">Default: Antigravity (Can call Local {localAgent.label} subagent)</option>
              <option value="agy_qwen4">Hybrid: Antigravity + Local {localAgent.label} (OpenCode)</option>
              <option value="local_qwen4">100% Local: {localAgent.label} via OpenCode (1M ctx)</option>
              <option value="implement_review">Optional: Antigravity Implement + Codex Review</option>
              <option value="parallel_bakeoff">Optional: Parallel Bake-Off (Antigravity vs Codex)</option>
            </select>

            <textarea
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              rows={4}
              autoFocus
              placeholder={`What should we work on? (Title is auto-generated by local ${localAgent.label})…`}
              className="w-full p-3.5 rounded-xl bg-slate-950 border border-slate-800 focus:border-indigo-500 focus:outline-none text-sm text-slate-100"
              required
            />

            <label
              className={`flex items-start gap-2.5 rounded-xl border px-3 py-2.5 cursor-pointer transition ${
                yoloMode
                  ? 'border-amber-500/60 bg-amber-950/25'
                  : 'border-slate-800 bg-slate-950/70 hover:border-slate-700'
              }`}
            >
              <input
                type="checkbox"
                checked={yoloMode}
                onChange={(e) => setYoloMode(e.target.checked)}
                className="mt-0.5 h-4 w-4 rounded border-slate-600 bg-slate-900 accent-amber-500 shrink-0"
              />
              <span className="min-w-0 space-y-0.5">
                <span className="block text-xs font-semibold text-slate-100">
                  ⚡ YOLO mode
                </span>
                <span className="block text-[11px] text-slate-400 leading-snug">
                  Remove workspace isolation &amp; approval gates so agents can read, edit, and run
                  commands outside this session&apos;s workspace.
                </span>
              </span>
            </label>

            <button
              type="submit"
              disabled={submitting}
              className="w-full min-h-[44px] rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-sm font-semibold disabled:opacity-50"
            >
              {submitting ? 'Provisioning Dedicated Session…' : 'Launch Session →'}
            </button>
          </form>
        )}

        <ProviderQuotaDashboard connected={connected} />

        <section className="space-y-3">
          <div className="flex items-center justify-between">
            <h2 className="text-xs font-semibold uppercase tracking-wide text-slate-400">
              Sessions ({activeSessions.length})
            </h2>
            {archivedSessions.length > 0 && (
              <button
                type="button"
                onClick={() => setShowArchived((v) => !v)}
                className="text-xs text-slate-400 hover:text-slate-200"
              >
                {showArchived ? 'Hide' : 'Show'} Archived ({archivedSessions.length})
              </button>
            )}
          </div>

          {activeSessions.length === 0 && !showNew && (
            <div className="rounded-2xl border border-dashed border-slate-800 p-8 text-center space-y-2">
              <div className="text-sm font-semibold text-slate-200">No Active Sessions</div>
              <p className="text-xs text-slate-400">
                Tap <strong>+ New Session</strong> to launch a dedicated Chat + Visualize workspace.
              </p>
            </div>
          )}

          <div className="space-y-2.5">
            {activeSessions.map((s) => {
              const gateCount = gatesBySession.get(s.id) || 0;
              const schedCount = schedulesBySession.get(s.id) || 0;
              const isConfirming = confirmDeleteId === s.id;
              return (
                <div
                  key={s.id}
                  className="rounded-2xl border border-slate-800 bg-slate-900/75 hover:border-indigo-500/50 transition p-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3"
                >
                  <button
                    type="button"
                    onClick={() => onOpenSession(s.id)}
                    className="flex-1 text-left min-w-0 space-y-1.5"
                  >
                    <div className="flex items-center gap-2 flex-wrap">
                      <span className="text-sm font-bold text-slate-50 truncate">{s.title}</span>
                      <span
                        className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border ${
                          s.state === 'ACTIVE'
                            ? 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35'
                            : 'bg-slate-800 text-slate-300 border-slate-700'
                        }`}
                      >
                        {s.state}
                      </span>
                      {s.yolo_mode && (
                        <span className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/45 text-[10px] font-semibold">
                          ⚡ YOLO
                        </span>
                      )}
                      {gateCount > 0 && (
                        <span className="px-2 py-0.5 rounded-full bg-amber-500/20 text-amber-200 border border-amber-500/40 text-[10px] font-semibold">
                          ⚠ {gateCount} approval
                        </span>
                      )}
                      {schedCount > 0 && (
                        <span className="px-2 py-0.5 rounded-full bg-sky-500/15 text-sky-200 border border-sky-500/40 text-[10px] font-semibold">
                          ⏰ {schedCount} scheduled
                        </span>
                      )}
                    </div>

                    <div className="flex items-center gap-2 flex-wrap text-xs">
                      <span className="font-mono text-[11px] text-slate-400">
                        {s.session_branch || s.mode}
                      </span>
                      <span className="text-slate-600">·</span>
                      <span className="text-[11px] text-slate-500">{relativeTime(s.updated_at)}</span>
                      {(s.agents || []).map((a) => (
                        <span
                          key={a.id}
                          className="px-1.5 py-0.5 rounded bg-slate-950 border border-slate-800 text-[11px] font-mono text-slate-300"
                        >
                          @{a.id} · {a.state}
                        </span>
                      ))}
                    </div>
                  </button>

                  <div className="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      onClick={() => onOpenSession(s.id)}
                      className="min-h-[36px] px-3 rounded-xl bg-indigo-600/20 border border-indigo-500/40 hover:bg-indigo-600 hover:text-white text-indigo-200 text-xs font-semibold"
                    >
                      Open →
                    </button>
                    <button
                      type="button"
                      onClick={() => void onArchiveSession(s.id)}
                      className="min-h-[36px] px-2.5 rounded-xl bg-slate-950 border border-slate-800 hover:border-slate-600 text-slate-400 text-xs"
                      title="Archive session"
                    >
                      Archive
                    </button>
                    {!isConfirming ? (
                      <button
                        type="button"
                        onClick={() => setConfirmDeleteId(s.id)}
                        className="min-h-[36px] px-2.5 rounded-xl bg-slate-950 border border-slate-800 hover:border-rose-500/50 text-rose-400 text-xs"
                        title="Delete session"
                      >
                        ✕
                      </button>
                    ) : (
                      <button
                        type="button"
                        onClick={async () => {
                          setConfirmDeleteId(null);
                          await onDeleteSession(s.id);
                        }}
                        className="min-h-[36px] px-2.5 rounded-xl bg-rose-600 text-white text-xs font-semibold"
                      >
                        Delete?
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </section>

        {showArchived && archivedSessions.length > 0 && (
          <section className="space-y-2 pt-2 border-t border-slate-800/80">
            <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-500">
              Archived ({archivedSessions.length})
            </h3>
            {archivedSessions.map((s) => (
              <div
                key={s.id}
                className="rounded-xl border border-slate-800/70 bg-slate-900/40 px-3.5 py-2.5 flex items-center justify-between gap-2 text-xs"
              >
                <button
                  type="button"
                  onClick={() => onOpenSession(s.id)}
                  className="text-left text-slate-300 hover:text-white truncate"
                >
                  {s.title} <span className="font-mono text-slate-500">({s.id})</span>
                </button>
                <button
                  type="button"
                  onClick={() => void onDeleteSession(s.id)}
                  className="px-2.5 py-1 rounded-lg bg-rose-950/40 border border-rose-500/30 text-rose-300 shrink-0"
                >
                  Delete
                </button>
              </div>
            ))}
          </section>
        )}
      </main>
    </div>
  );
}
