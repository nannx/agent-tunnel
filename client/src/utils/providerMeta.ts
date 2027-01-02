import type { ProviderDescriptor } from '../types';

export const DEFAULT_PROVIDERS: ProviderDescriptor[] = [
  { id: 'agy', display_name: 'Antigravity', local_gpu: false, requires_llm: false, available: true, accent: 'sky', builtin: true },
  { id: 'dsh', display_name: 'DeepSeek Harness', local_gpu: true, requires_llm: true, available: true, accent: 'indigo', builtin: true },
  { id: 'opencode', display_name: 'OpenCode', local_gpu: true, requires_llm: true, available: true, accent: 'violet', builtin: true },
  { id: 'codex', display_name: 'Codex', local_gpu: false, requires_llm: false, available: true, accent: 'emerald', builtin: true },
];

const ACCENT_BADGE: Record<string, string> = {
  sky: 'bg-sky-500/15 text-sky-300 border-sky-500/35',
  emerald: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/35',
  violet: 'bg-violet-500/15 text-violet-300 border-violet-500/35',
  amber: 'bg-amber-500/15 text-amber-300 border-amber-500/35',
  rose: 'bg-rose-500/15 text-rose-300 border-rose-500/35',
  indigo: 'bg-indigo-500/15 text-indigo-300 border-indigo-500/35',
  slate: 'bg-slate-800 text-slate-300 border-slate-700',
};

const ACCENT_PILL: Record<string, string> = {
  sky: 'bg-sky-500/10 text-sky-300 border-sky-500/30',
  emerald: 'bg-emerald-500/10 text-emerald-300 border-emerald-500/30',
  violet: 'bg-violet-500/10 text-violet-300 border-violet-500/30',
  amber: 'bg-amber-500/10 text-amber-300 border-amber-500/30',
  rose: 'bg-rose-500/10 text-rose-300 border-rose-500/30',
  indigo: 'bg-indigo-500/10 text-indigo-300 border-indigo-500/30',
  slate: 'bg-slate-800/80 text-slate-300 border-slate-700',
};

const ACCENT_DOT: Record<string, string> = {
  sky: 'bg-sky-400',
  emerald: 'bg-emerald-400',
  violet: 'bg-violet-400',
  amber: 'bg-amber-400',
  rose: 'bg-rose-400',
  indigo: 'bg-indigo-400',
  slate: 'bg-slate-400',
};

function resolveAccent(provider?: string, providers?: ProviderDescriptor[]): string {
  if (!provider) return 'slate';
  if (provider === 'agy') return 'sky';
  if (provider === 'codex') return 'emerald';
  if (provider === 'dsh') return 'indigo';
  if (provider === 'opencode') return 'violet';
  const match = providers?.find((p) => p.id === provider);
  if (match?.accent && ACCENT_BADGE[match.accent]) return match.accent;
  return 'indigo';
}

export function providerBadgeClass(provider?: string, providers?: ProviderDescriptor[]): string {
  return ACCENT_BADGE[resolveAccent(provider, providers)] || ACCENT_BADGE.slate;
}

export function providerPillClass(provider?: string, providers?: ProviderDescriptor[]): string {
  return ACCENT_PILL[resolveAccent(provider, providers)] || ACCENT_PILL.slate;
}

export function providerAccentDotClass(provider?: string, providers?: ProviderDescriptor[]): string {
  return ACCENT_DOT[resolveAccent(provider, providers)] || ACCENT_DOT.indigo;
}

/** Local-GPU worker identity as advertised by the server (from [llm].model). */
export function localAgentMeta(providers?: ProviderDescriptor[]): {
  id: string;
  label: string;
  model: string;
} {
  const local =
    providers?.find((p) => p.local_gpu && Boolean(p.default_agent_id))
    ?? providers?.find((p) => p.id === 'opencode' || p.id === 'dsh');
  return {
    id: local?.default_agent_id || 'local',
    label: local?.default_agent_label || 'Local',
    model: local?.default_model || '',
  };
}

/** Display name of the active local-GPU harness (e.g. 'DeepSeek Harness' or 'OpenCode'). */
export function localProviderLabel(providers?: ProviderDescriptor[]): string {
  const active =
    providers?.find((p) => p.local_gpu && Boolean(p.default_agent_id))
    ?? providers?.find((p) => p.id === 'opencode' || p.id === 'dsh');
  return active?.display_name || 'OpenCode';
}

export function defaultAgentOption(p: ProviderDescriptor): {
  provider: string;
  label: string;
  baseId: string;
  role: string;
  available: boolean;
} {
  if (p.id === 'agy') return { provider: 'agy', label: '+ agy', baseId: 'agy', role: 'specialist', available: p.available };
  // Local-GPU worker id/label follow the configured llama model, as
  // advertised by the server (Settings.local_agent_id / local_agent_label
  // via ProviderDescriptor.default_agent_*). Fall back to the provider id
  // when a secondary local harness or older server omits them.
  if (p.local_gpu) {
    const baseId = p.default_agent_id || p.id;
    return { provider: p.id, label: `+ ${baseId}`, baseId, role: 'local_worker', available: p.available };
  }
  if (p.id === 'codex') return { provider: 'codex', label: '+ codex', baseId: 'codex', role: 'reviewer', available: p.available };
  return {
    provider: p.id,
    label: `+ ${p.id}`,
    baseId: p.id,
    role: 'specialist',
    available: p.available,
  };
}
