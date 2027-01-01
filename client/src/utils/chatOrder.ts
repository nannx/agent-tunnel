import type { ChatEntry } from '../types';

const DELIVERY_RANK: Record<string, number> = { queued: 1, sending: 2, delivered: 3, failed: 4 };

/**
 * Merge persisted chat entries (strictly ordered by server monotonic `seq_id`) with
 * still-in-flight optimistic user prompts.
 *
 * Optimistic prompts are reconciled only against persisted `user_prompt` entries whose
 * `seq_id` is strictly greater than `after_seq` (the highest persisted `seq_id` observed
 * when the user pressed Send), so sending identical short messages ("ok", "yes") twice
 * never drops the second optimistic bubble prematurely.
 */
export function mergeChatEntries(existing: ChatEntry[], incoming: ChatEntry[]): ChatEntry[] {
  const bySeq = new Map<number, ChatEntry>();
  for (const item of existing) {
    if (!item.optimistic) bySeq.set(item.seq_id, item);
  }
  for (const item of incoming) {
    if (!item.optimistic) bySeq.set(item.seq_id, item);
  }

  const persisted = Array.from(bySeq.values()).sort((a, b) => a.seq_id - b.seq_id);
  const persistedPrompts = persisted.filter((e) => e.entry_type === 'user_prompt');

  // Deduplicate optimistic (incl. gateway staged) by command_id, else seq_id.
  const optimisticByKey = new Map<string, ChatEntry>();
  for (const opt of [...existing.filter((e) => e.optimistic), ...incoming.filter((e) => e.optimistic)]) {
    const key = opt.command_id ? `cmd:${opt.command_id}` : `seq:${opt.seq_id}`;
    const prev = optimisticByKey.get(key);
    if (!prev) {
      optimisticByKey.set(key, opt);
    } else {
      const prevRank = DELIVERY_RANK[prev.delivery_state || ''] || 0;
      const nextRank = DELIVERY_RANK[opt.delivery_state || ''] || 0;
      if (nextRank > prevRank || (nextRank === prevRank && opt.created_at >= prev.created_at)) {
        optimisticByKey.set(key, opt);
      }
    }
  }

  const matchedPersistedSeqs = new Set<number>();
  const remainingOptimistic: ChatEntry[] = [];
  const optimisticSorted = Array.from(optimisticByKey.values()).sort(
    (a, b) => a.created_at - b.created_at || b.seq_id - a.seq_id,
  );

  for (const opt of optimisticSorted) {
    const minSeq = typeof opt.after_seq === 'number' ? opt.after_seq : 0;
    const match = persistedPrompts.find(
      (p) =>
        !matchedPersistedSeqs.has(p.seq_id) &&
        p.seq_id > minSeq &&
        (p.target || '') === (opt.target || '') &&
        (p.text || '') === (opt.text || ''),
    );
    if (match) {
      matchedPersistedSeqs.add(match.seq_id);
    } else {
      remainingOptimistic.push(opt);
    }
  }

  return [...persisted, ...remainingOptimistic];
}

/**
 * Partition chat entries into server-persisted history (rendered BEFORE live streaming bubbles)
 * and still-sending optimistic user prompts (rendered AFTER live streaming bubbles so a newly
 * typed message never appears above an agent's currently streaming reply).
 */
export function partitionChatEntries(entries: ChatEntry[]): {
  persisted: ChatEntry[];
  optimistic: ChatEntry[];
} {
  const persisted: ChatEntry[] = [];
  const optimistic: ChatEntry[] = [];
  for (const entry of entries) {
    if (entry.optimistic) {
      optimistic.push(entry);
    } else {
      persisted.push(entry);
    }
  }
  persisted.sort((a, b) => a.seq_id - b.seq_id);
  optimistic.sort((a, b) => a.created_at - b.created_at);
  return { persisted, optimistic };
}
