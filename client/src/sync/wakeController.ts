import { apiUrl, getClientRuntimeConfig } from '../config';
import type { FleetSnapshot } from '../types';

const WAKE_CONFIG_STORAGE_KEY = 'agent_tunnel_wake_config_v1';
const FLEET_CACHE_STORAGE_KEY = 'agent_tunnel_cached_fleet_v1';

export interface WakeServiceConfig {
  url: string;
  token?: string | null;
}

export function loadSavedWakeConfig(): WakeServiceConfig | null {
  try {
    const raw = localStorage.getItem(WAKE_CONFIG_STORAGE_KEY);
    if (raw) {
      const parsed = JSON.parse(raw) as Partial<WakeServiceConfig>;
      if (typeof parsed.url === 'string' && parsed.url.trim()) {
        return {
          url: parsed.url.trim(),
          token: typeof parsed.token === 'string' && parsed.token.trim() ? parsed.token.trim() : null,
        };
      }
    }
  } catch {
    // ignore storage errors
  }
  const rt = getClientRuntimeConfig();
  if (rt.wakeUrl) {
    return { url: rt.wakeUrl, token: rt.wakeToken };
  }
  return null;
}

export function saveWakeConfig(url?: string | null, token?: string | null): WakeServiceConfig | null {
  const cleaned = (url || '').trim();
  if (!cleaned) {
    try {
      localStorage.removeItem(WAKE_CONFIG_STORAGE_KEY);
    } catch {
      // ignore
    }
    return null;
  }
  const cfg: WakeServiceConfig = {
    url: cleaned,
    token: token && token.trim() ? token.trim() : null,
  };
  try {
    localStorage.setItem(WAKE_CONFIG_STORAGE_KEY, JSON.stringify(cfg));
  } catch {
    // ignore
  }
  return cfg;
}

export function loadCachedFleet(): FleetSnapshot | null {
  try {
    const raw = localStorage.getItem(FLEET_CACHE_STORAGE_KEY);
    if (!raw) return null;
    return JSON.parse(raw) as FleetSnapshot;
  } catch {
    return null;
  }
}

export function saveCachedFleet(fleet: FleetSnapshot): void {
  try {
    localStorage.setItem(FLEET_CACHE_STORAGE_KEY, JSON.stringify(fleet));
  } catch {
    // ignore quota errors
  }
}

export async function probeDesktopHealth(timeoutMs = 1800): Promise<boolean> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(apiUrl('/api/v1/health'), {
      cache: 'no-store',
      signal: controller.signal,
    });
    return res.ok;
  } catch {
    return false;
  } finally {
    window.clearTimeout(timer);
  }
}

export async function sendPiWakeRequest(
  cfg: WakeServiceConfig,
  reason = 'pwa_message'
): Promise<boolean> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 5000);
  try {
    const headers: Record<string, string> = { 'Content-Type': 'application/json' };
    if (cfg.token) {
      headers['X-Wake-Token'] = cfg.token;
    }
    const res = await fetch(cfg.url, {
      method: 'POST',
      mode: 'cors',
      headers,
      body: JSON.stringify({ reason }),
      signal: controller.signal,
    });
    return res.ok;
  } catch {
    return false;
  } finally {
    window.clearTimeout(timer);
  }
}

export async function wakeDesktopAndWait(
  cfg: WakeServiceConfig,
  options: {
    reason?: string;
    timeoutMs?: number;
    pollIntervalMs?: number;
    onProgress?: (elapsedSec: number) => void;
  } = {}
): Promise<boolean> {
  const timeoutMs = options.timeoutMs ?? 75000;
  const pollIntervalMs = options.pollIntervalMs ?? 1200;
  const startedAt = Date.now();
  let lastWakeSentAt = 0;

  // Quick pre-check in case desktop already woke up
  if (await probeDesktopHealth(1400)) {
    return true;
  }

  await sendPiWakeRequest(cfg, options.reason || 'pwa_message');
  lastWakeSentAt = Date.now();

  while (Date.now() - startedAt < timeoutMs) {
    const elapsedSec = Math.max(1, Math.floor((Date.now() - startedAt) / 1000));
    options.onProgress?.(elapsedSec);

    await new Promise((resolve) => window.setTimeout(resolve, pollIntervalMs));

    if (await probeDesktopHealth(1600)) {
      return true;
    }

    // Re-nudge Pi wake every 10s in case Wi-Fi AP dropped an early packet
    if (Date.now() - lastWakeSentAt >= 10000) {
      await sendPiWakeRequest(cfg, `${options.reason || 'pwa'}_retry`);
      lastWakeSentAt = Date.now();
    }
  }

  return false;
}
