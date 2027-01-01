import { describe, expect, it } from 'vitest';
import {
  formatKeepAwakeRemaining,
  isKeepAwakeAtMax,
  KEEP_AWAKE_MAX_SEC,
} from './keepAwakeFormat';

describe('keepAwakeFormat', () => {
  const nowSec = 1_700_000_000;
  const nowMs = nowSec * 1000;

  it('returns null when unset or expired', () => {
    expect(formatKeepAwakeRemaining(null, nowMs)).toBeNull();
    expect(formatKeepAwakeRemaining(undefined, nowMs)).toBeNull();
    expect(formatKeepAwakeRemaining(nowSec, nowMs)).toBeNull();
    expect(formatKeepAwakeRemaining(nowSec - 10, nowMs)).toBeNull();
  });

  it('formats sub-minute, minutes, exact hours, and mixed hours/minutes cleanly', () => {
    expect(formatKeepAwakeRemaining(nowSec + 25, nowMs)).toBe('<1m');
    expect(formatKeepAwakeRemaining(nowSec + 2700, nowMs)).toBe('45m');
    // Slight post-request latency (3598s) still renders as 1h rather than 59m
    expect(formatKeepAwakeRemaining(nowSec + 3598, nowMs)).toBe('1h');
    expect(formatKeepAwakeRemaining(nowSec + 7198, nowMs)).toBe('2h');
    expect(formatKeepAwakeRemaining(nowSec + 3600 + 1800, nowMs)).toBe('1h30m');
  });

  it('detects when the 24h cap has been reached', () => {
    expect(isKeepAwakeAtMax(nowSec + 7200, nowMs)).toBe(false);
    expect(isKeepAwakeAtMax(nowSec + KEEP_AWAKE_MAX_SEC - 10, nowMs)).toBe(true);
    expect(isKeepAwakeAtMax(nowSec + KEEP_AWAKE_MAX_SEC, nowMs)).toBe(true);
  });
});
