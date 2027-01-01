import type { ScheduledEventRecord } from '../types';

function pad2(n: number): string {
  return String(n).padStart(2, '0');
}

function fmtHHMM(hour: number, minute: number): string {
  return `${pad2(hour)}:${pad2(minute)}`;
}

/**
 * Human-readable cadence label for a cron or interval schedule.
 * Examples: "Daily 08:00", "Weekdays 08:00", "Hourly", "Every 6h", "One-shot".
 */
export function formatScheduleCadence(
  sched: Pick<ScheduledEventRecord, 'cron_expr' | 'repeat_interval_sec'>
): string {
  const cron = (sched.cron_expr || '').trim();
  if (cron) {
    const parts = cron.split(/\s+/);
    if (parts.length === 5) {
      const [min, hr, dom, mon, dow] = parts;
      const isSimpleTime = /^\d{1,2}$/.test(min) && /^\d{1,2}$/.test(hr);
      const hhmm = isSimpleTime ? fmtHHMM(Number(hr), Number(min)) : '';

      if (min === '0' && hr === '*' && dom === '*' && mon === '*' && dow === '*') {
        return 'Hourly';
      }
      if (/^\*\/(\d+)$/.test(min) && hr === '*' && dom === '*' && mon === '*' && dow === '*') {
        return `Every ${min.slice(2)}m`;
      }
      if (min === '0' && /^\*\/(\d+)$/.test(hr) && dom === '*' && mon === '*' && dow === '*') {
        return `Every ${hr.slice(2)}h`;
      }
      if (isSimpleTime && dom === '*' && mon === '*') {
        if (dow === '*') return `Daily ${hhmm}`;
        if (dow === '1-5' || dow.toLowerCase() === 'mon-fri') return `Weekdays ${hhmm}`;
        if (dow === '0,6' || dow === '6,0' || dow === '6-7' || dow.toLowerCase() === 'sat,sun') {
          return `Weekends ${hhmm}`;
        }
        const dowNames: Record<string, string> = {
          '0': 'Sun',
          '7': 'Sun',
          '1': 'Mon',
          '2': 'Tue',
          '3': 'Wed',
          '4': 'Thu',
          '5': 'Fri',
          '6': 'Sat',
        };
        if (dowNames[dow]) return `${dowNames[dow]} ${hhmm}`;
      }
    }
    return `Cron ${cron}`;
  }

  const rep = sched.repeat_interval_sec;
  if (!rep || rep <= 0) return 'One-shot';
  if (rep % 86400 === 0) {
    const days = rep / 86400;
    return days === 1 ? 'Every 24h' : `Every ${days}d`;
  }
  if (rep % 3600 === 0) {
    const hrs = rep / 3600;
    return hrs === 1 ? 'Hourly' : `Every ${hrs}h`;
  }
  if (rep % 60 === 0) {
    return `Every ${rep / 60}m`;
  }
  return `Every ${rep}s`;
}

export function formatScheduleTime(ts: number, nowMs: number = Date.now()): string {
  try {
    const d = new Date(ts * 1000);
    const now = new Date(nowMs);
    const sameDay = d.toDateString() === now.toDateString();
    const tomorrow = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1).toDateString();
    const timeStr = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
    if (sameDay) return `Today ${timeStr}`;
    if (d.toDateString() === tomorrow) return `Tomorrow ${timeStr}`;
    return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${timeStr}`;
  } catch {
    return '';
  }
}

export function formatScheduleCountdown(ts: number, nowMs: number = Date.now()): string {
  const diffSec = Math.round(ts - nowMs / 1000);
  if (diffSec <= 30) return 'due now';
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `in ${mins}m`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  if (hrs < 24) return remMins > 0 ? `in ${hrs}h ${remMins}m` : `in ${hrs}h`;
  const days = Math.floor(hrs / 24);
  const remHrs = hrs % 24;
  return remHrs > 0 ? `in ${days}d ${remHrs}h` : `in ${days}d`;
}

export function formatNextWakeShort(
  ts?: number | null,
  nowMs: number = Date.now()
): string | null {
  if (!ts || ts * 1000 <= nowMs) return null;
  const d = new Date(ts * 1000);
  const timeStr = d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
  const diffHrs = (ts * 1000 - nowMs) / 3_600_000;
  if (diffHrs < 24) return timeStr;
  return `${d.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${timeStr}`;
}

export function buildCronFromPreset(
  kind: 'daily' | 'weekdays' | 'hourly',
  timeHHMM: string = '08:00'
): string {
  if (kind === 'hourly') return '0 * * * *';
  const [hRaw, mRaw] = (timeHHMM || '08:00').split(':');
  const h = Math.min(23, Math.max(0, Number.parseInt(hRaw || '8', 10) || 0));
  const m = Math.min(59, Math.max(0, Number.parseInt(mRaw || '0', 10) || 0));
  return kind === 'weekdays' ? `${m} ${h} * * 1-5` : `${m} ${h} * * *`;
}
