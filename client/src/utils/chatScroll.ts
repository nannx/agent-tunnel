import type { ChatEntry } from '../types';

export const REPIN_BOTTOM_THRESHOLD_PX = 24;
export const UNPIN_UPWARD_THRESHOLD_PX = 24;
export const UNPIN_DISTANCE_THRESHOLD_PX = 48;
export const SCROLLABLE_EPSILON_PX = 8;

export interface ScrollMetrics {
  scrollTop: number;
  scrollHeight: number;
  clientHeight: number;
}

export interface ScrollFollowState {
  following: boolean;
  jumpingToBottom: boolean;
}

export interface ScrollEventContext {
  metrics: ScrollMetrics;
  prevScrollTop: number;
  state: ScrollFollowState;
}

export interface JumpButtonInput {
  unreadMessages: number;
  pendingGatesCount: number;
  isStreaming: boolean;
  hasWorkingAgents: boolean;
}

export interface JumpButtonDisplay {
  label: string;
  tone: 'amber' | 'indigo' | 'neutral';
  pulse: boolean;
}

const UNREAD_ENTRY_TYPES = new Set<ChatEntry['entry_type']>([
  'agent_message',
  'user_prompt',
  'diff',
  'error',
]);

export function getDistanceFromBottom(metrics: ScrollMetrics): number {
  return Math.max(0, metrics.scrollHeight - metrics.scrollTop - metrics.clientHeight);
}

export function isScrollable(metrics: ScrollMetrics): boolean {
  return metrics.clientHeight > 0 && metrics.scrollHeight > metrics.clientHeight + SCROLLABLE_EPSILON_PX;
}

/**
 * Pure transition for chat auto-follow state on a container scroll event.
 *
 * Guarantees:
 * - Hidden containers (clientHeight === 0, e.g. inactive mobile tab) preserve state untouched.
 * - Non-scrollable histories stay pinned to bottom with no floating button.
 * - Upward user scrolls away from bottom immediately detach auto-follow (and cancel any
 *   in-progress "Jump to bottom" animation).
 * - Returning within REPIN_BOTTOM_THRESHOLD_PX of the bottom naturally re-engages auto-follow.
 * - Bottom rubber-band bounce (distance <= 0) never falsely unpins.
 */
export function evaluateScrollPosition(ctx: ScrollEventContext): ScrollFollowState {
  const { metrics, prevScrollTop, state } = ctx;

  if (metrics.clientHeight <= 0) {
    return state;
  }

  if (!isScrollable(metrics)) {
    return { following: true, jumpingToBottom: false };
  }

  const dist = getDistanceFromBottom(metrics);

  if (state.jumpingToBottom) {
    if (dist <= REPIN_BOTTOM_THRESHOLD_PX) {
      return { following: true, jumpingToBottom: false };
    }
    if (metrics.scrollTop < prevScrollTop - 2) {
      return { following: false, jumpingToBottom: false };
    }
    return { following: false, jumpingToBottom: true };
  }

  if (dist <= REPIN_BOTTOM_THRESHOLD_PX) {
    return { following: true, jumpingToBottom: false };
  }

  if (metrics.scrollTop < prevScrollTop - 1 && dist > UNPIN_UPWARD_THRESHOLD_PX) {
    return { following: false, jumpingToBottom: false };
  }

  if (dist > UNPIN_DISTANCE_THRESHOLD_PX) {
    return { following: false, jumpingToBottom: false };
  }

  return { following: state.following, jumpingToBottom: false };
}

/**
 * Returns true if an explicit upward input gesture (wheel up, touch drag down,
 * PageUp/ArrowUp/Home) should immediately detach auto-follow before the next
 * render/streaming frame can fight the user.
 */
export function shouldDetachOnUpwardIntent(metrics: ScrollMetrics): boolean {
  return isScrollable(metrics);
}

export function getMaxPersistedSeq(entries: ChatEntry[]): number {
  let maxSeq = 0;
  for (const e of entries) {
    if (!e.optimistic && e.seq_id > maxSeq) {
      maxSeq = e.seq_id;
    }
  }
  return maxSeq;
}

export function countUnreadMessages(entries: ChatEntry[], sinceSeq: number): number {
  let count = 0;
  for (const e of entries) {
    if (!e.optimistic && e.seq_id > sinceSeq && UNREAD_ENTRY_TYPES.has(e.entry_type)) {
      count++;
    }
  }
  return count;
}

export function formatJumpToBottom(input: JumpButtonInput): JumpButtonDisplay {
  const { unreadMessages, pendingGatesCount, isStreaming, hasWorkingAgents } = input;

  if (pendingGatesCount > 0) {
    return {
      label:
        unreadMessages > 0
          ? `${unreadMessages} new · Approval needed`
          : 'Approval needed',
      tone: 'amber',
      pulse: true,
    };
  }

  if (unreadMessages > 0) {
    return {
      label: `${unreadMessages} new ${unreadMessages === 1 ? 'message' : 'messages'}`,
      tone: 'indigo',
      pulse: isStreaming,
    };
  }

  if (isStreaming) {
    return {
      label: 'New response streaming',
      tone: 'indigo',
      pulse: true,
    };
  }

  if (hasWorkingAgents) {
    return {
      label: 'Jump to latest',
      tone: 'neutral',
      pulse: true,
    };
  }

  return {
    label: 'Jump to bottom',
    tone: 'neutral',
    pulse: false,
  };
}
