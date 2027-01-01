"""Bidirectional Worker Tunnel over outbound Desktop -> Gateway WebSocket.

Allows the Gateway (e.g. a Tailscale-tagged Raspberry Pi with no inbound access to Desktop)
to proxy HTTP requests, drain the outbox, and receive real-time seq_id + ephemeral stream
frames over a single Desktop-initiated WebSocket connection (`WSS /internal/worker/link`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import uuid
from typing import Any, Awaitable, Callable

import httpx
from fastapi import WebSocket, WebSocketDisconnect

logger = logging.getLogger(__name__)


class WorkerTunnel:
    """Manages the active outbound WebSocket session from the Heavy Worker Server."""

    def __init__(self, *, heartbeat_timeout_sec: float = 25.0) -> None:
        self._ws: WebSocket | None = None
        self._send_lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[httpx.Response]] = {}
        self.heartbeat_timeout_sec = max(0.1, float(heartbeat_timeout_sec))

    @property
    def is_connected(self) -> bool:
        return self._ws is not None

    async def send_json(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None:
            raise httpx.ConnectError("Worker tunnel is not connected")
        async with self._send_lock:
            if self._ws is not ws:
                raise httpx.ConnectError("Worker tunnel disconnected")
            await ws.send_json(payload)

    async def request(
        self,
        method: str,
        path: str,
        *,
        query_string: str = "",
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout: float = 20.0,
    ) -> httpx.Response:
        if self._ws is None:
            raise httpx.ConnectError("Worker tunnel is not connected")

        req_headers = dict(headers or {})
        raw_body = b""
        if isinstance(body, (dict, list)):
            raw_body = json.dumps(body).encode("utf-8")
            if not any(k.lower() == "content-type" for k in req_headers):
                req_headers["Content-Type"] = "application/json"
        elif isinstance(body, str) and body:
            raw_body = body.encode("utf-8")
        elif isinstance(body, bytes):
            raw_body = body

        req_id = f"rpc_{uuid.uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[httpx.Response] = loop.create_future()
        self._pending[req_id] = fut

        try:
            await self.send_json(
                {
                    "type": "http_request",
                    "req_id": req_id,
                    "method": method.upper(),
                    "path": path,
                    "query": query_string or "",
                    "headers": req_headers,
                    "body_b64": base64.b64encode(raw_body).decode("ascii") if raw_body else "",
                }
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise httpx.ReadTimeout(f"Worker tunnel request timed out: {method} {path}") from exc
        except httpx.HTTPError:
            raise
        except Exception as exc:
            raise httpx.ConnectError(f"Worker tunnel request failed: {exc}") from exc
        finally:
            self._pending.pop(req_id, None)

    def _fail_all_pending(self, reason: str) -> None:
        for req_id, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_exception(httpx.ConnectError(reason))
            self._pending.pop(req_id, None)

    async def handle_connection(
        self,
        ws: WebSocket,
        *,
        since_seq: int,
        on_connected: Callable[[], Awaitable[None]],
        on_frame: Callable[[dict[str, Any]], Awaitable[None]],
        on_sleeping: Callable[[float | None], Awaitable[None]],
        on_disconnected: Callable[[], Awaitable[None]],
    ) -> None:
        """Accept and drive a Desktop worker tunnel WebSocket until it closes."""
        await ws.accept()
        # Replace any stale prior connection cleanly
        old_ws = self._ws
        self._ws = ws
        if old_ws is not None and old_ws is not ws:
            self._fail_all_pending("Replaced by new worker tunnel")
            try:
                await old_ws.close(code=1001)
            except Exception:
                pass

        try:
            logger.info("WorkerTunnel connected (since_seq=%s)", since_seq)
            await self.send_json({"type": "gateway_hello", "since_seq": int(since_seq)})
            await on_connected()

            while True:
                try:
                    msg = await asyncio.wait_for(
                        ws.receive_json(), timeout=self.heartbeat_timeout_sec
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "WorkerTunnel heartbeat timed out after %.1fs (silent S3/network drop); closing",
                        self.heartbeat_timeout_sec,
                    )
                    try:
                        await ws.close(code=1001)
                    except Exception:
                        pass
                    break
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "http_response":
                    req_id = str(msg.get("req_id") or "")
                    fut = self._pending.get(req_id)
                    if fut and not fut.done():
                        raw_b64 = msg.get("body_b64") or ""
                        content = base64.b64decode(raw_b64) if raw_b64 else b""
                        status = int(msg.get("status") or 200)
                        resp_headers = msg.get("headers") if isinstance(msg.get("headers"), dict) else {}
                        req = httpx.Request("GET", "http://worker.tunnel/")
                        fut.set_result(
                            httpx.Response(status_code=status, headers=resp_headers, content=content, request=req)
                        )
                elif mtype == "stream_frame":
                    frame = msg.get("frame")
                    if isinstance(frame, dict):
                        try:
                            await on_frame(frame)
                        except Exception:
                            logger.debug("WorkerTunnel on_frame error", exc_info=True)
                elif mtype == "worker_sleeping":
                    nxt = msg.get("next_wake_at")
                    await on_sleeping(float(nxt) if isinstance(nxt, (int, float)) else None)
                elif mtype == "ping":
                    await self.send_json({"type": "pong"})
        except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError, ConnectionError, OSError):
            pass
        except Exception:
            logger.debug("WorkerTunnel loop ended unexpectedly", exc_info=True)
        finally:
            if self._ws is ws:
                self._ws = None
                self._fail_all_pending("Worker tunnel disconnected")
                try:
                    await on_disconnected()
                except Exception:
                    logger.debug("WorkerTunnel on_disconnected error", exc_info=True)
