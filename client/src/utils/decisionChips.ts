import type { ChatEntry, DecisionChipsState, EventRecord } from '../types';

export type ActiveDecisionChips = DecisionChipsState;

/**
 * Parse a `decision_chips` event into strongly typed `DecisionChipsState`.
 */
export function eventToDecisionChips(ev: EventRecord): DecisionChipsState | null {
  if (ev.kind !== 'decision_chips' || !ev.raw_payload) return null;
  const p = ev.raw_payload;
  const chips = Array.isArray(p.chips)
    ? (p.chips as Array<{ id?: unknown; label?: unknown; recommended?: unknown }>)
        .filter((c) => c && typeof c.label === 'string' && c.label.trim().length > 0)
        .map((c, idx) => ({
          id: typeof c.id === 'string' && c.id ? c.id : `opt_${idx + 1}`,
          label: String(c.label),
          recommended: Boolean(c.recommended),
        }))
    : [];
  if (chips.length === 0) return null;
  return {
    agentId: String(p.agent_id || ev.agent_id || 'session'),
    questionSummary: typeof p.question_summary === 'string' ? p.question_summary : undefined,
    chips,
    toSeq: typeof p.to_seq === 'number' ? p.to_seq : ev.seq_id,
  };
}

/**
 * Select Slot 0 quick-reply decision chips ONLY if they belong to the latest
 * agent turn after the most recent user prompt (prevents stale chips from
 * sticking above the composer across later turns).
 */
export function selectActiveDecisionChips(
  latestChips: DecisionChipsState | undefined,
  entries: ChatEntry[]
): ActiveDecisionChips | null {
  if (!latestChips || latestChips.chips.length === 0) return null;

  // Hide immediately if user just sent an optimistic prompt awaiting server ack
  if (entries.some((e) => e.optimistic && e.entry_type === 'user_prompt')) {
    return null;
  }

  let lastUserSeq = 0;
  let lastAgentSeq = 0;
  for (const e of entries) {
    if (e.optimistic) continue;
    if (e.entry_type === 'user_prompt' && e.seq_id > lastUserSeq) {
      lastUserSeq = e.seq_id;
    } else if (e.entry_type === 'agent_message' && e.seq_id > lastAgentSeq) {
      lastAgentSeq = e.seq_id;
    }
  }

  // User already replied and no newer agent message has arrived yet
  if (lastAgentSeq > 0 && lastUserSeq > lastAgentSeq) {
    return null;
  }

  // Must be strictly newer than the last user prompt
  if (lastUserSeq > 0 && latestChips.toSeq <= lastUserSeq) return null;
  // Must belong to the latest agent message (raw_event is appended right after chat_entry)
  if (lastAgentSeq > 0 && latestChips.toSeq < lastAgentSeq) return null;

  return latestChips;
}
