import { describe, expect, it, vi } from 'vitest';
import { executeApiAction } from './apiAction';

describe('executeApiAction', () => {
  it('injects X-Idempotency-Key and Content-Type via wakeAwareFetch on mutating requests', async () => {
    const wakeFetch = vi.fn(async (_path: string, _init?: RequestInit, _reason?: string) => {
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const res = await executeApiAction<{ ok: boolean }>(wakeFetch, '/api/v1/sessions/s1/yolo', {
      method: 'POST',
      body: { yolo_mode: true },
      reason: 'toggle_yolo',
      errorFallback: 'Failed to update YOLO mode',
    });

    expect(res.ok).toBe(true);
    if (res.ok) expect(res.data?.ok).toBe(true);
    expect(wakeFetch).toHaveBeenCalledTimes(1);
    const [path, init, reason] = wakeFetch.mock.calls[0];
    expect(path).toBe('/api/v1/sessions/s1/yolo');
    expect(reason).toBe('toggle_yolo');
    const hdrs = init?.headers as Record<string, string>;
    expect(hdrs['Content-Type']).toBe('application/json');
    expect(hdrs['X-Idempotency-Key']).toMatch(/^toggle_yolo_/);
  });

  it('preserves caller-provided idempotencyKey and parses server error detail', async () => {
    const wakeFetch = vi.fn(async (_path: string, _init?: RequestInit, _reason?: string) => {
      return new Response(JSON.stringify({ detail: 'Session archived' }), { status: 409 });
    });

    const res = await executeApiAction(wakeFetch, '/api/v1/sessions/s1/steer', {
      method: 'POST',
      body: { text: 'hi' },
      idempotencyKey: 'cli_custom_123',
      errorFallback: 'Failed to send message',
    });

    expect(res.ok).toBe(false);
    if (!res.ok) expect(res.error).toBe('Session archived');
    const hdrs = (wakeFetch.mock.calls[0]?.[1]?.headers ?? {}) as Record<string, string>;
    expect(hdrs['X-Idempotency-Key']).toBe('cli_custom_123');
  });

  it('bypasses wakeAwareFetch when skipWake is true (e.g. sleep action)', async () => {
    const wakeFetch = vi.fn();
    const rawFetch = vi.fn(async () => new Response(JSON.stringify({ sleeping: true }), { status: 200 }));

    const res = await executeApiAction(
      wakeFetch,
      '/api/v1/power/sleep',
      {
        method: 'POST',
        body: { force: false },
        skipWake: true,
        errorFallback: 'Cannot sleep desktop right now',
      },
      rawFetch as unknown as typeof fetch
    );

    expect(res.ok).toBe(true);
    expect(wakeFetch).not.toHaveBeenCalled();
    expect(rawFetch).toHaveBeenCalledTimes(1);
  });
});
