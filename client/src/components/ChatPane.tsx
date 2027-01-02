import { useEffect, useMemo, useRef, useState } from 'react';
import type {
  AgentRecord,
  ApprovalGateRecord,
  ChatEntry,
  DecisionChipsState,
  GateDecision,
  ScheduledEventRecord,
  SessionRecord,
} from '../types';
import { providerBadgeClass } from '../utils/providerMeta';
import { MarkdownView } from './MarkdownView';
import { selectActiveDecisionChips } from '../utils/decisionChips';
import { partitionChatEntries } from '../utils/chatOrder';
import {
  ApprovalGateCard,
  deliveryStatusLabel,
  DiffBlockCard,
  formatChatTime,
  PendingSchedulesStrip,
  ToolGroupCard,
} from './chat/ChatCards';
import { useChatScroll } from './chat/useChatScroll';

interface Props {
  session: SessionRecord;
  entries: ChatEntry[];
  pendingGates: ApprovalGateRecord[];
  pendingSchedules: ScheduledEventRecord[];
  decisionChips?: DecisionChipsState;
  streamingByAgent: Record<string, { text: string; provider?: string }>;
  liveStatusByAgent: Record<string, { state: string; activity: string }>;
  onSend: (target: string, text: string, hardInterrupt: boolean) => Promise<void>;
  onResolveGate: (gateId: string, decision: GateDecision) => Promise<void>;
  onCancelSchedule: (scheduleId: string) => Promise<void>;
  onRunScheduleNow: (scheduleId: string) => Promise<void>;
  onOpenSchedules: () => void;
  onInspectRaw: (fromSeq: number, toSeq: number) => void;
}

type TimelineBlock =
  | { kind: 'entry'; entry: ChatEntry }
  | { kind: 'tool_group'; id: string; agentId: string; provider?: string; steps: ChatEntry[] };

export function ChatPane({
  session,
  entries,
  pendingGates,
  pendingSchedules,
  decisionChips,
  streamingByAgent,
  liveStatusByAgent,
  onSend,
  onResolveGate,
  onCancelSchedule,
  onRunScheduleNow,
  onOpenSchedules,
  onInspectRaw,
}: Props) {
  const agents = session.agents || [];
  const defaultTarget = agents.length === 1 ? `@${agents[0].id}` : '@session';
  const [target, setTarget] = useState(defaultTarget);
  const [draft, setDraft] = useState('');
  const [hardInterrupt, setHardInterrupt] = useState(false);
  const [sending, setSending] = useState(false);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    const valid = new Set(['@session', ...agents.map((a) => `@${a.id}`)]);
    if (!valid.has(target)) {
      setTarget(agents.length === 1 ? `@${agents[0].id}` : '@session');
    }
  }, [agents, target]);

  // Separate server-persisted entries from still-sending optimistic user prompts.
  // Persisted history renders before live streaming bubbles; optimistic user prompts
  // render AFTER streaming bubbles so a just-typed message never jumps above an agent's reply.
  const { persisted: persistedEntries, optimistic: optimisticEntries } = useMemo(
    () => partitionChatEntries(entries),
    [entries]
  );

  // Group consecutive tool_step entries by the same agent into compact collapsible trails
  const blocks = useMemo<TimelineBlock[]>(() => {
    const out: TimelineBlock[] = [];
    for (const entry of persistedEntries) {
      if (entry.entry_type === 'tool_step') {
        const last = out[out.length - 1];
        if (last && last.kind === 'tool_group' && last.agentId === entry.agent_id) {
          last.steps.push(entry);
        } else {
          out.push({
            kind: 'tool_group',
            id: `tg_${entry.seq_id}`,
            agentId: entry.agent_id,
            provider: entry.provider,
            steps: [entry],
          });
        }
      } else {
        out.push({ kind: 'entry', entry });
      }
    }
    return out;
  }, [persistedEntries]);

  // Extract active Slot 0 quick-reply Decision Chips (only for the latest agent turn)
  const latestChips = useMemo(
    () => selectActiveDecisionChips(decisionChips, entries),
    [decisionChips, entries]
  );

  // Merge live ephemeral status with persisted agent records
  const activeWorkingAgents = useMemo(() => {
    return agents
      .map((a: AgentRecord) => {
        const live = liveStatusByAgent[a.id];
        return {
          ...a,
          state: live?.state || a.state,
          current_activity: live?.activity || a.current_activity,
        };
      })
      .filter((a) => a.state === 'RUNNING' || a.state === 'QUEUED');
  }, [agents, liveStatusByAgent]);

  const streamingEntries = Object.entries(streamingByAgent).filter(([, v]) => v.text.trim().length > 0);
  const streamingCharCount = streamingEntries.reduce((acc, [, v]) => acc + v.text.length, 0);

  const { scrollRef, showJumpButton, jumpDisplay, jumpToBottom, scrollContainerProps } =
    useChatScroll({
      sessionId: session.id,
      entries,
      streamingCharCount,
      isStreaming: streamingEntries.length > 0,
      activeWorkingCount: activeWorkingAgents.length,
      pendingGatesCount: pendingGates.length,
      latestChipsSeq: latestChips?.toSeq,
    });

  const submit = async () => {
    const text = draft.trim();
    if (!text || sending) return;
    setSending(true);
    setDraft('');
    if (textareaRef.current) {
      textareaRef.current.style.height = 'auto';
    }
    jumpToBottom('auto');
    try {
      await onSend(target, text, hardInterrupt);
      setHardInterrupt(false);
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="flex flex-col h-full min-h-0 bg-slate-950">
      <PendingSchedulesStrip
        schedules={pendingSchedules}
        onOpenSchedules={onOpenSchedules}
        onRunScheduleNow={onRunScheduleNow}
        onCancelSchedule={onCancelSchedule}
      />

      {/* Scrollable Chat History */}
      <div className="relative flex-1 min-h-0 flex flex-col">
        <div
          ref={scrollRef}
          {...scrollContainerProps}
          style={{ overflowAnchor: 'auto' }}
          className="flex-1 overflow-y-auto overscroll-contain px-3.5 sm:px-4 py-4 space-y-3"
        >
          {blocks.length === 0 && streamingEntries.length === 0 && optimisticEntries.length === 0 && (
            <div className="rounded-2xl border border-dashed border-slate-800 p-6 text-center space-y-1.5">
              <div className="text-sm font-semibold text-slate-200">Session Ready</div>
              <p className="text-xs text-slate-400">
                Your messages and every agent step appear here chronologically.
              </p>
            </div>
          )}

          {blocks.map((block) => {
            if (block.kind === 'tool_group') {
              return (
                <ToolGroupCard
                  key={block.id}
                  agentId={block.agentId}
                  provider={block.provider}
                  steps={block.steps}
                />
              );
            }

            const { entry } = block;

            if (entry.entry_type === 'user_prompt') {
              const isSched = Boolean(entry.is_scheduled);
              return (
                <div key={entry.seq_id} className="flex justify-end">
                  <div
                    className={`max-w-[88%] rounded-2xl rounded-br-sm px-3.5 py-2.5 shadow-sm space-y-1 ${
                      isSched
                        ? 'bg-sky-950/80 border border-sky-500/45 text-sky-50'
                        : 'bg-indigo-600/90 text-white'
                    }`}
                  >
                    <div
                      className={`flex items-center justify-between gap-3 text-[11px] ${
                        isSched ? 'text-sky-200/90' : 'text-indigo-100/85'
                      }`}
                    >
                      <span className="font-semibold">
                        {isSched
                          ? `⏰ Scheduled${entry.schedule_label ? ` · ${entry.schedule_label}` : ''} → ${entry.target || '@session'}`
                          : entry.is_initial
                            ? 'You · Session Goal'
                            : `You → ${entry.target || '@session'}`}
                        {entry.hard_interrupt ? ' · Interrupt' : ''}
                      </span>
                      <span className="opacity-80">
                        {entry.optimistic ? 'Sending…' : formatChatTime(entry.created_at)}
                      </span>
                    </div>
                    <div className="text-sm whitespace-pre-wrap leading-relaxed break-words">
                      {entry.text}
                    </div>
                  </div>
                </div>
              );
            }

            if (entry.entry_type === 'agent_message') {
              return (
                <div
                  key={entry.seq_id}
                  className="min-w-0 rounded-2xl rounded-bl-sm border border-slate-800 bg-slate-900/80 px-3.5 py-3 space-y-2"
                >
                  <div className="flex items-center justify-between gap-2 text-xs">
                    <div className="flex items-center gap-2">
                      <span
                        className={`px-2 py-0.5 rounded-md border font-mono text-[11px] font-semibold ${providerBadgeClass(entry.provider)}`}
                      >
                        @{entry.agent_id}
                      </span>
                      <span className="text-[11px] text-slate-500">
                        {formatChatTime(entry.created_at)}
                      </span>
                    </div>
                    <button
                      type="button"
                      onClick={() => onInspectRaw(Math.max(1, entry.seq_id - 12), entry.seq_id)}
                      className="text-[11px] text-slate-400 hover:text-indigo-300"
                    >
                      Raw
                    </button>
                  </div>
                  <MarkdownView content={entry.text || ''} />
                </div>
              );
            }

            if (entry.entry_type === 'diff' && entry.files && entry.files.length > 0) {
              return <DiffBlockCard key={entry.seq_id} agentId={entry.agent_id} files={entry.files} />;
            }

            if (entry.entry_type === 'board') {
              return (
                <div
                  key={entry.seq_id}
                  className="rounded-xl border border-slate-800/70 bg-slate-900/35 px-3 py-2 text-xs text-slate-300 flex items-start gap-2"
                >
                  <span className="font-mono text-[11px] text-indigo-300 shrink-0">
                    [{entry.agent_id}]
                  </span>
                  <span className="leading-snug break-words">{entry.text}</span>
                </div>
              );
            }

            if (entry.entry_type === 'error') {
              return (
                <div
                  key={entry.seq_id}
                  className="rounded-2xl border border-rose-500/50 bg-rose-950/25 px-3.5 py-3 space-y-1.5"
                >
                  <div className="text-xs font-semibold text-rose-300">
                    Error · @{entry.agent_id}
                  </div>
                  <pre className="text-xs font-mono text-rose-200 whitespace-pre-wrap break-words">
                    {entry.text}
                  </pre>
                </div>
              );
            }

            return null;
          })}

          {/* Inline Pending Approval Gates */}
          {pendingGates.map((g) => (
            <ApprovalGateCard
              key={g.id}
              gate={g}
              fallbackWorktreePath={session.worktree_path}
              onResolve={onResolveGate}
            />
          ))}

          {/* Real-Time Streaming Draft Bubbles (live text_delta) */}
          {streamingEntries.map(([aid, stream]) => (
            <div
              key={`stream_${aid}`}
              className="rounded-2xl rounded-bl-sm border border-indigo-500/40 bg-slate-900/90 px-3.5 py-3 space-y-2"
            >
              <div className="flex items-center gap-2 text-xs">
                <span
                  className={`px-2 py-0.5 rounded-md border font-mono text-[11px] font-semibold ${providerBadgeClass(stream.provider)}`}
                >
                  @{aid}
                </span>
                <span className="text-[11px] text-indigo-300 animate-pulse">Streaming…</span>
              </div>
              <MarkdownView content={stream.text} />
            </div>
          ))}

          {/* Optimistic In-Flight User Prompts (always rendered AFTER live streaming replies) */}
          {optimisticEntries.map((entry) => (
            <div key={entry.seq_id} className="flex justify-end">
              <div
                className={`max-w-[88%] rounded-2xl rounded-br-sm px-3.5 py-2.5 shadow-sm space-y-1 text-white ${
                  entry.delivery_state === 'failed' ? 'bg-rose-600/80' : 'bg-indigo-600/80'
                }`}
              >
                <div className="flex items-center justify-between gap-3 text-[11px] text-indigo-100/85">
                  <span className="font-semibold">
                    You → {entry.target || '@session'}
                    {entry.hard_interrupt ? ' · Interrupt' : ''}
                  </span>
                  <span className="opacity-80">{deliveryStatusLabel(entry.delivery_state)}</span>
                </div>
                <div className="text-sm whitespace-pre-wrap leading-relaxed break-words">
                  {entry.text}
                </div>
              </div>
            </div>
          ))}

          {/* Live Working / GPU Queued Status Banner */}
          {activeWorkingAgents.length > 0 && (
            <div className="space-y-1.5">
              {activeWorkingAgents.map((a) => {
                const isQueued = a.state === 'QUEUED';
                return (
                  <div
                    key={`work_${a.id}`}
                    className={`rounded-xl border px-3 py-2.5 flex items-center gap-2.5 text-xs ${
                      isQueued
                        ? 'border-amber-500/40 bg-amber-950/20 text-amber-200'
                        : 'border-indigo-500/35 bg-indigo-950/25 text-indigo-200'
                    }`}
                  >
                    <span
                      className={`w-2 h-2 rounded-full shrink-0 animate-pulse ${
                        isQueued ? 'bg-amber-400' : 'bg-indigo-400'
                      }`}
                    />
                    <div className="min-w-0 flex-1">
                      <span className="font-mono font-semibold">@{a.id}</span>{' '}
                      <span className="opacity-90">
                        {a.current_activity || (isQueued ? 'Queued for local GPU…' : 'Working…')}
                      </span>
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {/* Quick-Reply Decision Chips (hydrated by local Slot 0 when agent asks a question) */}
          {latestChips && activeWorkingAgents.length === 0 && (
            <div className="rounded-2xl border border-indigo-500/30 bg-indigo-950/20 p-3 space-y-2">
              <div className="text-xs font-semibold text-indigo-300">
                ✦ Quick Reply{latestChips.questionSummary ? `: ${latestChips.questionSummary}` : ''}
              </div>
              <div className="flex flex-wrap gap-2">
                {latestChips.chips.map((c) => (
                  <button
                    key={c.id}
                    type="button"
                    onClick={() => {
                      jumpToBottom('auto');
                      void onSend(`@${latestChips.agentId}`, c.label, false);
                    }}
                    className={`min-h-[38px] px-3 py-1.5 rounded-xl text-xs font-medium border transition ${
                      c.recommended
                        ? 'bg-indigo-600/30 border-indigo-400/70 text-indigo-100 hover:bg-indigo-600/50'
                        : 'bg-slate-900 border-slate-700 text-slate-200 hover:border-indigo-500/60'
                    }`}
                  >
                    {c.recommended ? '★ ' : ''}
                    {c.label}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>

        {/* User-controlled "Jump to bottom" floating pill when reading earlier messages */}
        {showJumpButton && (
          <div className="pointer-events-none absolute inset-x-0 bottom-3 z-20 flex justify-center px-3">
            <button
              type="button"
              onClick={() => jumpToBottom('smooth')}
              aria-label={jumpDisplay.label}
              className={`pointer-events-auto inline-flex items-center gap-2 min-h-[36px] px-3.5 py-1.5 rounded-full border shadow-lg backdrop-blur-md text-xs font-semibold transition active:scale-95 ${
                jumpDisplay.tone === 'amber'
                  ? 'bg-amber-950/90 border-amber-400/70 text-amber-100 hover:bg-amber-900/95'
                  : jumpDisplay.tone === 'indigo'
                    ? 'bg-indigo-600/95 border-indigo-400/70 text-white hover:bg-indigo-500'
                    : 'bg-slate-900/90 border-slate-700/90 text-slate-100 hover:border-slate-500 hover:bg-slate-800/95'
              }`}
            >
              {jumpDisplay.pulse && (
                <span
                  className={`w-1.5 h-1.5 rounded-full animate-pulse ${
                    jumpDisplay.tone === 'amber'
                      ? 'bg-amber-300'
                      : jumpDisplay.tone === 'indigo'
                        ? 'bg-white'
                        : 'bg-indigo-400'
                  }`}
                />
              )}
              <span>{jumpDisplay.label}</span>
              <span aria-hidden="true" className="text-sm leading-none">↓</span>
            </button>
          </div>
        )}
      </div>

      {/* Pinned Bottom Composer */}
      <div className="shrink-0 border-t border-slate-800 bg-slate-950/95 px-3 py-2.5 pb-[max(0.65rem,env(safe-area-inset-bottom))] space-y-2">
        <div className="flex items-center justify-between gap-2 text-xs">
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar">
            <span className="text-[11px] text-slate-500 shrink-0">To:</span>
            {['@session', ...agents.map((a) => `@${a.id}`)].map((t) => (
              <button
                key={t}
                type="button"
                onClick={() => setTarget(t)}
                className={`px-2.5 py-1 rounded-full font-mono text-[11px] border whitespace-nowrap transition ${
                  target === t
                    ? 'bg-indigo-600 text-white border-indigo-500'
                    : 'bg-slate-900 text-slate-300 border-slate-800 hover:border-slate-600'
                }`}
              >
                {t}
              </button>
            ))}
          </div>
          <div className="flex items-center gap-1.5 shrink-0">
            <button
              type="button"
              onClick={onOpenSchedules}
              title="Schedule recurring or timed wakeup for this session"
              className="px-2 py-1 rounded-lg bg-slate-900 border border-slate-800 hover:border-sky-500/50 text-[11px] text-sky-200"
            >
              ⏰{pendingSchedules.length > 0 ? ` ${pendingSchedules.length}` : ''}
            </button>
            <label
              className={`flex items-center gap-1.5 shrink-0 cursor-pointer text-[11px] px-2 py-1 rounded-lg border ${
                hardInterrupt
                  ? 'border-rose-500/50 bg-rose-950/40 text-rose-200'
                  : 'border-transparent text-slate-400'
              }`}
            >
              <input
                type="checkbox"
                checked={hardInterrupt}
                onChange={(e) => setHardInterrupt(e.target.checked)}
                className="accent-rose-500"
              />
              <span>Interrupt</span>
            </label>
          </div>
        </div>

        <div className="flex items-end gap-2">
          <textarea
            ref={textareaRef}
            rows={1}
            value={draft}
            onChange={(e) => {
              setDraft(e.target.value);
              e.target.style.height = 'auto';
              e.target.style.height = `${Math.min(140, e.target.scrollHeight)}px`;
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && !e.shiftKey) {
                e.preventDefault();
                void submit();
              }
            }}
            placeholder={
              hardInterrupt
                ? `Interrupt & pivot ${target}...`
                : `Message ${target}… (Enter to send)`
            }
            className="flex-1 min-h-[44px] max-h-[140px] px-3.5 py-2.5 rounded-xl bg-slate-900 border border-slate-800 focus:border-indigo-500 focus:outline-none text-sm text-slate-100 resize-none leading-snug"
          />
          <button
            type="button"
            disabled={sending || !draft.trim()}
            onClick={() => void submit()}
            className="min-h-[44px] px-4 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white text-sm font-semibold disabled:opacity-40 shrink-0"
          >
            {sending ? '…' : 'Send'}
          </button>
        </div>
      </div>
    </div>
  );
}
