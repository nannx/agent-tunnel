import { useEffect, useState } from 'react';
import { apiUrl } from '../config';
import type { EventRecord } from '../types';

interface Props {
  sessionId: string;
  range: { from_seq: number; to_seq: number } | null;
  onClose: () => void;
}

export function RawInspectorDrawer({ sessionId, range, onClose }: Props) {
  const [events, setEvents] = useState<EventRecord[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!range) return;
    const prevOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    setLoading(true);
    fetch(apiUrl(`/api/v1/sessions/${sessionId}/raw?from_seq=${range.from_seq}&to_seq=${range.to_seq}`))
      .then((r) => r.json())
      .then((d) => setEvents(d.events || []))
      .finally(() => setLoading(false));
    return () => {
      document.body.style.overflow = prevOverflow;
    };
  }, [sessionId, range]);

  if (!range) return null;

  return (
    <div className="fixed inset-0 z-40 bg-black/70 flex items-end justify-center">
      <div className="w-full max-w-xl max-h-[80vh] rounded-t-3xl bg-slate-950 border-t border-slate-800 flex flex-col">
        <div className="px-4 py-3 border-b border-slate-800 flex items-center justify-between">
          <div>
            <div className="text-sm font-bold text-slate-100">Raw Ground Truth Inspector</div>
            <div className="text-xs font-mono text-slate-400">
              {sessionId} · seq #{range.from_seq}..#{range.to_seq}
            </div>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="min-h-[36px] px-3 rounded-lg bg-slate-900 border border-slate-700 text-xs font-medium"
          >
            Close
          </button>
        </div>
        <div className="p-4 overflow-y-auto space-y-2">
          {loading && <div className="text-xs text-slate-400">Loading raw ledger...</div>}
          {!loading &&
            events.map((ev) => (
              <pre
                key={ev.seq_id}
                className="p-2.5 rounded-xl bg-slate-900 border border-slate-800 text-xs font-mono text-slate-200 whitespace-pre-wrap break-words overflow-x-auto"
              >
                {`#${ev.seq_id} [${ev.kind}] ${ev.agent_id || ''}\n` +
                  JSON.stringify(ev.raw_payload || ev.a2ui_messages, null, 2)}
              </pre>
            ))}
        </div>
      </div>
    </div>
  );
}
