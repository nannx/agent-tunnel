export const KEEP_AWAKE_STEP_SEC = 3600;
export const KEEP_AWAKE_MAX_SEC = 86400;

/**
 * Format remaining Keep-Awake hold time compactly (`1h`, `2h`, `1h45m`, `35m`, `<1m`).
 * Returns null if no hold is active or it has expired.
 */
export function formatKeepAwakeRemaining(
  keepAwakeUntilSec?: number | null,
  nowMs: number = Date.now()
): string | null {
  if (!keepAwakeUntilSec || !Number.isFinite(keepAwakeUntilSec)) return null;
  const remainingSec = keepAwakeUntilSec - nowMs / 1000;
  if (remainingSec <= 0) return null;
  if (remainingSec < 60) return '<1m';
  const totalMins = Math.round(remainingSec / 60);
  const hours = Math.floor(totalMins / 60);
  const mins = totalMins % 60;
  if (hours <= 0) return `${mins}m`;
  if (mins === 0) return `${hours}h`;
  return `${hours}h${mins}m`;
}

/** True when Keep-Awake is already within 60s of the 24h ceiling. */
export function isKeepAwakeAtMax(
  keepAwakeUntilSec?: number | null,
  nowMs: number = Date.now()
): boolean {
  if (!keepAwakeUntilSec || !Number.isFinite(keepAwakeUntilSec)) return false;
  return keepAwakeUntilSec - nowMs / 1000 >= KEEP_AWAKE_MAX_SEC - 60;
}

export function formatKeepAwakeUntilClock(keepAwakeUntilSec: number): string {
  return new Date(keepAwakeUntilSec * 1000).toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
  });
}
