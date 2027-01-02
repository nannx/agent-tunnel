import { useCallback, useEffect, useState } from 'react';
import { RawInspectorDrawer } from './components/RawInspectorDrawer';
import { SessionsHome } from './components/SessionsHome';
import { SessionWorkspace } from './components/SessionWorkspace';
import { WakingBanner } from './components/WorkerStatusControls';
import { useEventStream } from './sync/useEventStream';
import type {
  CreateSchedulePayload,
  GateDecision,
  LandMode,
  MediaAttachment,
  MediaAttachmentInput,
  ProviderType,
  WorkflowPreset,
} from './types';
import { executeApiAction, makeIdempotencyKey, type ApiActionOptions } from './utils/apiAction';

function readRouteSessionId(): string | null {
  const path = window.location.pathname;
  const m = path.match(/^\/s\/([^/]+)\/?$/);
  if (m && m[1]) return decodeURIComponent(m[1]);
  const params = new URLSearchParams(window.location.search);
  const qSess = params.get('session');
  if (qSess) return qSess;
  return null;
}

export function App() {
  const {
    fleet,
    decisionChipsBySession,
    connected,
    wakeState,
    wakeElapsedSec,
    canWake,
    chatBySession,
    visualizationsBySession,
    streamingBySession,
    liveStatusBySession,
    refreshFleet,
    refreshVisualizations,
    hydrateSession,
    appendOptimisticUserPrompt,
    removeOptimisticEntry,
    markOptimisticQueued,
    ensureDesktopAwake,
    wakeAwareFetch,
    gateway,
    toggleWakeOnAppOpen,
  } = useEventStream();

  const [routeSessionId, setRouteSessionId] = useState<string | null>(() => readRouteSessionId());
  const [rawRange, setRawRange] = useState<{ from_seq: number; to_seq: number } | null>(null);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);

  const reportError = useCallback((msg: string) => {
    setErrorBanner(msg);
    window.setTimeout(() => setErrorBanner((cur) => (cur === msg ? null : cur)), 6000);
  }, []);

  const apiAction = useCallback(
    async <T = unknown,>(path: string, opts: ApiActionOptions) => {
      const result = await executeApiAction<T>(wakeAwareFetch, path, opts);
      if (!result.ok) {
        reportError(result.error);
      }
      return result;
    },
    [wakeAwareFetch, reportError]
  );

  const navigateToSession = useCallback((sid: string | null) => {
    setRouteSessionId(sid);
    setRawRange(null);
    const nextUrl = sid ? `/s/${encodeURIComponent(sid)}` : '/';
    if (window.location.pathname !== nextUrl) {
      window.history.pushState({ sessionId: sid }, '', nextUrl);
    }
  }, []);

  useEffect(() => {
    const onPop = () => setRouteSessionId(readRouteSessionId());
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  useEffect(() => {
    if (routeSessionId) {
      void hydrateSession(routeSessionId);
    }
  }, [routeSessionId, hydrateSession]);

  const sessions = fleet?.sessions || [];
  const activeSession = routeSessionId
    ? sessions.find((s) => s.id === routeSessionId) || null
    : null;

  const handleResolveGate = async (gateId: string, decision: GateDecision) => {
    await apiAction(`/api/v1/gates/${gateId}/resolve`, {
      body: { decision },
      reason: 'resolve_gate',
      errorFallback: 'Failed to resolve approval gate',
      networkErrorMessage: 'Network error resolving gate — check Tailscale connection',
    });
    await refreshFleet();
  };

  const handleCreateSchedule = async (
    sessionId: string,
    payload: CreateSchedulePayload
  ): Promise<boolean> => {
    const res = await apiAction(`/api/v1/sessions/${sessionId}/schedules`, {
      body: payload,
      reason: 'create_schedule',
      errorFallback: 'Failed to save scheduled wakeup',
      networkErrorMessage: 'Network error saving scheduled wakeup',
    });
    if (res.ok) await refreshFleet();
    return res.ok;
  };

  const handleCreateSession = async (payload: {
    title?: string;
    mode: 'repo' | 'scratch';
    repo_path?: string;
    preset: WorkflowPreset;
    yolo_mode: boolean;
    prompt: string;
    initial_schedule?: CreateSchedulePayload;
  }) => {
    const { initial_schedule, ...sessionBody } = payload;
    const res = await apiAction<{ session: { id: string } }>('/api/v1/sessions', {
      body: sessionBody,
      reason: 'create_session',
      errorFallback: 'Failed to launch session',
      networkErrorMessage: 'Network error launching session — check Tailscale connection',
    });
    if (!res.ok || !res.data?.session?.id) return;
    const newSessionId = res.data.session.id;
    if (initial_schedule) {
      await apiAction(`/api/v1/sessions/${newSessionId}/schedules`, {
        body: initial_schedule,
        reason: 'create_schedule',
        errorFallback: 'Session created, but failed to register schedule',
        networkErrorMessage: 'Network error registering schedule',
      });
    }
    await refreshFleet();
    navigateToSession(newSessionId);
  };

  const handleSteer = async (
    target: string,
    text: string,
    hardInterrupt: boolean,
    attachments?: MediaAttachmentInput[],
    attachmentPreviews?: MediaAttachment[]
  ) => {
    if (!routeSessionId) return;
    const clientCmdId = makeIdempotencyKey('cli');
    const tempId = appendOptimisticUserPrompt(
      routeSessionId,
      target,
      text,
      hardInterrupt,
      clientCmdId,
      attachmentPreviews
    );
    const body: Record<string, unknown> = { target, text, hard_interrupt: hardInterrupt };
    if (attachments && attachments.length > 0) {
      body.attachments = attachments;
    }
    const res = await apiAction<{ queued?: boolean; command_id?: string }>(
      `/api/v1/sessions/${routeSessionId}/steer`,
      {
        body,
        reason: 'steer_message',
        idempotencyKey: clientCmdId,
        errorFallback: 'Failed to send message',
        networkErrorMessage: 'Network error sending message — check Tailscale connection',
      }
    );
    if (!res.ok) {
      removeOptimisticEntry(routeSessionId, tempId);
      return;
    }
    if (res.data?.queued && res.data?.command_id) {
      markOptimisticQueued(routeSessionId, tempId, res.data.command_id);
    }
    await refreshFleet();
  };

  const handleSleepNow = async () => {
    const res = await apiAction('/api/v1/power/sleep', {
      body: { force: false },
      skipWake: true,
      reason: 'power_sleep',
      errorFallback: 'Cannot sleep desktop right now',
      networkErrorMessage: 'Network error requesting desktop sleep',
    });
    if (res.ok) await refreshFleet();
  };

  const handleKeepAwake = async (durationSec: number | null, extend = false) => {
    const res = await apiAction('/api/v1/power/keep-awake', {
      body: { duration_sec: durationSec, extend },
      reason: 'keep_awake',
      errorFallback: 'Failed to update Keep Awake',
      networkErrorMessage: 'Network error updating Keep Awake',
    });
    if (res.ok) await refreshFleet();
  };

  const handleWakeDesktop = async () => {
    const ok = await ensureDesktopAwake('manual_button');
    if (!ok) {
      reportError('Desktop did not respond within 75s — verify WoWLAN / Pi wake service');
    }
  };

  const handleAddAgent = async (provider: ProviderType, id: string, role: string) => {
    if (!routeSessionId) return;
    await apiAction(`/api/v1/sessions/${routeSessionId}/agents`, {
      body: { spec: { id, provider, role } },
      reason: 'add_agent',
      errorFallback: `Failed to add @${id}`,
      networkErrorMessage: `Network error adding @${id}`,
    });
    await refreshFleet();
  };

  const handleLandSession = async (mode: LandMode) => {
    if (!routeSessionId) return;
    await apiAction(`/api/v1/sessions/${routeSessionId}/land`, {
      body: { mode },
      reason: 'land_session',
      errorFallback: 'Failed to land session',
      networkErrorMessage: 'Network error landing session',
    });
    await refreshFleet();
  };

  const handleArchiveSession = async (sid: string) => {
    await apiAction(`/api/v1/sessions/${sid}/archive`, {
      reason: 'archive_session',
      errorFallback: 'Failed to archive session',
      networkErrorMessage: 'Network error archiving session',
    });
    await refreshFleet();
    if (routeSessionId === sid) navigateToSession(null);
  };

  const handleDeleteSession = async (sid: string) => {
    await apiAction(`/api/v1/sessions/${sid}`, {
      method: 'DELETE',
      reason: 'delete_session',
      errorFallback: 'Failed to delete session',
      networkErrorMessage: 'Network error deleting session',
    });
    await refreshFleet();
    if (routeSessionId === sid) navigateToSession(null);
  };

  const handleRefreshVisualize = async () => {
    if (!routeSessionId) return;
    await apiAction(`/api/v1/sessions/${routeSessionId}/visualize/refresh`, {
      reason: 'refresh_visualize',
      errorFallback: 'Failed to refresh Visualize',
      networkErrorMessage: 'Network error refreshing Visualize',
    });
    await refreshVisualizations(routeSessionId);
  };

  const handleToggleYoloMode = async (enabled: boolean) => {
    if (!routeSessionId) return;
    await apiAction(`/api/v1/sessions/${routeSessionId}/yolo`, {
      body: { yolo_mode: enabled },
      reason: 'toggle_yolo',
      errorFallback: 'Failed to update YOLO mode',
      networkErrorMessage: 'Network error updating YOLO mode',
    });
    await refreshFleet();
  };

  const handleCancelSchedule = async (sessionId: string, scheduleId: string) => {
    await apiAction(`/api/v1/sessions/${sessionId}/schedules/${scheduleId}`, {
      method: 'DELETE',
      reason: 'cancel_schedule',
      errorFallback: 'Failed to cancel scheduled wakeup',
      networkErrorMessage: 'Network error cancelling scheduled wakeup',
    });
    await refreshFleet();
  };

  const handleRunScheduleNow = async (sessionId: string, scheduleId: string) => {
    await apiAction(`/api/v1/sessions/${sessionId}/schedules/${scheduleId}/run-now`, {
      reason: 'run_schedule_now',
      errorFallback: 'Failed to trigger scheduled wakeup',
      networkErrorMessage: 'Network error triggering scheduled wakeup',
    });
    await refreshFleet();
  };

  if (routeSessionId) {
    if (!activeSession) {
      return (
        <div className="min-h-screen bg-slate-950 text-slate-100 flex items-center justify-center p-6">
          <div className="max-w-sm w-full rounded-2xl border border-slate-800 bg-slate-900 p-6 text-center space-y-3">
            <div className="text-sm font-semibold">
              {fleet ? 'Session not found' : 'Loading session…'}
            </div>
            <button
              type="button"
              onClick={() => navigateToSession(null)}
              className="min-h-[40px] px-4 rounded-xl bg-indigo-600 text-white text-xs font-semibold"
            >
              ← Back to Sessions
            </button>
          </div>
        </div>
      );
    }

    const sessionGates = (fleet?.pending_gates || []).filter(
      (g) => g.session_id === activeSession.id
    );
    const sessionSchedules = (fleet?.pending_schedules || []).filter(
      (s) => s.session_id === activeSession.id && s.status === 'PENDING'
    );

    return (
      <>
        <SessionWorkspace
          session={activeSession}
          connected={connected}
          localGpu={fleet?.local_gpu}
          providers={fleet?.providers}
          sleepInhibited={fleet?.sleep_inhibited}
          power={fleet?.power}
          entries={chatBySession[activeSession.id] || []}
          pendingGates={sessionGates}
          pendingSchedules={sessionSchedules}
          visualizations={visualizationsBySession[activeSession.id] || []}
          decisionChips={decisionChipsBySession[activeSession.id]}
          streamingByAgent={streamingBySession[activeSession.id] || {}}
          liveStatusByAgent={liveStatusBySession[activeSession.id] || {}}
          onBack={() => navigateToSession(null)}
          onSend={handleSteer}
          onResolveGate={handleResolveGate}
          onCreateSchedule={(p) => handleCreateSchedule(activeSession.id, p)}
          onCancelSchedule={(sid) => handleCancelSchedule(activeSession.id, sid)}
          onRunScheduleNow={(sid) => handleRunScheduleNow(activeSession.id, sid)}
          onToggleYoloMode={handleToggleYoloMode}
          onAddAgent={handleAddAgent}
          onLandSession={handleLandSession}
          onArchiveSession={() => handleArchiveSession(activeSession.id)}
          onDeleteSession={() => handleDeleteSession(activeSession.id)}
          onRefreshVisualize={handleRefreshVisualize}
          onInspectRaw={(from_seq, to_seq) => setRawRange({ from_seq, to_seq })}
          gateway={gateway}
          onWakeDesktop={handleWakeDesktop}
        />
        <RawInspectorDrawer
          sessionId={activeSession.id}
          range={rawRange}
          onClose={() => setRawRange(null)}
        />
        <WakingBanner
          gateway={gateway}
          wakeState={wakeState}
          wakeElapsedSec={wakeElapsedSec}
          inSession
        />
        {errorBanner && (
          <div className="fixed top-14 left-1/2 -translate-x-1/2 z-50 max-w-md w-[92%] rounded-xl border border-rose-500/60 bg-rose-950/95 px-3.5 py-2.5 text-xs text-rose-100 shadow-2xl flex items-center justify-between gap-2">
            <span>{errorBanner}</span>
            <button type="button" onClick={() => setErrorBanner(null)} className="text-rose-300 font-bold">
              ✕
            </button>
          </div>
        )}
      </>
    );
  }

  return (
    <>
      <SessionsHome
        sessions={sessions}
        pendingGates={fleet?.pending_gates || []}
        pendingSchedules={fleet?.pending_schedules || []}
        connected={connected}
        sleepInhibited={fleet?.sleep_inhibited}
        power={fleet?.power}
        wakeState={wakeState}
        wakeElapsedSec={wakeElapsedSec}
        canWake={canWake}
        localGpu={fleet?.local_gpu}
        providers={fleet?.providers}
        onOpenSession={(sid) => navigateToSession(sid)}
        onCreateSession={handleCreateSession}
        onResolveGate={handleResolveGate}
        onRunScheduleNow={handleRunScheduleNow}
        onCancelSchedule={handleCancelSchedule}
        onArchiveSession={handleArchiveSession}
        onDeleteSession={handleDeleteSession}
        onWakeDesktop={handleWakeDesktop}
        onSleepNow={handleSleepNow}
        onKeepAwake={handleKeepAwake}
        gateway={gateway}
        onToggleWakeOnAppOpen={toggleWakeOnAppOpen}
      />
      <WakingBanner
        gateway={gateway}
        wakeState={wakeState}
        wakeElapsedSec={wakeElapsedSec}
      />
      {errorBanner && (
        <div className="fixed top-14 left-1/2 -translate-x-1/2 z-50 max-w-md w-[92%] rounded-xl border border-rose-500/60 bg-rose-950/95 px-3.5 py-2.5 text-xs text-rose-100 shadow-2xl flex items-center justify-between gap-2">
          <span>{errorBanner}</span>
          <button type="button" onClick={() => setErrorBanner(null)} className="text-rose-300 font-bold">
            ✕
          </button>
        </div>
      )}
    </>
  );
}
