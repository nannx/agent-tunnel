"""First-party bidirectional JSON-RPC 2.0 driver for `codex app-server --stdio`."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

from backend.drivers.base import (
    SUBPROCESS_STREAM_LIMIT,
    AgentDriver,
    DriverEvent,
    EventCallback,
    evaluate_worktree_policy,
    read_jsonl_line,
)
from backend.linux_supervisor import make_subprocess_preexec, terminate_process_group
from backend.models import GateDecision

logger = logging.getLogger(__name__)


class CodexAppServerDriver(AgentDriver):
    """Drives `codex app-server --stdio` with native turn/steer, review/start & approval gates."""

    def __init__(
        self,
        *,
        codex_bin: str,
        model: str | None = None,
        extra_args: list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.codex_bin = codex_bin
        self.model = model
        self.extra_args = extra_args or []
        self.proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_rpc_id = 1
        self._pending_calls: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._pending_server_requests: dict[str, tuple[Any, str]] = {}
        self._session_approved_commands: set[str] = set()
        self._active_turn_id: str | None = None
        self._message_buf: list[str] = []
        self._flushed_item_text: str = ""

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc and self.proc.returncode is None else None

    async def start(self) -> None:
        cmd = [
            self.codex_bin,
            "app-server",
            "--stdio",
            "-c",
            f'mcp_servers.session_board.url="{self.mcp_url}"',
            "-c",
            'mcp_servers.session_board.bearer_token_env_var="TUNNEL_MCP_TOKEN"',
            *self.extra_args,
        ]
        env = {**os.environ, "TUNNEL_MCP_TOKEN": self.mcp_token}
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=SUBPROCESS_STREAM_LIMIT,
            cwd=str(self.worktree_path),
            env=env,
            preexec_fn=make_subprocess_preexec(),
        )
        self._reader_task = asyncio.create_task(self._read_stdout_loop())
        self._stderr_task = asyncio.create_task(self._read_stderr_loop())

        await self._rpc_call(
            "initialize",
            {"clientInfo": {"name": "agent-tunnel", "version": "0.1.0"}},
        )
        thread_params: dict[str, Any] = {
            "cwd": str(self.worktree_path),
            "sandbox": "danger-full-access" if self.yolo_mode else "workspace-write",
            "approvalPolicy": "never" if self.yolo_mode else "on-request",
        }
        if self.model:
            thread_params["model"] = self.model
        res = await self._rpc_call("thread/start", thread_params)
        thread_obj = res.get("thread") or {}
        self.native_thread_id = str(thread_obj.get("id") or res.get("threadId") or "")
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "IDLE", "native_thread_id": self.native_thread_id},
            )
        )

    async def send_turn(self, text: str) -> None:
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "RUNNING", "activity": "Starting turn"},
            )
        )
        res = await self._rpc_call(
            "turn/start",
            {
                "threadId": self.native_thread_id,
                "input": [{"type": "text", "text": text}],
            },
        )
        turn_obj = res.get("turn") or {}
        self._active_turn_id = turn_obj.get("id") or res.get("turnId")

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        if hard_interrupt:
            await self.interrupt_turn()
            await self.send_turn(text)
            return
        try:
            await self._rpc_call(
                "turn/steer",
                {
                    "threadId": self.native_thread_id,
                    "turnId": self._active_turn_id,
                    "input": [{"type": "text", "text": text}],
                },
            )
        except Exception:
            # If no turn is actively running, start a fresh turn instead.
            await self.send_turn(text)

    async def flush_message_buffer(self) -> None:
        """Atomically drain buffered streaming text and emit a persisted `message` event."""
        if not self._message_buf:
            return
        text = "".join(self._message_buf)
        self._message_buf.clear()
        self._flushed_item_text += text
        if text.strip():
            await self.on_event(
                DriverEvent("message", self.session_id, self.agent_id, {"text": text})
            )

    async def interrupt_turn(self) -> None:
        await self.flush_message_buffer()
        if not self.native_thread_id:
            return
        try:
            await self._rpc_call(
                "turn/interrupt",
                {"threadId": self.native_thread_id, "turnId": self._active_turn_id},
            )
        except Exception as exc:
            logger.debug("codex turn/interrupt note: %s", exc)
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "PAUSED", "activity": "Interrupted by user"},
            )
        )

    async def start_review(self, instructions: str) -> None:
        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "RUNNING", "activity": "Running Codex native review"},
            )
        )
        await self._rpc_call(
            "review/start",
            {
                "threadId": self.native_thread_id,
                "target": {"type": "custom", "instructions": instructions},
            },
        )

    async def resolve_gate(
        self, rpc_req_id: str, decision: GateDecision, feedback: str | None = None
    ) -> None:
        entry = self._pending_server_requests.pop(rpc_req_id, None)
        if not entry:
            return
        raw_id, method = entry

        if method == "item/tool/requestUserInput":
            result: dict[str, Any] = {
                "answers": {"response": {"answers": [feedback or decision]}}
            }
        elif method in ("item/commandExecution/requestApproval", "execCommandApproval"):
            if decision == "acceptForSession" and feedback:
                self._session_approved_commands.add(feedback)
            result = {"decision": decision}
        elif method in ("item/fileChange/requestApproval", "applyPatchApproval"):
            mapped = "accept" if decision in ("accept", "acceptForSession") else decision
            result = {"decision": mapped}
        else:
            result = {"decision": decision}

        await self.on_event(
            DriverEvent(
                kind="state_change",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"state": "RUNNING", "activity": f"Gate resolved ({decision})"},
            )
        )
        await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": result})

    async def stop(self) -> None:
        if self.proc and self.proc.stdin:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        if self.proc:
            await terminate_process_group(self.proc, grace_seconds=2.5)
        for task in (self._reader_task, self._stderr_task):
            if task and not task.done():
                task.cancel()
        for fut in self._pending_calls.values():
            if not fut.done():
                fut.cancel()
        self._pending_calls.clear()

    # -----------------------------------------------------------------------
    # JSON-RPC 2.0 Framing & Event Dispatch
    # -----------------------------------------------------------------------

    async def _write_json(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise RuntimeError("Codex subprocess stdin is closed")
        line = (json.dumps(msg, separators=(",", ":")) + "\n").encode("utf-8")
        async with self._write_lock:
            self.proc.stdin.write(line)
            await self.proc.stdin.drain()

    async def _rpc_call(
        self, method: str, params: dict[str, Any], timeout: float = 30.0
    ) -> dict[str, Any]:
        req_id = self._next_rpc_id
        self._next_rpc_id += 1
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_calls[req_id] = fut
        await self._write_json({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        return await asyncio.wait_for(fut, timeout=timeout)

    async def _read_stdout_loop(self) -> None:
        assert self.proc and self.proc.stdout
        try:
            while True:
                raw_line = await read_jsonl_line(self.proc.stdout)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    await self.on_event(
                        DriverEvent("raw_stderr", self.session_id, self.agent_id, {"line": line})
                    )
                    continue
                await self._handle_rpc_message(msg)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("Codex stdout loop crashed (%s/%s)", self.session_id, self.agent_id)
            await self.on_event(
                DriverEvent("error", self.session_id, self.agent_id, {"error": str(exc)})
            )

    async def _read_stderr_loop(self) -> None:
        assert self.proc and self.proc.stderr
        try:
            while True:
                raw_line = await read_jsonl_line(self.proc.stderr)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    await self.on_event(
                        DriverEvent("raw_stderr", self.session_id, self.agent_id, {"line": line})
                    )
        except asyncio.CancelledError:
            return

    async def _handle_rpc_message(self, msg: dict[str, Any]) -> None:
        # 1. Response to one of our ClientRequests
        if "id" in msg and "method" not in msg:
            req_id = msg["id"]
            fut = self._pending_calls.pop(req_id, None)
            if fut and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    fut.set_exception(RuntimeError(str(msg["error"])))
                else:
                    fut.set_result(msg.get("result") or {})
            return

        method = str(msg.get("method", ""))
        params = msg.get("params") or {}

        # 2. ServerRequest expecting a JSON-RPC response on stdin
        if "id" in msg and method:
            await self._handle_server_request(msg["id"], method, params)
            return

        # 3. ServerNotification (streaming updates)
        await self._handle_notification(method, params)

    async def _handle_server_request(
        self, raw_id: Any, method: str, params: dict[str, Any]
    ) -> None:
        rpc_key = str(raw_id)
        if method in ("item/commandExecution/requestApproval", "execCommandApproval"):
            raw_cmd = params.get("command") or params.get("parsedCmd") or ""
            cmd_str = " ".join(raw_cmd) if isinstance(raw_cmd, list) else str(raw_cmd)
            cwd = str(params.get("cwd") or self.worktree_path)
            escaped = bool(params.get("additionalPermissions") or params.get("sandboxEscaped"))

            if cmd_str in self._session_approved_commands:
                await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"decision": "accept"}})
                return

            auto_ok, reason = evaluate_worktree_policy(
                self.worktree_path,
                tool_name="run_command",
                command=cmd_str,
                paths=[cwd],
                sandbox_escaped=escaped,
                yolo_mode=self.yolo_mode,
            )
            if auto_ok:
                await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"decision": "accept"}})
                return

            self._pending_server_requests[rpc_key] = (raw_id, method)
            await self.flush_message_buffer()
            await self.on_event(
                DriverEvent(
                    kind="gate_request",
                    session_id=self.session_id,
                    agent_id=self.agent_id,
                    payload={
                        "rpc_req_id": rpc_key,
                        "kind": "command",
                        "target": {"command": cmd_str, "cwd": cwd, "policy_reason": reason},
                    },
                )
            )
            return

        if method in ("item/fileChange/requestApproval", "applyPatchApproval"):
            changes = params.get("fileChanges") or {}
            paths = list(changes.keys()) if isinstance(changes, dict) else []
            auto_ok, reason = evaluate_worktree_policy(
                self.worktree_path, tool_name="apply_patch", paths=paths, yolo_mode=self.yolo_mode
            )
            if auto_ok:
                await self._write_json({"jsonrpc": "2.0", "id": raw_id, "result": {"decision": "accept"}})
                return
            self._pending_server_requests[rpc_key] = (raw_id, method)
            await self.on_event(
                DriverEvent(
                    kind="gate_request",
                    session_id=self.session_id,
                    agent_id=self.agent_id,
                    payload={
                        "rpc_req_id": rpc_key,
                        "kind": "file_change",
                        "target": {"paths": paths, "reason": params.get("reason") or reason},
                    },
                )
            )
            return

        if method == "item/tool/requestUserInput":
            self._pending_server_requests[rpc_key] = (raw_id, method)
            await self.on_event(
                DriverEvent(
                    kind="user_input_request",
                    session_id=self.session_id,
                    agent_id=self.agent_id,
                    payload={
                        "rpc_req_id": rpc_key,
                        "questions": params.get("questions") or [],
                    },
                )
            )
            return

        # Default fallback for unknown approval requests: gate on mobile safely
        self._pending_server_requests[rpc_key] = (raw_id, method)
        await self.on_event(
            DriverEvent(
                kind="gate_request",
                session_id=self.session_id,
                agent_id=self.agent_id,
                payload={"rpc_req_id": rpc_key, "kind": "permission", "target": {"method": method, "params": params}},
            )
        )

    async def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        if method in ("item/agentMessage/delta", "agentMessage/delta"):
            delta = str(params.get("delta") or params.get("text") or "")
            if delta:
                self._message_buf.append(delta)
                await self.on_event(
                    DriverEvent("text_delta", self.session_id, self.agent_id, {"delta": delta})
                )
        elif method in ("item/started", "item/updated"):
            item = params.get("item") or params
            itype = str(item.get("type") or method)
            if method == "item/started" and itype != "agentMessage":
                await self.flush_message_buffer()
            await self.on_event(
                DriverEvent("tool_use", self.session_id, self.agent_id, {"name": itype, "item": item})
            )
        elif method == "item/completed":
            item = params.get("item") or params
            if item.get("type") == "agentMessage":
                raw_text = str(item.get("text") or "")
                buf_text = "".join(self._message_buf)
                self._message_buf.clear()
                flushed = self._flushed_item_text
                self._flushed_item_text = ""
                if flushed and raw_text.startswith(flushed):
                    text = raw_text[len(flushed):]
                elif flushed and not buf_text:
                    text = ""
                else:
                    text = raw_text or buf_text
                if text.strip():
                    await self.on_event(
                        DriverEvent("message", self.session_id, self.agent_id, {"text": text})
                    )
            else:
                await self.on_event(
                    DriverEvent("tool_result", self.session_id, self.agent_id, {"item": item})
                )
        elif method == "turn/completed":
            await self.flush_message_buffer()
            self._flushed_item_text = ""
            await self.on_event(
                DriverEvent("turn_complete", self.session_id, self.agent_id, {"params": params})
            )
        elif method == "error":
            await self.on_event(
                DriverEvent("error", self.session_id, self.agent_id, {"error": str(params)})
            )
