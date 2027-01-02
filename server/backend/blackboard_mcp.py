"""Built-in per-session scoped MCP Blackboard (Streamable HTTP JSON-RPC 2.0) mounted in FastAPI."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Awaitable

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from backend.config import Settings
from backend.models import BlackboardItem
from backend.store import EventStore

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"


def build_mcp_tools_spec(
    *,
    local_model: str = "Qwen4-35B-A3B",
    local_label: str = "Qwen 4",
    local_id: str = "qwen4",
    local_provider: str = "opencode",
) -> list[dict[str, Any]]:
    """Build session MCP tool specs with local-GPU descriptions derived from active Settings."""
    provider_label = "DeepSeek Harness ACP" if local_provider == "dsh" else "OpenCode ACP"
    return [
    {
        "name": "board_read_state",
        "description": (
            "Read this session's shared blackboard: goal, peer agent statuses, "
            "active path reservations, decisions, and published artifacts."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30}
            },
        },
    },
    {
        "name": "board_post_message",
        "description": (
            "Post a concise progress update, architectural decision, or cross-provider review "
            "finding to the session blackboard so peer agents and the mobile user see it immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sender": {"type": "string", "description": "Your agent id (e.g. agy, codex, dsh)"},
                "item_type": {
                    "type": "string",
                    "enum": ["message", "decision", "review_finding"],
                    "default": "message",
                },
                "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
            },
            "required": ["summary"],
        },
    },
    {
        "name": "board_reserve_paths",
        "description": (
            "Claim advisory file or directory globs (e.g. ['src/auth/**']) to avoid overlapping "
            "edits with peer agents in this session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "globs": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            },
            "required": ["agent_id", "globs"],
        },
    },
    {
        "name": "board_release_paths",
        "description": "Release previously reserved file globs when finished editing them.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "globs": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["agent_id"],
        },
    },
    {
        "name": "board_publish_artifact",
        "description": (
            "Publish a contract, design doc, diff summary, or screenshot path on the session "
            "blackboard for peer agents and mobile display."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "sender": {"type": "string"},
                "name": {"type": "string"},
                "summary": {"type": "string"},
                "relative_path": {"type": "string"},
            },
            "required": ["name", "summary", "relative_path"],
        },
    },
    {
        "name": "board_publish_media",
        "description": (
            "Publish a generated image, video, audio clip, PDF, chart, or downloadable file to the "
            "user's Chat timeline and storage tier. Returns signed `url`, `thumb_url`, `poster_url`, "
            "and `download_url` that can also be embedded directly in `Visualize` HTML via <img> or <video>."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": {"type": "string", "description": "Your agent id (e.g. agy, codex, deepseek)"},
                "source_path": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Absolute path or path relative to your workspace / AGENT_TUNNEL_OUTPUT_DIR",
                },
                "caption": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "Optional short human-readable caption shown beneath the media card",
                },
                "post_to_chat": {
                    "type": "boolean",
                    "default": True,
                    "description": "When true (default), renders an inline media/file card in Chat immediately",
                },
            },
            "required": ["source_path"],
        },
    },
    {
        "name": "board_invoke_subagent",
        "description": (
            "Invoke or spawn a peer subagent inside this isolated session and delegate a task to it. "
            f"Use provider='{local_provider}' to call the local dual-RTX-3090 {local_model} coding agent "
            "(zero API cost, 1M context), 'agy' for Antigravity, or 'codex' for Codex. "
            "If agent_id already exists in this session, reuses and steers it. "
            "When wait=true (default), blocks until the subagent completes its turn and returns its response."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": {
                    "type": "string",
                    "description": f"Your agent id (e.g. agy, codex, {local_id})",
                },
                "provider": {
                    "type": "string",
                    "enum": ["dsh", "opencode", "agy", "codex"],
                    "default": local_provider,
                    "description": f"Subagent provider ('{local_provider}' = local {local_label} via {provider_label})",
                },
                "agent_id": {
                    "type": "string",
                    "description": f"Optional stable name for the subagent (e.g. '{local_id}', '{local_id}_analyst')",
                },
                "role": {
                    "type": "string",
                    "default": "subagent",
                    "description": "Short role label (e.g. 'local_researcher', 'reviewer', 'backtester')",
                },
                "prompt": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Clear, self-contained task prompt for the subagent",
                },
                "worktree_mode": {
                    "type": "string",
                    "enum": ["session_main", "child_slice"],
                    "default": "session_main",
                },
                "wait": {
                    "type": "boolean",
                    "default": True,
                    "description": "Wait for the subagent to finish its turn and return its response",
                },
                "timeout_sec": {
                    "type": "integer",
                    "minimum": 5,
                    "maximum": 1200,
                    "default": 600 if local_provider == "dsh" else 180,
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "board_steer_peer",
        "description": (
            "Send a follow-up instruction or mid-turn pivot to an existing peer agent in this session."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": {"type": "string"},
                "agent_id": {"type": "string"},
                "text": {"type": "string", "minLength": 1},
                "hard_interrupt": {"type": "boolean", "default": False},
                "wait": {"type": "boolean", "default": False},
                "timeout_sec": {"type": "integer", "minimum": 5, "maximum": 600, "default": 180},
            },
            "required": ["agent_id", "text"],
        },
    },
    {
        "name": "board_update_visualize",
        "description": (
            "Update this session's dedicated, Git-versioned `Visualize` HTML page (index.html + optional "
            "relative assets like data.json, chart.svg, styles.css). Treat `Visualize` as a living artifact "
            "updated on every meaningful milestone while keeping `Chat` concise. Call `board_read_visualize` "
            "first when evolving an existing page so prior findings/tables/decisions are preserved. Prefer "
            "a semantic `<article class='viz-doc'>...</article>` fragment using `./theme.css` classes "
            "(.hero, .kpi-grid, .kpi, .card, .callout, .split, .table-wrap, .checklist, .pill-row, .badge, "
            ".badge-ok, .badge-warn, .badge-danger, .action-row, .action-btn, .mono, .muted), or if writing "
            "standalone HTML, define both dark (`:root`) and light (`:root[data-theme='light']`) variables "
            "with mobile-scrollable containers. Always include 2–4 `<button class='action-btn' "
            "data-chat-prompt='...'>` next-step buttons."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": {"type": "string", "description": f"Your agent id (e.g. agy, {local_id}, codex)"},
                "title": {"type": "string", "minLength": 1, "maxLength": 140},
                "mode": {
                    "type": "string",
                    "enum": ["progress", "report"],
                    "default": "progress",
                },
                "summary": {
                    "type": "string",
                    "maxLength": 240,
                    "description": "Short commit message describing what changed in this revision",
                },
                "html": {
                    "type": "string",
                    "minLength": 1,
                    "description": (
                        "Prefer a semantic `<article class='viz-doc'>...</article>` fragment (auto-wrapped "
                        "with ./theme.css and ./agent-tunnel-bridge.js for mobile + native Light/Dark support), "
                        "or a standalone mobile-responsive HTML document with both dark & [data-theme='light'] styles."
                    ),
                },
                "assets": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "Optional extra relative files to commit alongside index.html (e.g. {'data.json': '...'})",
                },
            },
            "required": ["title", "html"],
        },
    },
    {
        "name": "board_read_visualize",
        "description": (
            "Read the current (or specific version) Visualize HTML, version history, files, and built-in "
            "theme.css guide before calling `board_update_visualize`, so you can evolve the living page "
            "incrementally without dropping valuable prior findings, tables, or decisions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "version": {"type": "integer", "minimum": 1},
            },
        },
    },
    {
        "name": "board_schedule_wakeup",
        "description": (
            "Register a persistent scheduled wakeup timer for THIS session's master agent (e.g. recheck "
            "a stock tomorrow morning at 9:00 AM). Stored in SQLite so it survives daemon restarts and "
            "auto-revives the master agent with the pre-filled `prompt` when due. Only the session master "
            "agent may register schedules. Provide exactly one of `cron_expr` (DST-safe 5-field cron "
            "like '0 8 * * *' or '0 8 * * 1-5'), `delay_seconds`, or ISO-8601 `run_at` (naive "
            "timestamps use the desktop's local timezone)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": {"type": "string", "description": "Your agent id (e.g. agy)"},
                "prompt": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 8000,
                    "description": "Self-contained prompt delivered to the master agent when the timer fires",
                },
                "cron_expr": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Standard 5-field local-time cron expression (e.g. '0 8 * * *' daily 8am, '0 8 * * 1-5' weekdays 8am); mutually exclusive with `delay_seconds` and `run_at`",
                },
                "delay_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 31536000,
                    "description": "Seconds from now to fire (mutually exclusive with `run_at` and `cron_expr`)",
                },
                "run_at": {
                    "type": "string",
                    "maxLength": 64,
                    "description": "Absolute ISO-8601 timestamp (e.g. '2026-12-16T09:00:00-08:00'; mutually exclusive with `delay_seconds` and `cron_expr`)",
                },
                "label": {
                    "type": "string",
                    "maxLength": 120,
                    "description": "Short human-readable label (e.g. 'NVDA morning check')",
                },
                "repeat_interval_seconds": {
                    "type": "integer",
                    "minimum": 60,
                    "maximum": 31536000,
                    "description": "Optional recurring repeat interval in seconds (omit for one-shot timer)",
                },
                "max_runs": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 1000,
                    "description": "Optional maximum number of firings for a recurring timer",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "board_list_schedules",
        "description": (
            "List scheduled wakeups for this session along with the desktop's current local time and "
            "timezone so you can schedule or manage upcoming wakeups accurately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_inactive": {
                    "type": "boolean",
                    "default": False,
                    "description": "Set true to also include FIRED, CANCELLED, and FAILED history",
                },
            },
        },
    },
    {
        "name": "board_cancel_schedule",
        "description": "Cancel a PENDING scheduled wakeup in this session by `schedule_id` (master agent only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "caller": {"type": "string", "description": "Your agent id (e.g. agy)"},
                "schedule_id": {"type": "string", "minLength": 1},
            },
            "required": ["schedule_id"],
        },
    },
]


MCP_TOOLS_SPEC: list[dict[str, Any]] = build_mcp_tools_spec()
SESSION_BOARD_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in MCP_TOOLS_SPEC)


class ScopedBlackboardMCP:
    """Handles token-scoped MCP Blackboard operations backed directly by EventStore SQLite WAL."""

    def __init__(
        self,
        store: EventStore,
        settings: Settings | None = None,
        on_board_event: Callable[[str, BlackboardItem], Awaitable[None]] | None = None,
        on_invoke_subagent: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        on_steer_peer: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        on_update_visualize: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        on_read_visualize: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        on_schedule_wakeup: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        on_list_schedules: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        on_cancel_schedule: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        on_publish_media: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.on_board_event = on_board_event
        self.on_invoke_subagent = on_invoke_subagent
        self.on_steer_peer = on_steer_peer
        self.on_update_visualize = on_update_visualize
        self.on_read_visualize = on_read_visualize
        self.on_schedule_wakeup = on_schedule_wakeup
        self.on_list_schedules = on_list_schedules
        self.on_cancel_schedule = on_cancel_schedule
        self.on_publish_media = on_publish_media
        self._tool_handlers: dict[
            str, Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
        ] = {
            "board_read_state": self._tool_read_state,
            "board_post_message": self._tool_post_message,
            "board_reserve_paths": self._tool_reserve_paths,
            "board_release_paths": self._tool_release_paths,
            "board_publish_artifact": self._tool_publish_artifact,
            "board_publish_media": self._tool_publish_media,
            "board_invoke_subagent": self._tool_invoke_subagent,
            "board_steer_peer": self._tool_steer_peer,
            "board_update_visualize": self._tool_update_visualize,
            "board_read_visualize": self._tool_read_visualize,
            "board_schedule_wakeup": self._tool_schedule_wakeup,
            "board_list_schedules": self._tool_list_schedules,
            "board_cancel_schedule": self._tool_cancel_schedule,
        }
        self.router = APIRouter()
        self.router.add_api_route(
            "/mcp/sessions/{session_id}",
            self.handle_mcp_post,
            methods=["POST"],
        )

    async def handle_mcp_post(
        self,
        session_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        if not await self.store.verify_mcp_token(session_id, token):
            raise HTTPException(
                status_code=403,
                detail="Invalid or out-of-scope session MCP bearer token",
            )

        body = await request.json()
        req_id = body.get("id")
        method = body.get("method", "")
        params = body.get("params") or {}

        if method == "initialize":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "capabilities": {"tools": {"listChanged": False}},
                        "serverInfo": {
                            "name": f"agent-tunnel-blackboard-{session_id}",
                            "version": "0.1.0",
                        },
                    },
                }
            )

        if method in ("notifications/initialized", "ping"):
            return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": {}})

        if method == "tools/list":
            tools = (
                build_mcp_tools_spec(
                    local_model=self.settings.local_agent_model,
                    local_label=self.settings.local_agent_label,
                    local_id=self.settings.local_agent_id,
                    local_provider=self.settings.effective_local_provider,
                )
                if self.settings is not None
                else MCP_TOOLS_SPEC
            )
            return JSONResponse(
                {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}
            )

        if method == "tools/call":
            tool_name = params.get("name")
            args = params.get("arguments") or {}
            try:
                payload = await self.dispatch_tool(session_id, tool_name, args)
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": json.dumps(payload, indent=2)}],
                            "isError": False,
                        },
                    }
                )
            except Exception as exc:
                logger.exception("MCP tool error in session %s (%s)", session_id, tool_name)
                return JSONResponse(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "content": [{"type": "text", "text": f"Error: {exc}"}],
                            "isError": True,
                        },
                    }
                )

        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            },
            status_code=200,
        )

    async def dispatch_tool(
        self, session_id: str, tool_name: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        handler = self._tool_handlers.get(tool_name)
        if handler is None:
            raise ValueError(f"Unknown MCP blackboard tool: {tool_name}")
        return await handler(session_id, args)

    async def _tool_read_state(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        agents = await self.store.list_agents(session_id)
        leases = await self.store.list_leases(session_id)
        items = await self.store.list_blackboard_items(
            session_id, limit=int(args.get("limit", 30))
        )
        pending_schedules = await self.store.list_scheduled_events(session_id, only_pending=True)
        now_dt = datetime.now(timezone.utc).astimezone()
        return {
            "now_local": now_dt.isoformat(timespec="seconds"),
            "timezone": str(now_dt.tzinfo),
            "session": session.model_dump() if session else None,
            "agents": [
                {
                    "id": a.id,
                    "provider": a.provider,
                    "role": a.role,
                    "state": a.state,
                    "worktree_path": a.worktree_path,
                    "activity": a.current_activity,
                }
                for a in agents
            ],
            "path_leases": [l.model_dump() for l in leases],
            "pending_schedules": [s.model_dump() for s in pending_schedules],
            "items": [i.model_dump() for i in items],
        }

    async def _tool_post_message(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        item = await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender=str(args.get("sender") or "agent"),
                item_type=args.get("item_type", "message"),
                summary=str(args["summary"]),
            )
        )
        await self._emit_board_event(session_id, item)
        return {"ok": True, "item": item.model_dump()}

    async def _tool_reserve_paths(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(args["agent_id"])
        globs = [str(g) for g in args.get("globs", [])]
        granted, conflicts = await self.store.reserve_paths(session_id, agent_id, globs)
        await self.store.append_event(
            session_id,
            "board_event",
            agent_id=agent_id,
            raw_payload={
                "action": "reserve_paths",
                "granted": granted,
                "conflicts": conflicts,
            },
        )
        return {"granted": granted, "conflicts": conflicts}

    async def _tool_release_paths(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        agent_id = str(args["agent_id"])
        globs = args.get("globs")
        removed = await self.store.release_paths(session_id, agent_id, globs)
        return {"released_count": removed}

    async def _tool_publish_artifact(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        sender = str(args.get("sender") or "agent")
        name = str(args["name"])
        summary = str(args["summary"])
        rel_path = str(args["relative_path"])
        item = await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender=sender,
                item_type="artifact",
                summary=f"[{name}] {summary}",
                artifact_path=rel_path,
            )
        )
        await self._emit_board_event(session_id, item)
        return {"ok": True, "artifact": item.model_dump()}

    async def _tool_publish_media(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_publish_media is None:
            raise RuntimeError("Media publishing is not enabled on this server")
        return await self.on_publish_media(
            session_id,
            caller=str(args.get("caller") or "agent"),
            source_path=str(args["source_path"]),
            caption=str(args.get("caption") or ""),
            post_to_chat=bool(args.get("post_to_chat", True)),
        )

    async def _tool_invoke_subagent(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_invoke_subagent is None:
            raise RuntimeError("Subagent delegation is not enabled on this server")
        caller = str(args.get("caller") or "agent")
        default_local = self.settings.effective_local_provider if self.settings else "opencode"
        provider = str(args.get("provider") or default_local)
        prompt = str(args["prompt"])
        agent_id = str(args["agent_id"]) if args.get("agent_id") else None
        role = str(args.get("role") or "subagent")
        worktree_mode = str(args.get("worktree_mode") or "session_main")
        wait = bool(args.get("wait", True))
        default_timeout = 600 if provider == "dsh" else 180
        timeout_sec = float(args.get("timeout_sec", default_timeout))

        notice = await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender=caller,
                item_type="message",
                summary=f"Delegated to @{agent_id or provider} ({provider}): {prompt[:240]}",
            )
        )
        await self._emit_board_event(session_id, notice)

        result = await self.on_invoke_subagent(
            session_id,
            caller=caller,
            provider=provider,
            prompt=prompt,
            agent_id=agent_id,
            role=role,
            worktree_mode=worktree_mode,
            wait=wait,
            timeout_sec=timeout_sec,
        )
        if wait and result.get("response"):
            done_item = await self.store.add_blackboard_item(
                BlackboardItem(
                    session_id=session_id,
                    sender=str(result.get("agent_id") or agent_id or provider),
                    item_type="message",
                    summary=f"Subagent reply to @{caller}: {str(result['response'])[:320]}",
                )
            )
            await self._emit_board_event(session_id, done_item)
        return result

    async def _tool_steer_peer(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_steer_peer is None:
            raise RuntimeError("Peer steering is not enabled on this server")
        caller = str(args.get("caller") or "agent")
        agent_id = str(args["agent_id"]).lstrip("@")
        text = str(args["text"])
        hard_interrupt = bool(args.get("hard_interrupt", False))
        wait = bool(args.get("wait", False))
        target_agent = await self.store.get_agent(session_id, agent_id)
        target_provider = target_agent.provider if target_agent is not None else ""
        default_timeout = 600 if target_provider == "dsh" else 180
        timeout_sec = float(args.get("timeout_sec", default_timeout))
        notice = await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender=caller,
                item_type="message",
                summary=f"Steered @{agent_id}: {text[:240]}",
            )
        )
        await self._emit_board_event(session_id, notice)
        return await self.on_steer_peer(
            session_id,
            agent_id=agent_id,
            text=text,
            hard_interrupt=hard_interrupt,
            wait=wait,
            timeout_sec=timeout_sec,
        )

    async def _tool_update_visualize(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_update_visualize is None:
            raise RuntimeError("Visualize maintenance is not enabled on this server")
        caller = str(args.get("caller") or "agent")
        title = str(args["title"])
        mode = str(args.get("mode") or "progress")
        summary = str(args.get("summary") or f"Updated by @{caller}")
        html = str(args["html"])
        assets = args.get("assets")
        if assets is not None and not isinstance(assets, dict):
            raise ValueError("assets must be an object mapping relative paths to string contents")
        return await self.on_update_visualize(
            session_id,
            caller=caller,
            title=title,
            mode=mode,
            summary=summary,
            html=html,
            assets=assets,
        )

    async def _tool_read_visualize(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_read_visualize is None:
            raise RuntimeError("Visualize reader is not enabled on this server")
        version = int(args["version"]) if args.get("version") is not None else None
        return await self.on_read_visualize(session_id, version=version)

    async def _tool_schedule_wakeup(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_schedule_wakeup is None:
            raise RuntimeError("Scheduled wakeups are not enabled on this server")
        repeat_raw = args.get("repeat_interval_seconds")
        if repeat_raw is not None and int(repeat_raw) < 60:
            raise ValueError("`repeat_interval_seconds` must be at least 60 seconds via MCP")
        return await self.on_schedule_wakeup(
            session_id,
            caller=args.get("caller"),
            prompt=str(args["prompt"]),
            delay_seconds=int(args["delay_seconds"]) if args.get("delay_seconds") is not None else None,
            run_at=str(args["run_at"]) if args.get("run_at") is not None else None,
            cron_expr=str(args["cron_expr"]) if args.get("cron_expr") is not None else None,
            label=str(args.get("label") or ""),
            repeat_interval_seconds=int(repeat_raw) if repeat_raw is not None else None,
            max_runs=int(args["max_runs"]) if args.get("max_runs") is not None else None,
        )

    async def _tool_list_schedules(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_list_schedules is None:
            raise RuntimeError("Scheduled wakeups are not enabled on this server")
        return await self.on_list_schedules(
            session_id, include_inactive=bool(args.get("include_inactive", False))
        )

    async def _tool_cancel_schedule(self, session_id: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.on_cancel_schedule is None:
            raise RuntimeError("Scheduled wakeups are not enabled on this server")
        return await self.on_cancel_schedule(
            session_id,
            str(args["schedule_id"]),
            caller=args.get("caller"),
        )

    async def _emit_board_event(self, session_id: str, item: BlackboardItem) -> None:
        await self.store.append_event(
            session_id,
            "board_event",
            agent_id=item.sender,
            raw_payload=item.model_dump(),
        )
        if self.on_board_event is not None:
            await self.on_board_event(session_id, item)
