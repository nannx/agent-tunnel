import { useCallback, useEffect, useRef, useState } from 'react';
import { A2uiMessageProcessor, type SurfaceState } from '../a2ui/messageProcessor';
import { apiUrl, wsUrl } from '../config';
import { mergeChatEntries } from '../utils/chatOrder';
import type {
  ChatEntry,
  DesktopWakeState,
  DiffFileEntry,
  EventRecord,
  FleetSnapshot,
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
  const wakePromiseRef = useRef<Promise<boolean> | null>(null);
  const wakeConfigRef = useRef<WakeServiceConfig | null>(wakeConfig);
  const lastAutoWakeAtRef = useRef<number>(0);

  useEffect(() => {
    wakeConfigRef.current = wakeConfig;
  }, [wakeConfig]);
  const [chatBySession, setChatBySession] = useState<Record<string, ChatEntry[]>>({});
  const [visualizationsBySession, setVisualizationsBySession] = useState<
    Record<string, VisualizationMeta[]>
  >({});
  const [streamingBySession, setStreamingBySession] = useState<
    Record<string, Record<string, { text: string; provider?: string }>>
  >({});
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
      setWakeState('awake');
      setWakeElapsedSec(0);
      if (snap.power && snap.power.wake_service_url !== undefined) {
        const updated = saveWakeConfig(snap.power.wake_service_url, snap.power.wake_service_token);
        setWakeConfig(updated);
      }
      return true;
    } catch {
      // Transient offline / sleeping state handled by wake controller & WS reconnect
      return false;
    }
  }, []);

  const ensureDesktopAwake = useCallback(
    async (reason = 'user_message'): Promise<boolean> => {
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
    (sessionId: string, target: string, text: string, hardInterrupt: boolean): number => {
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
        };
        return {
          ...prev,
          [sessionId]: [...current, entry],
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

  useEffect(() => {
    void refreshFleet().then((ok) => {
      if (
        !ok &&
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
    let ws: WebSocket | null = null;
    let closed = false;
    let backoffMs = 800;
    let cursor = lastSeq;

    const connect = () => {
      if (closed) return;
      const url = wsUrl(`/api/v1/stream?since=${cursor}`);
      ws = new WebSocket(url);

      ws.onopen = () => {
        setConnected(true);
        setWakeState('awake');
        setWakeElapsedSec(0);
        backoffMs = 800;
        void refreshFleet();
      };

      ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.kind === 'heartbeat') return;
          if (msg.kind === 'cursor_reset') {
            cursor = 0;
            setLastSeq(0);
            localStorage.setItem(SEQ_STORAGE_KEY, '0');
            processorRef.current = new A2uiMessageProcessor();
            setSurfaces({});
            setChatBySession({});
            void refreshFleet();
            return;
          }

          // Ephemeral real-time streaming deltas & live activity updates (not in SQLite)
          if (msg.kind === 'text_delta') {
            const sid = String(msg.session_id || '');
            const aid = String(msg.agent_id || '');
            const delta = String(msg.delta || '');
            if (sid && aid && delta) {
              setStreamingBySession((prev) => {
                const sessMap = prev[sid] || {};
                const cur = sessMap[aid] || { text: '', provider: msg.provider };
                return {
                  ...prev,
                  [sid]: {
                    ...sessMap,
                    [aid]: { text: cur.text + delta, provider: msg.provider || cur.provider },
                  },
                };
              });
            }
            return;
          }

          if (msg.kind === 'text_clear') {
            const sid = String(msg.session_id || '');
            const aid = String(msg.agent_id || '');
            if (sid && aid) {
              setStreamingBySession((prev) => {
                const sessMap = { ...(prev[sid] || {}) };
                delete sessMap[aid];
                return { ...prev, [sid]: sessMap };
              });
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
              setStreamingBySession((prev) => {
                const sessMap = prev[ev.session_id];
                if (!sessMap || !(ce.agent_id in sessMap)) return prev;
                const next = { ...sessMap };
                delete next[ce.agent_id];
                return { ...prev, [ev.session_id]: next };
              });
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
      };

      ws.onclose = () => {
        setConnected(false);
        if (!closed) {
          if (
            wakeConfigRef.current &&
            document.visibilityState === 'visible' &&
            Date.now() - lastAutoWakeAtRef.current > 35000
          ) {
            lastAutoWakeAtRef.current = Date.now();
            void ensureDesktopAwake('ws_reconnect').then((ok) => {
              if (ok && !closed) connect();
            });
          }
          setTimeout(connect, backoffMs);
          backoffMs = Math.min(8000, Math.floor(backoffMs * 1.6));
        }
      };
    };

    const onVisibility = () => {
      if (document.visibilityState === 'visible' && (!ws || ws.readyState !== WebSocket.OPEN)) {
        connect();
      }
    };

    connect();
    document.addEventListener('visibilitychange', onVisibility);

    return () => {
      closed = true;
      if (refreshTimerRef.current !== null) {
        window.clearTimeout(refreshTimerRef.current);
      }
      document.removeEventListener('visibilitychange', onVisibility);
      ws?.close();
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
    streamingBySession,
    liveStatusBySession,
    refreshFleet,
    refreshVisualizations,
    hydrateSession,
    appendOptimisticUserPrompt,
    removeOptimisticEntry,
    ensureDesktopAwake,
    wakeAwareFetch,
  };
}
