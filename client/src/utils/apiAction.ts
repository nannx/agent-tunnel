import { apiUrl } from '../config';

export type WakeAwareFetcher = (
  path: string,
  init?: RequestInit,
  reason?: string
) => Promise<Response>;

export interface ApiActionOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE';
  body?: unknown;
  reason?: string;
  idempotencyKey?: string;
  skipWake?: boolean;
  errorFallback: string;
  networkErrorMessage?: string;
}

export type ApiActionResult<T = unknown> =
  | { ok: true; data: T | null; response: Response }
  | { ok: false; error: string; response?: Response };

const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

export function makeIdempotencyKey(prefix = 'act'): string {
  const rand =
    typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
      ? crypto.randomUUID()
      : `${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
  return `${prefix}_${rand}`;
}

export async function readApiError(res: Response, fallback: string): Promise<string> {
  try {
    const data = await res.json();
    if (typeof data?.detail === 'string' && data.detail.trim()) {
      return data.detail;
    }
  } catch {
    // non-JSON error body
  }
  return `${fallback} (HTTP ${res.status})`;
}

/**
 * Unified client mutation helper:
 * - Automatically attaches `X-Idempotency-Key` on mutating methods (safe under Gateway outbox retries)
 * - Routes through `wakeAwareFetch` unless `skipWake` is set (e.g. manual sleep)
 * - Normalizes JSON error extraction and network failure reporting
 */
export async function executeApiAction<T = unknown>(
  wakeAwareFetch: WakeAwareFetcher,
  path: string,
  opts: ApiActionOptions,
  rawFetch: typeof fetch = fetch
): Promise<ApiActionResult<T>> {
  const method = opts.method ?? 'POST';
  const headers: Record<string, string> = {};
  if (opts.body !== undefined) {
    headers['Content-Type'] = 'application/json';
  }
  if (MUTATING_METHODS.has(method)) {
    headers['X-Idempotency-Key'] = opts.idempotencyKey || makeIdempotencyKey(opts.reason || 'act');
  }

  const init: RequestInit = {
    method,
    headers,
    body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
  };

  try {
    const res = opts.skipWake
      ? await rawFetch(apiUrl(path), init)
      : await wakeAwareFetch(path, init, opts.reason || 'action');
    if (!res.ok) {
      return {
        ok: false,
        error: await readApiError(res, opts.errorFallback),
        response: res,
      };
    }
    const data = (await res.json().catch(() => null)) as T | null;
    return { ok: true, data, response: res };
  } catch (err) {
    if (err instanceof Error && err.message.includes('wake')) {
      return { ok: false, error: err.message };
    }
    return {
      ok: false,
      error: opts.networkErrorMessage || `Network error: ${opts.errorFallback.toLowerCase()}`,
    };
  }
}
