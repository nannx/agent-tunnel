import { describe, expect, it } from 'vitest';
import type { SessionRecord } from '../types';
import { sortSessionsMostRecentFirst } from './sessionOrder';

function mkSession(id: string, updated_at: number, created_at?: number): SessionRecord {
  return {
    id,
    title: id,
    mode: 'scratch',
    preset: 'manual',
    state: 'ACTIVE',
    worktree_path: '',
    routing_mode: 'hybrid',
    updated_at,
    created_at,
  };
}

describe('sortSessionsMostRecentFirst', () => {
  it('orders sessions from most recent updated_at to most stale without mutating input', () => {
    const input = [
      mkSession('sess_oldest', 1700000100),
      mkSession('sess_newest', 1700000900),
      mkSession('sess_mid', 1700000500),
    ];
    const sorted = sortSessionsMostRecentFirst(input);
    expect(sorted.map((s) => s.id)).toEqual(['sess_newest', 'sess_mid', 'sess_oldest']);
    expect(input.map((s) => s.id)).toEqual(['sess_oldest', 'sess_newest', 'sess_mid']);
  });

  it('falls back to created_at when updated_at is zero or missing', () => {
    const input = [
      mkSession('sess_old_created', 0, 1700000100),
      mkSession('sess_recent_created', 0, 1700000800),
      mkSession('sess_updated', 1700000500, 1700000050),
    ];
    const sorted = sortSessionsMostRecentFirst(input);
    expect(sorted.map((s) => s.id)).toEqual([
      'sess_recent_created',
      'sess_updated',
      'sess_old_created',
    ]);
  });
});
