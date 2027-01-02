import { useState } from 'react';
import type {
  ApprovalGateRecord,
  CreateSchedulePayload,
  DesktopWakeState,
  GateDecision,
  GatewayStatus,
  LocalGpuSnapshot,
  PowerStatusSnapshot,
  ProviderDescriptor,
  ScheduledEventRecord,
  SessionRecord,
  WorkflowPreset,
} from '../types';
import { AttentionQueue } from './AttentionQueue';
import { ProviderQuotaDashboard } from './ProviderQuotaDashboard';
import { WorkerStatusControls } from './WorkerStatusControls';
import { localAgentMeta, localProviderLabel } from '../utils/providerMeta';
import { sortSessionsMostRecentFirst } from '../utils/sessionOrder';
import {
  buildCronFromPreset,
  formatScheduleCadence,
  formatScheduleCountdown,
  formatScheduleTime,
} from '../utils/scheduleFormat';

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
    initial_schedule?: CreateSchedulePayload;
  }) => Promise<void>;
  onResolveGate: (gateId: string, decision: GateDecision) => Promise<void>;
  onRunScheduleNow: (sessionId: string, scheduleId: string) => Promise<void>;
  onCancelSchedule: (sessionId: string, scheduleId: string) => Promise<void>;
  onArchiveSession: (sessionId: string) => Promise<void>;
  onDeleteSession: (sessionId: string) => Promise<void>;
  onWakeDesktop?: () => Promise<void>;
  onSleepNow?: () => Promise<void>;
  onKeepAwake?: (durationSec: number | null, extend?: boolean) => Promise<void>;
  gateway?: GatewayStatus | null;
  onToggleWakeOnAppOpen?: (enabled: boolean) => Promise<void>;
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
  onRunScheduleNow,
  onCancelSchedule,
  onArchiveSession,
  onDeleteSession,
  onWakeDesktop,
  onSleepNow,
  onKeepAwake,
  gateway,
  onToggleWakeOnAppOpen,
}: Props) {
  const [showNew, setShowNew] = useState(false);
  const [showArchived, setShowArchived] = useState(false);
  const [schedulesOpen, setSchedulesOpen] = useState(true);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);

  const [mode, setMode] = useState<'repo' | 'scratch'>('scratch');
  const [repoPath, setRepoPath] = useState('');
  const [preset, setPreset] = useState<WorkflowPreset>('manual');
  const [yoloMode, setYoloMode] = useState(false);
  const [prompt, setPrompt] = useState('');
  const [enableSchedule, setEnableSchedule] = useState(false);
  const [schedCadence, setSchedCadence] = useState<'daily' | 'weekdays' | 'hourly' | 'custom'>('daily');
  const [schedTime, setSchedTime] = useState('08:00');
  const [schedCustomCron, setSchedCustomCron] = useState('0 8 * * *');
  const [schedPromptOverride, setSchedPromptOverride] = useState('');
  const [submitting, setSubmitting] = useState(false);

  // Preset labels follow the server-advertised local model (from [llm].model),
  // not a hard-coded qwen4/glimmer string.
  const localAgent = localAgentMeta(providers);
  const localProvider = localProviderLabel(providers);

  const orderedSessions = sortSessionsMostRecentFirst(sessions);
  const activeSessions = orderedSessions.filter((s) => s.state !== 'ARCHIVED');
  const archivedSessions = orderedSessions.filter((s) => s.state === 'ARCHIVED');
  const sessionTitleById = new Map<string, string>(sessions.map((s) => [s.id, s.title]));

  const gatesBySession = new Map<string, number>();
  for (const g of pendingGates) {
    gatesBySession.set(g.session_id, (gatesBySession.get(g.session_id) || 0) + 1);
  }
  const activeSchedules = pendingSchedules
    .filter((sc) => sc.status === 'PENDING')
    .slice()
    .sort((a, b) => a.run_at - b.run_at);
  const schedulesBySession = new Map<string, ScheduledEventRecord[]>();
  for (const sc of activeSchedules) {
    const list = schedulesBySession.get(sc.session_id) || [];
    list.push(sc);
    schedulesBySession.set(sc.session_id, list);
  }

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!prompt.trim()) return;
    setSubmitting(true);
    try {
      let initial_schedule: CreateSchedulePayload | undefined;
      if (enableSchedule) {
        const cronExpr =
          schedCadence === 'custom'
            ? schedCustomCron.trim()
            : buildCronFromPreset(schedCadence, schedTime);
        if (cronExpr) {
          initial_schedule = {
            cron_expr: cronExpr,
            label: formatScheduleCadence({ cron_expr: cronExpr }),
            prompt: schedPromptOverride.trim() || prompt.trim(),
          };
        }
      }
      await onCreateSession({
        mode,
        repo_path: mode === 'repo' ? repoPath.trim() : undefined,
        preset,
        yolo_mode: yoloMode,
        prompt: prompt.trim(),
        initial_schedule,
      });
      setPrompt('');
      setYoloMode(false);
      setEnableSchedule(false);
      setSchedPromptOverride('');
      setShowNew(false);
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="sticky top-0 z-20 bg-slate-950/90 backdrop-blur border-b border-slate-800 px-4 py-3">
        <div className="max-w-4xl mx-auto flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2.5">
            <span
              className={`w-2.5 h-2.5 rounded-full ${
                connected ? 'bg-emerald-400' : 'bg-amber-400 animate-pulse'
              }`}
            />
            <span className="text-base font-bold tracking-tight">agent-tunnel</span>
          </div>
          <div className="flex flex-wrap items-center justify-end gap-2 text-xs font-mono text-slate-400">
            {localGpu && (localGpu.active.length > 0 || localGpu.queued.length > 0) && (
              <span className="px-2 py-0.5 rounded-full bg-violet-500/15 text-violet-300 border border-violet-500/35">
                GPU: @{localGpu.active[0]?.agent_id || 'busy'}
                {localGpu.queued.length > 0 ? ` +${localGpu.queued.length}q` : ''}
              </span>
            )}
            <WorkerStatusControls
              variant="full"
              connected={connected}
              gateway={gateway}
              power={power}
              sleepInhibited={sleepInhibited}
              wakeState={wakeState}
              wakeElapsedSec={wakeElapsedSec}
              canWake={canWake}
              onWakeDesktop={onWakeDesktop}
              onSleepNow={onSleepNow}
              onKeepAwake={onKeepAwake}
              onToggleWakeOnAppOpen={onToggleWakeOnAppOpen}
            />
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
              <option value="agy_qwen4">Hybrid: Antigravity + Local {localAgent.label} ({localProvider})</option>
              <option value="local_qwen4">100% Local: {localAgent.label} via {localProvider} (1M ctx)</option>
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

            <div
              className={`rounded-xl border px-3 py-2.5 space-y-2.5 transition ${
                enableSchedule
                  ? 'border-sky-500/60 bg-sky-950/20'
                  : 'border-slate-800 bg-slate-950/70 hover:border-slate-700'
              }`}
            >
              <label className="flex items-start gap-2.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={enableSchedule}
                  onChange={(e) => setEnableSchedule(e.target.checked)}
                  className="mt-0.5 h-4 w-4 rounded border-slate-600 bg-slate-900 accent-sky-500 shrink-0"
                />
                <span className="min-w-0 space-y-0.5">
                  <span className="block text-xs font-semibold text-slate-100">
                    ⏰ Schedule recurring wakeup (cron)
                  </span>
                  <span className="block text-[11px] text-slate-400 leading-snug">
                    Automatically wake Desktop (RTC + Pi WoL) and re-run this session on a DST-safe schedule.
                  </span>
                </span>
              </label>
              {enableSchedule && (
                <div className="space-y-2 pt-1 border-t border-sky-500/20">
                  <div className="flex flex-wrap items-center gap-2">
                    <select
                      value={schedCadence}
                      onChange={(e) =>
                        setSchedCadence(e.target.value as 'daily' | 'weekdays' | 'hourly' | 'custom')
                      }
                      className="rounded-lg bg-slate-900 border border-slate-700 px-2.5 py-1.5 text-xs text-slate-100"
                    >
                      <option value="daily">Daily</option>
                      <option value="weekdays">Weekdays (Mon–Fri)</option>
                      <option value="hourly">Hourly</option>
                      <option value="custom">Custom Cron</option>
                    </select>
                    {(schedCadence === 'daily' || schedCadence === 'weekdays') && (
                      <input
                        type="time"
                        value={schedTime}
                        onChange={(e) => setSchedTime(e.target.value)}
                        className="rounded-lg bg-slate-900 border border-slate-700 px-2.5 py-1.5 text-xs font-mono text-slate-100"
                      />
                    )}
                    {schedCadence === 'custom' && (
                      <input
                        type="text"
                        value={schedCustomCron}
                        onChange={(e) => setSchedCustomCron(e.target.value)}
                        placeholder="0 8 * * *"
                        className="flex-1 min-w-[120px] rounded-lg bg-slate-900 border border-slate-700 px-2.5 py-1.5 text-xs font-mono text-slate-100"
                      />
                    )}
                    <span className="text-[11px] font-mono text-sky-300/80">
                      {schedCadence === 'custom'
                        ? schedCustomCron
                        : buildCronFromPreset(schedCadence, schedTime)}
                    </span>
                  </div>
                  <input
                    type="text"
                    value={schedPromptOverride}
                    onChange={(e) => setSchedPromptOverride(e.target.value)}
                    placeholder="Optional recurring wakeup prompt (defaults to session prompt above)"
                    className="w-full rounded-lg bg-slate-900 border border-slate-700 px-2.5 py-1.5 text-xs text-slate-100 placeholder:text-slate-500"
                  />
                </div>
              )}
            </div>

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

        {activeSchedules.length > 0 && (
          <section className="rounded-2xl border border-sky-500/30 bg-sky-950/15 p-3.5 space-y-2.5">
            <button
              type="button"
              onClick={() => setSchedulesOpen((v) => !v)}
              className="w-full flex items-center justify-between gap-2 text-left"
            >
              <div className="flex items-center gap-2 min-w-0">
                <span className="text-xs font-semibold uppercase tracking-wide text-sky-200">
                  ⏰ Upcoming Schedules ({activeSchedules.length})
                </span>
                <span className="text-[11px] font-mono text-sky-300/80 truncate">
                  Next: {formatScheduleTime(activeSchedules[0].run_at)} (
                  {formatScheduleCountdown(activeSchedules[0].run_at)})
                </span>
              </div>
              <span className="text-xs text-sky-300 shrink-0">{schedulesOpen ? '▴' : '▾'}</span>
            </button>

            {schedulesOpen && (
              <div className="space-y-2">
                {activeSchedules.map((sc) => (
                  <div
                    key={sc.id}
                    className="rounded-xl border border-sky-500/20 bg-slate-950/75 px-3 py-2.5 flex flex-col sm:flex-row sm:items-center justify-between gap-2 text-xs"
                  >
                    <button
                      type="button"
                      onClick={() => onOpenSession(sc.session_id)}
                      className="flex-1 min-w-0 text-left space-y-1"
                    >
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="font-semibold text-sky-100">
                          {sc.label || 'Scheduled Wakeup'}
                        </span>
                        <span className="px-1.5 py-0.5 rounded bg-sky-500/15 border border-sky-500/35 text-[10px] font-mono text-sky-200">
                          {formatScheduleCadence(sc)}
                        </span>
                        <span className="text-[11px] text-slate-400">
                          {formatScheduleTime(sc.run_at)} · {formatScheduleCountdown(sc.run_at)}
                        </span>
                        {sc.run_count > 0 && (
                          <span className="text-[10px] font-mono text-slate-500">
                            #{sc.run_count}
                            {sc.max_runs ? `/${sc.max_runs}` : ''}
                          </span>
                        )}
                      </div>
                      <div className="text-[11px] text-slate-400 truncate">
                        <span className="text-slate-300 font-medium">
                          {sessionTitleById.get(sc.session_id) || sc.session_id}
                        </span>
                        <span className="mx-1.5 text-slate-600">·</span>
                        <span>{sc.prompt}</span>
                      </div>
                    </button>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <button
                        type="button"
                        onClick={() => void onRunScheduleNow(sc.session_id, sc.id)}
                        className="px-2.5 py-1 rounded-lg bg-sky-600/25 border border-sky-500/40 hover:bg-sky-600/45 text-[11px] font-semibold text-sky-100"
                      >
                        Run
                      </button>
                      <button
                        type="button"
                        onClick={() => void onCancelSchedule(sc.session_id, sc.id)}
                        className="px-2.5 py-1 rounded-lg bg-rose-950/40 border border-rose-500/40 hover:bg-rose-600/40 text-[11px] text-rose-200"
                      >
                        Cancel
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </section>
        )}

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
              const sessionScheds = schedulesBySession.get(s.id) || [];
              const nextSched = sessionScheds[0];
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
                      {s.provisional && (
                        <span className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/45 text-[10px] font-semibold">
                          Queued · waking PC
                        </span>
                      )}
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
                      {nextSched && (
                        <span
                          title={`Next run: ${formatScheduleTime(nextSched.run_at)} (${formatScheduleCountdown(nextSched.run_at)})`}
                          className="px-2 py-0.5 rounded-full bg-sky-500/15 text-sky-200 border border-sky-500/40 text-[10px] font-semibold"
                        >
                          ⏰{' '}
                          {nextSched.cron_expr || nextSched.repeat_interval_sec
                            ? formatScheduleCadence(nextSched)
                            : formatScheduleTime(nextSched.run_at)}
                          {sessionScheds.length > 1 ? ` +${sessionScheds.length - 1}` : ''}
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
