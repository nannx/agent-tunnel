import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { KeyboardEvent, TouchEvent, WheelEvent } from 'react';
import type { ChatEntry } from '../../types';
import {
  countUnreadMessages,
  evaluateScrollPosition,
  formatJumpToBottom,
  getDistanceFromBottom,
  getMaxPersistedSeq,
  shouldDetachOnUpwardIntent,
  type ScrollFollowState,
} from '../../utils/chatScroll';

export interface UseChatScrollOptions {
  sessionId: string;
  entries: ChatEntry[];
  streamingCharCount: number;
  isStreaming: boolean;
  activeWorkingCount: number;
  pendingGatesCount: number;
  latestChipsSeq?: number;
}

/**
 * Attention-respecting chat scroll controller:
 * - Follows live updates synchronously ONLY when already pinned at the bottom.
 * - Immediately detaches on upward user scroll/wheel/touch/keyboard input.
 * - Preserves scrolled reading position across mobile tab switches via ResizeObserver.
 * - Exposes a contextual floating "Jump to bottom" button state when detached.
 */
export function useChatScroll({
  sessionId,
  entries,
  streamingCharCount,
  isStreaming,
  activeWorkingCount,
  pendingGatesCount,
  latestChipsSeq,
}: UseChatScrollOptions) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const followStateRef = useRef<ScrollFollowState>({ following: true, jumpingToBottom: false });
  const prevScrollTopRef = useRef<number>(0);
  const savedScrollTopRef = useRef<number | null>(null);
  const wasHiddenRef = useRef<boolean>(false);
  const touchStartYRef = useRef<number | null>(null);
  const jumpFinishTimerRef = useRef<number | null>(null);

  const [showJumpButton, setShowJumpButton] = useState(false);
  const maxPersistedSeq = useMemo(() => getMaxPersistedSeq(entries), [entries]);
  const [seenSeq, setSeenSeq] = useState<number>(maxPersistedSeq);

  const unreadMessages = useMemo(
    () => (showJumpButton ? countUnreadMessages(entries, seenSeq) : 0),
    [entries, seenSeq, showJumpButton]
  );

  const jumpDisplay = useMemo(
    () =>
      formatJumpToBottom({
        unreadMessages,
        pendingGatesCount,
        isStreaming,
        hasWorkingAgents: activeWorkingCount > 0,
      }),
    [unreadMessages, pendingGatesCount, isStreaming, activeWorkingCount]
  );

  const cancelJumpTimer = useCallback(() => {
    if (jumpFinishTimerRef.current !== null) {
      window.clearTimeout(jumpFinishTimerRef.current);
      jumpFinishTimerRef.current = null;
    }
  }, []);

  const scrollToBottomInstant = useCallback(() => {
    const el = scrollRef.current;
    if (!el || el.clientHeight <= 0) return;
    el.scrollTop = el.scrollHeight;
    prevScrollTopRef.current = el.scrollTop;
  }, []);

  const jumpToBottom = useCallback(
    (behavior: ScrollBehavior = 'smooth') => {
      cancelJumpTimer();
      const el = scrollRef.current;
      setShowJumpButton(false);
      setSeenSeq(maxPersistedSeq);
      savedScrollTopRef.current = null;

      if (!el || el.clientHeight <= 0) {
        followStateRef.current = { following: true, jumpingToBottom: false };
        return;
      }

      if (behavior === 'auto' || getDistanceFromBottom(el) <= 48) {
        followStateRef.current = { following: true, jumpingToBottom: false };
        scrollToBottomInstant();
        return;
      }

      followStateRef.current = { following: false, jumpingToBottom: true };
      el.scrollTo({ top: el.scrollHeight, behavior: 'smooth' });
      jumpFinishTimerRef.current = window.setTimeout(() => {
        jumpFinishTimerRef.current = null;
        if (followStateRef.current.jumpingToBottom) {
          followStateRef.current = { following: true, jumpingToBottom: false };
          scrollToBottomInstant();
          setShowJumpButton(false);
        }
      }, 650);
    },
    [cancelJumpTimer, maxPersistedSeq, scrollToBottomInstant]
  );

  const detachOnUpwardIntent = useCallback(() => {
    const el = scrollRef.current;
    if (!el || !shouldDetachOnUpwardIntent(el)) return;
    cancelJumpTimer();
    followStateRef.current = { following: false, jumpingToBottom: false };
  }, [cancelJumpTimer]);

  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el || el.clientHeight <= 0) return;
    const next = evaluateScrollPosition({
      metrics: el,
      prevScrollTop: prevScrollTopRef.current,
      state: followStateRef.current,
    });
    prevScrollTopRef.current = el.scrollTop;
    followStateRef.current = next;

    if (next.following) {
      cancelJumpTimer();
      savedScrollTopRef.current = null;
      setShowJumpButton(false);
      setSeenSeq((prev) => (maxPersistedSeq > prev ? maxPersistedSeq : prev));
    } else if (!next.jumpingToBottom) {
      savedScrollTopRef.current = el.scrollTop;
      setShowJumpButton(true);
    }
  }, [cancelJumpTimer, maxPersistedSeq]);

  const onWheel = useCallback(
    (e: WheelEvent<HTMLDivElement>) => {
      if (e.deltaY < 0) detachOnUpwardIntent();
    },
    [detachOnUpwardIntent]
  );

  const onTouchStart = useCallback((e: TouchEvent<HTMLDivElement>) => {
    touchStartYRef.current = e.touches[0]?.clientY ?? null;
  }, []);

  const onTouchMove = useCallback(
    (e: TouchEvent<HTMLDivElement>) => {
      const y = e.touches[0]?.clientY;
      if (touchStartYRef.current !== null && y !== undefined && y - touchStartYRef.current > 8) {
        detachOnUpwardIntent();
      }
    },
    [detachOnUpwardIntent]
  );

  const onTouchEnd = useCallback(() => {
    touchStartYRef.current = null;
  }, []);

  const onKeyDown = useCallback(
    (e: KeyboardEvent<HTMLDivElement>) => {
      if (e.key === 'ArrowUp' || e.key === 'PageUp' || e.key === 'Home') {
        detachOnUpwardIntent();
      }
    },
    [detachOnUpwardIntent]
  );

  // Reset follow state cleanly when switching sessions
  useLayoutEffect(() => {
    cancelJumpTimer();
    followStateRef.current = { following: true, jumpingToBottom: false };
    savedScrollTopRef.current = null;
    setShowJumpButton(false);
    setSeenSeq(maxPersistedSeq);
    scrollToBottomInstant();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  // Follow live updates ONLY when pinned at the bottom
  useLayoutEffect(() => {
    if (!followStateRef.current.following) return;
    scrollToBottomInstant();
    setSeenSeq((prev) => (maxPersistedSeq > prev ? maxPersistedSeq : prev));
  }, [
    entries.length,
    streamingCharCount,
    activeWorkingCount,
    pendingGatesCount,
    latestChipsSeq,
    maxPersistedSeq,
    scrollToBottomInstant,
  ]);

  // Preserve scroll position across mobile tab visibility changes & viewport resizes
  useEffect(() => {
    const el = scrollRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(() => {
      if (el.clientHeight <= 0) {
        wasHiddenRef.current = true;
        return;
      }
      if (wasHiddenRef.current) {
        wasHiddenRef.current = false;
        if (followStateRef.current.following) {
          scrollToBottomInstant();
        } else if (savedScrollTopRef.current !== null) {
          el.scrollTop = savedScrollTopRef.current;
          prevScrollTopRef.current = el.scrollTop;
        }
        return;
      }
      if (followStateRef.current.following) {
        scrollToBottomInstant();
      }
    });
    ro.observe(el);
    return () => {
      ro.disconnect();
      cancelJumpTimer();
    };
  }, [cancelJumpTimer, scrollToBottomInstant]);

  return {
    scrollRef,
    showJumpButton,
    jumpDisplay,
    jumpToBottom,
    scrollContainerProps: {
      onScroll,
      onWheel,
      onTouchStart,
      onTouchMove,
      onTouchEnd,
      onKeyDown,
    },
  };
}
