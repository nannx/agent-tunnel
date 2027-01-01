"""Outbound Worker Link Client (Desktop -> 24/7 Edge Staging Gateway over WSS).

Keeps the heavy desktop server 100% private behind loopback (`127.0.0.1:8443`) with zero
inbound ports or Tailscale ACL exceptions needed from the Raspberry Pi gateway.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from typing import Any

import httpx
import websockets

from backend.config import Settings
from backend.store import EventStore

logger = logging.getLogger(__name__)


def derive_worker_link_ws_url(gateway_base_url: str | None) -> str | None:
    if not gateway_base_url or not gateway_base_url.strip():
        return None
    base = gateway_base_url.strip().rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    elif base.startswith(("ws://", "wss://")):
        ws_base = base
    else:
        return None
    return f"{ws_base}/internal/worker/link"


class WorkerLinkClient:
    """Maintains an outbound WSS tunnel from the Desktop server to the 24/7 Gateway."""

    def __init__(
        self,
        *,
        app: Any,
        settings: Settings,
        store: EventStore,
    ) -> None:
        self.app = app
        self.settings = settings
        self.store = store
        self._task: asyncio.Task[None] | None = None
        self._reconnect_event = asyncio.Event()
        self._active_ws: Any = None
        self._send_lock = asyncio.Lock()
        self._shutting_down = False
        self._asgi_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://worker.local",
            timeout=60.0,
        )
        self._heartbeat_interval_sec = 8.0

    @property
    def enabled(self) -> bool:
        return bool(derive_worker_link_ws_url(self.settings.gateway_base_url))

    def start(self) -> None:
        if not self.enabled:
            logger.info("WorkerLink disabled (no gateway_base_url configured)")
            return
        logger.info("WorkerLink starting -> %s", derive_worker_link_ws_url(self.settings.gateway_base_url))
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_loop())

    def notify_resume(self) -> None:
        """Immediately wake reconnect backoff after S3 resume and force-drop any stale pre-S3 socket."""
        self._reconnect_event.set()
        ws = self._active_ws
        if ws is not None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            async def _drop_stale(sock: Any) -> None:
                try:
                    await sock.close(code=1001, reason="system_resume")
                except Exception:
                    pass
            loop.create_task(_drop_stale(ws))

    async def notify_sleeping(self, next_wake_at: float | None = None) -> None:
        ws = self._active_ws
        if ws is None:
            return
        try:
            async with self._send_lock:
                await ws.send(
                    json.dumps({"type": "worker_sleeping", "next_wake_at": next_wake_at})
                )
        except Exception:
            pass

    async def shutdown(self) -> None:
        self._shutting_down = True
        self._reconnect_event.set()
        ws = self._active_ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        await self._asgi_client.aclose()

    async def _send_json(self, ws: Any, payload: dict[str, Any]) -> None:
        async with self._send_lock:
            await ws.send(json.dumps(payload))

    async def _run_loop(self) -> None:
        url = derive_worker_link_ws_url(self.settings.gateway_base_url)
        if not url:
            return
        backoff = 1.0
        while not self._shutting_down:
            self._reconnect_event.clear()
            headers: dict[str, str] = {}
            token = self.settings.gateway_token or self.settings.wake_service_token
            if token:
                headers["X-Gateway-Token"] = token
                headers["X-Wake-Token"] = token
            try:
                async with websockets.connect(
                    url,
                    additional_headers=headers,
                    ping_interval=20,
                    ping_timeout=15,
                    max_size=16 * 1024 * 1024,
                ) as ws:
                    self._active_ws = ws
                    backoff = 1.0
                    logger.info("Connected outbound worker link to %s", url)
                    await self._drive_session(ws)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("Outbound worker link error (%s): %s", url, exc)
            finally:
                self._active_ws = None
            if self._shutting_down:
                return
            try:
                await asyncio.wait_for(self._reconnect_event.wait(), timeout=backoff)
                backoff = 1.0
            except asyncio.TimeoutError:
                backoff = min(15.0, backoff * 1.8)

    async def _drive_session(self, ws: Any) -> None:
        # Expect gateway_hello with since_seq
        raw_hello = await asyncio.wait_for(ws.recv(), timeout=10.0)
        hello = json.loads(raw_hello) if isinstance(raw_hello, (str, bytes)) else {}
        since_seq = int(hello.get("since_seq", 0) or 0) if isinstance(hello, dict) else 0

        stream_task = asyncio.create_task(self._stream_pump(ws, since_seq))
        ping_task = asyncio.create_task(self._heartbeat_loop(ws))
        rpc_tasks: set[asyncio.Task[None]] = set()
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw) if isinstance(raw, str) else json.loads(raw.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "http_request":
                    t = asyncio.create_task(self._handle_http_request(ws, msg))
                    rpc_tasks.add(t)
                    t.add_done_callback(rpc_tasks.discard)
        finally:
            ping_task.cancel()
            stream_task.cancel()
            for t in list(rpc_tasks):
                t.cancel()
            await asyncio.gather(ping_task, stream_task, *rpc_tasks, return_exceptions=True)

    async def _heartbeat_loop(self, ws: Any) -> None:
        try:
            while not self._shutting_down:
                await asyncio.sleep(self._heartbeat_interval_sec)
                await self._send_json(ws, {"type": "ping"})
        except asyncio.CancelledError:
            return
        except Exception:
            return

    async def _stream_pump(self, ws: Any, since_seq: int) -> None:
        live_q = self.store.subscribe_live()
        live_task: asyncio.Task[None] | None = None

        async def _live_forward() -> None:
            try:
                while True:
                    frame = await live_q.get()
                    await self._send_json(ws, {"type": "stream_frame", "frame": frame})
            except (asyncio.CancelledError, Exception):
                return

        cursor = since_seq
        try:
            if cursor > self.store.latest_seq:
                cursor = 0
                await self._send_json(
                    ws,
                    {
                        "type": "stream_frame",
                        "frame": {"kind": "cursor_reset", "latest_seq": self.store.latest_seq},
                    },
                )
            while True:
                batch = await self.store.get_events_since(
                    cursor, only_mobile_visible=True, limit=200
                )
                for ev in batch:
                    await self._send_json(
                        ws, {"type": "stream_frame", "frame": ev.model_dump()}
                    )
                    cursor = ev.seq_id
                if live_task is None and len(batch) < 200:
                    while not live_q.empty():
                        try:
                            live_q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    live_task = asyncio.create_task(_live_forward())
                await self.store.wait_for_events(cursor, timeout=20.0)
                if self.store.latest_seq == cursor:
                    await self._send_json(
                        ws,
                        {
                            "type": "stream_frame",
                            "frame": {"kind": "heartbeat", "latest_seq": cursor},
                        },
                    )
        except asyncio.CancelledError:
            return
        finally:
            if live_task is not None:
                live_task.cancel()
                await asyncio.gather(live_task, return_exceptions=True)
            self.store.unsubscribe_live(live_q)

    async def _handle_http_request(self, ws: Any, msg: dict[str, Any]) -> None:
        req_id = str(msg.get("req_id") or "")
        method = str(msg.get("method") or "GET").upper()
        path = str(msg.get("path") or "/")
        query = str(msg.get("query") or "")
        url = f"{path}?{query}" if query else path
        headers = dict(msg.get("headers") or {}) if isinstance(msg.get("headers"), dict) else {}
        token = self.settings.gateway_token or self.settings.wake_service_token
        if token and not any(k.lower() == "x-gateway-token" for k in headers):
            headers["X-Gateway-Token"] = token
        body_b64 = msg.get("body_b64") or ""
        body_bytes = base64.b64decode(body_b64) if body_b64 else b""

        try:
            resp = await self._asgi_client.request(
                method,
                url,
                headers=headers,
                content=body_bytes if body_bytes else None,
            )
            resp_headers = {
                k: v
                for k, v in resp.headers.items()
                if k.lower() not in ("content-length", "transfer-encoding", "content-encoding")
            }
            await self._send_json(
                ws,
                {
                    "type": "http_response",
                    "req_id": req_id,
                    "status": resp.status_code,
                    "headers": resp_headers,
                    "body_b64": base64.b64encode(resp.content).decode("ascii") if resp.content else "",
                },
            )
        except Exception as exc:
            logger.debug("WorkerLink RPC %s %s failed: %s", method, url, exc)
            err_body = json.dumps({"detail": f"Worker dispatch error: {exc}"}).encode("utf-8")
            try:
                await self._send_json(
                    ws,
                    {
                        "type": "http_response",
                        "req_id": req_id,
                        "status": 502,
                        "headers": {"content-type": "application/json"},
                        "body_b64": base64.b64encode(err_body).decode("ascii"),
                    },
                )
            except Exception:
                pass
