import { useCallback, useEffect, useState } from 'react';
import type {
  ApprovalGateRecord,
  ChatEntry,
  CreateSchedulePayload,
  DecisionChipsState,
  GateDecision,
  GatewayStatus,
  LandMode,
  LocalGpuSnapshot,
  MediaAttachment,
  MediaAttachmentInput,
  PowerStatusSnapshot,
  ProviderDescriptor,
  ProviderType,
  ScheduledEventRecord,
  SessionRecord,
  VisualizationMeta,
} from '../types';
import { DEFAULT_PROVIDERS, defaultAgentOption, providerPillClass } from '../utils/providerMeta';
import { ChatPane } from './ChatPane';
import { SessionMediaDrawer } from './chat/MediaCards';
import { ScheduleModal } from './ScheduleModal';
import { VisualizePane } from './VisualizePane';
import { WorkerStatusControls } from './WorkerStatusControls';

interface Props {
  session: SessionRecord;
  connected: boolean;
  localGpu?: LocalGpuSnapshot;
  providers?: ProviderDescriptor[];
  sleepInhibited?: boolean;
  power?: PowerStatusSnapshot;
  entries: ChatEntry[];
  pendingGates: ApprovalGateRecord[];
  pendingSchedules: ScheduledEventRecord[];
  visualizations: VisualizationMeta[];
  decisionChips?: DecisionChipsState;
  streamingByAgent: Record<string, { text: string; provider?: string }>;
  liveStatusByAgent: Record<string, { state: string; activity: string }>;
  onBack: () => void;
  onSend: (
    target: string,
    text: string,
    hardInterrupt: boolean,
    attachments?: MediaAttachmentInput[],
    attachmentPreviews?: MediaAttachment[]
  ) => Promise<void>;
  onResolveGate: (gateId: string, decision: GateDecision) => Promise<void>;
  onCreateSchedule: (payload: CreateSchedulePayload) => Promise<boolean>;
  onCancelSchedule: (scheduleId: string) => Promise<void>;
  onRunScheduleNow: (scheduleId: string) => Promise<void>;
  onToggleYoloMode: (enabled: boolean) => Promise<void>;
  onAddAgent: (provider: ProviderType, id: string, role: string) => Promise<void>;
  onLandSession: (mode: LandMode) => Promise<void>;
  onArchiveSession: () => Promise<void>;
  onDeleteSession: () => Promise<void>;
  onRefreshVisualize: () => Promise<void>;
  onInspectRaw: (fromSeq: number, toSeq: number) => void;
  gateway?: GatewayStatus | null;
  onWakeDesktop?: () => Promise<void>;
}

function agentPillClass(state: string, provider: string, providers?: ProviderDescriptor[]): string {
  if (state === 'QUEUED') return 'bg-amber-500/15 text-amber-200 border-amber-500/40';
  if (state === 'WAITING_APPROVAL') return 'bg-rose-500/15 text-rose-200 border-rose-500/40';
  if (state === 'RUNNING') return 'bg-indigo-500/20 text-indigo-200 border-indigo-400/50';
  return providerPillClass(provider, providers);
}

export function SessionWorkspace({
  session,
  connected,
  localGpu,
  providers,
  sleepInhibited,
  power,
  entries,
  pendingGates,
  pendingSchedules,
  visualizations,
  decisionChips,
  streamingByAgent,
  liveStatusByAgent,
  onBack,
  onSend,
  onResolveGate,
  onCreateSchedule,
  onCancelSchedule,
  onRunScheduleNow,
  onToggleYoloMode,
  onAddAgent,
  onLandSession,
  onArchiveSession,
  onDeleteSession,
  onRefreshVisualize,
  onInspectRaw,
  gateway,
  onWakeDesktop,
}: Props) {
  const [mobileTab, setMobileTab] = useState<'chat' | 'visualize'>('chat');
  const [showActions, setShowActions] = useState(false);
  const [showSchedules, setShowSchedules] = useState(false);
  const [showMediaDrawer, setShowMediaDrawer] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [toast, setToast] = useState<string | null>(null);

  const latestVizVersion = visualizations[0]?.version ?? 0;
  const [seenVizVersion, setSeenVizVersion] = useState(latestVizVersion);

  useEffect(() => {
    setSeenVizVersion(latestVizVersion);
  }, [session.id]);

  useEffect(() => {
    if (mobileTab === 'visualize') {
      setSeenVizVersion(latestVizVersion);
    }
  }, [mobileTab, latestVizVersion]);

  const hasUnreadViz = latestVizVersion > seenVizVersion && mobileTab !== 'visualize';

  const agents = (session.agents || []).map((a) => {
    const live = liveStatusByAgent[a.id];
    return {
      ...a,
      state: live?.state || a.state,
      current_activity: live?.activity || a.current_activity,
    };
  });
  const anyWorking = agents.some((a) => a.state === 'RUNNING' || a.state === 'QUEUED');

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast((cur) => (cur === msg ? null : cur)), 2800);
  }, []);

  const handlePromptFromViz = useCallback(
    (prompt: string, target?: string | null) => {
      const resolvedTarget =
        target || (agents.length === 1 ? `@${agents[0].id}` : '@session');
      void onSend(resolvedTarget, prompt, false);
      showToast(`Sent to ${resolvedTarget}`);
      setMobileTab('chat');
    },
    [agents, onSend, showToast]
  );

  return (
    <div className="h-[100dvh] flex flex-col overflow-hidden bg-slate-950 text-slate-100">
      {/* Top Dedicated Session Header */}
      <header className="shrink-0 border-b border-slate-800 bg-slate-950/95 px-3 sm:px-4 py-2.5 flex items-center justify-between gap-2 relative z-30">
        <div className="flex items-center gap-2.5 min-w-0">
          <button
            type="button"
            onClick={onBack}
            className="min-h-[36px] px-2.5 rounded-xl bg-slate-900 border border-slate-800 hover:border-slate-600 text-xs font-medium text-slate-200 shrink-0 inline-flex items-center gap-1"
          >
            <span aria-hidden="true" className="text-sm leading-none">←</span>
            <span>Sessions</span>
          </button>
          <div className="min-w-0">
            <div className="flex items-center gap-2 min-w-0">
              <span
                className={`w-2 h-2 rounded-full shrink-0 ${
                  connected ? 'bg-emerald-400' : 'bg-amber-400 animate-pulse'
                }`}
              />
              <h1 className="text-sm sm:text-base font-bold text-slate-50 truncate">
                {session.title}
              </h1>
            </div>
            <div className="text-[11px] font-mono text-slate-400 truncate">
              {session.session_branch || `${session.mode} · ${session.id}`}
            </div>
          </div>
        </div>

        <div className="flex items-center gap-1.5 shrink-0">
          {/* Desktop live agent pills */}
          <div className="hidden md:flex items-center gap-1.5 mr-1">
            {agents.map((a) => (
              <span
                key={a.id}
                title={a.current_activity || a.state}
                className={`px-2 py-0.5 rounded-full border text-[11px] font-mono flex items-center gap-1 ${agentPillClass(a.state, a.provider, providers)}`}
              >
                {(a.state === 'RUNNING' || a.state === 'QUEUED') && (
                  <span className="w-1.5 h-1.5 rounded-full bg-current animate-pulse" />
                )}
                <span>@{a.id}</span>
                <span className="opacity-80">{a.state}</span>
              </span>
            ))}
          </div>

          {localGpu && (localGpu.active.length > 0 || localGpu.queued.length > 0) && (
            <span className="hidden sm:inline-flex px-2 py-0.5 rounded-full bg-violet-500/15 text-violet-300 border border-violet-500/35 text-[11px] font-mono">
              GPU: @{localGpu.active[0]?.agent_id || 'busy'}
              {localGpu.queued.length > 0 ? ` +${localGpu.queued.length}q` : ''}
            </span>
          )}

          {session.yolo_mode && (
            <span
              title="YOLO mode: workspace isolation & approval gates removed"
              className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/45 text-[11px] font-semibold shrink-0"
            >
              ⚡ YOLO
            </span>
          )}

          <WorkerStatusControls
            variant="compact"
            connected={connected}
            gateway={gateway}
            power={power}
            sleepInhibited={sleepInhibited}
            onWakeDesktop={onWakeDesktop}
          />

          <button
            type="button"
            onClick={() => setShowMediaDrawer(true)}
            title="View all media & files in this session"
            className="min-h-[36px] px-2.5 rounded-xl bg-slate-900 border border-slate-700 hover:border-indigo-500 text-xs font-semibold text-slate-200"
          >
            📎 Files
          </button>

          <button
            type="button"
            onClick={() => {
              setShowActions((v) => !v);
              setConfirmDelete(false);
            }}
            className="min-h-[36px] px-3 rounded-xl bg-slate-900 border border-slate-700 hover:border-slate-500 text-xs font-semibold text-slate-100"
          >
            Actions ▾
          </button>
        </div>

        {/* Actions Popover */}
        {showActions && (
          <div className="absolute right-3 top-full mt-1.5 w-72 rounded-2xl border border-slate-700 bg-slate-900 shadow-2xl p-3 space-y-3 z-40">
            <div className="space-y-1.5">
              <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                Add Peer Agent
              </div>
              <div className="grid grid-cols-3 gap-1.5">
                {(providers && providers.length > 0 ? providers : DEFAULT_PROVIDERS)
                  .map(defaultAgentOption)
                  .map((opt) => (
                    <button
                      key={opt.provider}
                      type="button"
                      disabled={!opt.available}
                      title={!opt.available ? 'Requires [llm].base_url configuration' : undefined}
                      onClick={async () => {
                        const existing = new Set(agents.map((a) => a.id));
                        const nextId = existing.has(opt.baseId)
                          ? `${opt.baseId}_${Date.now() % 1000}`
                          : opt.baseId;
                        await onAddAgent(opt.provider, nextId, opt.role);
                        setShowActions(false);
                        showToast(`Added @${nextId}`);
                      }}
                      className="min-h-[38px] rounded-xl bg-slate-950 border border-slate-700 hover:border-indigo-500 disabled:opacity-40 disabled:cursor-not-allowed text-xs font-mono text-slate-200 truncate px-1.5"
                    >
                      {opt.label}
                    </button>
                  ))}
              </div>
            </div>

            {session.mode === 'repo' && (
              <div className="space-y-1.5 border-t border-slate-800 pt-2.5">
                <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                  Land Code Changes
                </div>
                <div className="grid grid-cols-3 gap-1.5">
                  <button
                    type="button"
                    onClick={async () => {
                      await onLandSession('gh_pr');
                      setShowActions(false);
                    }}
                    className="min-h-[36px] rounded-xl bg-indigo-600 text-white text-xs font-semibold"
                  >
                    Open PR
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      await onLandSession('local_merge');
                      setShowActions(false);
                    }}
                    className="min-h-[36px] rounded-xl bg-emerald-600/25 border border-emerald-500/40 text-emerald-200 text-xs font-semibold"
                  >
                    Merge
                  </button>
                  <button
                    type="button"
                    onClick={async () => {
                      await onLandSession('keep_worktree');
                      setShowActions(false);
                    }}
                    className="min-h-[36px] rounded-xl bg-slate-950 border border-slate-700 text-slate-200 text-xs"
                  >
                    Keep Tree
                  </button>
                </div>
              </div>
            )}

            <div className="space-y-1.5 border-t border-slate-800 pt-2.5">
              <label
                className={`flex items-start gap-2 rounded-xl border px-2.5 py-2 cursor-pointer transition ${
                  session.yolo_mode
                    ? 'border-amber-500/60 bg-amber-950/25'
                    : 'border-slate-800 bg-slate-950 hover:border-slate-700'
                }`}
              >
                <input
                  type="checkbox"
                  checked={Boolean(session.yolo_mode)}
                  onChange={async (e) => {
                    const next = e.target.checked;
                    await onToggleYoloMode(next);
                    showToast(next ? 'YOLO mode enabled' : 'YOLO mode disabled');
                  }}
                  className="mt-0.5 h-4 w-4 rounded border-slate-600 bg-slate-900 accent-amber-500 shrink-0"
                />
                <span className="min-w-0">
                  <span className="block text-xs font-semibold text-slate-100">⚡ YOLO mode</span>
                  <span className="block text-[11px] text-slate-400 leading-snug">
                    Remove workspace isolation &amp; approval gates (idle agents reload on next turn).
                  </span>
                </span>
              </label>
            </div>

            <div className="space-y-1.5 border-t border-slate-800 pt-2.5">
              <button
                type="button"
                onClick={() => {
                  setShowActions(false);
                  setShowSchedules(true);
                }}
                className="w-full min-h-[36px] rounded-xl bg-sky-950/40 border border-sky-500/40 hover:border-sky-400 text-xs font-semibold text-sky-100 flex items-center justify-center gap-1.5"
              >
                <span>⏰</span>
                <span>
                  Schedules &amp; Cron{pendingSchedules.length > 0 ? ` (${pendingSchedules.length})` : ''}
                </span>
              </button>
              <button
                type="button"
                onClick={() => {
                  onInspectRaw(1, 999999);
                  setShowActions(false);
                }}
                className="w-full min-h-[36px] rounded-xl bg-slate-950 border border-slate-800 hover:border-slate-600 text-xs text-slate-200"
              >
                Inspect Raw Event Ledger
              </button>
              <div className="grid grid-cols-2 gap-1.5">
                <button
                  type="button"
                  onClick={async () => {
                    await onArchiveSession();
                    setShowActions(false);
                  }}
                  className="min-h-[36px] rounded-xl bg-slate-950 border border-slate-800 hover:border-amber-500/50 text-xs text-amber-200"
                >
                  Archive
                </button>
                {!confirmDelete ? (
                  <button
                    type="button"
                    onClick={() => setConfirmDelete(true)}
                    className="min-h-[36px] rounded-xl bg-rose-950/40 border border-rose-500/40 text-xs text-rose-300"
                  >
                    Delete
                  </button>
                ) : (
                  <button
                    type="button"
                    onClick={async () => {
                      setShowActions(false);
                      await onDeleteSession();
                    }}
                    className="min-h-[36px] rounded-xl bg-rose-600 text-white text-xs font-semibold"
                  >
                    Confirm Delete
                  </button>
                )}
              </div>
            </div>
          </div>
        )}
      </header>

      {/* Mobile 2-Tab Bar (Chat | Visualize) */}
      <div className="lg:hidden shrink-0 border-b border-slate-800 bg-slate-900/70 px-3 py-1.5 grid grid-cols-2 gap-2">
        <button
          type="button"
          onClick={() => setMobileTab('chat')}
          className={`min-h-[40px] rounded-xl text-xs font-semibold flex items-center justify-center gap-2 transition ${
            mobileTab === 'chat'
              ? 'bg-indigo-600 text-white shadow-sm'
              : 'bg-slate-950 text-slate-300 border border-slate-800'
          }`}
        >
          <span>Chat</span>
          {anyWorking && <span className="w-2 h-2 rounded-full bg-emerald-300 animate-pulse" />}
          {pendingGates.length > 0 && (
            <span className="px-1.5 py-0.5 rounded-full bg-amber-500 text-slate-950 text-[10px] font-bold">
              {pendingGates.length}
            </span>
          )}
        </button>

        <button
          type="button"
          onClick={() => setMobileTab('visualize')}
          className={`min-h-[40px] rounded-xl text-xs font-semibold flex items-center justify-center gap-2 transition ${
            mobileTab === 'visualize'
              ? 'bg-indigo-600 text-white shadow-sm'
              : 'bg-slate-950 text-slate-300 border border-slate-800'
          }`}
        >
          <span>Visualize</span>
          {latestVizVersion > 0 && (
            <span
              className={`px-1.5 py-0.5 rounded-full text-[10px] font-mono ${
                mobileTab === 'visualize'
                  ? 'bg-white/20 text-white'
                  : 'bg-indigo-500/20 text-indigo-300'
              }`}
            >
              v{latestVizVersion}
            </span>
          )}
          {hasUnreadViz && <span className="w-2 h-2 rounded-full bg-indigo-400 animate-pulse" />}
        </button>
      </div>

      {/* Main Content Area: Mobile single active tab | Desktop side-by-side Split View */}
      <div className="flex-1 min-h-0 lg:grid lg:grid-cols-12">
        <section
          className={`h-full min-h-0 lg:col-span-5 lg:border-r lg:border-slate-800 ${
            mobileTab === 'chat' ? 'block' : 'hidden lg:block'
          }`}
        >
          <ChatPane
            session={session}
            entries={entries}
            pendingGates={pendingGates}
            pendingSchedules={pendingSchedules}
            decisionChips={decisionChips}
            streamingByAgent={streamingByAgent}
            liveStatusByAgent={liveStatusByAgent}
            onSend={onSend}
            onResolveGate={onResolveGate}
            onCancelSchedule={onCancelSchedule}
            onRunScheduleNow={onRunScheduleNow}
            onOpenSchedules={() => setShowSchedules(true)}
            onInspectRaw={onInspectRaw}
          />
        </section>

        <section
          className={`h-full min-h-0 lg:col-span-7 ${
            mobileTab === 'visualize' ? 'block' : 'hidden lg:block'
          }`}
        >
          <VisualizePane
            sessionId={session.id}
            versions={visualizations}
            providers={providers}
            onRefresh={onRefreshVisualize}
            onChatPromptFromViz={handlePromptFromViz}
          />
        </section>
      </div>

      {showSchedules && (
        <ScheduleModal
          sessionId={session.id}
          sessionTitle={session.title}
          pendingSchedules={pendingSchedules}
          onClose={() => setShowSchedules(false)}
          onCreateSchedule={async (payload) => {
            const ok = await onCreateSchedule(payload);
            if (ok) showToast('Scheduled wakeup saved');
            return ok;
          }}
          onRunScheduleNow={async (sid) => {
            await onRunScheduleNow(sid);
            showToast('Triggered scheduled wakeup');
          }}
          onCancelSchedule={async (sid) => {
            await onCancelSchedule(sid);
            showToast('Cancelled scheduled wakeup');
          }}
        />
      )}

      <SessionMediaDrawer
        sessionId={session.id}
        open={showMediaDrawer}
        onClose={() => setShowMediaDrawer(false)}
      />

      {/* Action Confirmation Toast */}
      {toast && (
        <div className="fixed bottom-20 left-1/2 -translate-x-1/2 z-50 px-4 py-2 rounded-full bg-indigo-600 text-white text-xs font-semibold shadow-xl">
          {toast}
        </div>
      )}
    </div>
  );
}
