import type { ApprovalGateRecord, GateDecision } from '../types';

interface Props {
  gates: ApprovalGateRecord[];
  onResolve: (gateId: string, decision: GateDecision) => void;
  onJumpToSession: (sessionId: string) => void;
}

export function AttentionQueue({ gates, onResolve, onJumpToSession }: Props) {
  if (gates.length === 0) return null;

  return (
    <section className="space-y-2">
      <div className="flex items-center justify-between text-xs font-semibold text-amber-300 px-1">
        <span>🔔 Needs Attention ({gates.length})</span>
        <span className="text-slate-400 font-normal">Across all parallel sessions</span>
      </div>
      <div className="space-y-2">
        {gates.map((g) => {
          const cmd = String(g.target.command || (g.target.paths as string[] | undefined)?.join(', ') || g.kind);
          return (
            <div
              key={g.id}
              className="rounded-2xl border border-amber-500/60 bg-amber-950/25 p-3 space-y-2"
            >
              <div className="flex items-center justify-between text-xs">
                <button
                  type="button"
                  onClick={() => onJumpToSession(g.session_id)}
                  className="font-semibold text-amber-200 underline decoration-amber-500/40"
                >
                  {g.session_id} · @{g.agent_id}
                </button>
                <span className="font-mono text-amber-300">{g.risk_level}</span>
              </div>
              <pre className="p-2 rounded-lg bg-slate-950 text-xs font-mono text-slate-100 overflow-x-auto">
                {cmd}
              </pre>
              {g.risk_note && <p className="text-xs text-slate-300">{g.risk_note}</p>}
              <div className="grid grid-cols-3 gap-2">
                <button
                  type="button"
                  onClick={() => onResolve(g.id, 'accept')}
                  className="min-h-[44px] rounded-xl bg-emerald-600 text-white text-xs font-semibold"
                >
                  Approve
                </button>
                <button
                  type="button"
                  onClick={() => onResolve(g.id, 'acceptForSession')}
                  className="min-h-[44px] rounded-xl bg-indigo-600 text-white text-xs font-semibold"
                >
                  Session OK
                </button>
                <button
                  type="button"
                  onClick={() => onResolve(g.id, 'decline')}
                  className="min-h-[44px] rounded-xl bg-slate-900 border border-rose-500/40 text-rose-300 text-xs font-semibold"
                >
                  Deny
                </button>
              </div>
            </div>
          );
        })}
      </div>
    </section>
  );
}
