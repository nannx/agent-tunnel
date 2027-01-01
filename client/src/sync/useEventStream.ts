import { useCallback, useEffect, useRef, useState } from 'react';
import { A2uiMessageProcessor, type SurfaceState } from '../a2ui/messageProcessor';
import { apiUrl, wsUrl } from '../config';
import { mergeChatEntries } from '../utils/chatOrder';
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
  DesktopWakeState,
  DiffFileEntry,
  EventRecord,
  FleetSnapshot,
  GatewayStatus,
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

function parseWorkerStateFrame(msg: Record<string, unknown>): GatewayStatus {
  return {
    enabled: typeof msg.enabled === 'boolean' ? msg.enabled : true,
    worker_state: String(msg.worker_state || msg.state || 'online') as GatewayStatus['worker_state'],
    worker_last_seen_at:
      typeof msg.worker_last_seen_at === 'number'
        ? msg.worker_last_seen_at
        : typeof msg.last_seen_at === 'number'
          ? msg.last_seen_at
          : null,
    wake_elapsed_sec: Number(msg.wake_elapsed_sec || 0),
    queued_commands: Number(msg.queued_commands || 0),
    wake_on_app_open: Boolean(msg.wake_on_app_open),
    next_wake_at: typeof msg.next_wake_at === 'number' ? msg.next_wake_at : null,
    total_wakes: typeof msg.total_wakes === 'number' ? msg.total_wakes : undefined,
    last_wake_at: typeof msg.last_wake_at === 'number' ? msg.last_wake_at : null,
  };
}

function eventToChatEntry(ev: EventRecord): ChatEntry | null {
  if (ev.kind === 'chat_entry' && ev.raw_payload) {
    const p = ev.raw_payload;
    const et = String(p.entry_type || '');
    if (
      et === 'user_prompt' ||
      et === 'agent_message' ||
      et === 'tool_step' ||
      et === 'diff' ||
      et === 'error'
    ) {
      const evExtra = ev as unknown as Record<string, unknown>;
      const deliveryState = (p.delivery_state ?? evExtra.delivery_state) as
        | ChatEntry['delivery_state']
        | undefined;
      const commandId =
        typeof p.command_id === 'string'
          ? p.command_id
          : typeof evExtra.command_id === 'string'
            ? evExtra.command_id
            : undefined;
      return {
        seq_id: ev.seq_id,
        session_id: ev.session_id,
        agent_id: String(ev.agent_id || (et === 'user_prompt' ? 'user' : 'agent')),
        entry_type: et,
        text: typeof p.text === 'string' ? p.text : undefined,
        target: typeof p.target === 'string' ? p.target : undefined,
        is_initial: Boolean(p.is_initial),
        is_scheduled: Boolean(p.is_scheduled),
        schedule_id: typeof p.schedule_id === 'string' ? p.schedule_id : undefined,
        schedule_label: typeof p.schedule_label === 'string' ? p.schedule_label : undefined,
        hard_interrupt: Boolean(p.hard_interrupt),
        provider: typeof p.provider === 'string' ? p.provider : undefined,
        name: typeof p.name === 'string' ? p.name : undefined,
        label: typeof p.label === 'string' ? p.label : undefined,
        preview: typeof p.preview === 'string' ? p.preview : undefined,
        files: Array.isArray(p.files) ? (p.files as DiffFileEntry[]) : undefined,
        created_at: ev.created_at,
        optimistic: Boolean(p.optimistic ?? evExtra.optimistic),
        delivery_state: deliveryState,
        command_id: commandId,
      };
    }
  }
  if (ev.kind === 'board_event' && ev.raw_payload && typeof ev.raw_payload.summary === 'string') {
    const summary = String(ev.raw_payload.summary);
    // Avoid duplicating user goal/pivot notes that already appear as user_prompt bubbles
    if (summary.startsWith('Session Goal:') || summary.startsWith('[@session pivot]')) {
      return null;
    }
    return {
      seq_id: ev.seq_id,
      session_id: ev.session_id,
      agent_id: String(ev.raw_payload.sender || ev.agent_id || 'board'),
      entry_type: 'board',
      text: summary,
      created_at: ev.created_at,
    };
  }
  return null;
}

export function useEventStream() {
  const processorRef = useRef(new A2uiMessageProcessor());
  const [surfaces, setSurfaces] = useState<Record<string, SurfaceState>>({});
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
    Record<string, Record<string, { state: string; activity: string }>>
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
        for (const ev of events) {
          if (ev.a2ui_messages && ev.a2ui_messages.length > 0) {
            processorRef.current.processMessages(ev.a2ui_messages);
          }
        }
        for (const ev of chatSource) {
          const ce = eventToChatEntry(ev);
          if (ce) parsedChat.push(ce);
        }

        // Legacy fallback: if a pre-upgrade session has no chat_entry rows yet, synthesize readable history from A2UI cards + blackboard
        if (parsedChat.length === 0) {
          const board = (detail.blackboard || []) as Array<{
            id?: number;
            sender?: string;
            summary?: string;
            created_at?: number;
          }>;
          const goalItem = board.find((b) => String(b.summary || '').startsWith('Session Goal:'));
          if (goalItem) {
            parsedChat.push({
              seq_id: 1,
              session_id: sessionId,
              agent_id: 'user',
              entry_type: 'user_prompt',
              is_initial: true,
              target: '@session',
              text: String(goalItem.summary || '').replace(/^Session Goal:\s*/, ''),
              created_at: goalItem.created_at || Date.now() / 1000,
            });
          }
          const surf = processorRef.current.getSurface(`surface_${sessionId}`);
          const cards = (surf?.dataModel?.cards as Record<string, Record<string, unknown>>) || {};
          let syntheticSeq = 10;
          for (const card of Object.values(cards)) {
            if (typeof card.body === 'string' && card.body.trim()) {
              parsedChat.push({
                seq_id: syntheticSeq++,
                session_id: sessionId,
                agent_id: String(card.agentId || 'agent'),
                provider: typeof card.provider === 'string' ? card.provider : undefined,
                entry_type: 'agent_message',
                text: card.body,
                created_at: Date.now() / 1000,
              });
            }
          }
        }

        setSurfaces(processorRef.current.getAllSurfaces());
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
      commandId?: string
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
            const cmd = msg.command || {};
            const sid = String(msg.session_id || cmd.session_id || '');
            if (sid) {
              const entry: ChatEntry = {
                seq_id: typeof cmd.id === 'number' ? -cmd.id : -Date.now(),
                session_id: sid,
                agent_id: 'user',
                entry_type: 'user_prompt',
                target: typeof cmd.body?.target === 'string' ? cmd.body.target : msg.target || '@session',
                text: typeof cmd.body?.text === 'string' ? cmd.body.text : msg.text || '',
                hard_interrupt: Boolean(cmd.body?.hard_interrupt),
                created_at: Date.now() / 1000,
                optimistic: true,
                delivery_state: 'queued',
                command_id: cmd.idempotency_key || msg.command_id,
              };
              setChatBySession((prev) => ({ ...prev, [sid]: mergeChatEntries(prev[sid] || [], [entry]) }));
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
            processorRef.current = new A2uiMessageProcessor();
            setSurfaces({});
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
                  [aid]: {
                    state: String(msg.state || ''),
                    activity: String(msg.activity || ''),
                  },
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
          if (ev.a2ui_messages && ev.a2ui_messages.length > 0) {
            processorRef.current.processMessages(ev.a2ui_messages);
            setSurfaces(processorRef.current.getAllSurfaces());
          }
          const ce = eventToChatEntry(ev);
          if (ce) {
            setChatBySession((prev) => ({
              ...prev,
              [ev.session_id]: mergeChatEntries(prev[ev.session_id] || [], [ce]),
            }));
            // Clear any ephemeral streaming bubble once the agent's persisted message or error lands
            if (ce.entry_type === 'agent_message' || ce.entry_type === 'error') {
              setStreamingState((prev) => clearAgentStreaming(prev, ev.session_id, ce.agent_id));
            }
          }
          if (ev.kind === 'visualize_updated' && ev.raw_payload) {
            const meta: VisualizationMeta = {
              session_id: ev.session_id,
              version: Number(ev.raw_payload.version || 1),
              title: String(ev.raw_payload.title || 'Visualize'),
              mode: ev.raw_payload.mode === 'report' ? 'report' : 'progress',
              author: String(ev.raw_payload.author || 'snapshot'),
              summary: String(ev.raw_payload.summary || ''),
              commit_sha: typeof ev.raw_payload.commit_sha === 'string' ? ev.raw_payload.commit_sha : null,
              files: Array.isArray(ev.raw_payload.files) ? (ev.raw_payload.files as string[]) : undefined,
              created_at: Number(ev.raw_payload.created_at || ev.created_at),
            };
            setVisualizationsBySession((prev) => {
              const list = (prev[ev.session_id] || []).filter((v) => v.version !== meta.version);
              return { ...prev, [ev.session_id]: [meta, ...list].sort((a, b) => b.version - a.version) };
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
    surfaces,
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
