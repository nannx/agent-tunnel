import { useEffect, useRef, useState } from 'react';
import type {
  ApprovalGateRecord,
  ChatEntry,
  DiffFileEntry,
  GateDecision,
  ScheduledEventRecord,
} from '../../types';
import { providerBadgeClass } from '../../utils/providerMeta';
import {
  formatScheduleCadence,
  formatScheduleCountdown,
  formatScheduleTime,
} from '../../utils/scheduleFormat';

export function deliveryStatusLabel(state?: ChatEntry['delivery_state']): string {
  switch (state) {
    case 'queued':
      return 'Queued · waking PC…';
    case 'sending':
      return 'Delivering…';
    case 'delivered':
      return 'Delivered';
    case 'failed':
      return 'Failed to deliver';
    default:
      return 'Sending…';
  }
}

export function formatChatTime(ts?: number): string {
  if (!ts) return '';
  try {
    return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  } catch {
    return '';
  }
}

export function ToolGroupCard({
  agentId,
  provider,
  steps,
}: {
  agentId: string;
  provider?: string;
  steps: ChatEntry[];
}) {
  const [open, setOpen] = useState(false);
  // Show the most recent 3 step labels so long multi-step runs stay informative while collapsed
  const recentLabels = steps
    .slice(-3)
    .map((s) => s.label || s.name || 'step')
    .join(' · ');

  return (
    <div className="my-1.5 rounded-xl border border-slate-800/90 bg-slate-900/50 overflow-hidden">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full min-h-[38px] px-3 py-2 flex items-center justify-between gap-2 text-left hover:bg-slate-900/90 active:bg-slate-800/70"
      >
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-slate-500 text-xs">{open ? '▾' : '▸'}</span>
          <span className={`px-1.5 py-0.5 rounded border text-[11px] font-mono ${providerBadgeClass(provider)}`}>
            @{agentId}
          </span>
          <span className="text-xs font-medium text-slate-300 shrink-0">
            {steps.length} {steps.length === 1 ? 'step' : 'steps'}
          </span>
          <span className="text-xs text-slate-400 truncate">{recentLabels}</span>
        </div>
        <span className="text-[11px] text-slate-500 shrink-0">{open ? 'Hide' : 'Details'}</span>
      </button>

      {open && (
        <div className="border-t border-slate-800/80 px-3 py-2 space-y-2 bg-slate-950/60">
          {steps.map((step) => (
            <div key={step.seq_id} className="text-xs space-y-1">
              <div className="flex items-center justify-between gap-2">
                <span className="font-mono text-slate-200 break-words">
                  • {step.label || step.name}
                </span>
                <span className="text-[10px] text-slate-500 shrink-0">{formatChatTime(step.created_at)}</span>
              </div>
              {step.preview && (
                <pre className="ml-3 rounded-lg border border-slate-800/80 bg-slate-900/70 px-2.5 py-1.5 font-mono text-[11px] leading-relaxed text-slate-400 whitespace-pre-wrap break-words max-h-32 overflow-y-auto">
                  {step.preview}
                </pre>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

export function LiveThinkingCard({
  agentId,
  provider,
  thought,
  isActivelyThinking,
}: {
  agentId: string;
  provider?: string;
  thought: string;
  isActivelyThinking: boolean;
}) {
  const [open, setOpen] = useState(false);
  const bodyRef = useRef<HTMLPreElement | null>(null);
  const stickToBottomRef = useRef(true);

  const compactTail = (() => {
    const oneLine = thought.replace(/\s+/g, ' ').trim();
    if (oneLine.length <= 110) return oneLine;
    return '…' + oneLine.slice(-109).trimStart();
  })();

  useEffect(() => {
    const el = bodyRef.current;
    if (!open || !el || !stickToBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [open, thought]);

  const handleScroll = () => {
    const el = bodyRef.current;
    if (!el) return;
    stickToBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 28;
  };

  return (
    <div className="rounded-xl border border-indigo-500/35 bg-slate-900/65 overflow-hidden">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="w-full min-h-[38px] px-3 py-2 flex items-center justify-between gap-2 text-left hover:bg-slate-900/95 active:bg-slate-800/70"
      >
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-indigo-400 text-xs">{open ? '▾' : '▸'}</span>
          <span
            className={`px-1.5 py-0.5 rounded border text-[11px] font-mono shrink-0 ${providerBadgeClass(provider)}`}
          >
            @{agentId}
          </span>
          <span className="text-xs font-medium text-indigo-300 shrink-0">
            {isActivelyThinking ? 'Thinking' : 'Last thought'}
          </span>
          <span className="text-xs text-slate-400 truncate">{compactTail}</span>
        </div>
        <span className="text-[11px] text-indigo-300/80 shrink-0">{open ? 'Hide' : 'View'}</span>
      </button>

      {open && (
        <div className="border-t border-indigo-500/20 bg-slate-950/75">
          <pre
            ref={bodyRef}
            onScroll={handleScroll}
            className="px-3 py-2.5 font-mono text-[11px] leading-relaxed text-slate-300 whitespace-pre-wrap break-words max-h-64 overflow-y-auto"
          >
            {thought}
          </pre>
        </div>
      )}
    </div>
  );
}

export function DiffBlockCard({ agentId, files }: { agentId: string; files: DiffFileEntry[] }) {
  const [openFile, setOpenFile] = useState<string | null>(null);
  const totalIns = files.reduce((acc, f) => acc + (f.insertions || 0), 0);
  const totalDel = files.reduce((acc, f) => acc + (f.deletions || 0), 0);

  return (
    <div className="my-2 rounded-2xl border border-slate-800 bg-slate-900/70 p-3 space-y-2">
      <div className="flex items-center justify-between text-xs">
        <span className="font-semibold text-slate-200">
          Code Changes · <span className="font-mono text-indigo-300">@{agentId}</span>
        </span>
        <span className="font-mono text-[11px]">
          <span className="text-slate-400">{files.length} file(s) </span>
          <span className="text-emerald-400">+{totalIns}</span>{' '}
          <span className="text-rose-400">-{totalDel}</span>
        </span>
      </div>
      <div className="space-y-1.5">
        {files.map((f) => {
          const isOpen = openFile === f.path;
          return (
            <div key={f.path} className="rounded-xl border border-slate-800 bg-slate-950/70 overflow-hidden">
              <button
                type="button"
                onClick={() => setOpenFile(isOpen ? null : f.path)}
                className="w-full min-h-[38px] px-3 py-2 flex items-center justify-between gap-2 text-left text-xs"
              >
                <span className="font-mono text-slate-200 truncate">{f.path}</span>
                <span className="font-mono shrink-0 flex items-center gap-1.5">
                  <span className="text-emerald-400">+{f.insertions}</span>
                  <span className="text-rose-400">-{f.deletions}</span>
                  <span className="text-slate-500">{isOpen ? '▾' : '▸'}</span>
                </span>
              </button>
              {isOpen && f.hunk && (
                <pre className="p-2.5 border-t border-slate-800 text-[11px] font-mono overflow-x-auto leading-relaxed">
                  {f.hunk.split('\n').map((ln, idx) => (
                    <span
                      key={idx}
                      className={
                        ln.startsWith('+') && !ln.startsWith('+++')
                          ? 'block text-emerald-300 bg-emerald-500/10 px-1'
                          : ln.startsWith('-') && !ln.startsWith('---')
                            ? 'block text-rose-300 bg-rose-500/10 px-1'
                            : ln.startsWith('@@')
                              ? 'block text-sky-400 px-1'
                              : 'block text-slate-400 px-1'
                      }
                    >
                      {ln || ' '}
                    </span>
                  ))}
                </pre>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

export function ApprovalGateCard({
  gate,
  fallbackWorktreePath,
  onResolve,
}: {
  gate: ApprovalGateRecord;
  fallbackWorktreePath: string;
  onResolve: (gateId: string, decision: GateDecision) => Promise<void>;
}) {
  const cmd =
    (gate.target.command as string) ||
    ((gate.target.paths as string[]) || []).join(', ') ||
    gate.kind;
  const cwd = (gate.target.cwd as string) || fallbackWorktreePath;

  return (
    <div className="rounded-2xl border-2 border-amber-500/70 bg-amber-950/25 p-3.5 space-y-2.5">
      <div className="flex items-center justify-between text-xs">
        <span className="font-bold text-amber-300">
          ⚠ Approval Needed · @{gate.agent_id}
        </span>
        <span className="px-2 py-0.5 rounded bg-slate-950 border border-amber-500/40 font-mono text-[11px] text-amber-200">
          {gate.risk_level}
        </span>
      </div>
      <pre className="p-2.5 rounded-xl bg-slate-950 border border-slate-800 text-xs font-mono text-slate-100 whitespace-pre-wrap break-all">
        {cmd}
      </pre>
      <div className="text-[11px] font-mono text-slate-400 truncate">cwd: {cwd}</div>
      {gate.risk_note && <p className="text-xs text-slate-200">{gate.risk_note}</p>}
      <div className="grid grid-cols-3 gap-2 pt-1">
        <button
          type="button"
          onClick={() => void onResolve(gate.id, 'accept')}
          className="min-h-[42px] rounded-xl bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold"
        >
          Approve
        </button>
        <button
          type="button"
          onClick={() => void onResolve(gate.id, 'acceptForSession')}
          className="min-h-[42px] rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-xs font-semibold"
        >
          Session OK
        </button>
        <button
          type="button"
          onClick={() => void onResolve(gate.id, 'decline')}
          className="min-h-[42px] rounded-xl bg-slate-800 hover:bg-slate-700 text-rose-300 border border-rose-500/40 text-xs font-semibold"
        >
          Deny
        </button>
      </div>
    </div>
  );
}

export function PendingSchedulesStrip({
  schedules,
  onOpenSchedules,
  onRunScheduleNow,
  onCancelSchedule,
}: {
  schedules: ScheduledEventRecord[];
  onOpenSchedules: () => void;
  onRunScheduleNow: (scheduleId: string) => Promise<void>;
  onCancelSchedule: (scheduleId: string) => Promise<void>;
}) {
  const [expanded, setExpanded] = useState(false);

  if (schedules.length === 0) return null;

  return (
    <div className="shrink-0 border-b border-sky-500/25 bg-sky-950/30 px-3.5 py-2 space-y-2">
      <div className="flex items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          className="flex items-center gap-2 min-w-0 text-left text-xs text-sky-200"
        >
          <span className="shrink-0">⏰</span>
          <span className="font-semibold shrink-0">
            {schedules.length === 1
              ? formatScheduleCadence(schedules[0])
              : `${schedules.length} scheduled`}
          </span>
          <span className="text-sky-100/90 truncate">
            {schedules[0].label || schedules[0].prompt}
          </span>
          <span className="text-[11px] font-mono text-sky-300/80 shrink-0">
            · {formatScheduleTime(schedules[0].run_at)} ({formatScheduleCountdown(schedules[0].run_at)})
          </span>
          <span className="text-[10px] text-sky-400 shrink-0">
            {expanded ? '▴' : '▾'}
          </span>
        </button>
        <button
          type="button"
          onClick={onOpenSchedules}
          className="px-2 py-0.5 rounded-lg bg-sky-600/20 border border-sky-500/40 hover:bg-sky-600/40 text-[11px] font-semibold text-sky-100 shrink-0"
        >
          + Manage
        </button>
      </div>
      {expanded && (
        <div className="space-y-1.5">
          {schedules.map((s) => (
            <div
              key={s.id}
              className="rounded-xl border border-sky-500/25 bg-slate-950/75 px-3 py-2 flex items-start justify-between gap-2 text-xs"
            >
              <div className="min-w-0 space-y-0.5">
                <div className="flex items-center gap-1.5 flex-wrap">
                  <span className="font-semibold text-sky-100">
                    {s.label || 'Wakeup'}
                  </span>
                  <span className="px-1.5 py-0.5 rounded bg-sky-500/15 border border-sky-500/35 font-mono text-[10px] text-sky-200">
                    {formatScheduleCadence(s)}
                  </span>
                  <span className="font-mono text-[10px] text-sky-300">
                    → @{s.target_agent_id}
                  </span>
                  <span className="text-[11px] text-slate-400">
                    {formatScheduleTime(s.run_at)} · {formatScheduleCountdown(s.run_at)}
                  </span>
                </div>
                <div className="text-[11px] text-slate-300 line-clamp-2 break-words">
                  {s.prompt}
                </div>
              </div>
              <div className="flex items-center gap-1 shrink-0">
                <button
                  type="button"
                  onClick={() => void onRunScheduleNow(s.id)}
                  className="px-2 py-1 rounded-lg bg-sky-600/25 border border-sky-500/40 hover:bg-sky-600/45 text-[11px] font-semibold text-sky-100"
                  title="Fire wakeup now"
                >
                  Run
                </button>
                <button
                  type="button"
                  onClick={() => void onCancelSchedule(s.id)}
                  className="px-2 py-1 rounded-lg bg-rose-950/40 border border-rose-500/40 hover:bg-rose-600/40 text-[11px] text-rose-200"
                  title="Cancel scheduled wakeup"
                >
                  Cancel
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
