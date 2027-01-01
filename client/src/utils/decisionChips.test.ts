import { describe, expect, it } from 'vitest';
import type { ChatEntry, DecisionChipsState } from '../types';
import { eventToDecisionChips, selectActiveDecisionChips } from './decisionChips';

function makeChips(
  toSeq: number,
  chips: DecisionChipsState['chips'],
  opts?: { agentId?: string; questionSummary?: string }
): DecisionChipsState {
  return {
    agentId: opts?.agentId ?? 'agy',
    questionSummary: opts?.questionSummary,
    chips,
    toSeq,
  };
}

function makeEntry(
  seq_id: number,
  entry_type: ChatEntry['entry_type'],
  optimistic = false
): ChatEntry {
  return {
    seq_id,
    session_id: 'sess_1',
    agent_id: entry_type === 'user_prompt' ? 'user' : 'agy',
    entry_type,
    text: 'sample',
    optimistic,
    created_at: 1700000000 + seq_id,
  };
}

describe('selectActiveDecisionChips', () => {
  it('returns chips for the latest agent reply after the last user prompt', () => {
    const chips = makeChips(
      11,
      [
        { id: 'a', label: 'Canary first', recommended: true },
        { id: 'b', label: 'Full deploy', recommended: false },
      ],
      { questionSummary: 'Pick rollout strategy' }
    );
    const entries = [makeEntry(5, 'user_prompt'), makeEntry(10, 'agent_message')];
    const active = selectActiveDecisionChips(chips, entries);
    expect(active).not.toBeNull();
    expect(active?.agentId).toBe('agy');
    expect(active?.chips).toHaveLength(2);
    expect(active?.questionSummary).toBe('Pick rollout strategy');
  });

  it('hides stale chips once the user sends a follow-up prompt', () => {
    const chips = makeChips(11, [{ id: 'a', label: 'Option A', recommended: true }]);
    const entries = [
      makeEntry(5, 'user_prompt'),
      makeEntry(10, 'agent_message'),
      makeEntry(15, 'user_prompt'),
    ];
    expect(selectActiveDecisionChips(chips, entries)).toBeNull();
  });

  it('hides stale chips when an optimistic user prompt is pending', () => {
    const chips = makeChips(11, [{ id: 'a', label: 'Option A', recommended: true }]);
    const entries = [
      makeEntry(5, 'user_prompt'),
      makeEntry(10, 'agent_message'),
      makeEntry(999999, 'user_prompt', true),
    ];
    expect(selectActiveDecisionChips(chips, entries)).toBeNull();
  });

  it('hides older turn chips when a newer agent reply has no question', () => {
    const chips = makeChips(11, [{ id: 'a', label: 'Old choice', recommended: true }]);
    const entries = [
      makeEntry(5, 'user_prompt'),
      makeEntry(10, 'agent_message'),
      makeEntry(15, 'user_prompt'),
      makeEntry(20, 'agent_message'),
    ];
    expect(selectActiveDecisionChips(chips, entries)).toBeNull();
  });

  it('parses decision_chips EventRecord cleanly', () => {
    const parsed = eventToDecisionChips({
      seq_id: 22,
      session_id: 'sess_1',
      agent_id: 'glimmer',
      kind: 'decision_chips',
      raw_payload: {
        agent_id: 'glimmer',
        question_summary: 'Latest choice',
        chips: [{ id: 'new', label: 'New', recommended: true }],
        to_seq: 21,
      },
      created_at: 1700000022,
    });
    expect(parsed).toEqual({
      agentId: 'glimmer',
      questionSummary: 'Latest choice',
      chips: [{ id: 'new', label: 'New', recommended: true }],
      toSeq: 21,
    });
  });
});
