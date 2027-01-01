/**
 * Single-connection WebSocket lifecycle manager & idempotent streaming delta reducer.
 *
 * Prevents exponential WebSocket multiplication across reconnect timers, wake probes,
 * and tab visibility transitions, and deduplicates live `text_delta` frames via
 * `(stream_epoch, delta_seq)` so ephemeral streaming bubbles can never repeat chunks.
 */

export const WS_READY_CONNECTING = 0;
export const WS_READY_OPEN = 1;

export interface WebSocketLike {
  readonly readyState: number;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  onopen: ((ev: any) => void) | null;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  onmessage: ((ev: any) => void) | null;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  onclose: ((ev: any) => void) | null;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  onerror: ((ev: any) => void) | null;
  close(): void;
}

export interface ManagedEventSocketOptions {
  createSocket: () => WebSocketLike;
  onOpen: () => void;
  onMessage: (data: string) => void;
  onClose: () => void;
  shouldWakeOnClose: () => boolean;
  ensureAwake: (reason: string) => Promise<boolean>;
  initialBackoffMs?: number;
  maxBackoffMs?: number;
}

export class ManagedEventSocket {
  private ws: WebSocketLike | null = null;
  private closed = false;
  private connGen = 0;
  private backoffMs: number;
  private readonly initialBackoffMs: number;
  private readonly maxBackoffMs: number;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private wakeReconnectInFlight = false;

  constructor(private readonly opts: ManagedEventSocketOptions) {
    this.initialBackoffMs = opts.initialBackoffMs ?? 800;
    this.maxBackoffMs = opts.maxBackoffMs ?? 8000;
    this.backoffMs = this.initialBackoffMs;
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private detachAndClose(socket: WebSocketLike | null): void {
    if (!socket) return;
    socket.onopen = null;
    socket.onmessage = null;
    socket.onclose = null;
    socket.onerror = null;
    try {
      socket.close();
    } catch {
      // Ignore close errors on already-closed sockets
    }
  }

  private scheduleReconnect(): void {
    if (this.closed) return;
    this.clearReconnectTimer();
    const delay = this.backoffMs;
    this.backoffMs = Math.min(this.maxBackoffMs, Math.floor(this.backoffMs * 1.6));
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.connect(false);
    }, delay);
  }

  /**
   * Open the WebSocket if none is active.
   * Strict no-op when a socket is already CONNECTING or OPEN (unless `force === true`).
   */
  connect(force = false): void {
    if (this.closed) return;
    this.clearReconnectTimer();

    if (this.ws) {
      if (
        !force &&
        (this.ws.readyState === WS_READY_CONNECTING || this.ws.readyState === WS_READY_OPEN)
      ) {
        return;
      }
      const prev = this.ws;
      this.ws = null;
      this.detachAndClose(prev);
    }

    const gen = ++this.connGen;
    const socket = this.opts.createSocket();
    this.ws = socket;

    socket.onopen = () => {
      if (this.closed || gen !== this.connGen || this.ws !== socket) return;
      this.backoffMs = this.initialBackoffMs;
      this.wakeReconnectInFlight = false;
      this.opts.onOpen();
    };

    socket.onmessage = (evt) => {
      if (this.closed || gen !== this.connGen || this.ws !== socket) return;
      this.opts.onMessage(String(evt?.data ?? ''));
    };

    socket.onerror = () => {
      // Browser/runtime always follows error with onclose; keep handler attached cleanly.
    };

    socket.onclose = () => {
      if (this.closed || gen !== this.connGen || this.ws !== socket) return;
      this.ws = null;
      this.opts.onClose();

      if (this.wakeReconnectInFlight) {
        return;
      }

      if (this.opts.shouldWakeOnClose()) {
        this.wakeReconnectInFlight = true;
        void this.opts
          .ensureAwake('ws_reconnect')
          .then((ok) => {
            this.wakeReconnectInFlight = false;
            if (this.closed || gen !== this.connGen) return;
            if (ok) {
              this.connect(false);
            } else {
              this.scheduleReconnect();
            }
          })
          .catch(() => {
            this.wakeReconnectInFlight = false;
            if (this.closed || gen !== this.connGen) return;
            this.scheduleReconnect();
          });
        return;
      }

      this.scheduleReconnect();
    };
  }

  /**
   * Reconnect promptly when the tab/PWA becomes visible, without spawning a duplicate socket
   * if one is already OPEN, CONNECTING, or waiting on an in-flight wake probe.
   */
  handleVisibilityVisible(): void {
    if (this.closed || this.wakeReconnectInFlight) return;
    this.connect(false);
  }

  close(): void {
    this.closed = true;
    this.connGen += 1;
    this.wakeReconnectInFlight = false;
    this.clearReconnectTimer();
    const prev = this.ws;
    this.ws = null;
    this.detachAndClose(prev);
  }
}

export interface StreamingAgentDraft {
  text: string;
  provider?: string;
}

export interface StreamingState {
  bySession: Record<string, Record<string, StreamingAgentDraft>>;
  highWaterByKey: Record<string, { epoch: string; seq: number }>;
}

export function emptyStreamingState(): StreamingState {
  return { bySession: {}, highWaterByKey: {} };
}

export interface TextDeltaInput {
  sessionId: string;
  agentId: string;
  delta: string;
  provider?: string;
  deltaSeq?: number;
  streamEpoch?: string;
}

export interface TextClearInput {
  sessionId: string;
  agentId: string;
  deltaSeq?: number;
  streamEpoch?: string;
}

export function applyTextDelta(state: StreamingState, input: TextDeltaInput): StreamingState {
  const { sessionId, agentId, delta, provider, deltaSeq, streamEpoch } = input;
  if (!sessionId || !agentId || !delta) return state;

  const key = `${sessionId}:${agentId}`;
  let nextHighWater = state.highWaterByKey;

  if (typeof deltaSeq === 'number' && Number.isFinite(deltaSeq)) {
    const epoch = streamEpoch || '';
    const prevHw = state.highWaterByKey[key];
    if (prevHw && prevHw.epoch === epoch && deltaSeq <= prevHw.seq) {
      return state;
    }
    nextHighWater = {
      ...state.highWaterByKey,
      [key]: { epoch, seq: deltaSeq },
    };
  }

  const sessMap = state.bySession[sessionId] || {};
  const cur = sessMap[agentId] || { text: '', provider };
  return {
    bySession: {
      ...state.bySession,
      [sessionId]: {
        ...sessMap,
        [agentId]: {
          text: cur.text + delta,
          provider: provider || cur.provider,
        },
      },
    },
    highWaterByKey: nextHighWater,
  };
}

export function applyTextClear(state: StreamingState, input: TextClearInput): StreamingState {
  const { sessionId, agentId, deltaSeq, streamEpoch } = input;
  if (!sessionId || !agentId) return state;

  const key = `${sessionId}:${agentId}`;
  let nextHighWater = state.highWaterByKey;
  if (typeof deltaSeq === 'number' && Number.isFinite(deltaSeq)) {
    const epoch = streamEpoch || '';
    const prevHw = state.highWaterByKey[key];
    if (!prevHw || prevHw.epoch !== epoch || deltaSeq > prevHw.seq) {
      nextHighWater = {
        ...state.highWaterByKey,
        [key]: { epoch, seq: deltaSeq },
      };
    }
  }

  const sessMap = state.bySession[sessionId];
  if (!sessMap || !(agentId in sessMap)) {
    return nextHighWater === state.highWaterByKey
      ? state
      : { bySession: state.bySession, highWaterByKey: nextHighWater };
  }

  const nextSessMap = { ...sessMap };
  delete nextSessMap[agentId];
  return {
    bySession: {
      ...state.bySession,
      [sessionId]: nextSessMap,
    },
    highWaterByKey: nextHighWater,
  };
}

export function clearAgentStreaming(
  state: StreamingState,
  sessionId: string,
  agentId: string
): StreamingState {
  const sessMap = state.bySession[sessionId];
  if (!sessMap || !(agentId in sessMap)) return state;
  const nextSessMap = { ...sessMap };
  delete nextSessMap[agentId];
  return {
    ...state,
    bySession: {
      ...state.bySession,
      [sessionId]: nextSessMap,
    },
  };
}
