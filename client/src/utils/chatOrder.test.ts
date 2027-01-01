import { describe, expect, it } from 'vitest';
import type { ChatEntry } from '../types';
import { mergeChatEntries, partitionChatEntries } from './chatOrder';

function mk(partial: Partial<ChatEntry> & Pick<ChatEntry, 'seq_id' | 'entry_type'>): ChatEntry {
  return {
    session_id: 'sess_1',
    agent_id: partial.entry_type === 'user_prompt' ? 'user' : 'agy',
    created_at: 1000 + Math.abs(partial.seq_id),
    ...partial,
  };
}

describe('chatOrder', () => {
  it('merges persisted entries strictly by monotonic seq_id regardless of arrival order', () => {
    const existing = [
      mk({ seq_id: 10, entry_type: 'user_prompt', target: '@agy', text: 'first' }),
      mk({ seq_id: 12, entry_type: 'user_prompt', target: '@agy', text: 'second' }),
    ];
    const incoming = [
      mk({ seq_id: 11, entry_type: 'agent_message', text: 'reply to first' }),
    ];
    const merged = mergeChatEntries(existing, incoming);
    expect(merged.map((e) => e.seq_id)).toEqual([10, 11, 12]);
  });

  it('reconciles duplicate user prompt text only against newer seq_ids (> after_seq)', () => {
    const persistedOld = mk({
      seq_id: 10,
      entry_type: 'user_prompt',
      target: '@agy',
      text: 'ok',
    });
    const optimisticSecond = mk({
      seq_id: -1700000000000,
      entry_type: 'user_prompt',
      target: '@agy',
      text: 'ok',
      optimistic: true,
      after_seq: 11,
    });

    // Incoming agent reply at seq 11 must NOT drop optimistic "ok" because only seq 10 matched
    const afterAgent = mergeChatEntries(
      [persistedOld, optimisticSecond],
      [mk({ seq_id: 11, entry_type: 'agent_message', text: 'Done?' })]
    );
    expect(afterAgent.some((e) => e.optimistic)).toBe(true);

    // Once persisted user_prompt arrives at seq 12 (> after_seq 11), optimistic is replaced cleanly
    const afterUser = mergeChatEntries(afterAgent, [
      mk({ seq_id: 12, entry_type: 'user_prompt', target: '@agy', text: 'ok' }),
    ]);
    expect(afterUser.some((e) => e.optimistic)).toBe(false);
    expect(afterUser.map((e) => e.seq_id)).toEqual([10, 11, 12]);
  });

  it('deduplicates gateway staged entries by command_id and reconciles against persisted prompts', () => {
    const staged = mk({
      seq_id: -42,
      entry_type: 'user_prompt',
      target: '@session',
      text: 'wake up',
      optimistic: true,
      command_id: 'gw_abc123',
      delivery_state: 'queued',
      created_at: 2000,
    });
    const stagedDup = { ...staged, delivery_state: 'sending' as const, created_at: 2001 };
    const merged = mergeChatEntries([], [staged, stagedDup]);
    expect(merged.filter((e) => e.command_id === 'gw_abc123')).toHaveLength(1);
    expect(merged[0].delivery_state).toBe('sending');
    const reconciled = mergeChatEntries(merged, [
      mk({ seq_id: 30, entry_type: 'user_prompt', target: '@session', text: 'wake up' }),
    ]);
    expect(reconciled.some((e) => e.optimistic)).toBe(false);
    expect(reconciled.map((e) => e.seq_id)).toEqual([30]);
  });

  it('partitions persisted history ahead of optimistic in-flight user prompts', () => {
    const items: ChatEntry[] = [
      mk({ seq_id: -500, entry_type: 'user_prompt', text: 'new msg', optimistic: true, created_at: 2000 }),
      mk({ seq_id: 20, entry_type: 'agent_message', text: 'older reply', created_at: 1500 }),
      mk({ seq_id: 19, entry_type: 'user_prompt', text: 'older prompt', created_at: 1400 }),
    ];
    const { persisted, optimistic } = partitionChatEntries(items);
    expect(persisted.map((e) => e.seq_id)).toEqual([19, 20]);
    expect(optimistic.map((e) => e.seq_id)).toEqual([-500]);
  });
});
