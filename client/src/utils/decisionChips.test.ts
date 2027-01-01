import { describe, expect, it } from 'vitest';
import type { SurfaceState } from '../a2ui/messageProcessor';
import type { ChatEntry } from '../types';
import { selectActiveDecisionChips } from './decisionChips';

function makeSurface(cards: Record<string, Record<string, unknown>>): SurfaceState {
  return {
    surfaceId: 'surface_sess_1',
    catalogId: 'agent-tunnel/basic/v1',
    rootId: 'root_feed',
    components: {},
    dataModel: { cards },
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
    const surface = makeSurface({
      msg_1: {
        agentId: 'agy',
        rawRange: { from_seq: 6, to_seq: 11 },
        semantic: {
          questionSummary: 'Pick rollout strategy',
          chips: [
            { id: 'a', label: 'Canary first', recommended: true },
            { id: 'b', label: 'Full deploy', recommended: false },
          ],
        },
      },
    });
    const entries = [makeEntry(5, 'user_prompt'), makeEntry(10, 'agent_message')];
    const active = selectActiveDecisionChips(surface, entries);
    expect(active).not.toBeNull();
    expect(active?.agentId).toBe('agy');
    expect(active?.chips).toHaveLength(2);
    expect(active?.questionSummary).toBe('Pick rollout strategy');
  });

  it('hides stale chips once the user sends a follow-up prompt', () => {
    const surface = makeSurface({
      msg_1: {
        agentId: 'agy',
        rawRange: { from_seq: 6, to_seq: 11 },
        semantic: {
          chips: [{ id: 'a', label: 'Option A', recommended: true }],
        },
      },
    });
    const entries = [
      makeEntry(5, 'user_prompt'),
      makeEntry(10, 'agent_message'),
      makeEntry(15, 'user_prompt'),
    ];
    expect(selectActiveDecisionChips(surface, entries)).toBeNull();
  });

  it('hides stale chips when an optimistic user prompt is pending', () => {
    const surface = makeSurface({
      msg_1: {
        agentId: 'agy',
        rawRange: { from_seq: 6, to_seq: 11 },
        semantic: {
          chips: [{ id: 'a', label: 'Option A', recommended: true }],
        },
      },
    });
    const entries = [
      makeEntry(5, 'user_prompt'),
      makeEntry(10, 'agent_message'),
      makeEntry(999999, 'user_prompt', true),
    ];
    expect(selectActiveDecisionChips(surface, entries)).toBeNull();
  });

  it('hides older turn chips when a newer agent reply has no question', () => {
    const surface = makeSurface({
      msg_old: {
        agentId: 'agy',
        rawRange: { from_seq: 6, to_seq: 11 },
        semantic: {
          chips: [{ id: 'a', label: 'Old choice', recommended: true }],
        },
      },
      msg_new: {
        agentId: 'agy',
        rawRange: { from_seq: 16, to_seq: 21 },
        semantic: { chips: [] },
      },
    });
    const entries = [
      makeEntry(5, 'user_prompt'),
      makeEntry(10, 'agent_message'),
      makeEntry(15, 'user_prompt'),
      makeEntry(20, 'agent_message'),
    ];
    expect(selectActiveDecisionChips(surface, entries)).toBeNull();
  });

  it('selects the newest chip card across multiple turns', () => {
    const surface = makeSurface({
      msg_old: {
        agentId: 'agy',
        rawRange: { from_seq: 6, to_seq: 11 },
        semantic: {
          chips: [{ id: 'old', label: 'Old', recommended: false }],
        },
      },
      msg_new: {
        agentId: 'qwen4',
        rawRange: { from_seq: 16, to_seq: 21 },
        semantic: {
          questionSummary: 'Latest choice',
          chips: [{ id: 'new', label: 'New', recommended: true }],
        },
      },
    });
    const entries = [
      makeEntry(5, 'user_prompt'),
      makeEntry(10, 'agent_message'),
      makeEntry(15, 'user_prompt'),
      makeEntry(20, 'agent_message'),
    ];
    const active = selectActiveDecisionChips(surface, entries);
    expect(active?.agentId).toBe('qwen4');
    expect(active?.chips[0].id).toBe('new');
  });
});
