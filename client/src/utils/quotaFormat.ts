import type { ProviderQuotaBucket, ProviderQuotaCard } from '../types';

export type QuotaTone = 'emerald' | 'amber' | 'rose' | 'slate';

export function formatCompactTokens(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  const abs = Math.abs(value);
  if (abs >= 1_000_000_000) return `${(value / 1_000_000_000).toFixed(1).replace(/\.0$/, '')}B`;
  if (abs >= 1_000_000) return `${(value / 1_000_000).toFixed(1).replace(/\.0$/, '')}M`;
  if (abs >= 1_000) return `${(value / 1_000).toFixed(1).replace(/\.0$/, '')}K`;
  return String(Math.round(value));
}

export function formatRemainingPercent(bucket: ProviderQuotaBucket): string {
  if (bucket.unlimited) return 'Unlimited';
  if (bucket.remaining_percent === null || bucket.remaining_percent === undefined) return '—';
  const pct = Math.max(0, Math.min(100, bucket.remaining_percent));
  if (pct === 0 || pct === 100 || Math.abs(pct - Math.round(pct)) < 0.05) {
    return `${Math.round(pct)}%`;
  }
  return `${pct.toFixed(1)}%`;
}

export function getBucketTone(bucket: ProviderQuotaBucket): QuotaTone {
  if (bucket.unlimited) return 'emerald';
  if (bucket.remaining_percent === null || bucket.remaining_percent === undefined) return 'slate';
  if (bucket.remaining_percent >= 50) return 'emerald';
  if (bucket.remaining_percent >= 20) return 'amber';
  return 'rose';
}

export function formatResetCountdown(
  resetAt: number | null | undefined,
  nowSec: number = Date.now() / 1000
): string | null {
  if (resetAt === null || resetAt === undefined || !Number.isFinite(resetAt)) return null;
  const delta = Math.floor(resetAt - nowSec);
  if (delta <= 0) return 'Resetting…';
  if (delta < 60) return 'Resets <1m';
  const totalMins = Math.floor(delta / 60);
  const days = Math.floor(totalMins / 1440);
  const hours = Math.floor((totalMins % 1440) / 60);
  const mins = totalMins % 60;
  if (days >= 2) {
    return hours > 0 ? `Resets in ${days}d ${hours}h` : `Resets in ${days}d`;
  }
  if (days === 1) {
    return hours > 0 ? `Resets in 1d ${hours}h` : 'Resets in 1d';
  }
  if (hours > 0) {
    return mins > 0 ? `Resets in ${hours}h ${mins}m` : `Resets in ${hours}h`;
  }
  return `Resets in ${mins}m`;
}

export function formatLocalResetTimestamp(resetAt: number | null | undefined): string | undefined {
  if (resetAt === null || resetAt === undefined || !Number.isFinite(resetAt)) return undefined;
  try {
    return new Date(resetAt * 1000).toLocaleString();
  } catch {
    return undefined;
  }
}

export function summarizeCardHeadline(card: ProviderQuotaCard): string {
  if (card.status === 'offline') return 'Offline';
  if (card.status === 'unauthenticated') return 'Sign in';
  if (card.status === 'unavailable') return 'Not installed';
  if (card.status === 'error') return 'Error';
  if (card.unlimited) return '∞';
  const vals: number[] = [];
  for (const g of card.groups) {
    for (const b of g.buckets) {
      if (!b.unlimited && typeof b.remaining_percent === 'number') {
        vals.push(b.remaining_percent);
      }
    }
  }
  if (vals.length === 0) return card.plan || 'Active';
  const minVal = Math.min(...vals);
  const maxVal = Math.max(...vals);
  const fmt = (v: number) => (Math.abs(v - Math.round(v)) < 0.05 ? `${Math.round(v)}%` : `${v.toFixed(1)}%`);
  if (Math.abs(maxVal - minVal) < 0.5) return `${fmt(minVal)}`;
  return `${fmt(minVal)}–${fmt(maxVal)}`;
}
