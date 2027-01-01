import { useEffect, useState } from 'react';
import { apiUrl } from '../config';
import type { CreateSchedulePayload, ScheduledEventRecord } from '../types';
import {
  buildCronFromPreset,
  formatScheduleCadence,
  formatScheduleCountdown,
  formatScheduleTime,
} from '../utils/scheduleFormat';

interface Props {
  sessionId: string;
  sessionTitle: string;
  pendingSchedules: ScheduledEventRecord[];
  onClose: () => void;
  onCreateSchedule: (payload: CreateSchedulePayload) => Promise<boolean>;
  onRunScheduleNow: (scheduleId: string) => Promise<void>;
  onCancelSchedule: (scheduleId: string) => Promise<void>;
}

type PresetKind = 'daily' | 'weekdays' | 'hourly' | 'delay' | 'oneshot' | 'custom_cron';

function defaultLocalDatetimeValue(hoursAhead = 1): string {
  const d = new Date(Date.now() + hoursAhead * 3_600_000);
  d.setSeconds(0, 0);
  const offset = d.getTimezoneOffset() * 60_000;
  return new Date(d.getTime() - offset).toISOString().slice(0, 16);
}

const STATUS_BADGE: Record<ScheduledEventRecord['status'], string> = {
  PENDING: 'bg-sky-500/15 text-sky-200 border-sky-500/40',
  FIRED: 'bg-emerald-500/15 text-emerald-200 border-emerald-500/40',
  CANCELLED: 'bg-slate-800 text-slate-400 border-slate-700',
  FAILED: 'bg-rose-500/15 text-rose-200 border-rose-500/40',
};

export function ScheduleModal({
  sessionId,
  sessionTitle,
  pendingSchedules,
  onClose,
  onCreateSchedule,
  onRunScheduleNow,
  onCancelSchedule,
}: Props) {
  const [tab, setTab] = useState<'active' | 'history'>('active');
  const [preset, setPreset] = useState<PresetKind>('daily');
  const [timeHHMM, setTimeHHMM] = useState('08:00');
  const [customCron, setCustomCron] = useState('0 8 * * *');
  const [delayMinutes, setDelayMinutes] = useState('60');
  const [oneShotAt, setOneShotAt] = useState(() => defaultLocalDatetimeValue(1));
  const [label, setLabel] = useState('');
  const [prompt, setPrompt] = useState('');
  const [maxRuns, setMaxRuns] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);

  const [history, setHistory] = useState<ScheduledEventRecord[]>([]);
  const [loadingHistory, setLoadingHistory] = useState(false);

  useEffect(() => {
    if (tab !== 'history') return;
    let cancelled = false;
    setLoadingHistory(true);
    fetch(apiUrl(`/api/v1/sessions/${sessionId}/schedules?include_inactive=true`))
      .then((r: Response) => (r.ok ? r.json() : null))
      .then((data: { schedules?: ScheduledEventRecord[] } | null) => {
        if (!cancelled && data && Array.isArray(data.schedules)) {
          setHistory(data.schedules);
        }
      })
      .catch(() => {})
      .finally(() => {
        if (!cancelled) setLoadingHistory(false);
      });
    return () => {
      cancelled = true;
    };
  }, [tab, sessionId, pendingSchedules.length]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setLocalError(null);
    const trimmedPrompt = prompt.trim();
    if (!trimmedPrompt) {
      setLocalError('Enter a pre-filled prompt for the scheduled wakeup.');
      return;
    }

    const payload: CreateSchedulePayload = {
      prompt: trimmedPrompt,
      label: label.trim() || undefined,
    };

    const parsedMax = maxRuns.trim() ? Number.parseInt(maxRuns.trim(), 10) : NaN;
    if (maxRuns.trim()) {
      if (!Number.isFinite(parsedMax) || parsedMax < 1 || parsedMax > 1000) {
        setLocalError('Max runs must be between 1 and 1000.');
        return;
      }
      payload.max_runs = parsedMax;
    }

    if (preset === 'daily' || preset === 'weekdays' || preset === 'hourly') {
      payload.cron_expr = buildCronFromPreset(preset, timeHHMM);
      if (!payload.label) {
        payload.label = formatScheduleCadence({ cron_expr: payload.cron_expr });
      }
    } else if (preset === 'custom_cron') {
      const expr = customCron.trim();
      if (!expr) {
        setLocalError('Enter a 5-field cron expression (e.g. 0 8 * * *).');
        return;
      }
      payload.cron_expr = expr;
    } else if (preset === 'delay') {
      const mins = Number.parseInt(delayMinutes.trim(), 10);
      if (!Number.isFinite(mins) || mins < 1) {
        setLocalError('Delay must be at least 1 minute.');
        return;
      }
      payload.delay_seconds = mins * 60;
      if (!payload.label) payload.label = `In ${mins}m`;
    } else if (preset === 'oneshot') {
      if (!oneShotAt) {
        setLocalError('Pick a date and time.');
        return;
      }
      const parsed = new Date(oneShotAt);
      if (Number.isNaN(parsed.getTime()) || parsed.getTime() <= Date.now()) {
        setLocalError('Pick a future date and time.');
        return;
      }
      payload.run_at = parsed.toISOString();
    }

    setSubmitting(true);
    try {
      const ok = await onCreateSchedule(payload);
      if (ok) {
        setLabel('');
        setPrompt('');
        setMaxRuns('');
      }
    } finally {
      setSubmitting(false);
    }
  };

  const inactiveHistory = history.filter((s) => s.status !== 'PENDING');

  return (
    <div
      className="fixed inset-0 z-50 bg-slate-950/80 backdrop-blur-sm flex items-end sm:items-center justify-center p-0 sm:p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="w-full sm:max-w-lg max-h-[90dvh] rounded-t-2xl sm:rounded-2xl border border-slate-700 bg-slate-900 shadow-2xl flex flex-col overflow-hidden">
        {/* Header */}
        <div className="px-4 py-3 border-b border-slate-800 flex items-center justify-between gap-2 shrink-0">
          <div className="min-w-0">
            <h2 className="text-sm font-bold text-slate-50 flex items-center gap-1.5">
              <span>⏰</span>
              <span>Schedules</span>
            </h2>
            <p className="text-[11px] text-slate-400 truncate">{sessionTitle}</p>
          </div>
          <div className="flex items-center gap-1.5">
            <div className="inline-flex rounded-lg bg-slate-950 border border-slate-800 p-0.5 text-[11px]">
              <button
                type="button"
                onClick={() => setTab('active')}
                className={`px-2.5 py-1 rounded-md font-semibold transition ${
                  tab === 'active'
                    ? 'bg-sky-600/30 text-sky-100'
                    : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                Active ({pendingSchedules.length})
              </button>
              <button
                type="button"
                onClick={() => setTab('history')}
                className={`px-2.5 py-1 rounded-md font-semibold transition ${
                  tab === 'history'
                    ? 'bg-sky-600/30 text-sky-100'
                    : 'text-slate-400 hover:text-slate-200'
                }`}
              >
                History
              </button>
            </div>
            <button
              type="button"
              onClick={onClose}
              className="w-8 h-8 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-300 text-xs font-bold"
              aria-label="Close schedules"
            >
              ✕
            </button>
          </div>
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-4 space-y-4">
          {tab === 'active' ? (
            <>
              {/* Create new schedule form */}
              <form
                onSubmit={handleSubmit}
                className="rounded-xl border border-sky-500/30 bg-slate-950/75 p-3.5 space-y-3"
              >
                <div className="text-xs font-semibold text-sky-200">+ New Scheduled Wakeup</div>

                {/* Preset pills */}
                <div className="flex flex-wrap gap-1.5">
                  {(
                    [
                      ['daily', 'Daily'],
                      ['weekdays', 'Weekdays'],
                      ['hourly', 'Hourly'],
                      ['delay', 'In X min'],
                      ['oneshot', 'One-shot'],
                      ['custom_cron', 'Cron'],
                    ] as Array<[PresetKind, string]>
                  ).map(([k, title]) => (
                    <button
                      key={k}
                      type="button"
                      onClick={() => setPreset(k)}
                      className={`px-2.5 py-1 rounded-lg text-[11px] font-semibold border transition ${
                        preset === k
                          ? 'bg-sky-600/30 border-sky-400 text-sky-100'
                          : 'bg-slate-900 border-slate-800 text-slate-400 hover:text-slate-200'
                      }`}
                    >
                      {title}
                    </button>
                  ))}
                </div>

                {/* Timing control */}
                {(preset === 'daily' || preset === 'weekdays') && (
                  <div className="flex items-center gap-2">
                    <label className="text-xs text-slate-400 shrink-0">Local time</label>
                    <input
                      type="time"
                      value={timeHHMM}
                      onChange={(e) => setTimeHHMM(e.target.value)}
                      className="rounded-lg bg-slate-900 border border-slate-700 px-2.5 py-1.5 text-xs font-mono text-slate-100"
                    />
                    <span className="text-[11px] font-mono text-sky-300/80 truncate">
                      {buildCronFromPreset(preset, timeHHMM)}
                    </span>
                  </div>
                )}

                {preset === 'hourly' && (
                  <div className="text-[11px] font-mono text-sky-300/80">
                    Runs at minute :00 every hour (<span className="text-sky-200">0 * * * *</span>)
                  </div>
                )}

                {preset === 'custom_cron' && (
                  <div className="space-y-1">
                    <input
                      type="text"
                      value={customCron}
                      onChange={(e) => setCustomCron(e.target.value)}
                      placeholder="0 8 * * 1-5"
                      className="w-full rounded-lg bg-slate-900 border border-slate-700 px-3 py-2 text-xs font-mono text-slate-100"
                    />
                    <div className="text-[10px] text-slate-400">
                      5-field local-time cron (DST-safe): <span className="font-mono">min hour dom month dow</span>
                    </div>
                  </div>
                )}

                {preset === 'delay' && (
                  <div className="flex items-center gap-2">
                    <label className="text-xs text-slate-400 shrink-0">Fire in</label>
                    <input
                      type="number"
                      min={1}
                      max={525600}
                      value={delayMinutes}
                      onChange={(e) => setDelayMinutes(e.target.value)}
                      className="w-24 rounded-lg bg-slate-900 border border-slate-700 px-2.5 py-1.5 text-xs font-mono text-slate-100"
                    />
                    <span className="text-xs text-slate-400">minutes</span>
                  </div>
                )}

                {preset === 'oneshot' && (
                  <div className="flex items-center gap-2">
                    <label className="text-xs text-slate-400 shrink-0">Run at</label>
                    <input
                      type="datetime-local"
                      value={oneShotAt}
                      onChange={(e) => setOneShotAt(e.target.value)}
                      className="flex-1 rounded-lg bg-slate-900 border border-slate-700 px-2.5 py-1.5 text-xs font-mono text-slate-100"
                    />
                  </div>
                )}

                {/* Label & optional Max runs */}
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  <input
                    type="text"
                    value={label}
                    onChange={(e) => setLabel(e.target.value)}
                    placeholder="Label (e.g. Daily 8am digest)"
                    maxLength={120}
                    className="sm:col-span-2 rounded-lg bg-slate-900 border border-slate-700 px-3 py-2 text-xs text-slate-100 placeholder:text-slate-500"
                  />
                  <input
                    type="number"
                    min={1}
                    max={1000}
                    value={maxRuns}
                    onChange={(e) => setMaxRuns(e.target.value)}
                    placeholder="Max runs (∞)"
                    className="rounded-lg bg-slate-900 border border-slate-700 px-3 py-2 text-xs text-slate-100 placeholder:text-slate-500"
                  />
                </div>

                <textarea
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                  rows={3}
                  placeholder="Pre-filled prompt delivered to the master agent when this schedule wakes…"
                  className="w-full rounded-lg bg-slate-900 border border-slate-700 px-3 py-2 text-xs text-slate-100 placeholder:text-slate-500 resize-y"
                />

                {localError && (
                  <div className="text-[11px] text-rose-300 bg-rose-950/40 border border-rose-500/40 rounded-lg px-2.5 py-1.5">
                    {localError}
                  </div>
                )}

                <button
                  type="submit"
                  disabled={submitting}
                  className="w-full min-h-[38px] rounded-xl bg-sky-600 hover:bg-sky-500 text-white text-xs font-semibold disabled:opacity-50"
                >
                  {submitting ? 'Saving Schedule…' : 'Save Scheduled Wakeup'}
                </button>
              </form>

              {/* Active schedules list */}
              <div className="space-y-2">
                <div className="text-[11px] font-semibold uppercase tracking-wide text-slate-400">
                  Pending Wakeups ({pendingSchedules.length})
                </div>
                {pendingSchedules.length === 0 ? (
                  <div className="rounded-xl border border-dashed border-slate-800 p-4 text-center text-xs text-slate-400">
                    No active schedules in this session yet.
                  </div>
                ) : (
                  pendingSchedules.map((s) => (
                    <div
                      key={s.id}
                      className="rounded-xl border border-slate-800 bg-slate-950/70 p-3 space-y-2"
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0 space-y-1">
                          <div className="flex items-center gap-1.5 flex-wrap">
                            <span className="text-xs font-semibold text-slate-100">
                              {s.label || 'Scheduled Wakeup'}
                            </span>
                            <span className="px-1.5 py-0.5 rounded bg-sky-500/15 border border-sky-500/35 text-[10px] font-mono text-sky-200">
                              {formatScheduleCadence(s)}
                            </span>
                            {s.run_count > 0 && (
                              <span className="text-[10px] font-mono text-slate-400">
                                run #{s.run_count}
                                {s.max_runs ? `/${s.max_runs}` : ''}
                              </span>
                            )}
                          </div>
                          <div className="text-[11px] text-slate-400">
                            Next: <span className="text-sky-200">{formatScheduleTime(s.run_at)}</span>{' '}
                            <span className="text-slate-500">({formatScheduleCountdown(s.run_at)})</span>{' '}
                            · <span className="font-mono">@{s.target_agent_id}</span>
                          </div>
                        </div>
                        <div className="flex items-center gap-1 shrink-0">
                          <button
                            type="button"
                            onClick={() => void onRunScheduleNow(s.id)}
                            className="px-2.5 py-1 rounded-lg bg-sky-600/25 border border-sky-500/40 hover:bg-sky-600/45 text-[11px] font-semibold text-sky-100"
                          >
                            Run
                          </button>
                          <button
                            type="button"
                            onClick={() => void onCancelSchedule(s.id)}
                            className="px-2.5 py-1 rounded-lg bg-rose-950/40 border border-rose-500/40 hover:bg-rose-600/40 text-[11px] text-rose-200"
                          >
                            Cancel
                          </button>
                        </div>
                      </div>
                      <div className="text-xs text-slate-300 whitespace-pre-wrap break-words bg-slate-900/70 rounded-lg px-2.5 py-1.5 border border-slate-800/80">
                        {s.prompt}
                      </div>
                    </div>
                  ))
                )}
              </div>
            </>
          ) : (
            <div className="space-y-2">
              {loadingHistory ? (
                <div className="text-xs text-slate-400 text-center py-6">Loading schedule history…</div>
              ) : inactiveHistory.length === 0 ? (
                <div className="rounded-xl border border-dashed border-slate-800 p-6 text-center text-xs text-slate-400">
                  No past fired, cancelled, or failed schedules yet.
                </div>
              ) : (
                inactiveHistory.map((s) => (
                  <div
                    key={s.id}
                    className="rounded-xl border border-slate-800 bg-slate-950/60 p-3 space-y-1.5"
                  >
                    <div className="flex items-center justify-between gap-2 flex-wrap">
                      <div className="flex items-center gap-1.5 flex-wrap">
                        <span className="text-xs font-semibold text-slate-200">
                          {s.label || 'Wakeup'}
                        </span>
                        <span className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold ${STATUS_BADGE[s.status]}`}>
                          {s.status}
                        </span>
                        <span className="text-[10px] font-mono text-slate-400">
                          {formatScheduleCadence(s)} · {s.run_count} run{s.run_count === 1 ? '' : 's'}
                        </span>
                      </div>
                      <span className="text-[10px] text-slate-500">
                        {formatScheduleTime(s.last_fired_at || s.updated_at)}
                      </span>
                    </div>
                    <div className="text-[11px] text-slate-400 line-clamp-2 break-words">
                      {s.prompt}
                    </div>
                    {s.last_error && (
                      <div className="text-[11px] font-mono text-rose-300 bg-rose-950/40 rounded px-2 py-1 border border-rose-500/30">
                        {s.last_error}
                      </div>
                    )}
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
