import { useCallback, useEffect, useRef, useState } from 'react';
import { apiUrl } from '../config';
import type {
  ProviderQuotaBucket,
  ProviderQuotaCard,
  ProviderQuotaStatus,
  ProviderQuotasSnapshot,
} from '../types';
import { providerAccentDotClass } from '../utils/providerMeta';
import {
  formatCompactTokens,
  formatLocalResetTimestamp,
  formatRemainingPercent,
  formatResetCountdown,
  getBucketTone,
  summarizeCardHeadline,
  type QuotaTone,
} from '../utils/quotaFormat';

interface Props {
  connected: boolean;
}

const COLLAPSE_STORAGE_KEY = 'agent_tunnel_quota_dashboard_collapsed';
const AUTO_REFRESH_MS = 60_000;

function providerAccentDot(provider: string): string {
  return providerAccentDotClass(provider);
}

function statusBadgeStyle(status: ProviderQuotaStatus, unlimited: boolean): { label: string; cls: string } {
  if (status === 'offline') {
    return { label: 'Offline', cls: 'bg-slate-800 text-slate-400 border-slate-700' };
  }
  if (status === 'unauthenticated') {
    return { label: 'Sign In', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/35' };
  }
  if (status === 'unavailable') {
    return { label: 'Unavailable', cls: 'bg-slate-800 text-slate-400 border-slate-700' };
  }
  if (status === 'error') {
    return { label: 'Error', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/35' };
  }
  if (unlimited) {
    return { label: 'Unlimited', cls: 'bg-violet-500/15 text-violet-200 border-violet-500/35' };
  }
  if (status === 'exhausted') {
    return { label: 'Depleted', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/40' };
  }
  if (status === 'low') {
    return { label: 'Low', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/40' };
  }
  return { label: 'Healthy', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35' };
}

function toneBarClass(tone: QuotaTone): string {
  if (tone === 'emerald') return 'bg-emerald-400';
  if (tone === 'amber') return 'bg-amber-400';
  if (tone === 'rose') return 'bg-rose-500';
  return 'bg-slate-500';
}

function toneTextClass(tone: QuotaTone): string {
  if (tone === 'emerald') return 'text-emerald-300';
  if (tone === 'amber') return 'text-amber-300';
  if (tone === 'rose') return 'text-rose-300';
  return 'text-slate-300';
}

function formatUpdatedAgo(fetchedAt: number | undefined, nowSec: number): string {
  if (!fetchedAt) return '';
  const diff = Math.max(0, Math.floor(nowSec - fetchedAt));
  if (diff < 10) return 'just now';
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  return `${Math.floor(diff / 3600)}h ago`;
}

function BucketRow({ bucket, nowSec }: { bucket: ProviderQuotaBucket; nowSec: number }) {
  const tone = getBucketTone(bucket);
  const pctWidth = bucket.unlimited
    ? 100
    : Math.max(0, Math.min(100, bucket.remaining_percent ?? 0));
  const resetText = formatResetCountdown(bucket.reset_at, nowSec);
  const resetTitle = formatLocalResetTimestamp(bucket.reset_at);
  const spendDetail =
    bucket.used_amount && bucket.limit_amount
      ? `${bucket.used_amount}/${bucket.limit_amount}${bucket.unit ? ` ${bucket.unit}` : ''}`
      : null;

  return (
    <div className="space-y-1">
      <div className="flex items-baseline justify-between gap-2 text-xs">
        <span className="text-slate-300 truncate">{bucket.label}</span>
        <span className={`font-mono font-semibold shrink-0 ${toneTextClass(tone)}`}>
          {bucket.unlimited ? '∞ Unlimited' : `${formatRemainingPercent(bucket)} left`}
        </span>
      </div>
      <div className="h-1.5 w-full rounded-full bg-slate-800/90 overflow-hidden">
        <div
          className={`h-full rounded-full transition-all duration-300 ${
            bucket.unlimited ? 'bg-gradient-to-r from-violet-500 to-emerald-400' : toneBarClass(tone)
          }`}
          style={{ width: `${pctWidth}%` }}
        />
      </div>
      {(resetText || spendDetail || (bucket.unlimited && bucket.description)) && (
        <div className="flex items-center justify-between gap-2 text-[10px] text-slate-500">
          <span className="truncate" title={resetTitle || bucket.description || undefined}>
            {resetText || (bucket.unlimited ? bucket.description : spendDetail)}
          </span>
          {resetText && spendDetail && <span className="font-mono shrink-0">{spendDetail}</span>}
        </div>
      )}
    </div>
  );
}

function ProviderCard({ card, nowSec }: { card: ProviderQuotaCard; nowSec: number }) {
  const badge = statusBadgeStyle(card.status, card.unlimited && card.status === 'ok');
  const badgeLabel =
    card.plan && card.status !== 'offline' && card.status !== 'unauthenticated' && card.status !== 'unavailable'
      ? card.plan
      : badge.label;

  const usage = card.token_usage;
  const footerChips: string[] = [];
  if (card.reset_credits_available && card.reset_credits_available > 0) {
    footerChips.push(`${card.reset_credits_available} free reset`);
  }
  if (usage) {
    if (typeof usage.today_tokens === 'number' && usage.today_tokens > 0) {
      footerChips.push(`${formatCompactTokens(usage.today_tokens)} today`);
    }
    if (typeof usage.last_7d_tokens === 'number' && usage.last_7d_tokens > 0) {
      footerChips.push(`${formatCompactTokens(usage.last_7d_tokens)} 7d`);
    }
    if (typeof usage.lifetime_tokens === 'number' && usage.lifetime_tokens > 0) {
      footerChips.push(
        `${formatCompactTokens(usage.lifetime_tokens)} ${card.provider === 'opencode' || card.provider === 'dsh' ? 'local tok' : 'total'}`
      );
    }
  }

  return (
    <div className="rounded-2xl border border-slate-800 bg-slate-900/80 p-3.5 flex flex-col justify-between gap-3">
      <div className="space-y-3">
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <span className={`w-2 h-2 rounded-full shrink-0 ${providerAccentDot(card.provider)}`} />
              <span className="text-sm font-bold text-slate-100 truncate">{card.display_name}</span>
            </div>
            {card.subtitle && (
              <div className="text-[11px] text-slate-400 truncate mt-0.5">{card.subtitle}</div>
            )}
          </div>
          <span
            className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border shrink-0 ${badge.cls}`}
          >
            {badgeLabel}
          </span>
        </div>

        {card.error && card.groups.length === 0 ? (
          <div className="rounded-xl border border-slate-800/90 bg-slate-950/70 px-3 py-2.5 text-xs text-slate-400 leading-relaxed">
            {card.error}
          </div>
        ) : card.groups.length === 0 ? (
          <div className="rounded-xl border border-slate-800/90 bg-slate-950/70 px-3 py-2.5 text-xs text-slate-400">
            {card.subtitle || 'Active'}
          </div>
        ) : (
          <div className="space-y-3">
            {card.groups.map((group) => (
              <div key={group.id} className="space-y-2">
                <div className="flex items-center justify-between gap-2">
                  <span
                    className="text-[11px] font-semibold uppercase tracking-wide text-slate-400 truncate"
                    title={group.models.length > 0 ? group.models.join(', ') : undefined}
                  >
                    {group.name}
                  </span>
                  {group.models.length > 1 && (
                    <span
                      className="text-[10px] font-mono text-slate-500 shrink-0"
                      title={group.models.join(', ')}
                    >
                      {group.models.length} models
                    </span>
                  )}
                </div>
                <div className="space-y-2">
                  {group.buckets.map((bucket) => (
                    <BucketRow key={bucket.id} bucket={bucket} nowSec={nowSec} />
                  ))}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {footerChips.length > 0 && (
        <div className="pt-2 border-t border-slate-800/80 flex items-center gap-1.5 flex-wrap">
          {footerChips.map((chip) => (
            <span
              key={chip}
              className="px-1.5 py-0.5 rounded bg-slate-950 border border-slate-800 text-[10px] font-mono text-slate-400"
            >
              {chip}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

export function ProviderQuotaDashboard({ connected }: Props) {
  const [snapshot, setSnapshot] = useState<ProviderQuotasSnapshot | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [fetchError, setFetchError] = useState<string | null>(null);
  const [nowSec, setNowSec] = useState(() => Date.now() / 1000);
  const [collapsed, setCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem(COLLAPSE_STORAGE_KEY) === '1';
    } catch {
      return false;
    }
  });
  const wasConnectedRef = useRef(connected);

  const loadQuotas = useCallback(async (forceRefresh = false) => {
    if (forceRefresh) {
      setRefreshing(true);
    }
    try {
      const url = apiUrl(forceRefresh ? '/api/v1/quotas?refresh=true' : '/api/v1/quotas');
      const res = await fetch(url);
      if (!res.ok) {
        setFetchError(`Failed to load quotas (HTTP ${res.status})`);
        return;
      }
      const data = (await res.json()) as ProviderQuotasSnapshot;
      setSnapshot(data);
      setFetchError(null);
      setNowSec(Date.now() / 1000);
    } catch {
      setFetchError('Unable to reach agent-tunnel quota API');
    } finally {
      setLoading(false);
      setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void loadQuotas(false);
    const poll = window.setInterval(() => {
      if (document.visibilityState === 'visible') {
        void loadQuotas(false);
      }
    }, AUTO_REFRESH_MS);
    const tick = window.setInterval(() => {
      setNowSec(Date.now() / 1000);
    }, 30_000);
    return () => {
      window.clearInterval(poll);
      window.clearInterval(tick);
    };
  }, [loadQuotas]);

  useEffect(() => {
    if (connected && !wasConnectedRef.current) {
      void loadQuotas(false);
    }
    wasConnectedRef.current = connected;
  }, [connected, loadQuotas]);

  const toggleCollapsed = () => {
    setCollapsed((prev) => {
      const next = !prev;
      try {
        localStorage.setItem(COLLAPSE_STORAGE_KEY, next ? '1' : '0');
      } catch {
        // ignore storage errors
      }
      return next;
    });
  };

  const providers = snapshot?.providers || [];

  return (
    <section className="space-y-2.5" aria-label="Model Provider Quota Dashboard">
      <div className="flex items-center justify-between gap-2 flex-wrap">
        <div className="flex items-center gap-2 min-w-0">
          <button
            type="button"
            onClick={toggleCollapsed}
            className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wide text-slate-400 hover:text-slate-200"
            aria-expanded={!collapsed}
          >
            <span className="text-[10px]">{collapsed ? '▸' : '▾'}</span>
            <span>Provider Tokens &amp; Quotas</span>
          </button>
          {collapsed && providers.length > 0 && (
            <div className="flex items-center gap-1.5 flex-wrap">
              {providers.map((p) => (
                <span
                  key={p.provider}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-slate-900 border border-slate-800 text-[10px] font-mono text-slate-300"
                >
                  <span className={`w-1.5 h-1.5 rounded-full ${providerAccentDot(p.provider)}`} />
                  {p.display_name}: {summarizeCardHeadline(p)}
                </span>
              ))}
            </div>
          )}
        </div>

        <div className="flex items-center gap-2 text-[11px] text-slate-500">
          {snapshot && (
            <span className="font-mono">
              {refreshing ? 'Refreshing…' : `Updated ${formatUpdatedAgo(snapshot.fetched_at, nowSec)}`}
            </span>
          )}
          <button
            type="button"
            onClick={() => void loadQuotas(true)}
            disabled={refreshing}
            className="min-h-[28px] px-2.5 rounded-lg bg-slate-900 border border-slate-800 hover:border-slate-600 text-slate-300 text-[11px] font-medium disabled:opacity-50"
            title="Refresh live provider quotas"
          >
            {refreshing ? '↻ …' : '↻ Refresh'}
          </button>
        </div>
      </div>

      {!collapsed && (
        <>
          {fetchError && !snapshot && (
            <div className="rounded-2xl border border-rose-500/40 bg-rose-950/20 px-3.5 py-2.5 text-xs text-rose-200 flex items-center justify-between gap-2">
              <span>{fetchError}</span>
              <button
                type="button"
                onClick={() => void loadQuotas(true)}
                className="px-2.5 py-1 rounded-lg bg-rose-900/50 border border-rose-500/40 text-[11px] font-semibold"
              >
                Retry
              </button>
            </div>
          )}

          {loading && !snapshot ? (
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              {[0, 1, 2].map((i) => (
                <div
                  key={i}
                  className="rounded-2xl border border-slate-800 bg-slate-900/60 p-3.5 space-y-3 animate-pulse"
                >
                  <div className="flex items-center justify-between">
                    <div className="h-4 w-24 rounded bg-slate-800" />
                    <div className="h-4 w-14 rounded-full bg-slate-800" />
                  </div>
                  <div className="space-y-2">
                    <div className="h-3 w-full rounded bg-slate-800/80" />
                    <div className="h-1.5 w-full rounded-full bg-slate-800" />
                    <div className="h-3 w-4/5 rounded bg-slate-800/80" />
                    <div className="h-1.5 w-full rounded-full bg-slate-800" />
                  </div>
                </div>
              ))}
            </div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
              {providers.map((card) => (
                <ProviderCard key={card.provider} card={card} nowSec={nowSec} />
              ))}
            </div>
          )}
        </>
      )}
    </section>
  );
}
