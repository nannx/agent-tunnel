import { describe, expect, it } from 'vitest';
import {
  buildCronFromPreset,
  formatNextWakeShort,
  formatScheduleCadence,
  formatScheduleCountdown,
} from './scheduleFormat';

describe('scheduleFormat', () => {
  it('formats common cron expressions into human-readable labels', () => {
    expect(formatScheduleCadence({ cron_expr: '0 8 * * *' })).toBe('Daily 08:00');
    expect(formatScheduleCadence({ cron_expr: '30 9 * * 1-5' })).toBe('Weekdays 09:30');
    expect(formatScheduleCadence({ cron_expr: '0 * * * *' })).toBe('Hourly');
    expect(formatScheduleCadence({ cron_expr: '*/15 * * * *' })).toBe('Every 15m');
    expect(formatScheduleCadence({ cron_expr: '0 */6 * * *' })).toBe('Every 6h');
    expect(formatScheduleCadence({ cron_expr: '0 10 * * 1' })).toBe('Mon 10:00');
    expect(formatScheduleCadence({ cron_expr: '0 9 1 * *' })).toBe('Cron 0 9 1 * *');
  });

  it('formats interval and one-shot cadences cleanly', () => {
    expect(formatScheduleCadence({ repeat_interval_sec: 86400 })).toBe('Every 24h');
    expect(formatScheduleCadence({ repeat_interval_sec: 3600 })).toBe('Hourly');
    expect(formatScheduleCadence({ repeat_interval_sec: 1800 })).toBe('Every 30m');
    expect(formatScheduleCadence({})).toBe('One-shot');
  });

  it('builds cron expressions from presets', () => {
    expect(buildCronFromPreset('daily', '08:00')).toBe('0 8 * * *');
    expect(buildCronFromPreset('weekdays', '09:15')).toBe('15 9 * * 1-5');
    expect(buildCronFromPreset('hourly', '08:00')).toBe('0 * * * *');
  });

  it('formats countdowns and next wake short labels', () => {
    const nowMs = 1_700_000_000_000;
    expect(formatScheduleCountdown(nowMs / 1000 + 20, nowMs)).toBe('due now');
    expect(formatScheduleCountdown(nowMs / 1000 + 900, nowMs)).toBe('in 15m');
    expect(formatScheduleCountdown(nowMs / 1000 + 7500, nowMs)).toBe('in 2h 5m');
    expect(formatScheduleCountdown(nowMs / 1000 + 93600, nowMs)).toBe('in 1d 2h');
    expect(formatNextWakeShort(nowMs / 1000 - 10, nowMs)).toBeNull();
    expect(formatNextWakeShort(nowMs / 1000 + 3600, nowMs)).toMatch(/^\d{2}:\d{2}$/);
  });
});
