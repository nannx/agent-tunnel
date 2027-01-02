"""Generic JSON-RPC 2.0 ACP (Agent Client Protocol) driver over bidirectional stdio.

Supports any ACP-compatible coding agent CLI (`agy acp`, `opencode acp`, or custom
user-defined `[agents.<id>]` entries in `agent-tunnel.toml`) with:
- Native Streamable HTTP MCP injection (`session_board`)
- Bidirectional `session/request_permission` callbacks over stdio
- Instant `session/cancel` mid-turn interrupts
- Fast EOF failure propagation and leak-free startup cleanup
"""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import os
from pathlib import Path
import time
from typing import Any

from backend.drivers.base import DriverEvent, evaluate_worktree_policy
from backend.drivers.jsonrpc_stdio import JsonRpcStdioDriver
from backend.models import GateDecision

logger = logging.getLogger(__name__)


TRUSTED_SESSION_BOARD_TOOLS = frozenset(
    {
        "board_read_state",
        "board_post_message",
        "board_reserve_paths",
        "board_release_paths",
        "board_publish_artifact",
        "board_invoke_subagent",
        "board_steer_peer",
        "board_update_visualize",
        "board_read_visualize",
        "board_schedule_wakeup",
        "board_list_schedules",
        "board_cancel_schedule",
    }
)


class AcpDriver(JsonRpcStdioDriver):
    """Reusable bidirectional JSON-RPC 2.0 ACP subprocess driver."""

    _driver_label = "ACP"

    def __init__(
        self,
        *,
        command: list[str] | None = None,
        extra_args: list[str] | None = None,
        extra_allowed_roots: list[Path] | None = None,
        env_overrides: dict[str, str] | None = None,
        strip_proxies: bool = False,
        activity_label: str = "Running agent turn",
        idle_flush_seconds: float = 2.5,
        initial_config_options: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.command = list(command or [])
        self.extra_args = list(extra_args or [])
        self.extra_allowed_roots = list(extra_allowed_roots or [])
        self.env_overrides = dict(env_overrides or {})
        self.strip_proxies = strip_proxies
        self._default_activity_label = activity_label
        self._idle_flush_seconds = float(idle_flush_seconds)
        self.initial_config_options = dict(initial_config_options or {})
        self._idle_flush_task: asyncio.Task[None] | None = None
        self._steer_lock = asyncio.Lock()
        self._pending_permissions: dict[str, tuple[Any, list[dict[str, Any]]]] = {}
        self._pending_prompts: deque[str] = deque()
        self._drain_allowed = asyncio.Event()
        self._drain_allowed.set()
        self._active_turn_done = asyncio.Event()
        self._active_turn_done.set()
        self._active_turn_gen = 0
        self._suppressed_turn_gen: int | None = None
        self._prompt_task: asyncio.Task[None] | None = None
        self._message_buf: list[str] = []
        self._thought_buf: list[str] = []
        self._last_thought_emit: float = 0.0
        self._thought_emit_interval: float = 1.5
        self.last_context_usage: dict[str, int] | None = None
        self.server_info: dict[str, Any] = {}

    def _build_cmd(self) -> list[str]:
        if not self.command:
            raise ValueError("AcpDriver requires a non-empty `command` list")
        return [*self.command, *self.extra_args]

    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.strip_proxies:
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                env.pop(k, None)
            env["NO_PROXY"] = "127.0.0.1,localhost"
        env["TUNNEL_MCP_TOKEN"] = self.mcp_token
        env.update(self.env_overrides)
        return env

    def _activity_label(self) -> str:
        return self._default_activity_label

    def _format_start_error(self, exc: Exception) -> Exception | None:
        """Optional subclass hook to wrap startup errors with provider-specific guidance."""
        return None

    async def start(self) -> None:
        cmd = self._build_cmd()
        try:
            await self._spawn_stdio_process(cmd, self._build_env())

            init_res = await self._rpc_call(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "agent-tunnel", "version": "0.2.0"},
                },
            )
            self.server_info = init_res.get("agentInfo") or {}

            sess_res = await self._rpc_call(
                "session/new",
                {
                    "cwd": str(self.worktree_path),
                    "mcpServers": [
                        {
                            "name": "session_board",
                            "type": "http",
                            "url": self.mcp_url,
                            "headers": [{"name": "Authorization", "value": f"Bearer {self.mcp_token}"}],
                        }
                    ],
                },
            )
            self.native_thread_id = str(sess_res.get("sessionId") or "")
            for cfg_id, cfg_val in self.initial_config_options.items():
                if not self.native_thread_id or not cfg_val:
                    continue
                try:
                    await self._rpc_call(
                        "session/set_config_option",
                        {
                            "sessionId": self.native_thread_id,
                            "configId": cfg_id,
                            "value": cfg_val,
                        },
                        timeout=15.0,
                    )
                except Exception as cfg_exc:
                    logger.warning(
                        "%s failed to apply initial config option %s=%s: %s",
                        self._driver_label,
                        cfg_id,
                        cfg_val,
                        cfg_exc,
                    )
        except Exception as exc:
            await self.stop()
            formatted = self._format_start_error(exc)
            if formatted is not None:
                raise formatted from exc
            raise
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "IDLE", "native_thread_id": self.native_thread_id},
            )
        )

    def _ensure_prompt_worker(self) -> None:
        if self._prompt_task is None or self._prompt_task.done():
            self._prompt_task = asyncio.create_task(self._prompt_worker_loop())

    def _cancel_idle_flush(self) -> None:
        task = self._idle_flush_task
        self._idle_flush_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    def _schedule_idle_flush(self) -> None:
        self._cancel_idle_flush()
        if self._idle_flush_seconds <= 0:
            return

        async def _flush_after_idle() -> None:
            try:
                await asyncio.sleep(self._idle_flush_seconds)
                await self.flush_message_buffer()
            except asyncio.CancelledError:
                return

        self._idle_flush_task = asyncio.create_task(_flush_after_idle())

    async def send_turn(self, text: str) -> None:
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "RUNNING", "activity": self._activity_label()},
            )
        )
        self._pending_prompts.append(text)
        self._ensure_prompt_worker()

    async def flush_message_buffer(self) -> None:
        """Atomically drain buffered streaming text and emit a persisted `message` event."""
        self._cancel_idle_flush()
        if not self._message_buf:
            return
        full_text = "".join(self._message_buf)
        self._message_buf.clear()
        if full_text.strip():
            await self.on_event(
                DriverEvent("message", self.session_id, self.agent_id, {"text": full_text})
            )

    async def _prompt_worker_loop(self) -> None:
        try:
            while True:
                await self._drain_allowed.wait()
                if not self._pending_prompts:
                    return
                batch = list(self._pending_prompts)
                self._pending_prompts.clear()
                if len(batch) == 1:
                    prompt_text = batch[0]
                else:
                    numbered = "\n\n".join(f"{i}. {m}" for i, m in enumerate(batch, 1))
                    prompt_text = (
                        "[Multiple user messages arrived while you were busy — address all of them in order:]\n\n"
                        + numbered
                    )
                await self._execute_single_turn(prompt_text)
        except asyncio.CancelledError:
            await self.flush_message_buffer()
            return

    async def _execute_single_turn(self, text: str) -> None:
        self._active_turn_gen += 1
        my_gen = self._active_turn_gen
        self._active_turn_done.clear()
        self._thought_buf.clear()
        self._last_thought_emit = 0.0
        await self.flush_message_buffer()
        try:
            res = await self._rpc_call(
                "session/prompt",
                {
                    "sessionId": self.native_thread_id,
                    "prompt": [{"type": "text", "text": text}],
                },
                timeout=3600.0,
            )
            await self.flush_message_buffer()
            if my_gen != self._suppressed_turn_gen and not self._pending_prompts:
                await self.on_event(
                    DriverEvent("turn_complete", self.session_id, self.agent_id, {"result": res})
                )
        except asyncio.CancelledError:
            await self.flush_message_buffer()
            raise
        except Exception as exc:
            await self.flush_message_buffer()
            if my_gen != self._suppressed_turn_gen:
                await self.on_event(
                    DriverEvent("error", self.session_id, self.agent_id, {"error": str(exc)})
                )
        finally:
            self._active_turn_done.set()

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        if not hard_interrupt:
            await self.send_turn(text)
            return

        async with self._steer_lock:
            self._drain_allowed.clear()
            try:
                prior_pending = list(self._pending_prompts)
                self._pending_prompts.clear()

                if not self._active_turn_done.is_set():
                    self._suppressed_turn_gen = self._active_turn_gen
                    await self.interrupt_turn()
                    try:
                        await asyncio.wait_for(self._active_turn_done.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass

                if prior_pending:
                    numbered = "\n\n".join(f"{i}. {m}" for i, m in enumerate(prior_pending, 1))
                    combined = (
                        "[Earlier unanswered user messages queued while you were busy:]\n\n"
                        f"{numbered}\n\n"
                        "[Latest user interrupt — address this and the messages above immediately:]\n"
                        f"{text}"
                    )
                else:
                    combined = text

                self._pending_prompts.appendleft(combined)
                await self.on_event(
                    DriverEvent(
                        kind="state_change",
                        session_id=self.session_id,
                        agent_id=self.agent_id,
                        payload={"state": "RUNNING", "activity": self._activity_label()},
                    )
                )
                self._ensure_prompt_worker()
            finally:
                self._drain_allowed.set()

    async def interrupt_turn(self) -> None:
        await self.flush_message_buffer()
        if self.native_thread_id:
            await self._write_json(
                {
                    "jsonrpc": "2.0",
                    "method": "session/cancel",
                    "params": {"sessionId": self.native_thread_id},
                }
            )
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "PAUSED", "activity": "Cancelled by user"},
            )
        )

    async def resolve_gate(
        self, rpc_req_id: str, decision: GateDecision, feedback: str | None = None
    ) -> None:
        entry = self._pending_permissions.pop(rpc_req_id, None)
        if not entry:
            return
        raw_id, options = entry

        if decision == "acceptForSession" and feedback:
            self._session_approved_commands.add(feedback)

        outcome = self._map_acp_permission_outcome(decision, options)
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "RUNNING", "activity": f"Gate resolved ({decision})"},
            )
        )
        await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"outcome": outcome}})

    @staticmethod
    def _map_acp_permission_outcome(
        decision: GateDecision, options: list[dict[str, Any]]
    ) -> dict[str, Any]:
        if decision == "cancel":
            return {"outcome": "cancelled"}
        preferred_kinds = (
            ["allow_always", "allow_once"]
            if decision == "acceptForSession"
            else ["allow_once", "allow_always"]
            if decision == "accept"
            else ["reject_once", "reject_always"]
        )
        for kind in preferred_kinds:
            for opt in options:
                if opt.get("kind") == kind and opt.get("optionId"):
                    return {"outcome": "selected", "optionId": opt["optionId"]}
        if decision in ("accept", "acceptForSession") and options and options[0].get("optionId"):
            return {"outcome": "selected", "optionId": options[0]["optionId"]}
        return {"outcome": "cancelled"}

    async def stop(self) -> None:
        self._cancel_idle_flush()
        self._pending_prompts.clear()
        self._drain_allowed.set()
        if self._prompt_task and not self._prompt_task.done():
            self._prompt_task.cancel()
        await self._stop_stdio_process()

    async def _handle_rpc_message(self, msg: dict[str, Any]) -> None:
        method = str(msg.get("method") or "")
        params = msg.get("params") or {}

        if "id" in msg and method == "session/request_permission":
            raw_id = msg["id"]
            tool_call = params.get("toolCall") or {}
            options = params.get("options") or []
            title = str(tool_call.get("title") or tool_call.get("kind") or "tool")
            raw_input = tool_call.get("rawInput") or {}
            cmd_str = raw_input.get("CommandLine") or raw_input.get("command") or title
            paths = [str(loc.get("path")) for loc in (tool_call.get("locations") or []) if loc.get("path")]

            if str(cmd_str) in self._session_approved_commands:
                outcome = self._map_acp_permission_outcome("accept", options)
                await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"outcome": outcome}})
                return

            # Auto-approve our own token-scoped in-process session_board MCP coordination tools
            is_trusted_board_mcp = (
                raw_input.get("ServerName") == "session_board"
                and str(raw_input.get("ToolName") or "") in TRUSTED_SESSION_BOARD_TOOLS
            ) or any(
                title
                in (
                    f"session_board_{t}",
                    f"session_board__{t}",
                    f"mcp__session_board__{t}",
                    f"session_board:{t}",
                    f"session_board/{t}",
                )
                for t in TRUSTED_SESSION_BOARD_TOOLS
            )
            if is_trusted_board_mcp:
                outcome = self._map_acp_permission_outcome("acceptForSession", options)
                await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"outcome": outcome}})
                return

            if self.yolo_mode:
                outcome = self._map_acp_permission_outcome("acceptForSession", options)
                await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"outcome": outcome}})
                return

            auto_ok, reason = evaluate_worktree_policy(
                self.worktree_path,
                tool_name=str(tool_call.get("kind") or title),
                command=str(cmd_str) if raw_input.get("CommandLine") or raw_input.get("command") else None,
                paths=paths or None,
                extra_allowed_roots=self.extra_allowed_roots,
                sandbox_escaped=bool(raw_input.get("BypassSandbox")),
                yolo_mode=self.yolo_mode,
            )
            if auto_ok:
                outcome = self._map_acp_permission_outcome("accept", options)
                await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"outcome": outcome}})
                return

            key = str(raw_id)
            self._pending_permissions[key] = (raw_id, options)
            await self.flush_message_buffer()
            await self.on_event(
                DriverEvent(
                    kind="gate_request",
                    session_id=self.session_id,
                    agent_id=self.agent_id,
                    payload={
                        "rpc_req_id": key,
                        "kind": "command" if raw_input.get("CommandLine") or raw_input.get("command") else "permission",
                        "target": {
                            "command": str(cmd_str),
                            "paths": paths,
                            "cwd": str(self.worktree_path),
                            "policy_reason": reason,
                        },
                    },
                )
            )
            return

        if method == "session/update":
            upd = params.get("update") or {}
            utype = str(upd.get("sessionUpdate") or "")
            if utype == "agent_thought_chunk":
                content = upd.get("content") or {}
                delta = str(content.get("text") or "")
                if delta:
                    self._thought_buf.append(delta)
                    # Keep a bounded rolling tail so long reasoning traces never grow memory
                    if len(self._thought_buf) > 32:
                        tail_joined = "".join(self._thought_buf)[-240:]
                        self._thought_buf = [tail_joined]
                now = time.monotonic()
                if self._last_thought_emit == 0.0 or (now - self._last_thought_emit) >= self._thought_emit_interval:
                    self._last_thought_emit = now
                    compact = " ".join("".join(self._thought_buf).split())
                    if len(compact) > 96:
                        compact = "…" + compact[-95:].lstrip()
                    activity = f"Thinking: {compact}" if compact else "Thinking…"
                    await self.on_event(
                        DriverEvent(
                            kind="state_change",
                            session_id=self.session_id,
                            agent_id=self.agent_id,
                            payload={"state": "RUNNING", "activity": activity},
                        )
                    )
            elif utype == "agent_message_chunk":
                self._thought_buf.clear()
                self._last_thought_emit = 0.0
                content = upd.get("content") or {}
                delta = str(content.get("text") or "")
                if delta:
                    self._message_buf.append(delta)
                    await self.on_event(
                        DriverEvent("text_delta", self.session_id, self.agent_id, {"delta": delta})
                    )
                    self._schedule_idle_flush()
            elif utype in ("tool_call", "tool_call_update"):
                if utype == "tool_call":
                    self._thought_buf.clear()
                    self._last_thought_emit = 0.0
                    await self.flush_message_buffer()
                await self.on_event(
                    DriverEvent(
                        "tool_use" if utype == "tool_call" else "tool_result",
                        self.session_id,
                        self.agent_id,
                        {"name": upd.get("title") or upd.get("kind") or "tool", "update": upd},
                    )
                )
            elif utype == "usage_update":
                used = upd.get("used")
                size = upd.get("size")
                if isinstance(used, int) and isinstance(size, int) and size > 0:
                    self.last_context_usage = {"used": used, "size": size}
