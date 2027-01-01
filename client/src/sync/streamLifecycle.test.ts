import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  applyTextClear,
  applyTextDelta,
  clearAgentStreaming,
  emptyStreamingState,
  ManagedEventSocket,
  WS_READY_CONNECTING,
  WS_READY_OPEN,
  type WebSocketLike,
} from './streamLifecycle';

class FakeWebSocket implements WebSocketLike {
  readyState: number = WS_READY_CONNECTING;
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: ((ev: unknown) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  closedCalls = 0;

  open(): void {
    this.readyState = WS_READY_OPEN;
    this.onopen?.({});
  }

  emitMessage(data: string): void {
    this.onmessage?.({ data });
  }

  simulateClose(): void {
    this.readyState = 3;
    this.onclose?.({});
  }

  close(): void {
    this.closedCalls += 1;
    this.readyState = 3;
  }
}

describe('ManagedEventSocket (single-socket lifecycle)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('never forks duplicate sockets when wake-on-close triggers', async () => {
    const sockets: FakeWebSocket[] = [];
    let resolveWake!: (ok: boolean) => void;
    const ensureAwake = vi.fn(
      () =>
        new Promise<boolean>((resolve) => {
          resolveWake = resolve;
        })
    );

    const managed = new ManagedEventSocket({
      createSocket: () => {
        const ws = new FakeWebSocket();
        sockets.push(ws);
        return ws;
      },
      onOpen: vi.fn(),
      onMessage: vi.fn(),
      onClose: vi.fn(),
      shouldWakeOnClose: () => true,
      ensureAwake,
    });

    managed.connect();
    expect(sockets).toHaveLength(1);

    // Disconnect triggers wake path — must NOT also schedule a parallel setTimeout reconnect
    sockets[0].simulateClose();
    expect(ensureAwake).toHaveBeenCalledTimes(1);

    // Advancing timers well past backoff while wake is in-flight must NOT spawn extra sockets
    vi.advanceTimersByTime(15000);
    expect(sockets).toHaveLength(1);

    // Visibility changes while wake is in-flight must also NOT spawn extra sockets
    managed.handleVisibilityVisible();
    expect(sockets).toHaveLength(1);

    // Resolving wake spawns exactly ONE replacement socket
    resolveWake(true);
    await Promise.resolve();
    await Promise.resolve();
    expect(sockets).toHaveLength(2);

    // Even advancing timers afterward never spawns a 3rd socket
    vi.advanceTimersByTime(15000);
    expect(sockets).toHaveLength(2);

    managed.close();
  });

  it('ignores handleVisibilityVisible while CONNECTING or OPEN, and cancels pending backoff when disconnected', () => {
    const sockets: FakeWebSocket[] = [];
    const managed = new ManagedEventSocket({
      createSocket: () => {
        const ws = new FakeWebSocket();
        sockets.push(ws);
        return ws;
      },
      onOpen: vi.fn(),
      onMessage: vi.fn(),
      onClose: vi.fn(),
      shouldWakeOnClose: () => false,
      ensureAwake: vi.fn().mockResolvedValue(true),
    });

    managed.connect();
    expect(sockets).toHaveLength(1);
    expect(sockets[0].readyState).toBe(WS_READY_CONNECTING);

    // While CONNECTING, repeated visibility events must NOT open duplicate sockets
    managed.handleVisibilityVisible();
    managed.handleVisibilityVisible();
    expect(sockets).toHaveLength(1);

    // While OPEN, repeated visibility events must NOT open duplicate sockets
    sockets[0].open();
    managed.handleVisibilityVisible();
    expect(sockets).toHaveLength(1);

    // When closed, backoff timer is scheduled; visibility reconnects immediately and cancels timer
    sockets[0].simulateClose();
    managed.handleVisibilityVisible();
    expect(sockets).toHaveLength(2);

    // The cancelled backoff timer must NOT open a 3rd socket later
    vi.advanceTimersByTime(10000);
    expect(sockets).toHaveLength(2);

    managed.close();
  });

  it('maintains at most 1 live socket across repeated disconnect/visibility storms and ignores stale socket messages', () => {
    const sockets: FakeWebSocket[] = [];
    const received: string[] = [];

    const managed = new ManagedEventSocket({
      createSocket: () => {
        const ws = new FakeWebSocket();
        sockets.push(ws);
        return ws;
      },
      onOpen: vi.fn(),
      onMessage: (data) => received.push(data),
      onClose: vi.fn(),
      shouldWakeOnClose: () => false,
      ensureAwake: vi.fn().mockResolvedValue(true),
    });

    managed.connect();
    for (let i = 0; i < 8; i += 1) {
      const current = sockets[sockets.length - 1];
      current.open();
      current.simulateClose();
      managed.handleVisibilityVisible();
      vi.advanceTimersByTime(500);
    }

    // Exactly 1 initial + 8 reconnects = 9 total created, only the last one open
    expect(sockets).toHaveLength(9);
    const activeCount = sockets.filter(
      (s) => s.readyState === WS_READY_CONNECTING || s.readyState === WS_READY_OPEN
    ).length;
    expect(activeCount).toBe(1);

    // Stale message on an older socket must be completely ignored
    const latest = sockets[sockets.length - 1];
    latest.open();
    sockets[0].emitMessage('stale-frame');
    latest.emitMessage('fresh-frame');
    expect(received).toEqual(['fresh-frame']);

    managed.close();
  });
});

describe('Streaming delta deduplication (applyTextDelta / applyTextClear)', () => {
  it('deduplicates replayed text_delta chunks by (stream_epoch, delta_seq)', () => {
    let state = emptyStreamingState();

    // Simulate 8x duplicate delivery of the same chunks
    for (let i = 0; i < 8; i += 1) {
      state = applyTextDelta(state, {
        sessionId: 'sess_1',
        agentId: 'agy',
        provider: 'agy',
        delta: 'Got it — ',
        deltaSeq: 1,
        streamEpoch: 'ep_a',
      });
    }
    for (let i = 0; i < 8; i += 1) {
      state = applyTextDelta(state, {
        sessionId: 'sess_1',
        agentId: 'agy',
        provider: 'agy',
        delta: 'all done.',
        deltaSeq: 2,
        streamEpoch: 'ep_a',
      });
    }

    expect(state.bySession.sess_1.agy.text).toBe('Got it — all done.');
  });

  it('drops stale out-of-order text_delta after text_clear and accepts new stream_epoch', () => {
    let state = emptyStreamingState();
    state = applyTextDelta(state, {
      sessionId: 'sess_1',
      agentId: 'agy',
      delta: 'Hello',
      deltaSeq: 10,
      streamEpoch: 'ep_1',
    });
    state = applyTextClear(state, {
      sessionId: 'sess_1',
      agentId: 'agy',
      deltaSeq: 11,
      streamEpoch: 'ep_1',
    });
    expect(state.bySession.sess_1.agy).toBeUndefined();

    // Late duplicate delta with older seq in same epoch is ignored
    state = applyTextDelta(state, {
      sessionId: 'sess_1',
      agentId: 'agy',
      delta: 'Hello',
      deltaSeq: 10,
      streamEpoch: 'ep_1',
    });
    expect(state.bySession.sess_1.agy).toBeUndefined();

    // Fresh server epoch resets delta_seq cleanly
    state = applyTextDelta(state, {
      sessionId: 'sess_1',
      agentId: 'agy',
      delta: 'After restart',
      deltaSeq: 1,
      streamEpoch: 'ep_2',
    });
    expect(state.bySession.sess_1.agy.text).toBe('After restart');

    // clearAgentStreaming removes active draft when persisted chat_entry lands
    state = clearAgentStreaming(state, 'sess_1', 'agy');
    expect(state.bySession.sess_1.agy).toBeUndefined();
  });

  it('remains backwards-compatible when delta_seq is omitted', () => {
    let state = emptyStreamingState();
    state = applyTextDelta(state, { sessionId: 's', agentId: 'a', delta: 'Part 1 ' });
    state = applyTextDelta(state, { sessionId: 's', agentId: 'a', delta: 'Part 2' });
    expect(state.bySession.s.a.text).toBe('Part 1 Part 2');
  });
});
