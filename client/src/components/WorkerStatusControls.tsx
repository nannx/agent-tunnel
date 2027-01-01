import { useEffect, useState } from 'react';
import type { DesktopWakeState, GatewayStatus, PowerStatusSnapshot } from '../types';
import {
  formatKeepAwakeRemaining,
  formatKeepAwakeUntilClock,
  isKeepAwakeAtMax,
  KEEP_AWAKE_STEP_SEC,
} from '../utils/keepAwakeFormat';
import { formatNextWakeShort, formatScheduleTime } from '../utils/scheduleFormat';

interface ControlsProps {
  variant: 'full' | 'compact';
  connected: boolean;
  gateway?: GatewayStatus | null;
  power?: PowerStatusSnapshot;
  sleepInhibited?: boolean;
  wakeState?: DesktopWakeState;
  wakeElapsedSec?: number;
  canWake?: boolean;
  onWakeDesktop?: () => Promise<void>;
  onSleepNow?: () => Promise<void>;
  onKeepAwake?: (durationSec: number | null, extend?: boolean) => Promise<void>;
  onToggleWakeOnAppOpen?: (enabled: boolean) => Promise<void>;
}

function KeepAwakeControl({
  power,
  onKeepAwake,
  allowStart = true,
}: {
  power?: PowerStatusSnapshot;
  onKeepAwake?: (durationSec: number | null, extend?: boolean) => Promise<void>;
  allowStart?: boolean;
}) {
  const [nowMs, setNowMs] = useState(() => Date.now());
  const untilSec = power?.keep_awake_until ?? null;

  useEffect(() => {
    setNowMs(Date.now());
    if (!untilSec) return;
    const id = window.setInterval(() => setNowMs(Date.now()), 30_000);
    return () => window.clearInterval(id);
  }, [untilSec]);

  if (!onKeepAwake) return null;

  const remaining = formatKeepAwakeRemaining(untilSec, nowMs);
  if (remaining && untilSec) {
    const atMax = isKeepAwakeAtMax(untilSec, nowMs);
    const clock = formatKeepAwakeUntilClock(untilSec);
    return (
      <span className="inline-flex items-center rounded-full bg-emerald-500/20 text-emerald-200 border border-emerald-500/40 overflow-hidden">
        <button
          type="button"
          disabled={atMax}
          onClick={() => void onKeepAwake(KEEP_AWAKE_STEP_SEC, true)}
          title={
            atMax
              ? `Keep awake active until ${clock} (24h max reached)`
              : `Keeping desktop awake until ${clock} — click to add +1 hr`
          }
          className="px-2 py-0.5 hover:bg-emerald-500/25 disabled:opacity-60 disabled:cursor-not-allowed transition"
        >
          ⏱ {remaining}
          {!atMax ? ' · +1hr' : ''}
        </button>
        <button
          type="button"
          onClick={() => void onKeepAwake(null)}
          title="Release Keep Awake hold"
          aria-label="Release Keep Awake hold"
          className="px-1.5 py-0.5 border-l border-emerald-500/35 hover:bg-emerald-500/30 transition"
        >
          ✕
        </button>
      </span>
    );
  }

  if (allowStart && power?.auto_sleep_enabled) {
    return (
      <button
        type="button"
        onClick={() => void onKeepAwake(KEEP_AWAKE_STEP_SEC, true)}
        title="Keep desktop awake (+1 hr per click)"
        className="px-2 py-0.5 rounded-full bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700"
      >
        +1hr
      </button>
    );
  }

  return null;
}

/**
 * Unified desktop power / gateway worker lifecycle controls shared by
 * SessionsHome (full) and SessionWorkspace (compact).
 */
export function WorkerStatusControls({
  variant,
  connected,
  gateway,
  power,
  sleepInhibited,
  wakeState = 'awake',
  wakeElapsedSec = 0,
  canWake = false,
  onWakeDesktop,
  onSleepNow,
  onKeepAwake,
  onToggleWakeOnAppOpen,
}: ControlsProps) {
  if (gateway?.enabled) {
    const nextWakeEpoch = gateway.next_wake_at || power?.next_scheduled_wake_at || null;
    const nextWakeShort = formatNextWakeShort(nextWakeEpoch);
    const nextWakeTitle = nextWakeEpoch
      ? `Scheduled desktop wake armed for ${formatScheduleTime(nextWakeEpoch)}`
      : undefined;

    const queuedBadge =
      gateway.queued_commands > 0 ? (
        <span className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/35">
          {gateway.queued_commands} queued
        </span>
      ) : null;

    if (variant === 'compact') {
      if (gateway.worker_state === 'online') {
        return sleepInhibited ? (
          <span className="hidden xl:inline-flex px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 text-[11px] font-mono">
            awake
          </span>
        ) : null;
      }
      if (gateway.worker_state === 'waking') {
        return (
          <span className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/35 text-[11px] font-mono animate-pulse">
            Waking PC… {Math.round(gateway.wake_elapsed_sec || 0)}s
            {gateway.queued_commands > 0 ? ` · ${gateway.queued_commands} queued` : ''}
          </span>
        );
      }
      return (
        <button
          type="button"
          onClick={() => void onWakeDesktop?.()}
          title={nextWakeTitle}
          className={`px-2 py-0.5 rounded-full border text-[11px] font-mono ${
            gateway.worker_state === 'degraded'
              ? 'bg-rose-500/15 text-rose-300 border-rose-500/35'
              : 'bg-slate-500/15 text-slate-300 border-slate-500/35'
          }`}
        >
          PC {gateway.worker_state}
          {nextWakeShort ? ` · ⏰ ${nextWakeShort}` : ' · Wake'}
          {gateway.queued_commands > 0 ? ` · ${gateway.queued_commands} queued` : ''}
        </button>
      );
    }

    return (
      <>
        {gateway.worker_state === 'online' ? (
          <>
            <span className="px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/35">
              ● PC awake
            </span>
            {nextWakeShort && (
              <span
                title={nextWakeTitle}
                className="hidden sm:inline-flex px-2 py-0.5 rounded-full bg-sky-500/15 text-sky-200 border border-sky-500/35"
              >
                ⏰ {nextWakeShort}
              </span>
            )}
            <KeepAwakeControl power={power} onKeepAwake={onKeepAwake} />
            {onSleepNow && (
              <button
                type="button"
                onClick={() => void onSleepNow()}
                title="Put desktop to sleep now (llama-server stays warm in RAM)"
                className="px-2 py-0.5 rounded-full bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700"
              >
                Sleep
              </button>
            )}
          </>
        ) : gateway.worker_state === 'waking' ? (
          <span className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/35 animate-pulse">
            Waking PC {Math.round(gateway.wake_elapsed_sec || 0)}s
          </span>
        ) : gateway.worker_state === 'degraded' ? (
          <button
            type="button"
            onClick={() => void onWakeDesktop?.()}
            className="px-2 py-0.5 rounded-full bg-rose-500/15 text-rose-300 border border-rose-500/35"
          >
            PC unreachable · Retry Wake
          </button>
        ) : (
          <button
            type="button"
            onClick={() => void onWakeDesktop?.()}
            title={nextWakeTitle || 'Click to wake desktop via Wake-on-LAN'}
            className="px-2 py-0.5 rounded-full bg-slate-500/15 text-slate-300 border border-slate-500/35"
          >
            PC sleeping{nextWakeShort ? ` · next wake ${nextWakeShort}` : ' · Wake PC'}
          </button>
        )}
        {queuedBadge}
        {onToggleWakeOnAppOpen && (
          <button
            type="button"
            onClick={() => void onToggleWakeOnAppOpen(!gateway.wake_on_app_open)}
            title={
              gateway.wake_on_app_open
                ? 'Auto-wake desktop on app open (click for Lazy wake)'
                : 'Lazy wake: browsing never wakes desktop (click for Auto-wake)'
            }
            className="hidden sm:inline-flex px-2 py-0.5 rounded-full bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700"
          >
            {gateway.wake_on_app_open ? 'Auto-wake' : 'Lazy wake'}
          </button>
        )}
      </>
    );
  }

  // Direct Mode (no 24/7 gateway)
  if (variant === 'compact') {
    return sleepInhibited ? (
      <span className="hidden xl:inline-flex px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/30 text-[11px] font-mono">
        awake
      </span>
    ) : null;
  }

  if (wakeState === 'waking') {
    return (
      <span className="px-2 py-0.5 rounded-full bg-amber-500/15 text-amber-300 border border-amber-500/35 animate-pulse">
        waking {wakeElapsedSec}s
      </span>
    );
  }

  if (!connected && canWake && onWakeDesktop) {
    return (
      <button
        type="button"
        onClick={() => void onWakeDesktop()}
        className="px-2.5 py-1 rounded-full bg-amber-500/20 hover:bg-amber-500/30 text-amber-200 border border-amber-500/40 font-sans font-semibold"
      >
        Wake PC
      </button>
    );
  }

  return (
    <>
      {!power?.keep_awake_until && sleepInhibited && (
        <span className="px-2 py-0.5 rounded-full bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">
          awake
        </span>
      )}
      <KeepAwakeControl power={power} onKeepAwake={onKeepAwake} allowStart={connected} />
      {connected && onSleepNow && (power?.auto_sleep_enabled || canWake) && (
        <button
          type="button"
          onClick={() => void onSleepNow()}
          title="Put desktop to sleep now (llama-server stays warm in RAM)"
          className="px-2 py-0.5 rounded-full bg-slate-800 hover:bg-slate-700 text-slate-300 border border-slate-700"
        >
          Sleep
        </button>
      )}
    </>
  );
}

interface BannerProps {
  gateway?: GatewayStatus | null;
  wakeState: DesktopWakeState;
  wakeElapsedSec: number;
  inSession?: boolean;
}

export function WakingBanner({ gateway, wakeState, wakeElapsedSec, inSession = false }: BannerProps) {
  if (gateway?.enabled) {
    if (gateway.worker_state !== 'waking') return null;
    return (
      <div className="fixed top-14 left-1/2 -translate-x-1/2 z-50 max-w-md w-[92%] rounded-full border border-amber-500/60 bg-amber-950/90 px-3.5 py-1.5 text-xs text-amber-100 shadow-2xl flex items-center justify-center gap-2 animate-pulse">
        <span>
          Waking PC… ({Math.round(gateway.wake_elapsed_sec || 0)}s)
          {gateway.queued_commands > 0 ? ` · ${gateway.queued_commands} queued` : ''}
        </span>
      </div>
    );
  }
  if (wakeState !== 'waking') return null;
  return (
    <div className="fixed top-14 left-1/2 -translate-x-1/2 z-50 max-w-md w-[92%] rounded-xl border border-amber-500/60 bg-amber-950/95 px-3.5 py-2.5 text-xs text-amber-100 shadow-2xl flex items-center justify-between gap-2">
      <span>
        Waking desktop via gateway… ({wakeElapsedSec}s)
        {inSession ? ' — pending messages will send automatically' : ''}
      </span>
    </div>
  );
}
