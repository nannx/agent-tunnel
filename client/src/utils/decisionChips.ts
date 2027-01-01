import type { SurfaceState } from '../a2ui/messageProcessor';
import type { ChatEntry } from '../types';

export interface ActiveDecisionChips {
  agentId: string;
  questionSummary?: string;
  chips: Array<{ id: string; label: string; recommended?: boolean }>;
  toSeq: number;
}

/**
 * Select Slot 0 quick-reply decision chips ONLY if they belong to the latest
 * agent turn after the most recent user prompt (prevents stale chips from
 * sticking above the composer across later turns).
 */
export function selectActiveDecisionChips(
  surface: SurfaceState | undefined,
  entries: ChatEntry[]
): ActiveDecisionChips | null {
  if (!surface?.dataModel?.cards) return null;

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

  const cards = surface.dataModel.cards as Record<string, Record<string, unknown>>;
  let best: ActiveDecisionChips | null = null;

  for (const card of Object.values(cards)) {
    const sem = card.semantic as
      | { chips?: Array<{ id: string; label: string; recommended?: boolean }>; questionSummary?: string }
      | undefined;
    if (!sem?.chips || sem.chips.length === 0) continue;

    const rawRange = card.rawRange as { from_seq?: number; to_seq?: number } | undefined;
    const toSeq = typeof rawRange?.to_seq === 'number' ? rawRange.to_seq : 0;

    // Must be strictly newer than the last user prompt
    if (lastUserSeq > 0 && toSeq <= lastUserSeq) continue;
    // Must belong to the latest agent message (raw_event is appended right after chat_entry)
    if (lastAgentSeq > 0 && toSeq < lastAgentSeq) continue;

    if (!best || toSeq >= best.toSeq) {
      best = {
        agentId: String(card.agentId || 'session'),
        questionSummary: sem.questionSummary,
        chips: sem.chips,
        toSeq,
      };
    }
  }

  return best;
}
