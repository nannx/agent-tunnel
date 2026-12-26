import { afterEach, describe, expect, it, vi } from 'vitest';
import { apiUrl, setClientRuntimeConfig, wsUrl } from '../config';
import { sendPiWakeRequest, wakeDesktopAndWait } from './wakeController';

describe('client runtime config & wakeController', () => {
  afterEach(() => {
    setClientRuntimeConfig({ serverUrl: '', wakeUrl: null, wakeToken: null });
    vi.restoreAllMocks();
  });

  it('resolves same-origin and cross-origin API & WS URLs cleanly', () => {
    setClientRuntimeConfig({ serverUrl: '' });
    expect(apiUrl('/api/v1/fleet')).toBe('/api/v1/fleet');

    setClientRuntimeConfig({ serverUrl: 'https://my-desktop.example.ts.net/' });
    expect(apiUrl('/api/v1/fleet')).toBe('https://my-desktop.example.ts.net/api/v1/fleet');
    expect(wsUrl('/api/v1/stream?since=4')).toBe('wss://my-desktop.example.ts.net/api/v1/stream?since=4');
  });

  it('sends wake request with optional token header', async () => {
    const mockFetch = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', mockFetch);
    vi.stubGlobal('window', globalThis);

    const ok = await sendPiWakeRequest(
      { url: 'https://wake-hook.example.ts.net/wake', token: 'sec-123' },
      'unit_test'
    );
    expect(ok).toBe(true);
    expect(mockFetch).toHaveBeenCalledTimes(1);
    const [calledUrl, calledInit] = mockFetch.mock.calls[0];
    expect(calledUrl).toBe('https://wake-hook.example.ts.net/wake');
    expect((calledInit.headers as Record<string, string>)['X-Wake-Token']).toBe('sec-123');
  });

  it('wakes sleeping desktop and resolves once health probe turns green', async () => {
    let healthCalls = 0;
    const mockFetch = vi.fn().mockImplementation((url: string) => {
      if (String(url).includes('/api/v1/health')) {
        healthCalls += 1;
        if (healthCalls === 1) {
          return Promise.reject(new Error('offline'));
        }
        return Promise.resolve(new Response('{"status":"ok"}', { status: 200 }));
      }
      return Promise.resolve(new Response('{"ok":true,"status":"waking"}', { status: 200 }));
    });
    vi.stubGlobal('fetch', mockFetch);
    vi.stubGlobal('window', globalThis);

    const woke = await wakeDesktopAndWait(
      { url: 'https://wake-hook.example.ts.net/wake' },
      { reason: 'test_msg', timeoutMs: 3000, pollIntervalMs: 10 }
    );
    expect(woke).toBe(true);
    expect(healthCalls).toBe(2);
  });
});
