import type { SessionRecord } from '../types';

function sessionRecencyTs(s: SessionRecord): number {
  const updated =
    typeof s.updated_at === 'number' && Number.isFinite(s.updated_at) ? s.updated_at : 0;
  if (updated > 0) return updated;
  const created =
    typeof s.created_at === 'number' && Number.isFinite(s.created_at) ? s.created_at : 0;
  return created;
}

/** Sort sessions from most recent to most stale (descending updated_at, fallback created_at). */
export function sortSessionsMostRecentFirst(sessions: readonly SessionRecord[]): SessionRecord[] {
  return sessions.slice().sort((a, b) => {
    const diff = sessionRecencyTs(b) - sessionRecencyTs(a);
    if (diff !== 0) return diff;
    const createdDiff = (b.created_at || 0) - (a.created_at || 0);
    if (createdDiff !== 0) return createdDiff;
    return b.id.localeCompare(a.id);
  });
}
