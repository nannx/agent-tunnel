"""Shared request context, upstream proxy helpers, and auth dependencies for Gateway routes."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, Response

from gateway.auth import GatewayAuth
from gateway.config import GatewayConfig
from gateway.outbox import OutboxDrainer
from gateway.presign import build_visualize_csp, hydrate_payload_media_urls
from gateway.replicator import UpstreamReplicator
from gateway.store import GatewayStore
from gateway.transport import UpstreamTransport
from gateway.tunnel import WorkerTunnel
from gateway.worker_fsm import WorkerLifecycleManager

logger = logging.getLogger(__name__)

VISUALIZE_CSP = (
    "default-src 'self' 'unsafe-inline' data: blob:; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "frame-ancestors 'self'"
)

HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "content-encoding",
        "content-length",
        "host",
    }
)


@dataclass
class GatewayContext:
    cfg: GatewayConfig
    store: GatewayStore
    auth: GatewayAuth
    worker_tunnel: WorkerTunnel
    transport: UpstreamTransport
    worker_fsm: WorkerLifecycleManager
    replicator: UpstreamReplicator
    outbox: OutboxDrainer

    def verify_client_user(self, request: Request) -> str:
        return self.auth.verify_client_http(request.headers)

    def verify_worker_token(self, request: Request) -> str:
        return self.auth.verify_worker_http(request.headers)

    @staticmethod
    async def json_body(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def is_online(self) -> bool:
        return self.worker_fsm.state == "online"

    @property
    def storage_configured(self) -> bool:
        return bool(self.cfg.storage_public_url and self.cfg.storage_secret)

    def visualize_csp(self) -> str:
        return build_visualize_csp(self.cfg.storage_public_url)

    def hydrate_media_payload(self, session_id: str, payload: Any) -> Any:
        if not self.storage_configured:
            return payload
        return hydrate_payload_media_urls(
            payload,
            public_url=self.cfg.storage_public_url,
            secret=self.cfg.storage_secret,
            session_id=session_id,
            ttl_sec=self.cfg.storage_presign_ttl_sec,
        )

    @staticmethod
    def sanitize_power_payload(power_obj: Any) -> Any:
        if isinstance(power_obj, dict):
            cleaned = dict(power_obj)
            if "wake_service_token" in cleaned:
                cleaned["wake_service_token"] = None
            return cleaned
        return power_obj

    @staticmethod
    def to_response(resp: httpx.Response) -> Response:
        filtered = {k: v for k, v in resp.headers.items() if k.lower() not in HOP_BY_HOP_HEADERS}
        return Response(content=resp.content, status_code=resp.status_code, headers=filtered)

    @staticmethod
    def forwarded_request_headers(request: Request) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        for key in ("content-type", "accept", "x-idempotency-key"):
            val = request.headers.get(key)
            if val:
                hdrs[key] = val
        return hdrs

    async def upstream_request(
        self,
        method: str,
        path: str,
        *,
        query_string: str = "",
        body: Any = None,
        timeout: float = 20.0,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return await self.transport.request(
            method, path, query_string=query_string, headers=headers, body=body, timeout=timeout
        )

    async def cached_session_collections(
        self, session_id: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        fleet_meta = await self.store.get_meta("fleet", {}) or {}
        if not isinstance(fleet_meta, dict):
            return [], []
        gates = [
            g for g in (fleet_meta.get("pending_gates") or [])
            if isinstance(g, dict) and g.get("session_id") == session_id
        ]
        schedules = [
            s for s in (fleet_meta.get("pending_schedules") or [])
            if isinstance(s, dict) and s.get("session_id") == session_id
        ]
        return gates, schedules

    async def try_upstream_get(
        self,
        path: str,
        *,
        query_string: str = "",
        timeout: float = 5.0,
        mark_sleeping_reason: str | None = None,
    ) -> httpx.Response | None:
        """Fetch from upstream only when online; narrow transport errors trigger clean offline fallback."""
        if not self.is_online():
            return None
        try:
            resp = await self.upstream_request("GET", path, query_string=query_string, timeout=timeout)
        except (httpx.HTTPError, OSError) as exc:
            logger.debug("Upstream GET %s unreachable: %s", path, exc)
            if mark_sleeping_reason:
                await self.worker_fsm.mark_sleeping(reason=mark_sleeping_reason)
            return None
        if resp.status_code in (502, 503, 504):
            if mark_sleeping_reason:
                await self.worker_fsm.mark_sleeping(reason=mark_sleeping_reason)
            return None
        return resp

    async def cached_or_upstream(self, key: str, path: str, default: dict[str, Any]) -> Any:
        up = await self.try_upstream_get(path, timeout=5.0, mark_sleeping_reason="upstream_fetch_failed")
        if up is not None and up.status_code == 200:
            try:
                data = up.json()
                await self.store.set_meta(key, data)
                return data
            except ValueError:
                pass
        return await self.store.get_meta(key, default)

    async def try_direct_forward(
        self,
        method: str,
        path: str,
        *,
        query_string: str = "",
        body: Any = None,
        idempotency_key: str,
        timeout: float = 20.0,
    ) -> Response | None:
        if not self.is_online():
            return None
        if await self.store.count_pending_commands() > 0:
            return None
        try:
            resp = await self.upstream_request(
                method,
                path,
                query_string=query_string,
                body=body,
                timeout=timeout,
                headers={"X-Idempotency-Key": idempotency_key},
            )
        except (httpx.HTTPError, OSError) as exc:
            logger.debug("Direct forward %s %s unreachable: %s", method, path, exc)
            await self.worker_fsm.mark_sleeping(reason="upstream_unreachable")
            return None
        if 200 <= resp.status_code < 300:
            self.replicator.trigger_sync()
            return self.to_response(resp)
        if 400 <= resp.status_code < 500:
            return self.to_response(resp)
        if resp.status_code in (502, 503, 504):
            await self.worker_fsm.mark_sleeping(reason="upstream_unreachable")
            return None
        return self.to_response(resp)

    async def forward_or_stage(
        self,
        method: str,
        path: str,
        *,
        query_string: str = "",
        body: Any = None,
        session_id: str | None = None,
        staged_meta: Any = None,
        idempotency_key: str | None = None,
        wake_reason: str = "user_write",
    ) -> Response:
        idem = idempotency_key or f"gw_{uuid.uuid4().hex}"
        direct = await self.try_direct_forward(
            method, path, query_string=query_string, body=body, idempotency_key=idem
        )
        if direct is not None:
            return direct
        cmd = await self.outbox.enqueue_and_stage(
            idem,
            method,
            path,
            query_string=query_string,
            body=body,
            session_id=session_id,
            staged_meta=staged_meta,
            wake_reason=wake_reason,
        )
        return JSONResponse(
            {
                "ok": True,
                "queued": True,
                "command_id": cmd["idempotency_key"],
                "outbox_id": cmd["id"],
                "worker_state": self.worker_fsm.state,
            }
        )

    async def stage_session_write(
        self,
        method: str,
        path: str,
        request: Request,
        *,
        session_id: str | None = None,
        with_body: bool = True,
    ) -> Response:
        body = await self.json_body(request) if with_body else None
        return await self.forward_or_stage(
            method,
            path,
            body=body,
            session_id=session_id,
            idempotency_key=request.headers.get("X-Idempotency-Key"),
        )

    async def proxy_live_or_wake(
        self, method: str, path: str, request: Request, *, wake_reason: str
    ) -> Response:
        if self.is_online():
            body = await request.body()
            try:
                resp = await self.upstream_request(
                    method,
                    path,
                    query_string=request.url.query,
                    headers=self.forwarded_request_headers(request),
                    body=body,
                    timeout=20.0,
                )
                if resp.status_code not in (502, 503, 504):
                    return self.to_response(resp)
            except httpx.HTTPError:
                pass
            await self.worker_fsm.mark_sleeping(reason=f"{wake_reason}_unreachable")
        await self.worker_fsm.ensure_waking(wake_reason)
        return JSONResponse(
            {"detail": "Desktop is waking up — retry shortly", "worker_state": self.worker_fsm.state},
            status_code=503,
        )
