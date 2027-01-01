import { useCallback, useEffect, useState } from 'react';
import { apiUrl } from './config';
import { RawInspectorDrawer } from './components/RawInspectorDrawer';
import { SessionsHome } from './components/SessionsHome';
import { SessionWorkspace } from './components/SessionWorkspace';
import { WakingBanner } from './components/WorkerStatusControls';
import { useEventStream } from './sync/useEventStream';
import type { GateDecision, LandMode, ProviderType, WorkflowPreset } from './types';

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
    surfaces,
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

  const readErr = async (res: Response, fallback: string): Promise<string> => {
    try {
      const data = await res.json();
      if (typeof data?.detail === 'string') return data.detail;
    } catch {
      // ignore
    }
    return `${fallback} (HTTP ${res.status})`;
  };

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
    try {
      const res = await wakeAwareFetch(
        `/api/v1/gates/${gateId}/resolve`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ decision }),
        },
        'resolve_gate'
      );
      if (!res.ok) reportError(await readErr(res, 'Failed to resolve approval gate'));
      await refreshFleet();
    } catch (err) {
      reportError(
        err instanceof Error && err.message.includes('wake')
          ? err.message
          : 'Network error resolving gate — check Tailscale connection'
      );
    }
  };

  const handleCreateSession = async (payload: {
    title?: string;
    mode: 'repo' | 'scratch';
    repo_path?: string;
    preset: WorkflowPreset;
    yolo_mode: boolean;
    prompt: string;
  }) => {
    try {
      const res = await wakeAwareFetch(
        '/api/v1/sessions',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        'create_session'
      );
      if (!res.ok) {
        reportError(await readErr(res, 'Failed to launch session'));
        return;
      }
      const data = await res.json();
      await refreshFleet();
      navigateToSession(data.session.id);
    } catch (err) {
      reportError(
        err instanceof Error && err.message.includes('wake')
          ? err.message
          : 'Network error launching session — check Tailscale connection'
      );
    }
  };

  const handleSteer = async (target: string, text: string, hardInterrupt: boolean) => {
    if (!routeSessionId) return;
    const clientCmdId = `cli_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
    const tempId = appendOptimisticUserPrompt(
      routeSessionId,
      target,
      text,
      hardInterrupt,
      clientCmdId
    );
    try {
      const res = await wakeAwareFetch(
        `/api/v1/sessions/${routeSessionId}/steer`,
        {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-Idempotency-Key': clientCmdId,
          },
          body: JSON.stringify({ target, text, hard_interrupt: hardInterrupt }),
        },
        'steer_message'
      );
      if (!res.ok) {
        removeOptimisticEntry(routeSessionId, tempId);
        reportError(await readErr(res, 'Failed to send message'));
        return;
      }
      const data = await res.json().catch(() => null);
      if (data?.queued && data?.command_id) {
        markOptimisticQueued(routeSessionId, tempId, data.command_id);
      }
      await refreshFleet();
    } catch (err) {
      removeOptimisticEntry(routeSessionId, tempId);
      reportError(
        err instanceof Error && err.message.includes('wake')
          ? err.message
          : 'Network error sending message — check Tailscale connection'
      );
    }
  };

  const handleSleepNow = async () => {
    try {
      const res = await fetch(apiUrl('/api/v1/power/sleep'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ force: false }),
      });
      if (!res.ok) {
        reportError(await readErr(res, 'Cannot sleep desktop right now'));
        return;
      }
      await refreshFleet();
    } catch {
      reportError('Network error requesting desktop sleep');
    }
  };

  const handleKeepAwake = async (durationSec: number | null) => {
    try {
      const res = await wakeAwareFetch(
        '/api/v1/power/keep-awake',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ duration_sec: durationSec }),
        },
        'keep_awake'
      );
      if (!res.ok) {
        reportError(await readErr(res, 'Failed to update Keep Awake'));
        return;
      }
      await refreshFleet();
    } catch {
      reportError('Network error updating Keep Awake');
    }
  };

  const handleWakeDesktop = async () => {
    const ok = await ensureDesktopAwake('manual_button');
    if (!ok) {
      reportError('Desktop did not respond within 75s — verify WoWLAN / Pi wake service');
    }
  };

  const handleAddAgent = async (provider: ProviderType, id: string, role: string) => {
    if (!routeSessionId) return;
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${routeSessionId}/agents`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ spec: { id, provider, role } }),
      });
      if (!res.ok) reportError(await readErr(res, `Failed to add @${id}`));
      await refreshFleet();
    } catch {
      reportError(`Network error adding @${id}`);
    }
  };

  const handleLandSession = async (mode: LandMode) => {
    if (!routeSessionId) return;
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${routeSessionId}/land`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mode }),
      });
      if (!res.ok) reportError(await readErr(res, 'Failed to land session'));
      await refreshFleet();
    } catch {
      reportError('Network error landing session');
    }
  };

  const handleArchiveSession = async (sid: string) => {
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${sid}/archive`), { method: 'POST' });
      if (!res.ok) reportError(await readErr(res, 'Failed to archive session'));
      await refreshFleet();
      if (routeSessionId === sid) navigateToSession(null);
    } catch {
      reportError('Network error archiving session');
    }
  };

  const handleDeleteSession = async (sid: string) => {
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${sid}`), { method: 'DELETE' });
      if (!res.ok) reportError(await readErr(res, 'Failed to delete session'));
      await refreshFleet();
      if (routeSessionId === sid) navigateToSession(null);
    } catch {
      reportError('Network error deleting session');
    }
  };

  const handleRefreshVisualize = async () => {
    if (!routeSessionId) return;
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${routeSessionId}/visualize/refresh`), { method: 'POST' });
      if (!res.ok) reportError(await readErr(res, 'Failed to refresh Visualize'));
      await refreshVisualizations(routeSessionId);
    } catch {
      reportError('Network error refreshing Visualize');
    }
  };

  const handleToggleYoloMode = async (enabled: boolean) => {
    if (!routeSessionId) return;
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${routeSessionId}/yolo`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ yolo_mode: enabled }),
      });
      if (!res.ok) reportError(await readErr(res, 'Failed to update YOLO mode'));
      await refreshFleet();
    } catch {
      reportError('Network error updating YOLO mode');
    }
  };

  const handleCancelSchedule = async (scheduleId: string) => {
    if (!routeSessionId) return;
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${routeSessionId}/schedules/${scheduleId}`), {
        method: 'DELETE',
      });
      if (!res.ok) reportError(await readErr(res, 'Failed to cancel scheduled wakeup'));
      await refreshFleet();
    } catch {
      reportError('Network error cancelling scheduled wakeup');
    }
  };

  const handleRunScheduleNow = async (scheduleId: string) => {
    if (!routeSessionId) return;
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${routeSessionId}/schedules/${scheduleId}/run-now`), {
        method: 'POST',
      });
      if (!res.ok) reportError(await readErr(res, 'Failed to trigger scheduled wakeup'));
      await refreshFleet();
    } catch {
      reportError('Network error triggering scheduled wakeup');
    }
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
          entries={chatBySession[activeSession.id] || []}
          pendingGates={sessionGates}
          pendingSchedules={sessionSchedules}
          visualizations={visualizationsBySession[activeSession.id] || []}
          surface={surfaces[`surface_${activeSession.id}`]}
          streamingByAgent={streamingBySession[activeSession.id] || {}}
          liveStatusByAgent={liveStatusBySession[activeSession.id] || {}}
          onBack={() => navigateToSession(null)}
          onSend={handleSteer}
          onResolveGate={handleResolveGate}
          onCancelSchedule={handleCancelSchedule}
          onRunScheduleNow={handleRunScheduleNow}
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
