import type {
  ChatEntry,
  DiffFileEntry,
  EventRecord,
  GatewayStatus,
  LiveAgentStatus,
  MediaAttachment,
  VisualizationMeta,
} from '../types';

export function parseWorkerStateFrame(msg: Record<string, unknown>): GatewayStatus {
  return {
    enabled: typeof msg.enabled === 'boolean' ? msg.enabled : true,
    worker_state: String(msg.worker_state || msg.state || 'online') as GatewayStatus['worker_state'],
    worker_last_seen_at:
      typeof msg.worker_last_seen_at === 'number'
        ? msg.worker_last_seen_at
        : typeof msg.last_seen_at === 'number'
          ? msg.last_seen_at
          : null,
    wake_elapsed_sec: Number(msg.wake_elapsed_sec || 0),
    queued_commands: Number(msg.queued_commands || 0),
    wake_on_app_open: Boolean(msg.wake_on_app_open),
    next_wake_at: typeof msg.next_wake_at === 'number' ? msg.next_wake_at : null,
    total_wakes: typeof msg.total_wakes === 'number' ? msg.total_wakes : undefined,
    last_wake_at: typeof msg.last_wake_at === 'number' ? msg.last_wake_at : null,
  };
}

export function applyAgentStatusFrame(
  prev: LiveAgentStatus | undefined,
  msg: { state?: unknown; activity?: unknown; thought?: unknown }
): LiveAgentStatus {
  const state = String(msg.state || '');
  const activity = String(msg.activity || '');
  const isTerminal = state === 'IDLE' || state === 'COMPLETED' || state === 'FAILED';
  let thought: string | undefined;
  if (isTerminal) {
    thought = undefined;
  } else if (typeof msg.thought === 'string') {
    thought = msg.thought.trim().length > 0 ? msg.thought : undefined;
  } else {
    thought = prev?.thought;
  }
  return { state, activity, thought };
}

export function eventToChatEntry(ev: EventRecord): ChatEntry | null {
  if (ev.kind === 'chat_entry' && ev.raw_payload) {
    const p = ev.raw_payload;
    const et = String(p.entry_type || '');
    if (
      et === 'user_prompt' ||
      et === 'agent_message' ||
      et === 'tool_step' ||
      et === 'diff' ||
      et === 'error' ||
      et === 'media'
    ) {
      const evExtra = ev as unknown as Record<string, unknown>;
      const deliveryState = (p.delivery_state ?? evExtra.delivery_state) as
        | ChatEntry['delivery_state']
        | undefined;
      const commandId =
        typeof p.command_id === 'string'
          ? p.command_id
          : typeof evExtra.command_id === 'string'
            ? evExtra.command_id
            : undefined;
      return {
        seq_id: ev.seq_id,
        session_id: ev.session_id,
        agent_id: String(ev.agent_id || (et === 'user_prompt' ? 'user' : 'agent')),
        entry_type: et,
        text: typeof p.text === 'string' ? p.text : undefined,
        caption: typeof p.caption === 'string' ? p.caption : undefined,
        target: typeof p.target === 'string' ? p.target : undefined,
        is_initial: Boolean(p.is_initial),
        is_scheduled: Boolean(p.is_scheduled),
        schedule_id: typeof p.schedule_id === 'string' ? p.schedule_id : undefined,
        schedule_label: typeof p.schedule_label === 'string' ? p.schedule_label : undefined,
        hard_interrupt: Boolean(p.hard_interrupt),
        provider: typeof p.provider === 'string' ? p.provider : undefined,
        name: typeof p.name === 'string' ? p.name : undefined,
        label: typeof p.label === 'string' ? p.label : undefined,
        preview: typeof p.preview === 'string' ? p.preview : undefined,
        files: Array.isArray(p.files) ? (p.files as DiffFileEntry[]) : undefined,
        attachments: Array.isArray(p.attachments) ? (p.attachments as MediaAttachment[]) : undefined,
        media: Array.isArray(p.media) ? (p.media as MediaAttachment[]) : undefined,
        created_at: ev.created_at,
        optimistic: Boolean(p.optimistic ?? evExtra.optimistic),
        delivery_state: deliveryState,
        command_id: commandId,
      };
    }
  }
  if (ev.kind === 'board_event' && ev.raw_payload && typeof ev.raw_payload.summary === 'string') {
    const summary = String(ev.raw_payload.summary);
    // Avoid duplicating user goal/pivot notes that already appear as user_prompt bubbles
    if (summary.startsWith('Session Goal:') || summary.startsWith('[@session pivot]')) {
      return null;
    }
    return {
      seq_id: ev.seq_id,
      session_id: ev.session_id,
      agent_id: String(ev.raw_payload.sender || ev.agent_id || 'board'),
      entry_type: 'board',
      text: summary,
      created_at: ev.created_at,
    };
  }
  return null;
}

export function stagedFrameToChatEntry(
  msg: Record<string, unknown>,
  nowMs = Date.now()
): { sessionId: string; entry: ChatEntry } | null {
  const cmd = (msg.command && typeof msg.command === 'object'
    ? (msg.command as Record<string, unknown>)
    : {}) as Record<string, unknown>;
  const sid = String(msg.session_id || cmd.session_id || '');
  if (!sid) return null;
  const body = (cmd.body && typeof cmd.body === 'object'
    ? (cmd.body as Record<string, unknown>)
    : {}) as Record<string, unknown>;
  const entry: ChatEntry = {
    seq_id: typeof cmd.id === 'number' ? -cmd.id : -nowMs,
    session_id: sid,
    agent_id: 'user',
    entry_type: 'user_prompt',
    target: typeof body.target === 'string' ? body.target : String(msg.target || '@session'),
    text: typeof body.text === 'string' ? body.text : String(msg.text || ''),
    attachments: Array.isArray(body.attachments) ? (body.attachments as MediaAttachment[]) : undefined,
    hard_interrupt: Boolean(body.hard_interrupt),
    created_at: nowMs / 1000,
    optimistic: true,
    delivery_state: 'queued',
    command_id:
      typeof cmd.idempotency_key === 'string'
        ? cmd.idempotency_key
        : typeof msg.command_id === 'string'
          ? msg.command_id
          : undefined,
  };
  return { sessionId: sid, entry };
}

export function eventToVisualizationMeta(ev: EventRecord): VisualizationMeta | null {
  if (ev.kind !== 'visualize_updated' || !ev.raw_payload) return null;
  const p = ev.raw_payload;
  return {
    session_id: ev.session_id,
    version: Number(p.version || 1),
    title: String(p.title || 'Visualize'),
    mode: p.mode === 'report' ? 'report' : 'progress',
    author: String(p.author || 'snapshot'),
    summary: String(p.summary || ''),
    commit_sha: typeof p.commit_sha === 'string' ? p.commit_sha : null,
    files: Array.isArray(p.files) ? (p.files as string[]) : undefined,
    created_at: Number(p.created_at || ev.created_at),
  };
}
