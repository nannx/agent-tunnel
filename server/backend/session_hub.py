"""Multi-session Fleet & Session Hub coordinator bridging drivers, FastMCP, A2UI, and notifications."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable, Awaitable

from backend.config import Settings
from backend.drivers.base import AgentDriver, DriverEvent
from backend.drivers.registry import DriverContext, DriverRegistry
from backend.linux_supervisor import SleepInhibitor, detect_listening_ports
from backend.local_gpu import LocalGpuScheduler
from backend.media import MediaService, PreparedAttachment, format_attachments_manifest
from backend.models import (
    AddAgentRequest,
    AgentRecord,
    AgentSpec,
    ApprovalGateRecord,
    BlackboardItem,
    CreateSessionRequest,
    GateDecision,
    GateStatus,
    LandSessionRequest,
    ScheduledEventRecord,
    SessionRecord,
    SteerRequest,
)
from backend.scheduler import (
    WakeupScheduler,
    resolve_master_agent,
    serialize_schedule,
)
from backend.store import EventStore
from backend.worktrees import WorkspaceManager

logger = logging.getLogger(__name__)

DriverFactory = Callable[[SessionRecord, AgentRecord, str, str], AgentDriver]

def _build_session_mcp_hint(
    local_id: str = "qwen4",
    local_label: str = "Qwen 4",
    local_provider: str = "opencode",
    local_vision: bool = False,
) -> str:
    """Workspace hint, with the local-GPU delegation target derived from the
    configured llama model (``Settings.local_agent_id`` / ``local_agent_label``).
    ``_SESSION_MCP_HINT`` below is the Qwen4-default rendering kept for
    back-compat/tests; live sessions use :meth:`SessionHub._workspace_hint`."""
    vision_note = ", vision-capable for images/screenshots" if local_vision else ""
    delegation_clause = (
        f"Proactively delegate self-contained or parallel local work via `board_invoke_subagent(provider=\"{local_provider}\", agent_id=\"{local_id}\", wait=false|true, timeout_sec=600, prompt=...)` "
        "when handling: (a) interactive coding tasks, multi-file edits, or running test suites and fixing lint/type errors (`wait=true` or `wait=false`), "
        "(b) 100k+ token codebase/log/SQLite forensic scans across many files, "
        "(c) parallel second-opinion code/security reviews of large diffs (`wait=false` while you continue), "
        "(d) privacy-sensitive local file processing"
        + (", or (e) local image/screenshot/UI inspection via vision + headless browser MCP. " if local_vision else ". ")
        + "Use `wait=false` to run parallel work without blocking the user, or `wait=true` when you need the result directly; keep high-level architecture, final synthesis, and Visualize updates in the lead agent.\n"
        if local_provider == "dsh"
        else f"Proactively delegate self-contained local work via `board_invoke_subagent(provider=\"{local_provider}\", agent_id=\"{local_id}\", prompt=...)` "
        "when handling: (a) bulk codebase/log/SQLite scans across many files, "
        "(b) running test suites and fixing mechanical/lint/type errors, "
        "(c) multi-file boilerplate edits or test fixture generation, "
        "(d) privacy-sensitive local file processing, or "
        "(e) parallel second-opinion code/security reviews. Keep high-level architecture, final synthesis, and Visualize updates in the lead agent.\n"
    )
    return (
        "\n\n[agent-tunnel workspace instructions:\n"
        "You have a `session_board` MCP server for this isolated session.\n"
        "1. Maintain `Visualize` as a living HTML state: This session has a dedicated Git-versioned `Visualize` pane "
        "beside `Chat` (or as a tab on mobile). Keep `Chat` concise and conversational, and treat `Visualize` as the "
        "structured source of truth (`mode=\"progress\"` for engineering status/architecture/files/tests, or "
        "`mode=\"report\"` for research/analysis/planning). Update `Visualize` via `board_update_visualize` whenever you "
        "reach a meaningful milestone, complete research/design, or change state—not only when explicitly asked.\n"
        "2. Evolve incrementally: Before updating an existing `Visualize` page, call `board_read_visualize` first so you "
        "preserve valuable prior findings, tables, metrics, and decisions while refining or expanding them.\n"
        "3. Visual & mobile design contract:\n"
        "   - Prefer returning a clean semantic `<article class=\"viz-doc\">...</article>` fragment (the server wraps it "
        "automatically with `./theme.css` and `./agent-tunnel-bridge.js`, guaranteeing crisp mobile layout and native "
        "Light/Dark theme switching).\n"
        "   - Built-in `./theme.css` classes: `.hero`, `.kpi-grid`, `.kpi` (`.label`/`.value`), `.card`, `.callout`, "
        "`.split`, `.table-wrap` (wraps `<table>` for mobile horizontal scroll), `.checklist`, `.pill-row`, `.badge`, "
        "`.badge-ok`, `.badge-warn`, `.badge-danger`, `.action-row`, `.action-btn`, `.mono`, `.muted`.\n"
        "   - If you author a full standalone `<html>` document with custom CSS, link `./theme.css` or define CSS "
        "variables for BOTH dark (`:root`) and light (`:root[data-theme=\"light\"]`) themes, avoid fixed pixel widths "
        "wider than 360px, and wrap wide tables or charts in scrollable containers (`overflow-x: auto`).\n"
        "   - Use responsive inline `<svg viewBox=\"...\">` diagrams/charts when visual structure helps (leave generous "
        "padding inside the viewBox so labels never clip at the right edge); keep all numbers, files, and statuses "
        "strictly grounded in verified work.\n"
        "   - Always include 2–4 concrete next-step buttons at the bottom using "
        "`<button class=\"action-btn\" data-chat-prompt=\"...\">Short label</button>` so the user can steer `Chat` in 1 tap.\n"
        f"4. Local {local_label} delegation (`@{local_id}`, dual RTX 3090, 1M context, fast local inference{vision_note}, zero cloud quota cost): "
        + delegation_clause
        + "5. Scheduled wakeups (master agent): Use `board_schedule_wakeup(prompt=..., delay_seconds=... | run_at=...)` "
        "whenever you want to set a persistent timer (e.g. recheck a stock tomorrow at 9:00 AM) that wakes you up in "
        "this session with a pre-filled prompt—survives daemon restarts and auto-revives your thread. Use "
        "`board_list_schedules` to inspect upcoming timers (and the desktop's current local time) and "
        "`board_cancel_schedule` to cancel one. Never run `sleep` in bash for delayed follow-ups.\n"
        "6. Returning media & files to the user: Whenever you generate images, plots, videos, audio clips, PDFs, or "
        "downloadable artifacts for the user, ALWAYS call `board_publish_media(source_path=..., caption=...)` (which "
        "uploads to the Storage Tier, renders inline in Chat, and returns a permanent `embed_url` like "
        "`/s/<session_id>/media/<media_id>` you can link in Chat or embed in `Visualize` HTML) or save the file into "
        "`$AGENT_TUNNEL_OUTPUT_DIR`. NEVER cite local desktop `file:///` paths in Chat for user-facing outputs—the "
        "user is reading from a remote mobile/web browser and cannot open Desktop `file://` URLs.]"
    )


_SESSION_MCP_HINT = _build_session_mcp_hint()


def derive_fallback_title(prompt: str, max_len: int = 48) -> str:
    """Instant deterministic Pass 1 title derived from the user's prompt while local Slot 0 summarizes."""
    cleaned = " ".join(str(prompt or "").strip().split())
    if not cleaned:
        return "New Session"
    first = re.split(r"(?<=[.!?])\s+", cleaned, maxsplit=1)[0].rstrip(".!?;:,")
    candidate = first if len(first) >= 8 else cleaned
    if len(candidate) > max_len:
        cut = candidate[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
        candidate = (cut or candidate[: max_len - 1]) + "…"
    return candidate[0].upper() + candidate[1:]


_RUN_CODE_TOOL_RE = re.compile(r"\btools\.([a-zA-Z0-9_]+)\s*\(")
_RUN_CODE_URL_RE = re.compile(r"""["'](https?://[^"'\s]{4,300})["']""")
_RUN_CODE_QUERY_RE = re.compile(r"""\b(?:query|q)\s*[:=]\s*["']([^"'\n]{2,120})["']""")
_RUN_CODE_CMD_RE = re.compile(r"""\b(?:command|cmd)\s*[:=]\s*["']([^"'\n]{2,120})["']""")
_RUN_CODE_PATH_RE = re.compile(r"""\b(?:path|file_?path|filePath)\s*[:=]\s*["']([^"'\n]{2,160})["']""")


def _shorten_url_for_label(raw_url: str) -> str:
    """Turn a raw (possibly Jina-proxied) URL into a concise host/path label."""
    u = raw_url.strip()
    for proxy_prefix in ("https://r.jina.ai/", "http://r.jina.ai/"):
        if u.lower().startswith(proxy_prefix):
            u = u[len(proxy_prefix) :]
            break
    u = re.sub(r"^https?://(?:www\.)?", "", u, flags=re.IGNORECASE)
    u = u.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if len(u) > 54:
        parts = u.split("/")
        if len(parts) >= 2:
            tail = parts[-1] or parts[-2]
            cand = f"{parts[0]}/…/{tail}"
            u = cand[:53] + "…" if len(cand) > 54 else cand
        else:
            u = u[:53] + "…"
    return u or raw_url[:48]


def _format_run_code_step(code: str) -> tuple[str, str]:
    """Extract a crisp human-readable action label and clean code preview from `dsh` PTC `run_code`."""
    clean_code = code.strip()
    preview = clean_code[:400] + ("…" if len(clean_code) > 400 else "")
    tool_calls = list(dict.fromkeys(_RUN_CODE_TOOL_RE.findall(clean_code)))

    urls_raw = list(dict.fromkeys(_RUN_CODE_URL_RE.findall(clean_code)))
    short_urls = [_shorten_url_for_label(u) for u in urls_raw]

    if "web_fetch" in tool_calls and short_urls:
        first = short_urls[0]
        extra = f" (+{len(short_urls) - 1} more)" if len(short_urls) > 1 else ""
        return f"Fetch {first}{extra}"[:100], preview

    if any(t in tool_calls for t in ("web_search", "search_web")):
        m_q = _RUN_CODE_QUERY_RE.search(clean_code)
        if m_q:
            return f'Search "{m_q.group(1).strip()[:70]}"'[:100], preview
        return "Web search", preview

    if any("bash" in t or t in ("exec", "shell", "terminal") for t in tool_calls):
        m_cmd = _RUN_CODE_CMD_RE.search(clean_code)
        if m_cmd:
            return f"Bash: {m_cmd.group(1).strip()[:80]}"[:100], preview
        return "Run bash command", preview

    browser_tools = [t for t in tool_calls if "browser" in t or "playwright" in t]
    if browser_tools:
        action = browser_tools[0].split("__")[-1].replace("browser_", "").replace("_", " ")
        if short_urls:
            return f"Browser {action}: {short_urls[0]}"[:100], preview
        return f"Browser: {action}"[:100], preview

    file_tools = [t for t in tool_calls if any(k in t for k in ("read_file", "write_file", "edit_file", "glob", "grep", "document"))]
    if file_tools:
        action = file_tools[0].split("__")[-1].replace("_", " ").capitalize()
        m_p = _RUN_CODE_PATH_RE.search(clean_code)
        if m_p:
            short_p = "/".join(m_p.group(1).strip().split("/")[-2:])
            return f"{action}: {short_p}"[:100], preview
        return f"{action}"[:100], preview

    mcp_tools = [t for t in tool_calls if t.startswith("mcp__")]
    if mcp_tools:
        parts = mcp_tools[0].split("__")
        if len(parts) >= 3:
            return f"MCP {parts[1]}: {parts[2]}"[:100], preview
        return f"MCP: {mcp_tools[0]}"[:100], preview

    if tool_calls:
        listed = ", ".join(tool_calls[:3])
        extra = f" (+{len(tool_calls) - 3})" if len(tool_calls) > 3 else ""
        return f"Code: {listed}{extra}"[:100], preview

    first_line = next((ln.strip() for ln in clean_code.splitlines() if ln.strip()), "")
    if first_line:
        return f"Code: {first_line[:75]}"[:100], preview
    return "run_code", preview


def _format_tool_step(payload: dict[str, Any]) -> tuple[str, str]:
    """Build a crisp human-readable tool label and short args preview for the Chat work trail."""
    name = str(payload.get("name") or "tool")
    upd = payload.get("update") if isinstance(payload.get("update"), dict) else {}
    raw_in = upd.get("rawInput") if isinstance(upd.get("rawInput"), dict) else {}
    args = upd.get("args") if isinstance(upd.get("args"), dict) else raw_in
    title = str(upd.get("title") or name)
    kind = str(upd.get("kind") or "")

    # DeepSeek Harness (dsh) Programmatic Tool Calling wraps tools inside `run_code({code: ...})`
    if (name == "run_code" or title == "run_code") and isinstance(raw_in.get("code"), str) and raw_in["code"].strip():
        return _format_run_code_step(raw_in["code"])

    cmd = raw_in.get("CommandLine") or raw_in.get("command") or payload.get("command")
    path = raw_in.get("Path") or raw_in.get("path") or raw_in.get("filePath")
    locs = upd.get("locations") if isinstance(upd.get("locations"), list) else []
    if not path and locs and isinstance(locs[0], dict):
        path = locs[0].get("path")
    tool_name = args.get("ToolName") if isinstance(args, dict) else None
    server_name = args.get("ServerName") if isinstance(args, dict) else None

    if server_name and tool_name:
        label = f"MCP {server_name}: {tool_name}"
        preview = str(args.get("Arguments") or "")[:320]
    elif cmd:
        label = f"Run: {str(cmd).strip()[:90]}"
        preview = str(cmd)[:320]
    elif kind == "execute":
        label = f"Run: {title[:90]}"
        preview = str(raw_in)[:320] if raw_in else ""
    elif path:
        short_p = str(path).split("/")[-2:]
        verb = kind.capitalize() if kind in ("read", "edit", "write", "delete") else "File"
        label = f"{verb} {'/'.join(short_p)}"
        preview = str(path)[:320]
    else:
        label = title[:100]
        preview = str(raw_in)[:320] if raw_in else ""

    return label, preview


class SessionHub:
    """Orchestrates N isolated sessions × M heterogeneous providers with zero cross-session bleed."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: EventStore,
        workspaces: WorkspaceManager,
        sleep_inhibitor: SleepInhibitor,
        on_driver_event: Callable[[SessionRecord, AgentRecord, DriverEvent], Awaitable[None]],
        on_gate_created: Callable[[SessionRecord, ApprovalGateRecord], Awaitable[None]],
        on_session_created: Callable[[SessionRecord, list[AgentRecord]], Awaitable[None]],
        on_preview_detected: Callable[[SessionRecord, int], Awaitable[None]],
        on_schedule_fired: Callable[[SessionRecord, ScheduledEventRecord], Awaitable[None]] | None = None,
        driver_factory: DriverFactory | None = None,
        driver_registry: DriverRegistry | None = None,
        gpu_scheduler: LocalGpuScheduler | None = None,
        media: MediaService | None = None,
        llama_worker_relay_url: str | None = None,
        llama_worker_relay_token: str | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.workspaces = workspaces
        self.sleep_inhibitor = sleep_inhibitor
        self.on_driver_event = on_driver_event
        self.on_gate_created = on_gate_created
        self.on_session_created = on_session_created
        self.on_preview_detected = on_preview_detected
        self.on_schedule_fired = on_schedule_fired
        self.driver_registry = driver_registry or DriverRegistry(settings)
        self._driver_factory = driver_factory or self._default_driver_factory
        self.media = media
        self._llama_worker_relay_url = llama_worker_relay_url
        self._llama_worker_relay_token = llama_worker_relay_token
        self.gpu_scheduler = gpu_scheduler or LocalGpuScheduler(
            max_concurrent=settings.max_concurrent_local_agents,
            first_worker_slot_id=settings.llama_worker_slot_id,
            on_queued=self._on_gpu_queued,
        )
        if self.gpu_scheduler.on_queued is None:
            self.gpu_scheduler.on_queued = self._on_gpu_queued

        # Isolated map: (session_id, agent_id) -> AgentDriver
        self._drivers: dict[tuple[str, str], AgentDriver] = {}
        self._driver_init_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._queued_dispatch_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._turn_done_events: dict[tuple[str, str], asyncio.Event] = {}
        self._last_messages: dict[tuple[str, str], str] = {}
        self._last_errors: dict[tuple[str, str], str] = {}
        self._port_scanner_task: asyncio.Task[None] | None = None
        self.scheduler = WakeupScheduler(
            store=store,
            on_dispatch=self._handle_scheduled_dispatch,
            on_schedule_fired=self._notify_schedule_fired,
            on_before_emit=self.flush_session_drivers,
        )
        self._shutting_down = False
        self._stream_epoch: str = uuid.uuid4().hex[:8]
        self._delta_seq: int = 0

    def _next_delta_seq(self) -> int:
        self._delta_seq += 1
        return self._delta_seq

    async def _notify_schedule_fired(
        self, session: SessionRecord, schedule: ScheduledEventRecord
    ) -> None:
        if self.on_schedule_fired is not None:
            await self.on_schedule_fired(session, schedule)

    def notify_scheduler(self) -> None:
        self.scheduler.notify()

    def _is_local_gpu(self, provider: str) -> bool:
        return self.driver_registry.is_local_gpu(provider)

    def start_background_monitors(self) -> None:
        if self._port_scanner_task is None or self._port_scanner_task.done():
            self._port_scanner_task = asyncio.create_task(self._port_scan_loop())
        self.scheduler.start()

    def _build_mcp_url(self, session_id: str) -> str:
        return f"http://{self.settings.bind_host}:{self.settings.bind_port}/mcp/sessions/{session_id}"

    def _publish_text_clear(self, session_id: str, agent_id: str) -> None:
        self.store.publish_live_frame(
            {
                "kind": "text_clear",
                "session_id": session_id,
                "agent_id": agent_id,
                "delta_seq": self._next_delta_seq(),
                "stream_epoch": self._stream_epoch,
            }
        )

    def _signal_turn_done(self, session_id: str, agent_id: str) -> None:
        ev = self._turn_done_events.get((session_id, agent_id))
        if ev:
            ev.set()

    def _clear_session_runtime_caches(self, session_id: str) -> None:
        """Evict per-(session_id, agent_id) in-memory coordination dicts when a session ends."""
        for mapping in (
            self._driver_init_locks,
            self._turn_done_events,
            self._last_messages,
            self._last_errors,
        ):
            for key in [k for k in mapping if k[0] == session_id]:
                mapping.pop(key, None)

    async def _teardown_session_runtime(
        self,
        session_id: str,
        *,
        cancel_store_pending: bool = True,
        agent_activity: str | None = None,
    ) -> list[AgentRecord]:
        """Stop all running drivers, GPU leases, queued tasks, and sleep locks for a session."""
        self._cancel_queued_dispatch(session_id, agent_id=None)
        self.gpu_scheduler.release_session(session_id)
        if cancel_store_pending:
            await self.store.cancel_pending_gates(session_id)
            await self.store.cancel_pending_schedules(session_id)
            self.scheduler.notify()

        agents = await self.store.list_agents(session_id)
        for a in agents:
            driver = self._drivers.pop((session_id, a.id), None)
            if driver:
                await driver.stop()
            if agent_activity is not None:
                await self.store.update_agent_state(
                    session_id, a.id, state="COMPLETED", current_activity=agent_activity
                )

        await self.sleep_inhibitor.release(session_id)
        self._clear_session_runtime_caches(session_id)
        return agents

    async def shutdown(self) -> None:
        self._shutting_down = True
        await self.scheduler.shutdown()
        tasks_to_drain = [t for t in self._queued_dispatch_tasks.values() if not t.done()]
        if self._port_scanner_task and not self._port_scanner_task.done():
            tasks_to_drain.append(self._port_scanner_task)
        for task in tasks_to_drain:
            task.cancel()
        self._queued_dispatch_tasks.clear()
        await self.gpu_scheduler.shutdown()
        if tasks_to_drain:
            await asyncio.gather(*tasks_to_drain, return_exceptions=True)
        for driver in list(self._drivers.values()):
            try:
                await driver.stop()
            except Exception:
                logger.exception("Error stopping driver %s/%s", driver.session_id, driver.agent_id)
        self._drivers.clear()
        await self.sleep_inhibitor.shutdown()

    # -----------------------------------------------------------------------
    # Session Lifecycle
    # -----------------------------------------------------------------------

    async def create_session(self, req: CreateSessionRequest) -> tuple[SessionRecord, list[AgentRecord]]:
        if req.session_id:
            existing = await self.store.get_session(req.session_id)
            if existing:
                raise ValueError(f"Session {req.session_id} already exists")
            session_id = req.session_id
        else:
            session_id = f"sess_{uuid.uuid4().hex[:8]}"
        explicit_title = (req.title or "").strip()
        fallback_seed = req.prompt.strip() or (
            f"Shared {req.attachments[0].filename}" if req.attachments else "New Session"
        )
        resolved_title = explicit_title[:140] if explicit_title else derive_fallback_title(fallback_seed)

        if req.mode == "repo":
            if not req.repo_path:
                raise ValueError("repo_path is required when mode='repo'")
            wt_path, branch_name = await self.workspaces.provision_repo_session(
                session_id, Path(req.repo_path), req.base_branch, resolved_title
            )
            repo_path_str: str | None = str(Path(req.repo_path).expanduser().resolve())
            base_branch_str: str | None = req.base_branch
        else:
            wt_path = await self.workspaces.provision_scratch(session_id)
            branch_name = None
            repo_path_str = None
            base_branch_str = None

        specs = list(req.agents)
        if not specs:
            specs = self._default_preset_agents(req.preset)
        elif req.preset == "parallel_bakeoff" and len(specs) >= 2:
            for s in specs:
                s.worktree_mode = "child_slice"

        lead_id = req.lead_agent_id
        if req.routing_mode == "lead_agent" and not lead_id and specs:
            lead_id = specs[0].id

        session = SessionRecord(
            id=session_id,
            title=resolved_title,
            mode=req.mode,
            repo_path=repo_path_str,
            base_branch=base_branch_str,
            session_branch=branch_name,
            worktree_path=str(wt_path),
            routing_mode=req.routing_mode,
            preset=req.preset,
            lead_agent_id=lead_id,
            yolo_mode=bool(req.yolo_mode),
            state="ACTIVE",
        )
        mcp_token = await self.store.create_session(session)

        await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender="user",
                item_type="decision",
                summary=f"Session Goal: {resolved_title} — {req.prompt}",
            )
        )

        created_agents: list[AgentRecord] = []
        for idx, spec in enumerate(specs):
            agent_rec = await self._spawn_agent_internal(session, spec, mcp_token)
            created_agents.append(agent_rec)

        prepared_atts: list[PreparedAttachment] = []
        if req.attachments and self.media is not None:
            prepared_atts = await self.media.ingest_inputs(session_id, req.attachments)

        await self.on_session_created(session, created_agents)
        prompt_payload: dict[str, Any] = {
            "entry_type": "user_prompt",
            "is_initial": True,
            "target": "@session",
            "text": req.prompt,
            "hard_interrupt": False,
        }
        if prepared_atts:
            prompt_payload["attachments"] = [p.asset.to_chat_dict() for p in prepared_atts]
        elif req.attachments:
            prompt_payload["attachments"] = [a.model_dump() for a in req.attachments]
        await self.store.append_event(
            session_id,
            "chat_entry",
            agent_id="user",
            raw_payload=prompt_payload,
        )
        await self.sleep_inhibitor.acquire(session_id)

        # Dispatch initial prompt according to routing mode / preset
        effective_prompt = req.prompt or (
            "Please inspect the attached file(s) and help me with them."
            if prepared_atts
            else req.prompt
        )
        if prepared_atts and self.media is not None:
            effective_prompt = effective_prompt + format_attachments_manifest(
                prepared_atts, output_dir=self.media.session_outbox_dir(session_id)
            )
        await self._dispatch_initial_prompts(
            session, created_agents, specs, effective_prompt, attachments=prepared_atts
        )
        return session, created_agents

    async def add_agent(self, session_id: str, req: AddAgentRequest) -> AgentRecord:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        mcp_token = await self.store.ensure_session_mcp_token(session_id)

        agent = await self._spawn_agent_internal(session, req.spec, mcp_token)
        await self.store.append_event(
            session_id,
            "session_state",
            agent_id=agent.id,
            raw_payload={"event": "agent_added", "agent": agent.model_dump()},
        )
        if req.prompt:
            await self.sleep_inhibitor.acquire(session_id)
            await self._dispatch_turn(
                session, agent, req.prompt + self._workspace_hint(session), is_steer=False, hard_interrupt=False
            )
        return agent

    async def flush_session_drivers(self, session_id: str) -> None:
        """Flush any buffered streaming text on active drivers in `session_id` before a new timeline boundary."""
        for (sid, _aid), drv in list(self._drivers.items()):
            if sid != session_id:
                continue
            try:
                await drv.flush_message_buffer()
            except Exception:
                logger.exception("Failed flushing message buffer for %s/%s", sid, _aid)

    async def steer_session(self, session_id: str, req: SteerRequest) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")

        target = req.target.strip()
        agents = await self.store.list_agents(session_id)
        dispatched: list[str] = []

        if target in ("@session", "session", "@all"):
            await self.store.add_blackboard_item(
                BlackboardItem(
                    session_id=session_id,
                    sender="user",
                    item_type="decision",
                    summary=f"[@session pivot] {req.text}",
                )
            )
            if session.routing_mode == "lead_agent" and session.lead_agent_id:
                targets = [a for a in agents if a.id == session.lead_agent_id]
            else:
                targets = agents
        else:
            clean_id = target.lstrip("@")
            targets = [a for a in agents if a.id == clean_id]
            if not targets:
                raise KeyError(f"Agent '{clean_id}' not found in session '{session_id}'")

        # Commit any already-streamed assistant text BEFORE recording the new user message
        # so the user's message can never receive a lower seq_id than the agent's prior reply.
        await self.flush_session_drivers(session_id)

        prepared_atts: list[PreparedAttachment] = []
        if req.attachments and self.media is not None:
            prepared_atts = await self.media.ingest_inputs(session_id, req.attachments)

        steer_payload: dict[str, Any] = {
            "entry_type": "user_prompt",
            "is_initial": False,
            "target": target,
            "text": req.text,
            "hard_interrupt": req.hard_interrupt,
        }
        if prepared_atts:
            steer_payload["attachments"] = [p.asset.to_chat_dict() for p in prepared_atts]
        elif req.attachments:
            steer_payload["attachments"] = [a.model_dump() for a in req.attachments]

        await self.store.append_event(
            session_id,
            "chat_entry",
            agent_id="user",
            raw_payload=steer_payload,
        )

        effective_text = req.text or (
            "Please inspect the attached file(s)." if prepared_atts else req.text
        )
        if prepared_atts and self.media is not None:
            effective_text = effective_text + format_attachments_manifest(
                prepared_atts, output_dir=self.media.session_outbox_dir(session_id)
            )

        await self.sleep_inhibitor.acquire(session_id)
        errors: list[str] = []
        for a in targets:
            try:
                driver, was_revived = await self._ensure_driver_running(session, a)
                if not driver:
                    continue
                self._prepare_turn_waiter(session_id, a.id)
                turn_text = (
                    await self._build_resume_prompt(session, effective_text)
                    if was_revived
                    else effective_text
                )
                await self._dispatch_turn(
                    session,
                    a,
                    turn_text,
                    is_steer=not was_revived,
                    hard_interrupt=req.hard_interrupt,
                    attachments=prepared_atts,
                )
                dispatched.append(a.id)
            except Exception as exc:
                logger.exception("Failed dispatching steer to %s/%s", session_id, a.id)
                errors.append(str(exc))

        if not dispatched:
            await self._check_release_sleep_lock(session_id)
            if errors:
                raise RuntimeError("; ".join(errors))

        return {
            "session_id": session_id,
            "dispatched_to": dispatched,
            "hard_interrupt": req.hard_interrupt,
            "local_gpu": self.gpu_scheduler.snapshot(),
        }

    async def _ensure_driver_running(
        self, session: SessionRecord, agent: AgentRecord
    ) -> tuple[AgentDriver | None, bool]:
        """Auto-revive a crashed or post-restart agent subprocess in the exact same workspace (race-safe)."""
        key = (session.id, agent.id)
        lock = self._driver_init_locks.setdefault(key, asyncio.Lock())
        async with lock:
            drv = self._drivers.get(key)
            proc = getattr(drv, "proc", None) if drv is not None else None
            proc_dead = proc is not None and proc.returncode is not None
            latest_agent = await self.store.get_agent(session.id, agent.id) or agent
            needs_revive = drv is None or proc_dead or latest_agent.state == "FAILED"
            if not needs_revive:
                return drv, False

            if drv is not None:
                try:
                    await drv.stop()
                except Exception:
                    pass
                self._drivers.pop(key, None)

            wt = Path(agent.worktree_path)
            if session.mode == "scratch":
                wt.mkdir(parents=True, exist_ok=True)
            elif not wt.exists():
                logger.warning("Cannot revive agent %s/%s: worktree missing at %s", session.id, agent.id, wt)
                return None, False

            mcp_token = await self.store.ensure_session_mcp_token(session.id)
            mcp_url = self._build_mcp_url(session.id)
            await self.store.cancel_pending_gates(session.id, agent_id=agent.id)
            new_drv = self._driver_factory(session, agent, mcp_url, mcp_token)
            try:
                await new_drv.start()
            except Exception as exc:
                try:
                    await new_drv.stop()
                except Exception:
                    pass
                self._drivers.pop(key, None)
                err_text = str(exc)
                await self.store.update_agent_state(
                    session.id, agent.id, state="FAILED", current_activity=err_text[:300]
                )
                await self.store.append_event(
                    session.id,
                    "chat_entry",
                    agent_id=agent.id,
                    raw_payload={
                        "entry_type": "error",
                        "text": f"Failed to start @{agent.id}: {err_text}",
                        "provider": agent.provider,
                    },
                )
                refreshed = await self.store.get_agent(session.id, agent.id) or agent
                await self.on_driver_event(
                    session,
                    refreshed,
                    DriverEvent("error", session.id, agent.id, {"error": err_text}),
                )
                raise RuntimeError(f"Failed to start @{agent.id} ({agent.provider}): {err_text}") from exc
            self._drivers[key] = new_drv
            await self.store.update_agent_state(
                session.id, agent.id, state="IDLE", current_activity="Resumed session"
            )
            return new_drv, True

    async def _build_resume_prompt(self, session: SessionRecord, latest_user_msg: str) -> str:
        """Give a revived agent concise continuity of the LATEST Chat messages so it picks up seamlessly."""
        events = await self.store.get_recent_chat_entries(session.id, limit=80)
        lines: list[str] = []
        for ev in events:
            if ev.kind == "chat_entry" and ev.raw_payload:
                et = ev.raw_payload.get("entry_type")
                if et == "user_prompt":
                    txt = str(ev.raw_payload.get("text") or "").strip()
                    if txt and txt != latest_user_msg:
                        lines.append(f"User: {txt[:600]}")
                elif et == "agent_message":
                    txt = str(ev.raw_payload.get("text") or "").strip()
                    if txt:
                        lines.append(f"@{ev.agent_id}: {txt[:700]}")
        recap = "\n".join(lines[-8:])
        header = (
            f"[Session '{session.title}' resumed after restart/recovery. Recent conversation recap:]\n"
            f"{recap}\n\n"
            f"[Latest user message to respond to now:]\n"
            if recap
            else ""
        )
        return f"{header}{latest_user_msg}{self._workspace_hint(session)}"

    async def _on_gpu_queued(
        self, session_id: str, agent_id: str, position: int, holder_label: str
    ) -> None:
        session = await self.store.get_session(session_id)
        agent = await self.store.get_agent(session_id, agent_id)
        if not session or not agent:
            return
        suffix = f" behind {holder_label}" if holder_label else ""
        activity = f"Queued for local GPU (#{position}{suffix})"
        await self.store.update_agent_state(
            session_id, agent_id, state="QUEUED", current_activity=activity
        )
        refreshed = await self.store.get_agent(session_id, agent_id) or agent
        await self.on_driver_event(
            session,
            refreshed,
            DriverEvent("state_change", session_id, agent_id, {"state": "QUEUED", "activity": activity}),
        )
        await self.store.append_event(
            session_id,
            "session_state",
            agent_id=agent_id,
            raw_payload={"event": "gpu_queued", "position": position, "local_gpu": self.gpu_scheduler.snapshot()},
        )

    def _cancel_queued_dispatch(self, session_id: str, agent_id: str | None = None) -> None:
        self.gpu_scheduler.cancel_queued(session_id, agent_id=agent_id)
        for (sid, aid), task in list(self._queued_dispatch_tasks.items()):
            if sid == session_id and (agent_id is None or aid == agent_id):
                if not task.done():
                    task.cancel()
                self._queued_dispatch_tasks.pop((sid, aid), None)

    async def _dispatch_turn(
        self,
        session: SessionRecord,
        agent: AgentRecord,
        text: str,
        *,
        is_steer: bool = False,
        hard_interrupt: bool = False,
        attachments: list[PreparedAttachment] | None = None,
    ) -> None:
        key = (session.id, agent.id)
        driver = self._drivers.get(key)
        if not driver:
            return

        async def _invoke(drv: AgentDriver) -> None:
            if is_steer:
                if attachments:
                    await drv.steer_turn(text, hard_interrupt=hard_interrupt, attachments=attachments)
                else:
                    await drv.steer_turn(text, hard_interrupt=hard_interrupt)
            else:
                if attachments:
                    await drv.send_turn(text, attachments=attachments)
                else:
                    await drv.send_turn(text)

        if not self._is_local_gpu(agent.provider):
            await _invoke(driver)
            return

        # Local GPU provider (opencode/dsh): enforce max_concurrent_local_agents cleanly.
        # If this agent is already waiting in the queue and gets re-steered, replace the queued task.
        prev_task = self._queued_dispatch_tasks.pop(key, None)
        if prev_task and not prev_task.done():
            prev_task.cancel()
            self.gpu_scheduler.cancel_queued(session.id, agent.id)

        # Synchronously enqueue or acquire the local GPU lease
        fut, pos, holder = self.gpu_scheduler.enqueue(
            session.id, agent.id, session_title=session.title
        )
        if pos == 0:
            # GPU immediately granted (either already owned or free slot acquired)
            try:
                await _invoke(driver)
            except Exception:
                self.gpu_scheduler.release(session.id, agent.id)
                raise
            return

        # GPU is busy: deterministically persist QUEUED state & A2UI badge BEFORE returning
        await self._on_gpu_queued(session.id, agent.id, pos, holder)

        async def _queued_worker() -> None:
            try:
                await self.gpu_scheduler.await_waiter(session.id, agent.id, fut)
                live_driver = self._drivers.get(key)
                if not live_driver:
                    self.gpu_scheduler.release(session.id, agent.id)
                    return
                await self.sleep_inhibitor.acquire(session.id)
                await _invoke(live_driver)
            except asyncio.CancelledError:
                if not self._shutting_down:
                    try:
                        cur = await self.store.get_agent(session.id, agent.id)
                        if cur and cur.state == "QUEUED":
                            await self.store.update_agent_state(
                                session.id,
                                agent.id,
                                state="PAUSED",
                                current_activity="Cancelled from GPU queue",
                            )
                            refreshed = await self.store.get_agent(session.id, agent.id) or cur
                            await self.on_driver_event(
                                session,
                                refreshed,
                                DriverEvent(
                                    "state_change",
                                    session.id,
                                    agent.id,
                                    {"state": "PAUSED", "activity": "Cancelled from GPU queue"},
                                ),
                            )
                    except Exception:
                        pass
                self._last_errors[key] = "Cancelled while queued for local GPU"
                ev = self._turn_done_events.get(key)
                if ev:
                    ev.set()
                return
            except Exception as exc:
                self.gpu_scheduler.release(session.id, agent.id)
                self._last_errors[key] = str(exc)
                ev = self._turn_done_events.get(key)
                if ev:
                    ev.set()
            finally:
                if self._queued_dispatch_tasks.get(key) is asyncio.current_task():
                    self._queued_dispatch_tasks.pop(key, None)

        task = asyncio.create_task(_queued_worker())
        self._queued_dispatch_tasks[key] = task

    def _prepare_turn_waiter(self, session_id: str, agent_id: str) -> asyncio.Event:
        key = (session_id, agent_id)
        ev = self._turn_done_events.get(key)
        if ev is None:
            ev = asyncio.Event()
            self._turn_done_events[key] = ev
        ev.clear()
        self._last_messages.pop(key, None)
        self._last_errors.pop(key, None)
        return ev

    async def _await_turn_result(
        self,
        session_id: str,
        agent_id: str,
        done_ev: asyncio.Event,
        timeout_sec: float,
        *,
        provider: str | None = None,
        fallback_state: str = "UNKNOWN",
    ) -> dict[str, Any]:
        timed_out = False
        try:
            await asyncio.wait_for(done_ev.wait(), timeout=timeout_sec)
        except asyncio.TimeoutError:
            timed_out = True
        key = (session_id, agent_id)
        refreshed = await self.store.get_agent(session_id, agent_id)
        err = self._last_errors.get(key)
        res: dict[str, Any] = {
            "ok": (not timed_out) and (err is None),
            "session_id": session_id,
            "agent_id": agent_id,
            "state": refreshed.state if refreshed else fallback_state,
            "timed_out": timed_out,
            "response": self._last_messages.get(key, ""),
            "error": err,
        }
        if provider is not None:
            res["provider"] = provider
        return res

    async def invoke_subagent(
        self,
        session_id: str,
        *,
        caller: str | None = None,
        provider: str | None = None,
        prompt: str,
        agent_id: str | None = None,
        role: str = "subagent",
        worktree_mode: str = "session_main",
        wait: bool = True,
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        """Spawn or reuse a peer subagent inside the same isolated session and delegate a turn."""
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")

        provider = (provider or self.settings.effective_local_provider).strip()
        default_id = (
            self.settings.local_agent_id
            if self._is_local_gpu(provider)
            else f"{provider}_{uuid.uuid4().hex[:4]}"
        )
        raw_id = (agent_id or default_id).lstrip("@")
        clean_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id)[:32] or f"{provider}_sub"
        clean_caller = (caller or "").lstrip("@").strip()

        if clean_caller and clean_caller == clean_id:
            raise ValueError(f"Agent @{clean_id} cannot invoke itself as a subagent")

        # Prevent re-entrant deadlock if a local GPU agent synchronously invokes another local GPU subagent:
        # temporarily yield the parent's GPU lease while blocked on the MCP tool call, then re-acquire on return.
        yielded_caller_lease = False
        if (
            wait
            and clean_caller
            and self._is_local_gpu(provider)
            and self.gpu_scheduler.holds_lease(session_id, clean_caller)
        ):
            yielded_caller_lease = self.gpu_scheduler.release(session_id, clean_caller)

        try:
            existing_agents = await self.store.list_agents(session_id)
            existing = next((a for a in existing_agents if a.id == clean_id), None)

            if existing and (session_id, clean_id) in self._drivers:
                done_ev = self._prepare_turn_waiter(session_id, clean_id)
                await self.sleep_inhibitor.acquire(session_id)
                await self._dispatch_turn(session, existing, prompt, is_steer=True, hard_interrupt=False)
                agent = existing
            else:
                if len(existing_agents) >= 8:
                    raise ValueError("Maximum 8 agents per session reached")
                spec = AgentSpec(
                    id=clean_id,
                    provider=provider,  # type: ignore[arg-type]
                    role=role,
                    worktree_mode=worktree_mode,  # type: ignore[arg-type]
                )
                agent = await self.add_agent(session_id, AddAgentRequest(spec=spec, prompt=None))
                done_ev = self._prepare_turn_waiter(session_id, agent.id)
                await self.sleep_inhibitor.acquire(session_id)
                await self._dispatch_turn(session, agent, prompt, is_steer=False, hard_interrupt=False)

            if not wait:
                refreshed = await self.store.get_agent(session_id, agent.id) or agent
                return {
                    "ok": True,
                    "session_id": session_id,
                    "agent_id": agent.id,
                    "provider": agent.provider,
                    "state": refreshed.state,
                    "async": True,
                }

            return await self._await_turn_result(
                session_id,
                agent.id,
                done_ev,
                timeout_sec,
                provider=agent.provider,
                fallback_state=agent.state,
            )
        finally:
            if yielded_caller_lease and clean_caller:
                await self.gpu_scheduler.acquire(session_id, clean_caller, session_title=session.title)

    async def steer_peer_from_mcp(
        self,
        session_id: str,
        *,
        agent_id: str,
        text: str,
        hard_interrupt: bool = False,
        wait: bool = False,
        timeout_sec: float = 180.0,
    ) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        clean_id = agent_id.lstrip("@")
        agent = await self.store.get_agent(session_id, clean_id)
        driver = self._drivers.get((session_id, clean_id))
        if not session or not agent or not driver:
            raise KeyError(f"Peer agent '{clean_id}' not found in session '{session_id}'")
        done_ev = self._prepare_turn_waiter(session_id, clean_id)
        await self.sleep_inhibitor.acquire(session_id)
        await self._dispatch_turn(session, agent, text, is_steer=True, hard_interrupt=hard_interrupt)
        if not wait:
            refreshed = await self.store.get_agent(session_id, clean_id) or agent
            return {"ok": True, "session_id": session_id, "agent_id": clean_id, "state": refreshed.state}
        return await self._await_turn_result(session_id, clean_id, done_ev, timeout_sec)

    async def resolve_gate(
        self, gate_id: str, decision: GateDecision, feedback: str | None = None
    ) -> ApprovalGateRecord:
        gate = await self.store.get_gate(gate_id)
        if not gate:
            raise KeyError(f"Approval gate not found: {gate_id}")
        if gate.status != "PENDING":
            return gate

        status_map: dict[GateDecision, GateStatus] = {
            "accept": "APPROVED",
            "acceptForSession": "APPROVED_SESSION",
            "decline": "DENIED",
            "cancel": "CANCELLED",
        }
        updated = await self.store.resolve_gate(gate_id, status_map[decision])
        assert updated is not None

        driver = self._drivers.get((gate.session_id, gate.agent_id))
        if driver:
            cmd_hint = gate.target.get("command") if decision == "acceptForSession" else feedback
            agent = await self.store.get_agent(gate.session_id, gate.agent_id)
            session = await self.store.get_session(gate.session_id)
            if (
                agent
                and session
                and self._is_local_gpu(agent.provider)
                and not self.gpu_scheduler.holds_lease(gate.session_id, gate.agent_id)
            ):
                # Re-acquire local GPU lease (yielded while paused on WAITING_APPROVAL) before resuming
                fut, pos, holder = self.gpu_scheduler.enqueue(
                    gate.session_id, gate.agent_id, session_title=session.title
                )
                if pos == 0:
                    await driver.resolve_gate(gate.rpc_req_id, decision, feedback=cmd_hint)
                else:
                    await self._on_gpu_queued(gate.session_id, gate.agent_id, pos, holder)
                    key = (gate.session_id, gate.agent_id)

                    async def _resume_after_gpu() -> None:
                        try:
                            await self.gpu_scheduler.await_waiter(gate.session_id, gate.agent_id, fut)
                            live_drv = self._drivers.get(key)
                            if not live_drv:
                                self.gpu_scheduler.release(gate.session_id, gate.agent_id)
                                return
                            await live_drv.resolve_gate(gate.rpc_req_id, decision, feedback=cmd_hint)
                        except asyncio.CancelledError:
                            return
                        finally:
                            if self._queued_dispatch_tasks.get(key) is asyncio.current_task():
                                self._queued_dispatch_tasks.pop(key, None)

                    task = asyncio.create_task(_resume_after_gpu())
                    self._queued_dispatch_tasks[key] = task
            else:
                await driver.resolve_gate(gate.rpc_req_id, decision, feedback=cmd_hint)

        await self.store.append_event(
            gate.session_id,
            "gate_state",
            agent_id=gate.agent_id,
            raw_payload={"gate_id": gate_id, "status": updated.status, "decision": decision},
        )
        return updated

    async def merge_child_slice(self, session_id: str, agent_id: str) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        agent = await self.store.get_agent(session_id, agent_id)
        if not session or not agent:
            raise KeyError("Session or agent not found")
        if session.mode != "repo" or not session.repo_path or not agent.branch_name:
            raise ValueError("Agent does not have a mergeable child Git worktree slice")

        result = await self.workspaces.check_and_merge_slice(
            Path(session.repo_path),
            Path(session.worktree_path),
            Path(agent.worktree_path),
            agent.branch_name,
        )
        await self.store.append_event(
            session_id,
            "board_event",
            agent_id=agent_id,
            raw_payload={"action": "merge_slice", **result},
        )
        return result

    async def land_session(self, session_id: str, req: LandSessionRequest) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")

        await self._teardown_session_runtime(
            session_id, cancel_store_pending=True, agent_activity="Stopped"
        )

        result = await self.workspaces.land_session(
            session,
            req.mode,
            commit_message=req.commit_message,
            pr_title=req.pr_title,
            pr_body=req.pr_body,
            target_branch=req.target_branch,
        )
        await self.store.update_session(session_id, state="COMPLETED")
        await self.store.append_event(
            session_id,
            "session_state",
            raw_payload={"event": "session_landed", **result},
        )
        return result

    async def archive_session(self, session_id: str) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        await self._teardown_session_runtime(
            session_id, cancel_store_pending=True, agent_activity="Archived"
        )
        await self.store.update_session(session_id, state="ARCHIVED")
        await self.store.append_event(
            session_id, "session_state", raw_payload={"event": "session_archived"}
        )
        return {"ok": True, "session_id": session_id, "state": "ARCHIVED"}

    async def delete_session(self, session_id: str) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        agents = await self._teardown_session_runtime(
            session_id, cancel_store_pending=False, agent_activity=None
        )

        wt = Path(session.worktree_path)
        if session.mode == "scratch":
            if wt.exists() and str(wt).startswith(str(self.settings.scratch_dir)):
                shutil.rmtree(wt, ignore_errors=True)
        elif session.mode == "repo" and session.repo_path:
            repo = Path(session.repo_path)
            for a in agents:
                if a.worktree_path and a.worktree_path != session.worktree_path:
                    await self.workspaces.cleanup_worktree(repo, Path(a.worktree_path))
            await self.workspaces.cleanup_worktree(repo, wt)

        await self.store.delete_session(session_id)
        self.scheduler.notify()
        return {"ok": True, "session_id": session_id, "deleted": True}

    def _workspace_hint(self, session: SessionRecord) -> str:
        # Local-GPU delegation target follows the configured llama model.
        hint = _build_session_mcp_hint(
            self.settings.local_agent_id,
            self.settings.local_agent_label,
            self.settings.effective_local_provider,
            local_vision=self.settings.local_llm_vision,
        )
        if not session.yolo_mode:
            return hint
        repo_note = f" (origin repo: `{session.repo_path}`)" if session.repo_path else ""
        return hint + (
            "\n\n[YOLO mode ENABLED for this session: workspace isolation and approval gates are removed. "
            f"Your starting cwd is `{session.worktree_path}`{repo_note}, and you may freely read/edit files "
            "and run commands anywhere on the host as requested by the user.]"
        )

    async def set_session_yolo_mode(self, session_id: str, yolo_mode: bool) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        enabled = bool(yolo_mode)
        await self.store.update_session(session_id, yolo_mode=enabled)
        restarted_on_next_turn: list[str] = []
        active_updated: list[str] = []
        for a in await self.store.list_agents(session_id):
            key = (session_id, a.id)
            drv = self._drivers.get(key)
            if not drv:
                continue
            drv.yolo_mode = enabled
            if a.state not in ("RUNNING", "QUEUED", "WAITING_APPROVAL"):
                # Recycle idle subprocess so the next turn launches with matching sandbox / YOLO CLI flags
                self._drivers.pop(key, None)
                try:
                    await drv.stop()
                except Exception:
                    pass
                restarted_on_next_turn.append(a.id)
            else:
                active_updated.append(a.id)
        item = await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender="user",
                item_type="decision",
                summary=(
                    "⚡ YOLO mode enabled (workspace isolation & approval gates removed)"
                    if enabled
                    else "YOLO mode disabled (workspace isolation & approval gates restored)"
                ),
            )
        )
        await self.store.append_event(
            session_id, "board_event", agent_id="user", raw_payload=item.model_dump()
        )
        await self.store.append_event(
            session_id,
            "session_state",
            raw_payload={"event": "session_yolo_updated", "yolo_mode": enabled},
        )
        updated = await self.store.get_session(session_id)
        assert updated is not None
        return {
            "ok": True,
            "session": updated.model_dump(),
            "yolo_mode": enabled,
            "recycled_idle_agents": restarted_on_next_turn,
            "updated_active_agents": active_updated,
        }

    # -----------------------------------------------------------------------
    # Persistent Scheduled Wakeups (delegated to WakeupScheduler)
    # -----------------------------------------------------------------------

    @staticmethod
    def resolve_master_agent(
        session: SessionRecord, agents: list[AgentRecord]
    ) -> AgentRecord | None:
        return resolve_master_agent(session, agents)

    @staticmethod
    def _serialize_schedule(rec: ScheduledEventRecord) -> dict[str, Any]:
        return serialize_schedule(rec)

    async def schedule_wakeup(
        self,
        session_id: str,
        *,
        prompt: str,
        caller: str | None = None,
        delay_seconds: int | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        label: str = "",
        repeat_interval_seconds: int | None = None,
        max_runs: int | None = None,
    ) -> dict[str, Any]:
        return await self.scheduler.schedule_wakeup(
            session_id,
            prompt=prompt,
            caller=caller,
            delay_seconds=delay_seconds,
            run_at=run_at,
            cron_expr=cron_expr,
            label=label,
            repeat_interval_seconds=repeat_interval_seconds,
            max_runs=max_runs,
        )

    async def list_schedules(
        self, session_id: str, *, include_inactive: bool = False
    ) -> dict[str, Any]:
        return await self.scheduler.list_schedules(session_id, include_inactive=include_inactive)

    async def cancel_schedule(
        self, session_id: str, schedule_id: str, *, caller: str | None = None
    ) -> dict[str, Any]:
        return await self.scheduler.cancel_schedule(session_id, schedule_id, caller=caller)

    async def run_schedule_now(self, session_id: str, schedule_id: str) -> dict[str, Any]:
        return await self.scheduler.run_schedule_now(session_id, schedule_id)

    async def _handle_scheduled_dispatch(
        self,
        session: SessionRecord,
        target: AgentRecord,
        schedule: ScheduledEventRecord,
        wakeup_prompt: str,
    ) -> None:
        await self.sleep_inhibitor.acquire(session.id)
        try:
            driver, was_revived = await self._ensure_driver_running(session, target)
        except Exception as exc:
            await self.store.mark_schedule_error(
                schedule.id, str(exc), terminal=(schedule.status != "PENDING")
            )
            await self._check_release_sleep_lock(session.id)
            return
        if not driver:
            await self.store.mark_schedule_error(
                schedule.id, f"Could not revive master agent @{target.id}", terminal=(schedule.status != "PENDING")
            )
            await self._check_release_sleep_lock(session.id)
            return

        self._prepare_turn_waiter(session.id, target.id)
        turn_text = (
            await self._build_resume_prompt(session, wakeup_prompt) if was_revived else wakeup_prompt
        )
        await self._dispatch_turn(session, target, turn_text, is_steer=not was_revived, hard_interrupt=False)

    async def get_session_diffs(self, session_id: str) -> list[dict[str, Any]]:
        session = await self.store.get_session(session_id)
        if not session or session.mode != "repo":
            return []
        diffs = await self.workspaces.get_unified_diff(Path(session.worktree_path))
        return [
            {
                "path": d.path,
                "status": d.status,
                "insertions": d.insertions,
                "deletions": d.deletions,
                "hunk": d.hunk,
                "is_boilerplate": d.is_boilerplate,
            }
            for d in diffs
        ]

    # -----------------------------------------------------------------------
    # Internal Helpers & Driver Event Routing
    # -----------------------------------------------------------------------

    def _default_preset_agents(self, preset: str) -> list[AgentSpec]:
        # Preset names are kept for API/back-compat; the local worker's chat id
        # and provider follow the configured llama model profile (e.g. @deepseek via dsh).
        local_id = self.settings.local_agent_id
        local_model = self.settings.local_agent_model
        local_provider = self.settings.effective_local_provider
        if preset == "agy_qwen4":
            return [
                AgentSpec(id="agy", provider="agy", role="architect", worktree_mode="session_main"),
                AgentSpec(id=local_id, provider=local_provider, role="local_worker", model=local_model, worktree_mode="session_main"),
            ]
        if preset == "local_qwen4":
            return [
                AgentSpec(id=local_id, provider=local_provider, role="local_worker", model=local_model, worktree_mode="session_main"),
            ]
        if preset == "implement_review":
            return [
                AgentSpec(id="agy", provider="agy", role="implementer", worktree_mode="session_main"),
                AgentSpec(id="codex", provider="codex", role="reviewer", worktree_mode="child_slice"),
            ]
        if preset == "parallel_bakeoff":
            return [
                AgentSpec(id="agy", provider="agy", role="contender_a", worktree_mode="child_slice"),
                AgentSpec(id="codex", provider="codex", role="contender_b", worktree_mode="child_slice"),
            ]
        return [AgentSpec(id="agy", provider="agy", role="worker", worktree_mode="session_main")]

    async def _spawn_agent_internal(
        self, session: SessionRecord, spec: AgentSpec, mcp_token: str
    ) -> AgentRecord:
        wt_path = Path(session.worktree_path)
        branch_name = session.session_branch

        if (
            session.mode == "repo"
            and spec.worktree_mode == "child_slice"
            and session.repo_path
            and session.session_branch
        ):
            wt_path, branch_name = await self.workspaces.provision_child_slice(
                session.id, spec.id, Path(session.repo_path), session.session_branch
            )

        agent_rec = AgentRecord(
            id=spec.id,
            session_id=session.id,
            provider=spec.provider,
            role=spec.role,
            model=spec.model,
            effort=spec.effort,
            worktree_mode=spec.worktree_mode,
            worktree_path=str(wt_path),
            branch_name=branch_name,
            state="IDLE",
        )
        await self.store.upsert_agent(agent_rec)

        mcp_url = self._build_mcp_url(session.id)
        driver = self._driver_factory(session, agent_rec, mcp_url, mcp_token)
        try:
            await driver.start()
        except Exception as exc:
            try:
                await driver.stop()
            except Exception:
                pass
            err_text = str(exc)
            await self.store.update_agent_state(
                session.id, agent_rec.id, state="FAILED", current_activity=err_text[:300]
            )
            raise RuntimeError(f"Failed to start @{agent_rec.id} ({agent_rec.provider}): {err_text}") from exc
        self._drivers[(session.id, agent_rec.id)] = driver
        return agent_rec

    async def _dispatch_initial_prompts(
        self,
        session: SessionRecord,
        agents: list[AgentRecord],
        specs: list[AgentSpec],
        prompt: str,
        *,
        attachments: list[PreparedAttachment] | None = None,
    ) -> None:
        spec_by_id = {s.id: s for s in specs}
        if session.preset == "implement_review" and len(agents) >= 2:
            # Start implementer immediately; reviewer joins automatically upon completion or manual steer
            primary = agents[0]
            p_text = (spec_by_id[primary.id].initial_prompt or prompt) + self._workspace_hint(session)
            await self._dispatch_turn(
                session, primary, p_text, is_steer=False, hard_interrupt=False, attachments=attachments
            )
            return

        if session.routing_mode == "lead_agent" and session.lead_agent_id:
            lead_agent = next((a for a in agents if a.id == session.lead_agent_id), None)
            if lead_agent:
                peer_names = ", ".join(f"@{a.id} ({a.provider}/{a.role})" for a in agents if a.id != session.lead_agent_id)
                lead_prompt = (
                    f"You are the Lead Coordinator for session `{session.id}`. "
                    f"Peers on your MCP Blackboard: {peer_names or 'none'}.\n\nGoal: {prompt}"
                    + self._workspace_hint(session)
                )
                await self._dispatch_turn(
                    session, lead_agent, lead_prompt, is_steer=False, hard_interrupt=False, attachments=attachments
                )
                return

        for a in agents:
            text = (spec_by_id[a.id].initial_prompt or prompt) + self._workspace_hint(session)
            await self._dispatch_turn(
                session, a, text, is_steer=False, hard_interrupt=False, attachments=attachments
            )

    def _default_driver_factory(
        self, session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str
    ) -> AgentDriver:
        return self.driver_registry.create_driver(
            DriverContext(
                settings=self.settings,
                session=session,
                agent=agent,
                mcp_url=mcp_url,
                mcp_token=mcp_token,
                on_event=self._handle_driver_event,
                llama_worker_relay_url=self._llama_worker_relay_url,
                llama_worker_relay_token=self._llama_worker_relay_token,
            )
        )

    async def _handle_driver_event(self, event: DriverEvent) -> None:
        session = await self.store.get_session(event.session_id)
        agent = await self.store.get_agent(event.session_id, event.agent_id)
        if not session or not agent:
            return

        if event.kind == "text_delta":
            delta = str(event.payload.get("delta") or "")
            if delta:
                self.store.publish_live_frame(
                    {
                        "kind": "text_delta",
                        "session_id": session.id,
                        "agent_id": agent.id,
                        "provider": agent.provider,
                        "delta": delta,
                        "delta_seq": self._next_delta_seq(),
                        "stream_epoch": self._stream_epoch,
                    }
                )
            return

        if event.kind == "state_change":
            await self.store.update_agent_state(
                session.id,
                agent.id,
                state=event.payload.get("state"),
                current_activity=event.payload.get("activity"),
                native_thread_id=event.payload.get("native_thread_id"),
            )
            live_status: dict[str, Any] = {
                "kind": "agent_status",
                "session_id": session.id,
                "agent_id": agent.id,
                "state": event.payload.get("state") or agent.state,
                "activity": event.payload.get("activity") or agent.current_activity,
            }
            if isinstance(event.payload.get("thought"), str):
                live_status["thought"] = event.payload["thought"]
            self.store.publish_live_frame(live_status)
        elif event.kind == "tool_use":
            tname = str(event.payload.get("name") or "tool")
            label, preview = _format_tool_step(event.payload)
            await self.store.update_agent_state(
                session.id,
                agent.id,
                state="RUNNING",
                current_activity=label,
                inc_tool_count=1,
            )
            await self.store.append_event(
                session.id,
                "chat_entry",
                agent_id=agent.id,
                raw_payload={
                    "entry_type": "tool_step",
                    "provider": agent.provider,
                    "name": tname,
                    "label": label,
                    "preview": preview,
                },
            )
            self.store.publish_live_frame(
                {
                    "kind": "agent_status",
                    "session_id": session.id,
                    "agent_id": agent.id,
                    "state": "RUNNING",
                    "activity": label,
                }
            )
        elif event.kind in ("gate_request", "user_input_request"):
            # Yield local GPU lease while paused on human approval so other sessions are never starved
            if self._is_local_gpu(agent.provider):
                self.gpu_scheduler.release(session.id, agent.id)
            gate_state = "WAITING_APPROVAL" if event.kind == "gate_request" else "WAITING_INPUT"
            await self.store.update_agent_state(
                session.id,
                agent.id,
                state=gate_state,
                current_activity="Waiting for mobile decision",
            )
            gate = ApprovalGateRecord(
                id=f"gate_{uuid.uuid4().hex[:8]}",
                session_id=session.id,
                agent_id=agent.id,
                rpc_req_id=str(event.payload["rpc_req_id"]),
                kind="user_input" if event.kind == "user_input_request" else event.payload.get("kind", "command"),
                target=event.payload.get("target") or {"questions": event.payload.get("questions", [])},
            )
            await self.store.create_gate(gate)
            await self.on_gate_created(session, gate)
            return
        elif event.kind == "media_output":
            if self.media is not None and event.payload.get("data_b64"):
                try:
                    raw_bytes = base64.b64decode(str(event.payload["data_b64"]))
                    await self.media.publish_inline_bytes(
                        session,
                        raw_bytes,
                        mime_type=str(event.payload.get("mime_type") or "application/octet-stream"),
                        filename=str(event.payload.get("filename") or "output.bin"),
                        agent_id=agent.id,
                        origin="agent_block",
                        post_to_chat=True,
                    )
                except Exception:
                    logger.warning("Failed capturing native media_output from %s/%s", session.id, agent.id, exc_info=True)
        elif event.kind == "message":
            msg_text = str(event.payload.get("text") or "")
            if msg_text.strip() and self.media is not None:
                try:
                    msg_text = await self.media.rewrite_agent_message_links(
                        session, msg_text, agent_id=agent.id
                    )
                except Exception:
                    logger.debug("Failed rewriting agent file:// links", exc_info=True)
            self._last_messages[(session.id, agent.id)] = msg_text
            if msg_text.strip():
                await self.store.append_event(
                    session.id,
                    "chat_entry",
                    agent_id=agent.id,
                    raw_payload={
                        "entry_type": "agent_message",
                        "provider": agent.provider,
                        "text": msg_text,
                    },
                )
            self._publish_text_clear(session.id, agent.id)
        elif event.kind == "turn_complete":
            if self._is_local_gpu(agent.provider):
                self.gpu_scheduler.release(session.id, agent.id)
            self._publish_text_clear(session.id, agent.id)
            await self.store.update_agent_state(
                session.id, agent.id, state="IDLE", current_activity="Turn complete"
            )
            self._signal_turn_done(session.id, agent.id)
            await self._maybe_trigger_implement_review(session, agent)
            await self._check_release_sleep_lock(session.id)
        elif event.kind == "error":
            if self._is_local_gpu(agent.provider):
                self.gpu_scheduler.release(session.id, agent.id)
            self._publish_text_clear(session.id, agent.id)
            err_text = str(event.payload.get("error", "Error"))
            self._last_errors[(session.id, agent.id)] = err_text
            await self.store.update_agent_state(
                session.id,
                agent.id,
                state="FAILED",
                current_activity=err_text[:120],
            )
            await self.store.append_event(
                session.id,
                "chat_entry",
                agent_id=agent.id,
                raw_payload={
                    "entry_type": "error",
                    "provider": agent.provider,
                    "text": err_text,
                },
            )
            self._signal_turn_done(session.id, agent.id)
            await self._check_release_sleep_lock(session.id)

        refreshed_agent = await self.store.get_agent(session.id, agent.id) or agent
        await self.on_driver_event(session, refreshed_agent, event)

    async def _maybe_trigger_implement_review(
        self, session: SessionRecord, completed_agent: AgentRecord
    ) -> None:
        if session.preset != "implement_review" or completed_agent.role != "implementer":
            return
        agents = await self.store.list_agents(session.id)
        reviewer = next((a for a in agents if a.role == "reviewer" and a.state == "IDLE"), None)
        if not reviewer:
            return
        driver = self._drivers.get((session.id, reviewer.id))
        if driver:
            await self.sleep_inhibitor.acquire(session.id)
            await driver.start_review(
                f"Review changes made by @{completed_agent.id} in {session.worktree_path} "
                "and post any security or correctness findings to the session_board MCP."
            )

    async def _check_release_sleep_lock(self, session_id: str) -> None:
        agents = await self.store.list_agents(session_id)
        if not any(a.state in ("RUNNING", "QUEUED") for a in agents):
            await self.sleep_inhibitor.release(session_id)

    async def _port_scan_loop(self) -> None:
        """Periodically inspect Linux /proc listeners under running sessions for LivePreviewCard."""
        try:
            while True:
                await asyncio.sleep(5.0)
                sessions_pids: dict[str, list[int]] = {}
                for (sess_id, _), driver in list(self._drivers.items()):
                    if driver.pid:
                        sessions_pids.setdefault(sess_id, []).append(driver.pid)
                for sess_id, pids in sessions_pids.items():
                    ports = detect_listening_ports(pids)
                    if not ports:
                        continue
                    session = await self.store.get_session(sess_id)
                    if session and session.preview_port != ports[0]:
                        await self.store.update_session(sess_id, preview_port=ports[0])
                        updated = await self.store.get_session(sess_id)
                        if updated:
                            await self.on_preview_detected(updated, ports[0])
        except asyncio.CancelledError:
            return
