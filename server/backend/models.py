"""Canonical domain models, A2UI v0.9/v1.0 envelopes, and llama-server Slot 0 GBNF schemas."""

from __future__ import annotations

import time
from typing import Annotated, Any, Literal
from pydantic import BaseModel, Field, model_validator

ProviderType = Annotated[str, Field(min_length=1, max_length=32, pattern=r"^[a-z0-9][a-z0-9_-]*$")]
SessionMode = Literal["repo", "scratch"]
RoutingMode = Literal["hybrid", "lead_agent"]
WorkflowPreset = Literal["manual", "agy_qwen4", "local_qwen4", "implement_review", "parallel_bakeoff"]
SessionState = Literal["PROVISIONING", "ACTIVE", "IDLE", "COMPLETED", "ARCHIVED", "FAILED"]
AgentRunState = Literal[
    "IDLE",
    "QUEUED",
    "RUNNING",
    "WAITING_APPROVAL",
    "WAITING_INPUT",
    "PAUSED",
    "COMPLETED",
    "FAILED",
]
GateDecision = Literal["accept", "acceptForSession", "decline", "cancel"]
GateStatus = Literal["PENDING", "APPROVED", "APPROVED_SESSION", "DENIED", "CANCELLED"]
ScheduleStatus = Literal["PENDING", "FIRED", "CANCELLED", "FAILED"]
LandMode = Literal["gh_pr", "local_merge", "keep_worktree"]


# ---------------------------------------------------------------------------
# API Request & Domain Models
# ---------------------------------------------------------------------------


class AgentSpec(BaseModel):
    id: str = Field(..., min_length=1, max_length=32, pattern=r"^[a-zA-Z0-9_-]+$")
    provider: ProviderType
    role: str = "worker"
    model: str | None = None
    effort: Literal["none", "low", "medium", "high", "xhigh"] | None = None
    worktree_mode: Literal["session_main", "child_slice", "read_only"] = "session_main"
    initial_prompt: str | None = None


class MediaAttachmentInput(BaseModel):
    media_id: str = Field(..., min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,127}$")
    filename: str = Field(default="file.bin", max_length=200)
    size_bytes: int = Field(default=0, ge=0)
    sha256: str = Field(default="", max_length=128)
    mime_type: str | None = Field(default=None, max_length=160)
    bucket: Literal["in", "out", "derived"] = "in"


class MediaAssetRecord(BaseModel):
    id: str
    session_id: str
    direction: Literal["input", "output"] = "input"
    bucket: Literal["in", "out", "derived"] = "in"
    origin: str = "user_upload"
    agent_id: str | None = None
    filename: str
    mime_type: str = "application/octet-stream"
    kind: Literal["image", "video", "audio", "document", "file"] = "file"
    size_bytes: int = 0
    sha256: str = ""
    local_path: str = ""
    caption: str = ""
    meta: dict[str, Any] = Field(default_factory=dict)
    has_thumb: bool = False
    has_poster: bool = False
    has_web_video: bool = False
    created_at: float = Field(default_factory=time.time)

    def to_chat_dict(self) -> dict[str, Any]:
        return {
            "media_id": self.id,
            "session_id": self.session_id,
            "direction": self.direction,
            "bucket": self.bucket,
            "origin": self.origin,
            "agent_id": self.agent_id,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "kind": self.kind,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "caption": self.caption,
            "meta": self.meta,
            "has_thumb": self.has_thumb,
            "has_poster": self.has_poster,
            "has_web_video": self.has_web_video,
            "created_at": self.created_at,
        }


class CreateSessionRequest(BaseModel):
    session_id: str | None = Field(default=None, pattern=r"^sess_[a-zA-Z0-9_-]{4,32}$")
    title: str | None = Field(default=None, max_length=140)
    mode: SessionMode = "repo"
    repo_path: str | None = None
    base_branch: str = "main"
    routing_mode: RoutingMode = "hybrid"
    preset: WorkflowPreset = "manual"
    lead_agent_id: str | None = None
    yolo_mode: bool = False
    prompt: str = Field(default="")
    attachments: list[MediaAttachmentInput] = Field(default_factory=list)
    agents: list[AgentSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def _require_prompt_or_attachments(self) -> "CreateSessionRequest":
        if not self.prompt.strip() and not self.attachments:
            raise ValueError("Either prompt or attachments is required")
        return self


class AddAgentRequest(BaseModel):
    spec: AgentSpec
    prompt: str | None = None


class SteerRequest(BaseModel):
    target: str = "@session"  # '@session' or '@<agent_id>' or '<agent_id>'
    text: str = Field(default="")
    attachments: list[MediaAttachmentInput] = Field(default_factory=list)
    hard_interrupt: bool = False
    selected_chip_id: str | None = None

    @model_validator(mode="after")
    def _require_text_or_attachments(self) -> "SteerRequest":
        if not self.text.strip() and not self.attachments:
            raise ValueError("Either text or attachments is required")
        return self


class ResolveGateRequest(BaseModel):
    decision: GateDecision
    feedback: str | None = None


class LandSessionRequest(BaseModel):
    mode: LandMode = "keep_worktree"
    commit_message: str | None = None
    pr_title: str | None = None
    pr_body: str | None = None
    target_branch: str | None = None


class MergeSliceRequest(BaseModel):
    agent_id: str


class UpdateYoloModeRequest(BaseModel):
    yolo_mode: bool


class KeepAwakeRequest(BaseModel):
    duration_sec: int | None = Field(default=3600, ge=0, le=86400)
    extend: bool = False


class SleepNowRequest(BaseModel):
    force: bool = False


class VramPreserveStatus(BaseModel):
    configured_temp_path: str | None = None
    preserve_allocations: bool = False
    tmpfs_path: str = "/run/nvidia-vram"
    tmpfs_mounted: bool = False
    tmpfs_size_gib: float | None = None
    vram_used_gib: float | None = None
    mem_available_gib: float | None = None
    ram_safe_for_warm_suspend: bool | None = None
    strata_unload_on_sleep: bool = False
    strata_loaded: bool | None = None


class PowerStatusSnapshot(BaseModel):
    auto_sleep_enabled: bool = False
    sleep_inhibited: bool = False
    can_auto_sleep_now: bool = False
    idle_timeout_sec: int = 1800
    idle_seconds: int = 0
    seconds_until_sleep: int | None = None
    keep_awake_until: float | None = None
    last_activity_at: float = 0.0
    last_activity_reason: str = "startup"
    last_wake_at: float | None = None
    next_scheduled_wake_at: float | None = None
    blockers: list[str] = Field(default_factory=list)
    wake_service_url: str | None = None
    wake_service_token: str | None = None
    vram_preserve: VramPreserveStatus = Field(default_factory=VramPreserveStatus)


class CustomAgentSpec(BaseModel):
    """Declarative zero-code ACP agent definition loaded from `[agents.<id>]` in agent-tunnel.toml."""

    display_name: str = ""
    description: str = ""
    command: list[str] = Field(..., min_length=1)
    yolo_args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    local_gpu: bool = False
    requires_llm: bool = False
    accent: str = "sky"


class ProviderDescriptor(BaseModel):
    """Public metadata for a registered agent provider (exposed via GET /api/v1/providers)."""

    id: str
    display_name: str
    description: str = ""
    local_gpu: bool = False
    requires_llm: bool = False
    available: bool = True
    accent: str = "slate"
    builtin: bool = True
    # Local-GPU (opencode) only: default worker identity derived from
    # Settings.llama_model_name (see backend.config.local_agent_id_for_model).
    # The frontend uses these instead of hard-coding qwen4/glimmer, so
    # `agent-tunnel llm use <profile>` + server restart resyncs every label.
    default_agent_id: str | None = None
    default_agent_label: str | None = None
    default_model: str | None = None


class CreateScheduleRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8000)
    delay_seconds: int | None = Field(default=None, ge=1, le=31_536_000)
    run_at: str | None = Field(default=None, max_length=64)
    cron_expr: str | None = Field(default=None, max_length=120)
    label: str = Field(default="", max_length=120)
    repeat_interval_seconds: int | None = Field(default=None, ge=1, le=31_536_000)
    max_runs: int | None = Field(default=None, ge=1, le=1000)


class SessionRecord(BaseModel):
    id: str
    title: str
    mode: SessionMode
    repo_path: str | None = None
    base_branch: str | None = None
    session_branch: str | None = None
    worktree_path: str
    routing_mode: RoutingMode = "hybrid"
    preset: WorkflowPreset = "manual"
    lead_agent_id: str | None = None
    yolo_mode: bool = False
    state: SessionState = "ACTIVE"
    preview_port: int | None = None
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)


class AgentRecord(BaseModel):
    id: str
    session_id: str
    provider: ProviderType
    role: str
    model: str | None = None
    effort: str | None = None
    worktree_mode: str = "session_main"
    worktree_path: str
    branch_name: str | None = None
    state: AgentRunState = "IDLE"
    native_thread_id: str | None = None
    current_activity: str = ""
    tool_count: int = 0
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)


class ApprovalGateRecord(BaseModel):
    id: str
    session_id: str
    agent_id: str
    rpc_req_id: str
    kind: Literal["command", "file_change", "permission", "user_input"]
    target: dict[str, Any]  # 100% deterministic argv / cwd / fileChanges / questions
    risk_level: Literal["LOW", "MEDIUM", "HIGH"] = "MEDIUM"
    risk_note: str | None = None
    status: GateStatus = "PENDING"
    created_at: float = Field(default_factory=time.time)
    resolved_at: float | None = None


class BlackboardItem(BaseModel):
    id: int | None = None
    session_id: str
    sender: str
    item_type: Literal["message", "decision", "artifact", "review_finding"]
    summary: str
    artifact_path: str | None = None
    created_at: float = Field(default_factory=time.time)


class PathLease(BaseModel):
    session_id: str
    glob_pattern: str
    agent_id: str
    created_at: float = Field(default_factory=time.time)


class EventRecord(BaseModel):
    seq_id: int
    session_id: str
    agent_id: str | None = None
    kind: Literal[
        "raw_event",
        "decision_chips",
        "gate_state",
        "board_event",
        "session_state",
        "chat_entry",
        "visualize_updated",
        "a2ui_update",  # legacy read compatibility for pre-existing DB rows
    ]
    raw_payload: dict[str, Any] | None = None
    created_at: float


class ScheduledEventRecord(BaseModel):
    id: str
    session_id: str
    target_agent_id: str
    created_by: str = "agent"
    label: str = ""
    prompt: str
    run_at: float
    cron_expr: str | None = None
    repeat_interval_sec: int | None = None
    max_runs: int | None = None
    run_count: int = 0
    status: ScheduleStatus = "PENDING"
    last_fired_at: float | None = None
    last_error: str | None = None
    created_at: float = Field(default_factory=time.time)
    updated_at: float = Field(default_factory=time.time)


class VisualizationRecord(BaseModel):
    id: int | None = None
    session_id: str
    version: int
    title: str
    mode: Literal["progress", "report"] = "progress"
    author: str = "snapshot"
    summary: str = ""
    commit_sha: str | None = None
    files: list[str] = Field(default_factory=list)
    html: str = ""
    created_at: float = Field(default_factory=time.time)


ProviderQuotaStatus = Literal[
    "ok",
    "low",
    "exhausted",
    "unauthenticated",
    "offline",
    "unavailable",
    "error",
]


class ProviderQuotaBucket(BaseModel):
    id: str
    label: str
    window: str | None = None
    remaining_percent: float | None = None
    used_percent: float | None = None
    unlimited: bool = False
    reset_at: float | None = None
    reset_time: str | None = None
    description: str | None = None
    used_amount: str | None = None
    limit_amount: str | None = None
    unit: str | None = None


class ProviderQuotaGroup(BaseModel):
    id: str
    name: str
    models: list[str] = Field(default_factory=list)
    buckets: list[ProviderQuotaBucket] = Field(default_factory=list)


class ProviderTokenUsage(BaseModel):
    lifetime_tokens: int | None = None
    today_tokens: int | None = None
    last_7d_tokens: int | None = None
    peak_daily_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    sessions: int | None = None


class ProviderQuotaCard(BaseModel):
    provider: str
    display_name: str
    status: ProviderQuotaStatus
    unlimited: bool = False
    plan: str | None = None
    subtitle: str | None = None
    ordinary_usage_allowed: bool | None = None
    reset_credits_available: int | None = None
    context_limit: int | None = None
    active_slots: int | None = None
    total_slots: int | None = None
    groups: list[ProviderQuotaGroup] = Field(default_factory=list)
    token_usage: ProviderTokenUsage | None = None
    error: str | None = None
    fetched_at: float = Field(default_factory=time.time)


class ProviderQuotasSnapshot(BaseModel):
    fetched_at: float = Field(default_factory=time.time)
    cache_ttl_sec: float = 60.0
    cached: bool = False
    providers: list[ProviderQuotaCard] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# llama-server Slot 0 Strict GBNF Schemas (tools=[] security firewall)
# ---------------------------------------------------------------------------


class Slot0SessionTitleSchema(BaseModel):
    title: str = Field(..., min_length=2, max_length=72)


class Slot0GateRiskSchema(BaseModel):
    risk_level: Literal["LOW", "MEDIUM", "HIGH"]
    explanation: str = Field(..., max_length=400)


class Slot0DecisionOption(BaseModel):
    id: str = Field(..., max_length=32)
    label: str = Field(..., max_length=80)
    recommended: bool = False


class Slot0DecisionSchema(BaseModel):
    question_summary: str = Field(..., max_length=180)
    options: list[Slot0DecisionOption] = Field(..., min_length=1, max_length=4)


class Slot0VisualizeSchema(BaseModel):
    title: str = Field(..., max_length=120)
    mode: Literal["progress", "report"] = "progress"
    change_summary: str = Field(..., max_length=200)
    body_html: str = Field(
        ...,
        description=(
            "Self-contained semantic HTML fragment (inside <article>) using clean classes/inline styles "
            "or responsive inline <svg> diagrams to present either live engineering progress or a rich "
            "detailed research report."
        ),
    )
