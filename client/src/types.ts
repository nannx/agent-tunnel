export type WorkerState = 'online' | 'sleeping' | 'waking' | 'degraded';

export interface GatewayStatus {
  enabled: boolean;
  worker_state: WorkerState;
  worker_last_seen_at?: number | null;
  wake_elapsed_sec: number;
  queued_commands: number;
  wake_on_app_open: boolean;
  next_wake_at?: number | null;
  total_wakes?: number;
  last_wake_at?: number | null;
}

export type ProviderType = string;

export interface ProviderDescriptor {
  id: string;
  display_name: string;
  description?: string;
  local_gpu: boolean;
  requires_llm: boolean;
  available: boolean;
  accent?: string;
  builtin?: boolean;
  /** Local-GPU (opencode) only: derived server-side from [llm].model. */
  default_agent_id?: string | null;
  default_agent_label?: string | null;
  default_model?: string | null;
}
export type WorkflowPreset =
  | 'manual'
  | 'agy_qwen4'
  | 'local_qwen4'
  | 'implement_review'
  | 'parallel_bakeoff';
export type GateDecision = 'accept' | 'acceptForSession' | 'decline' | 'cancel';
export type LandMode = 'gh_pr' | 'local_merge' | 'keep_worktree';

export interface LiveAgentStatus {
  state: string;
  activity: string;
  thought?: string;
}

export interface AgentRecord {
  id: string;
  session_id: string;
  provider: ProviderType;
  role: string;
  model?: string | null;
  effort?: string | null;
  worktree_mode: string;
  worktree_path: string;
  branch_name?: string | null;
  state: string;
  current_activity: string;
  tool_count: number;
}

export interface SessionRecord {
  id: string;
  title: string;
  mode: 'repo' | 'scratch';
  repo_path?: string | null;
  base_branch?: string | null;
  session_branch?: string | null;
  worktree_path: string;
  routing_mode: 'hybrid' | 'lead_agent';
  preset: WorkflowPreset;
  lead_agent_id?: string | null;
  yolo_mode?: boolean;
  state: string;
  preview_port?: number | null;
  created_at?: number;
  updated_at: number;
  agents?: AgentRecord[];
  provisional?: boolean;
}

export interface ApprovalGateRecord {
  id: string;
  session_id: string;
  agent_id: string;
  kind: string;
  target: Record<string, unknown>;
  risk_level: 'LOW' | 'MEDIUM' | 'HIGH';
  risk_note?: string | null;
  status: string;
  created_at: number;
}

export interface ScheduledEventRecord {
  id: string;
  session_id: string;
  target_agent_id: string;
  created_by: string;
  label: string;
  prompt: string;
  run_at: number;
  run_at_local?: string;
  cron_expr?: string | null;
  repeat_interval_sec?: number | null;
  max_runs?: number | null;
  run_count: number;
  status: 'PENDING' | 'FIRED' | 'CANCELLED' | 'FAILED';
  last_fired_at?: number | null;
  last_fired_at_local?: string | null;
  last_error?: string | null;
  created_at: number;
  updated_at: number;
}

export interface CreateSchedulePayload {
  label?: string;
  prompt: string;
  cron_expr?: string;
  delay_seconds?: number;
  run_at?: string;
  repeat_interval_seconds?: number;
  max_runs?: number;
}

export interface VisualizationMeta {
  id?: number | null;
  session_id: string;
  version: number;
  title: string;
  mode: 'progress' | 'report';
  author: string;
  summary: string;
  commit_sha?: string | null;
  files?: string[];
  created_at: number;
}

export interface DiffFileEntry {
  path: string;
  status: string;
  insertions: number;
  deletions: number;
  hunk: string;
}

export interface MediaAttachment {
  media_id: string;
  session_id?: string;
  direction?: 'input' | 'output';
  bucket?: 'in' | 'out' | 'derived';
  origin?: string;
  agent_id?: string | null;
  filename: string;
  mime_type?: string;
  kind?: 'image' | 'video' | 'audio' | 'document' | 'file';
  size_bytes?: number;
  sha256?: string;
  caption?: string;
  meta?: Record<string, unknown>;
  has_thumb?: boolean;
  has_poster?: boolean;
  has_web_video?: boolean;
  url?: string;
  embed_url?: string;
  thumb_embed_url?: string;
  download_url?: string;
  thumb_url?: string;
  poster_url?: string;
  local_preview_url?: string;
  created_at?: number;
}

export interface MediaAttachmentInput {
  media_id: string;
  filename: string;
  size_bytes: number;
  sha256: string;
  mime_type?: string;
  bucket?: 'in' | 'out' | 'derived';
}

export interface ChatEntry {
  seq_id: number;
  session_id: string;
  agent_id: string;
  entry_type: 'user_prompt' | 'agent_message' | 'tool_step' | 'diff' | 'error' | 'board' | 'media';
  text?: string;
  caption?: string;
  target?: string;
  is_initial?: boolean;
  is_scheduled?: boolean;
  schedule_id?: string;
  schedule_label?: string;
  hard_interrupt?: boolean;
  provider?: string;
  name?: string;
  label?: string;
  preview?: string;
  files?: DiffFileEntry[];
  attachments?: MediaAttachment[];
  media?: MediaAttachment[];
  created_at: number;
  optimistic?: boolean;
  /** Max persisted seq_id present when this optimistic message was queued, so duplicate texts match cleanly. */
  after_seq?: number;
  delivery_state?: 'queued' | 'sending' | 'delivered' | 'failed';
  command_id?: string;
}

export interface DecisionChipOption {
  id: string;
  label: string;
  recommended?: boolean;
}

export interface DecisionChipsState {
  agentId: string;
  questionSummary?: string;
  chips: DecisionChipOption[];
  toSeq: number;
}

export interface EventRecord {
  seq_id: number;
  session_id: string;
  agent_id?: string | null;
  kind: string;
  raw_payload?: Record<string, unknown> | null;
  created_at: number;
}

export interface LocalGpuSnapshot {
  max_concurrent: number;
  active: Array<{
    session_id: string;
    agent_id: string;
    session_title: string;
    slot_id: number;
    since: number;
  }>;
  queued: Array<{
    position: number;
    session_id: string;
    agent_id: string;
    session_title: string;
  }>;
}

export interface VramPreserveStatus {
  configured_temp_path?: string | null;
  preserve_allocations: boolean;
  tmpfs_path: string;
  tmpfs_mounted: boolean;
  tmpfs_size_gib?: number | null;
  vram_used_gib?: number | null;
  mem_available_gib?: number | null;
  ram_safe_for_warm_suspend?: boolean | null;
  strata_unload_on_sleep?: boolean;
  strata_loaded?: boolean | null;
}

export interface PowerStatusSnapshot {
  auto_sleep_enabled: boolean;
  sleep_inhibited: boolean;
  can_auto_sleep_now: boolean;
  idle_timeout_sec: number;
  idle_seconds: number;
  seconds_until_sleep?: number | null;
  keep_awake_until?: number | null;
  last_activity_at: number;
  last_activity_reason: string;
  last_wake_at?: number | null;
  next_scheduled_wake_at?: number | null;
  blockers: string[];
  wake_service_url?: string | null;
  wake_service_token?: string | null;
  vram_preserve?: VramPreserveStatus;
}

export type DesktopWakeState = 'awake' | 'waking' | 'offline';

export interface FleetSnapshot {
  latest_seq: number;
  sleep_inhibited: boolean;
  power?: PowerStatusSnapshot;
  local_gpu?: LocalGpuSnapshot;
  providers?: ProviderDescriptor[];
  pending_gates: ApprovalGateRecord[];
  pending_schedules?: ScheduledEventRecord[];
  sessions: SessionRecord[];
  gateway?: GatewayStatus;
}

export type ProviderQuotaStatus =
  | 'ok'
  | 'low'
  | 'exhausted'
  | 'unauthenticated'
  | 'offline'
  | 'unavailable'
  | 'error';

export interface ProviderQuotaBucket {
  id: string;
  label: string;
  window?: string | null;
  remaining_percent?: number | null;
  used_percent?: number | null;
  unlimited: boolean;
  reset_at?: number | null;
  reset_time?: string | null;
  description?: string | null;
  used_amount?: string | null;
  limit_amount?: string | null;
  unit?: string | null;
}

export interface ProviderQuotaGroup {
  id: string;
  name: string;
  models: string[];
  buckets: ProviderQuotaBucket[];
}

export interface ProviderTokenUsage {
  lifetime_tokens?: number | null;
  today_tokens?: number | null;
  last_7d_tokens?: number | null;
  peak_daily_tokens?: number | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cache_read_tokens?: number | null;
  sessions?: number | null;
}

export interface ProviderQuotaCard {
  provider: string;
  display_name: string;
  status: ProviderQuotaStatus;
  unlimited: boolean;
  plan?: string | null;
  subtitle?: string | null;
  ordinary_usage_allowed?: boolean | null;
  reset_credits_available?: number | null;
  context_limit?: number | null;
  active_slots?: number | null;
  total_slots?: number | null;
  groups: ProviderQuotaGroup[];
  token_usage?: ProviderTokenUsage | null;
  error?: string | null;
  fetched_at: number;
}

export interface ProviderQuotasSnapshot {
  fetched_at: number;
  cache_ttl_sec: number;
  cached: boolean;
  providers: ProviderQuotaCard[];
}
