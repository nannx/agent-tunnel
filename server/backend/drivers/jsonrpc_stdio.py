"""Shared bidirectional JSON-RPC 2.0 over stdio subprocess base class for ACP & Codex drivers."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from backend.drivers.base import (
    SUBPROCESS_STREAM_LIMIT,
    AgentDriver,
    DriverEvent,
    read_jsonl_line,
)
from backend.linux_supervisor import make_subprocess_preexec, terminate_process_group

logger = logging.getLogger(__name__)


class JsonRpcStdioDriver(AgentDriver):
    """Shared JSON-RPC 2.0 stdio transport: subprocess lifecycle, framing, RPC futures, and EOF propagation."""

    _driver_label: str = "JSON-RPC"

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._write_lock = asyncio.Lock()
        self._next_rpc_id = 1
        self._pending_calls: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._session_approved_commands: set[str] = set()

    @property
    def pid(self) -> int | None:
        return self.proc.pid if self.proc and self.proc.returncode is None else None

    async def _spawn_stdio_process(self, cmd: list[str], env: dict[str, str]) -> None:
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

    async def _stop_stdio_process(self) -> None:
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

    async def stop(self) -> None:
        await self._stop_stdio_process()

    async def _write_json(self, msg: dict[str, Any]) -> None:
        if not self.proc or not self.proc.stdin:
            raise RuntimeError(f"{self._driver_label} subprocess stdin is closed")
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
                await self._dispatch_rpc_frame(msg)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception(
                "%s stdout loop crashed (%s/%s)", self._driver_label, self.session_id, self.agent_id
            )
            await self.on_event(
                DriverEvent("error", self.session_id, self.agent_id, {"error": str(exc)})
            )
        finally:
            # Fail any in-flight RPC futures immediately on unexpected subprocess EOF/crash
            # so callers and GPU turn leases never hang until timeout.
            if self._pending_calls:
                err = RuntimeError(f"{self._driver_label} subprocess closed stdout unexpectedly")
                for fut in list(self._pending_calls.values()):
                    if not fut.done():
                        fut.set_exception(err)
                self._pending_calls.clear()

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

    async def _dispatch_rpc_frame(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" not in msg:
            fut = self._pending_calls.pop(msg["id"], None)
            if fut and not fut.done():
                if msg.get("error") is not None:
                    fut.set_exception(RuntimeError(str(msg["error"])))
                else:
                    fut.set_result(msg.get("result") or {})
            return
        await self._handle_rpc_message(msg)

    async def _handle_rpc_message(self, msg: dict[str, Any]) -> None:
        raise NotImplementedError
