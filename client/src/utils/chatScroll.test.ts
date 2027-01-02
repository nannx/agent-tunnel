import { describe, expect, it } from 'vitest';
import type { ChatEntry } from '../types';
import {
  countUnreadMessages,
  evaluateScrollPosition,
  formatJumpToBottom,
  getDistanceFromBottom,
  getMaxPersistedSeq,
  shouldDetachOnUpwardIntent,
} from './chatScroll';

function mk(partial: Partial<ChatEntry> & Pick<ChatEntry, 'seq_id' | 'entry_type'>): ChatEntry {
  return {
    session_id: 'sess_1',
    agent_id: partial.entry_type === 'user_prompt' ? 'user' : 'agy',
    created_at: 1000 + Math.abs(partial.seq_id),
    ...partial,
  };
}

describe('chatScroll', () => {
  it('detaches auto-follow when user scrolls up away from bottom', () => {
    const next = evaluateScrollPosition({
      metrics: { scrollTop: 3100, scrollHeight: 4000, clientHeight: 800 },
      prevScrollTop: 3200,
      state: { following: true, jumpingToBottom: false },
    });
    expect(next).toEqual({ following: false, jumpingToBottom: false });
  });

  it('stays detached when scrolled up and new content increases scrollHeight', () => {
    // User reading near top (scrollTop=1000), scrollHeight grows from 4000 -> 4500
    const next = evaluateScrollPosition({
      metrics: { scrollTop: 1000, scrollHeight: 4500, clientHeight: 800 },
      prevScrollTop: 1000,
      state: { following: false, jumpingToBottom: false },
    });
    expect(next).toEqual({ following: false, jumpingToBottom: false });
  });

  it('re-engages auto-follow only when user scrolls back near the bottom', () => {
    const mid = evaluateScrollPosition({
      metrics: { scrollTop: 3000, scrollHeight: 4000, clientHeight: 800 },
      prevScrollTop: 2500,
      state: { following: false, jumpingToBottom: false },
    });
    expect(mid.following).toBe(false);

    const nearBottom = evaluateScrollPosition({
      metrics: { scrollTop: 3185, scrollHeight: 4000, clientHeight: 800 },
      prevScrollTop: 3000,
      state: { following: false, jumpingToBottom: false },
    });
    expect(nearBottom).toEqual({ following: true, jumpingToBottom: false });
  });

  it('ignores iOS bottom rubber-band bounce without falsely unpinning', () => {
    // Overshoot past bottom (scrollTop=3230) bouncing back to exact bottom (scrollTop=3200)
    const next = evaluateScrollPosition({
      metrics: { scrollTop: 3200, scrollHeight: 4000, clientHeight: 800 },
      prevScrollTop: 3230,
      state: { following: true, jumpingToBottom: false },
    });
    expect(next).toEqual({ following: true, jumpingToBottom: false });
  });

  it('cancels an in-progress jump-to-bottom animation if user scrolls up', () => {
    const downward = evaluateScrollPosition({
      metrics: { scrollTop: 2400, scrollHeight: 4000, clientHeight: 800 },
      prevScrollTop: 1800,
      state: { following: false, jumpingToBottom: true },
    });
    expect(downward).toEqual({ following: false, jumpingToBottom: true });

    const userInterrupted = evaluateScrollPosition({
      metrics: { scrollTop: 2350, scrollHeight: 4000, clientHeight: 800 },
      prevScrollTop: 2400,
      state: { following: false, jumpingToBottom: true },
    });
    expect(userInterrupted).toEqual({ following: false, jumpingToBottom: false });

    const arrived = evaluateScrollPosition({
      metrics: { scrollTop: 3190, scrollHeight: 4000, clientHeight: 800 },
      prevScrollTop: 2900,
      state: { following: false, jumpingToBottom: true },
    });
    expect(arrived).toEqual({ following: true, jumpingToBottom: false });
  });

  it('preserves state when container is hidden (mobile tab switched away)', () => {
    const preserved = evaluateScrollPosition({
      metrics: { scrollTop: 0, scrollHeight: 0, clientHeight: 0 },
      prevScrollTop: 1200,
      state: { following: false, jumpingToBottom: false },
    });
    expect(preserved).toEqual({ following: false, jumpingToBottom: false });
  });

  it('keeps short non-scrollable chats pinned without detaching on upward wheel', () => {
    const metrics = { scrollTop: 0, scrollHeight: 500, clientHeight: 800 };
    expect(getDistanceFromBottom(metrics)).toBe(0);
    expect(shouldDetachOnUpwardIntent(metrics)).toBe(false);
    expect(
      evaluateScrollPosition({
        metrics,
        prevScrollTop: 0,
        state: { following: false, jumpingToBottom: false },
      })
    ).toEqual({ following: true, jumpingToBottom: false });
  });

  it('counts only meaningful persisted messages after sinceSeq', () => {
    const entries: ChatEntry[] = [
      mk({ seq_id: 10, entry_type: 'agent_message', text: 'old' }),
      mk({ seq_id: 11, entry_type: 'tool_step', label: 'read_file' }),
      mk({ seq_id: 12, entry_type: 'board', text: 'status note' }),
      mk({ seq_id: 13, entry_type: 'agent_message', text: 'new reply' }),
      mk({ seq_id: 14, entry_type: 'diff' }),
      mk({ seq_id: -999, entry_type: 'user_prompt', optimistic: true, text: 'draft' }),
    ];
    expect(getMaxPersistedSeq(entries)).toBe(14);
    expect(countUnreadMessages(entries, 10)).toBe(2);
    expect(countUnreadMessages(entries, 14)).toBe(0);
  });

  it('formats jump-to-bottom button labels cleanly by priority', () => {
    expect(
      formatJumpToBottom({
        unreadMessages: 2,
        pendingGatesCount: 1,
        isStreaming: true,
        hasWorkingAgents: true,
      })
    ).toEqual({ label: '2 new · Approval needed', tone: 'amber', pulse: true });

    expect(
      formatJumpToBottom({
        unreadMessages: 1,
        pendingGatesCount: 0,
        isStreaming: false,
        hasWorkingAgents: false,
      })
    ).toEqual({ label: '1 new message', tone: 'indigo', pulse: false });

    expect(
      formatJumpToBottom({
        unreadMessages: 0,
        pendingGatesCount: 0,
        isStreaming: true,
        hasWorkingAgents: true,
      })
    ).toEqual({ label: 'New response streaming', tone: 'indigo', pulse: true });

    expect(
      formatJumpToBottom({
        unreadMessages: 0,
        pendingGatesCount: 0,
        isStreaming: false,
        hasWorkingAgents: false,
      })
    ).toEqual({ label: 'Jump to bottom', tone: 'neutral', pulse: false });
  });
});
