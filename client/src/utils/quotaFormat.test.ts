import { describe, expect, it } from 'vitest';
import type { ProviderQuotaCard } from '../types';
import {
  formatCompactTokens,
  formatRemainingPercent,
  formatResetCountdown,
  getBucketTone,
  summarizeCardHeadline,
} from './quotaFormat';

describe('quotaFormat helpers', () => {
  it('formats compact token counts cleanly', () => {
    expect(formatCompactTokens(0)).toBe('0');
    expect(formatCompactTokens(850)).toBe('850');
    expect(formatCompactTokens(72101)).toBe('72.1K');
    expect(formatCompactTokens(948540912)).toBe('948.5M');
    expect(formatCompactTokens(2_000_000_000)).toBe('2B');
    expect(formatCompactTokens(null)).toBe('—');
  });

  it('formats remaining percentage and tone thresholds', () => {
    expect(formatRemainingPercent({ id: 'u', label: 'Local', unlimited: true })).toBe('Unlimited');
    expect(getBucketTone({ id: 'u', label: 'Local', unlimited: true })).toBe('emerald');

    expect(
      formatRemainingPercent({ id: 'a', label: '5h', unlimited: false, remaining_percent: 54.9 })
    ).toBe('54.9%');
    expect(getBucketTone({ id: 'a', label: '5h', unlimited: false, remaining_percent: 54.9 })).toBe(
      'emerald'
    );

    expect(
      formatRemainingPercent({ id: 'b', label: 'Weekly', unlimited: false, remaining_percent: 30 })
    ).toBe('30%');
    expect(getBucketTone({ id: 'b', label: 'Weekly', unlimited: false, remaining_percent: 30 })).toBe(
      'amber'
    );

    expect(
      formatRemainingPercent({ id: 'c', label: 'Weekly', unlimited: false, remaining_percent: 0.1 })
    ).toBe('0.1%');
    expect(getBucketTone({ id: 'c', label: 'Weekly', unlimited: false, remaining_percent: 0.1 })).toBe(
      'rose'
    );
  });

  it('formats relative reset countdowns', () => {
    const now = 1_700_000_000;
    expect(formatResetCountdown(now - 5, now)).toBe('Resetting…');
    expect(formatResetCountdown(now + 45, now)).toBe('Resets <1m');
    expect(formatResetCountdown(now + 45 * 60, now)).toBe('Resets in 45m');
    expect(formatResetCountdown(now + 19 * 3600 + 29 * 60, now)).toBe('Resets in 19h 29m');
    expect(formatResetCountdown(now + 25 * 86400, now)).toBe('Resets in 25d');
    expect(formatResetCountdown(null, now)).toBeNull();
  });

  it('summarizes collapsed provider headline', () => {
    const agyCard: ProviderQuotaCard = {
      provider: 'agy',
      display_name: 'Antigravity',
      status: 'exhausted',
      unlimited: false,
      groups: [
        {
          id: 'g1',
          name: 'Gemini',
          models: [],
          buckets: [
            { id: 'b1', label: 'Weekly', unlimited: false, remaining_percent: 0.1 },
            { id: 'b2', label: '5h', unlimited: false, remaining_percent: 55 },
          ],
        },
        {
          id: 'g2',
          name: 'Claude',
          models: [],
          buckets: [{ id: 'b3', label: 'Weekly', unlimited: false, remaining_percent: 100 }],
        },
      ],
      fetched_at: 1_700_000_000,
    };
    expect(summarizeCardHeadline(agyCard)).toBe('0.1%–100%');

    const localCard: ProviderQuotaCard = {
      provider: 'opencode',
      display_name: 'Local GPU',
      status: 'ok',
      unlimited: true,
      groups: [],
      fetched_at: 1_700_000_000,
    };
    expect(summarizeCardHeadline(localCard)).toBe('∞');
  });
});
