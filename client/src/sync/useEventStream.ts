import { useCallback, useEffect, useRef, useState } from 'react';
import { apiUrl, wsUrl } from '../config';
import { mergeChatEntries } from '../utils/chatOrder';
import { eventToDecisionChips } from '../utils/decisionChips';
import {
  applyAgentStatusFrame,
  eventToChatEntry,
  eventToVisualizationMeta,
  parseWorkerStateFrame,
  stagedFrameToChatEntry,
} from './eventParser';
import {
  applyTextClear,
  applyTextDelta,
  clearAgentStreaming,
  emptyStreamingState,
  ManagedEventSocket,
  type StreamingState,
} from './streamLifecycle';
import type {
  ChatEntry,
  DecisionChipsState,
  DesktopWakeState,
  EventRecord,
  FleetSnapshot,
  GatewayStatus,
  LiveAgentStatus,
  VisualizationMeta,
} from '../types';
import {
  loadCachedFleet,
  loadSavedWakeConfig,
  probeDesktopHealth,
  saveCachedFleet,
  saveWakeConfig,
  wakeDesktopAndWait,
  type WakeServiceConfig,
} from './wakeController';

const SEQ_STORAGE_KEY = 'agent_tunnel_last_seq';

export function useEventStream() {
  const [decisionChipsBySession, setDecisionChipsBySession] = useState<
    Record<string, DecisionChipsState>
  >({});
  const [fleet, setFleet] = useState<FleetSnapshot | null>(() => loadCachedFleet());
  const [connected, setConnected] = useState(false);
  const [wakeConfig, setWakeConfig] = useState<WakeServiceConfig | null>(() => loadSavedWakeConfig());
  const [wakeState, setWakeState] = useState<DesktopWakeState>('awake');
  const [wakeElapsedSec, setWakeElapsedSec] = useState(0);
  const [gateway, setGateway] = useState<GatewayStatus | null>(null);
  const gatewayRef = useRef<GatewayStatus | null>(null);
  const wakePromiseRef = useRef<Promise<boolean> | null>(null);
  const wakeConfigRef = useRef<WakeServiceConfig | null>(wakeConfig);
  const lastAutoWakeAtRef = useRef<number>(0);

  useEffect(() => {
    wakeConfigRef.current = wakeConfig;
  }, [wakeConfig]);

  const applyGateway = useCallback((g: GatewayStatus) => {
    gatewayRef.current = g;
    setGateway(g);
    if (g.enabled) {
      setWakeState(g.worker_state === 'online' ? 'awake' : g.worker_state === 'waking' ? 'waking' : 'offline');
      setWakeElapsedSec(Math.round(g.wake_elapsed_sec || 0));
    }
  }, []);
  const [chatBySession, setChatBySession] = useState<Record<string, ChatEntry[]>>({});
  const [visualizationsBySession, setVisualizationsBySession] = useState<
    Record<string, VisualizationMeta[]>
  >({});
  const [streamingState, setStreamingState] = useState<StreamingState>(() => emptyStreamingState());
  const [liveStatusBySession, setLiveStatusBySession] = useState<
    Record<string, Record<string, LiveAgentStatus>>
  >({});
  const [lastSeq, setLastSeq] = useState<number>(() => {
    const saved = localStorage.getItem(SEQ_STORAGE_KEY);
    return saved ? Math.max(0, parseInt(saved, 10) || 0) : 0;
  });

  const refreshTimerRef = useRef<number | null>(null);

  const refreshFleet = useCallback(async (): Promise<boolean> => {
    try {
      const res = await fetch(apiUrl('/api/v1/fleet'), { cache: 'no-store' });
      if (!res.ok) return false;
      const snap = (await res.json()) as FleetSnapshot;
      setFleet(snap);
      saveCachedFleet(snap);
      if (snap.gateway?.enabled) {
        applyGateway(snap.gateway);
      } else {
        setWakeState('awake');
        setWakeElapsedSec(0);
      }
      if (snap.power && snap.power.wake_service_url !== undefined) {
        const wakeToken = snap.gateway?.enabled
          ? null
          : (snap.power.wake_service_token ?? wakeConfigRef.current?.token ?? null);
        const updated = saveWakeConfig(snap.power.wake_service_url, wakeToken);
        setWakeConfig(updated);
      }
      return true;
    } catch {
      // Transient offline / sleeping state handled by wake controller & WS reconnect
      return false;
    }
  }, [applyGateway]);

  const ensureDesktopAwake = useCallback(
    async (reason = 'user_message'): Promise<boolean> => {
      if (gatewayRef.current?.enabled) {
        try {
          const res = await fetch(apiUrl('/api/v1/gateway/wake'), { method: 'POST' });
          return res.ok;
        } catch {
          return true;
        }
      }
      if (wakePromiseRef.current) {
        return wakePromiseRef.current;
      }
      const cfg = wakeConfigRef.current;
      if (!cfg) {
        return probeDesktopHealth(1800);
      }
      const promise = (async () => {
        setWakeState('waking');
        setWakeElapsedSec(0);
        const ok = await wakeDesktopAndWait(cfg, {
          reason,
          timeoutMs: 75000,
          pollIntervalMs: 1200,
          onProgress: (sec) => setWakeElapsedSec(sec),
        });
        if (ok) {
          setWakeState('awake');
          setWakeElapsedSec(0);
          void refreshFleet();
        } else {
          setWakeState('offline');
        }
        return ok;
      })().finally(() => {
        wakePromiseRef.current = null;
      });
      wakePromiseRef.current = promise;
      return promise;
    },
    [refreshFleet]
  );

  const wakeAwareFetch = useCallback(
    async (input: string, init?: RequestInit, reason = 'user_message'): Promise<Response> => {
      const targetUrl = apiUrl(input);
      if (gatewayRef.current?.enabled) {
        return fetch(targetUrl, init);
      }
      const canWake = Boolean(wakeConfigRef.current);
      try {
        const res = await fetch(targetUrl, init);
        if (res.status !== 502 && res.status !== 503 && res.status !== 504) {
          return res;
        }
        if (!canWake) return res;
      } catch (err) {
        if (!canWake) throw err;
      }
      const woke = await ensureDesktopAwake(reason);
      if (!woke) {
        throw new Error('Desktop did not wake in time — check power/Wi-Fi and retry');
      }
      return fetch(targetUrl, init);
    },
    [ensureDesktopAwake]
  );

  const scheduleRefreshFleet = useCallback(() => {
    if (refreshTimerRef.current !== null) return;
    refreshTimerRef.current = window.setTimeout(() => {
      refreshTimerRef.current = null;
      void refreshFleet();
    }, 250);
  }, [refreshFleet]);

  const refreshVisualizations = useCallback(async (sessionId: string) => {
    try {
      const res = await fetch(apiUrl(`/api/v1/sessions/${sessionId}/visualize`));
      if (!res.ok) return;
      const data = await res.json();
      const versions = (data.versions || []) as VisualizationMeta[];
      setVisualizationsBySession((prev) => ({ ...prev, [sessionId]: versions }));
    } catch {
      // Ignore while offline
    }
  }, []);

  const hydrateSession = useCallback(
    async (sessionId: string) => {
      try {
        const res = await fetch(apiUrl(`/api/v1/sessions/${sessionId}`));
        if (!res.ok) return;
        const detail = await res.json();
        const events = (detail.events || []) as EventRecord[];
        const chatSource = Array.isArray(detail.chat_entries)
          ? (detail.chat_entries as EventRecord[])
          : events;
        const parsedChat: ChatEntry[] = [];
        let latestChips: DecisionChipsState | null = null;
        for (const ev of events) {
          const parsedChips = eventToDecisionChips(ev);
          if (parsedChips && (!latestChips || parsedChips.toSeq >= latestChips.toSeq)) {
            latestChips = parsedChips;
          }
        }
        for (const ev of chatSource) {
          const ce = eventToChatEntry(ev);
          if (ce) parsedChat.push(ce);
        }

        if (latestChips) {
          const chipsToSet = latestChips;
          setDecisionChipsBySession((prev) => {
            const cur = prev[sessionId];
            if (cur && cur.toSeq > chipsToSet.toSeq) return prev;
            return { ...prev, [sessionId]: chipsToSet };
          });
        }
        setChatBySession((prev) => ({
          ...prev,
          [sessionId]: mergeChatEntries(prev[sessionId] || [], parsedChat),
        }));
        if (Array.isArray(detail.visualizations) && detail.visualizations.length > 0) {
          setVisualizationsBySession((prev) => ({
            ...prev,
            [sessionId]: detail.visualizations as VisualizationMeta[],
          }));
        } else {
          void refreshVisualizations(sessionId);
        }
      } catch {
        // Ignore while offline
      }
    },
    [refreshVisualizations]
  );

  const appendOptimisticUserPrompt = useCallback(
    (
      sessionId: string,
      target: string,
      text: string,
      hardInterrupt: boolean,
      commandId?: string,
      attachments?: import('../types').MediaAttachment[]
    ): number => {
      const tempId = -Date.now() - Math.floor(Math.random() * 1000);
      setChatBySession((prev) => {
        const current = prev[sessionId] || [];
        let maxSeq = 0;
        for (const e of current) {
          if (!e.optimistic && e.seq_id > maxSeq) {
            maxSeq = e.seq_id;
          }
        }
        const entry: ChatEntry = {
          seq_id: tempId,
          session_id: sessionId,
          agent_id: 'user',
          entry_type: 'user_prompt',
          target,
          text,
          attachments: attachments && attachments.length > 0 ? attachments : undefined,
          hard_interrupt: hardInterrupt,
          created_at: Date.now() / 1000,
          optimistic: true,
          after_seq: maxSeq,
          command_id: commandId,
        };
        return {
          ...prev,
          [sessionId]: mergeChatEntries(current, [entry]),
        };
      });
      return tempId;
    },
    []
  );

  const removeOptimisticEntry = useCallback((sessionId: string, tempId: number) => {
    setChatBySession((prev) => ({
      ...prev,
      [sessionId]: (prev[sessionId] || []).filter((e) => e.seq_id !== tempId),
    }));
  }, []);

  const toggleWakeOnAppOpen = useCallback(async (enabled: boolean): Promise<void> => {
    try {
      const res = await fetch(apiUrl('/api/v1/gateway/config'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ wake_on_app_open: enabled }),
      });
      if (res.ok) {
        const snap = (await res.json()) as GatewayStatus;
        applyGateway({ ...(gatewayRef.current || { enabled: true, wake_elapsed_sec: 0, queued_commands: 0 }), ...snap, enabled: true });
      } else if (gatewayRef.current) {
        applyGateway({ ...gatewayRef.current, wake_on_app_open: enabled });
      }
    } catch {
      if (gatewayRef.current) applyGateway({ ...gatewayRef.current, wake_on_app_open: enabled });
    }
  }, [applyGateway]);

  const markOptimisticQueued = useCallback((sessionId: string, tempId: number, commandId: string) => {
    setChatBySession((prev) => {
      const updated = (prev[sessionId] || []).map((e) =>
        e.seq_id === tempId ? { ...e, command_id: commandId, delivery_state: 'queued' as const } : e,
      );
      return {
        ...prev,
        [sessionId]: mergeChatEntries([], updated),
      };
    });
  }, []);

  useEffect(() => {
    void refreshFleet().then((ok) => {
      if (
        !ok &&
        !gatewayRef.current?.enabled &&
        wakeConfigRef.current &&
        document.visibilityState === 'visible' &&
        Date.now() - lastAutoWakeAtRef.current > 30000
      ) {
        lastAutoWakeAtRef.current = Date.now();
        void ensureDesktopAwake('app_open');
      }
    });
  }, [refreshFleet, ensureDesktopAwake]);

  useEffect(() => {
    let cursor = lastSeq;

    const managed = new ManagedEventSocket({
      createSocket: () => new WebSocket(wsUrl(`/api/v1/stream?since=${cursor}`)),
      onOpen: () => {
        setConnected(true);
        if (!gatewayRef.current?.enabled) {
          setWakeState('awake');
          setWakeElapsedSec(0);
        }
        // Clear any partial ephemeral streaming drafts from a prior broken connection;
        // persisted messages arrive cleanly via ?since=cursor catch-up.
        setStreamingState(emptyStreamingState());
        void refreshFleet();
      },
      onClose: () => {
        setConnected(false);
      },
      shouldWakeOnClose: () => {
        if (gatewayRef.current?.enabled) return false;
        if (
          wakeConfigRef.current &&
          document.visibilityState === 'visible' &&
          Date.now() - lastAutoWakeAtRef.current > 35000
        ) {
          lastAutoWakeAtRef.current = Date.now();
          return true;
        }
        return false;
      },
      ensureAwake: (reason) => ensureDesktopAwake(reason),
      onMessage: (rawData) => {
        try {
          const msg = JSON.parse(rawData);
          if (msg.kind === 'worker_state') {
            const prev = gatewayRef.current?.worker_state;
            const g = parseWorkerStateFrame(msg);
            applyGateway(g);
            if (g.worker_state === 'online' && prev !== 'online') {
              scheduleRefreshFleet();
            }
            return;
          }
          if (msg.kind === 'staged_chat') {
            const staged = stagedFrameToChatEntry(msg);
            if (staged) {
              setChatBySession((prev) => ({
                ...prev,
                [staged.sessionId]: mergeChatEntries(prev[staged.sessionId] || [], [staged.entry]),
              }));
            }
            return;
          }
          if (msg.kind === 'outbox_updated') {
            if (typeof msg.queued_commands === 'number' && gatewayRef.current) {
              applyGateway({ ...gatewayRef.current, queued_commands: msg.queued_commands });
            }
            const cmdKey =
              typeof msg.idempotency_key === 'string' && msg.idempotency_key
                ? msg.idempotency_key
                : typeof msg.command_id === 'string'
                  ? msg.command_id
                  : null;
            if (msg.status === 'DELIVERED' && cmdKey) {
              setChatBySession((prev) => {
                const next = { ...prev };
                for (const [sid, list] of Object.entries(next)) {
                  next[sid] = list.map((e) =>
                    e.optimistic && e.command_id === cmdKey
                      ? { ...e, delivery_state: 'delivered' as const }
                      : e
                  );
                }
                return next;
              });
              scheduleRefreshFleet();
            } else if (msg.status === 'FAILED' && cmdKey) {
              setChatBySession((prev) => {
                const next = { ...prev };
                for (const [sid, list] of Object.entries(next)) {
                  next[sid] = list.map((e) =>
                    e.command_id === cmdKey ? { ...e, delivery_state: 'failed' as const } : e
                  );
                }
                return next;
              });
            }
            return;
          }
          if (msg.kind === 'heartbeat') return;
          if (msg.kind === 'cursor_reset') {
            cursor = 0;
            setLastSeq(0);
            localStorage.setItem(SEQ_STORAGE_KEY, '0');
            setDecisionChipsBySession({});
            setChatBySession({});
            setStreamingState(emptyStreamingState());
            void refreshFleet();
            return;
          }

          // Ephemeral real-time streaming deltas & live activity updates (not in SQLite)
          if (msg.kind === 'text_delta') {
            const sid = String(msg.session_id || '');
            const aid = String(msg.agent_id || '');
            const delta = String(msg.delta || '');
            if (sid && aid && delta) {
              setStreamingState((prev) =>
                applyTextDelta(prev, {
                  sessionId: sid,
                  agentId: aid,
                  delta,
                  provider: typeof msg.provider === 'string' ? msg.provider : undefined,
                  deltaSeq: typeof msg.delta_seq === 'number' ? msg.delta_seq : undefined,
                  streamEpoch: typeof msg.stream_epoch === 'string' ? msg.stream_epoch : undefined,
                })
              );
            }
            return;
          }

          if (msg.kind === 'text_clear') {
            const sid = String(msg.session_id || '');
            const aid = String(msg.agent_id || '');
            if (sid && aid) {
              setStreamingState((prev) =>
                applyTextClear(prev, {
                  sessionId: sid,
                  agentId: aid,
                  deltaSeq: typeof msg.delta_seq === 'number' ? msg.delta_seq : undefined,
                  streamEpoch: typeof msg.stream_epoch === 'string' ? msg.stream_epoch : undefined,
                })
              );
            }
            return;
          }

          if (msg.kind === 'agent_status') {
            const sid = String(msg.session_id || '');
            const aid = String(msg.agent_id || '');
            if (sid && aid) {
              setLiveStatusBySession((prev) => ({
                ...prev,
                [sid]: {
                  ...(prev[sid] || {}),
                  [aid]: applyAgentStatusFrame(prev[sid]?.[aid], msg),
                },
              }));
            }
            return;
          }

          const ev = msg as EventRecord;
          if (typeof ev.seq_id === 'number') {
            cursor = Math.max(cursor, ev.seq_id);
            setLastSeq(cursor);
            localStorage.setItem(SEQ_STORAGE_KEY, String(cursor));
          }
          const parsedChips = eventToDecisionChips(ev);
          if (parsedChips) {
            setDecisionChipsBySession((prev) => {
              const cur = prev[ev.session_id];
              if (cur && cur.toSeq > parsedChips.toSeq) return prev;
              return { ...prev, [ev.session_id]: parsedChips };
            });
          }
          const ce = eventToChatEntry(ev);
          if (ce) {
            setChatBySession((prev) => ({
              ...prev,
              [ev.session_id]: mergeChatEntries(prev[ev.session_id] || [], [ce]),
            }));
            // Clear any ephemeral streaming bubble & live thought once the agent's persisted message or error lands
            if (ce.entry_type === 'agent_message' || ce.entry_type === 'error') {
              setStreamingState((prev) => clearAgentStreaming(prev, ev.session_id, ce.agent_id));
              setLiveStatusBySession((prev) => {
                const sessMap = prev[ev.session_id];
                const cur = sessMap?.[ce.agent_id];
                if (!cur?.thought) return prev;
                return {
                  ...prev,
                  [ev.session_id]: {
                    ...sessMap,
                    [ce.agent_id]: { ...cur, thought: undefined },
                  },
                };
              });
            }
          }
          const vizMeta = eventToVisualizationMeta(ev);
          if (vizMeta) {
            setVisualizationsBySession((prev) => {
              const list = (prev[ev.session_id] || []).filter((v) => v.version !== vizMeta.version);
              return { ...prev, [ev.session_id]: [vizMeta, ...list].sort((a, b) => b.version - a.version) };
            });
          }
          if (ev.kind === 'gate_state' || ev.kind === 'session_state' || ev.kind === 'chat_entry') {
            if (ev.kind !== 'chat_entry' || ev.raw_payload?.entry_type === 'agent_message') {
              scheduleRefreshFleet();
            }
          }
        } catch {
          // Ignore malformed frames
        }
      },
    });

    const onVisibility = () => {
      if (document.visibilityState === 'visible') {
        managed.handleVisibilityVisible();
      }
    };

    managed.connect(false);
    document.addEventListener('visibilitychange', onVisibility);

    return () => {
      if (refreshTimerRef.current !== null) {
        window.clearTimeout(refreshTimerRef.current);
      }
      document.removeEventListener('visibilitychange', onVisibility);
      managed.close();
    };
  }, [refreshFleet, scheduleRefreshFleet, ensureDesktopAwake]);

  return {
    fleet,
    decisionChipsBySession,
    connected,
    wakeState,
    wakeElapsedSec,
    canWake: Boolean(wakeConfig),
    lastSeq,
    chatBySession,
    visualizationsBySession,
    streamingBySession: streamingState.bySession,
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
  };
}
