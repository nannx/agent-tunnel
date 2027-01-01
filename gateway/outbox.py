"""Outbox drainer: FIFO delivery of staged commands to the upstream desktop."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from typing import Any, Awaitable, Callable

import httpx

from gateway.config import GatewayConfig
from gateway.store import GatewayStore
from gateway.transport import UpstreamTransport
from gateway.tunnel import WorkerTunnel
from gateway.worker_fsm import WorkerLifecycleManager

logger = logging.getLogger(__name__)


class OutboxDrainer:
    def __init__(
        self,
        config: GatewayConfig,
        store: GatewayStore,
        worker_fsm: WorkerLifecycleManager,
        *,
        transport: UpstreamTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
        on_delivered: Callable[[dict, Any], Awaitable[None] | None] | None = None,
        worker_tunnel: Any = None,
    ) -> None:
        self.config = config
        self.store = store
        self.worker_fsm = worker_fsm
        self._owns_transport = transport is None
        self.transport = transport or UpstreamTransport(
            config, worker_tunnel or WorkerTunnel(), http_client=http_client
        )
        self.on_delivered = on_delivered
        self._wake_event = asyncio.Event()
        self._drain_task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        await self.store.reset_stuck_sending_commands()
        self._running = True
        self._drain_task = asyncio.create_task(self._drain_loop())
        self._wake_event.set()

    async def shutdown(self) -> None:
        self._running = False
        self._wake_event.set()
        if self._drain_task and not self._drain_task.done():
            self._drain_task.cancel()
            await asyncio.gather(self._drain_task, return_exceptions=True)
        if self._owns_transport:
            await self.transport.close()

    def notify(self) -> None:
        self._wake_event.set()

    def _broadcast_outbox_update(
        self,
        cmd: dict[str, Any],
        *,
        status: str,
        error: str | None = None,
    ) -> None:
        frame: dict[str, Any] = {
            "kind": "outbox_updated",
            "command": cmd,
            "command_id": cmd["id"],
            "idempotency_key": cmd["idempotency_key"],
            "session_id": cmd.get("session_id"),
            "path": cmd["path"],
            "status": status,
            "queued_commands": self.store.pending_command_count,
        }
        if error is not None:
            frame["error"] = error
        self.store.broadcast(frame)

    async def enqueue_and_stage(
        self,
        idempotency_key: str,
        method: str,
        path: str,
        *,
        query_string: str = "",
        body: Any = None,
        session_id: str | None = None,
        staged_meta: Any = None,
        wake_reason: str = "outbox_enqueue",
    ) -> dict:
        cmd, is_new = await self.store.enqueue_command_with_status(
            idempotency_key, method, path,
            query_string=query_string, body=body, session_id=session_id, staged_meta=staged_meta,
        )
        if is_new:
            self._broadcast_outbox_update(cmd, status=cmd["status"])
            if path.rstrip("/").endswith("/steer"):
                self.store.broadcast({"kind": "staged_chat", "command": cmd, "session_id": session_id, "body": body})
        if cmd["status"] in ("QUEUED", "SENDING"):
            if self.worker_fsm.state != "online":
                await self.worker_fsm.ensure_waking(wake_reason)
            self.notify()
        return cmd

    async def _drain_loop(self) -> None:
        while self._running:
            self._wake_event.clear()
            try:
                while self.worker_fsm.state == "online":
                    cmd = await self.store.claim_next_queued_command()
                    if not cmd:
                        break
                    outcome = await self._deliver_one(cmd)
                    if outcome == "requeue":
                        break
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=1.0)
                except TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("outbox drain loop iteration failed")
                await asyncio.sleep(1.0)

    async def _deliver_one(self, cmd: dict) -> str:
        headers = {"X-Idempotency-Key": cmd["idempotency_key"]}
        body = cmd.get("body")
        try:
            resp = await self.transport.request(
                cmd["method"],
                cmd["path"],
                query_string=cmd.get("query_string") or "",
                headers=headers,
                body=body,
                timeout=30.0,
            )
        except (httpx.HTTPError, OSError) as exc:
            await self.store.requeue_command(cmd["id"], str(exc))
            await self.worker_fsm.mark_sleeping(reason="upstream_unreachable")
            await self.worker_fsm.ensure_waking("outbox_retry")
            return "requeue"
        except Exception as exc:
            logger.exception("Unexpected error delivering outbox command %s", cmd["id"])
            await self.store.requeue_command(cmd["id"], str(exc))
            return "requeue"
        if 200 <= resp.status_code < 300:
            try:
                resp_json = resp.json()
            except (ValueError, json.JSONDecodeError):
                resp_json = {"text": resp.text}
            await self.store.mark_command_delivered(cmd["id"], resp_json)
            if cmd["path"] == "/api/v1/sessions":
                sid = (resp_json.get("session") or {}).get("id") if isinstance(resp_json, dict) else cmd.get("session_id")
                if sid:
                    await self.store.clear_provisional_session(sid)
            self._broadcast_outbox_update(cmd, status="DELIVERED")
            if self.on_delivered:
                try:
                    res = self.on_delivered(cmd, resp_json)
                    if inspect.isawaitable(res):
                        await res
                except Exception:
                    logger.exception("on_delivered callback failed")
            return "delivered"
        if 400 <= resp.status_code < 500 and resp.status_code not in (408, 429):
            err_msg = f"{resp.status_code}: {resp.text[:500]}"
            await self.store.mark_command_failed(cmd["id"], err_msg)
            if cmd["path"] == "/api/v1/sessions" and cmd.get("session_id"):
                sid = str(cmd["session_id"])
                await self.store.cancel_pending_commands_for_session(sid)
                await self.store.prune_session_artifacts(sid)
            self._broadcast_outbox_update(cmd, status="FAILED", error=err_msg)
            return "failed"
        # 502/503/504 and other 5xx: worker likely gone, requeue and wake again
        await self.store.requeue_command(cmd["id"], f"{resp.status_code}: {resp.text[:500]}")
        await self.worker_fsm.mark_sleeping(reason="upstream_unreachable")
        await self.worker_fsm.ensure_waking("outbox_retry")
        return "requeue"
