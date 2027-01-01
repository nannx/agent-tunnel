"""Internal worker link, Wake-on-LAN compatibility, and gateway control routes."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Request, WebSocket

from gateway.routes.context import GatewayContext


def build_worker_router(ctx: GatewayContext) -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------------
    # Internal worker routes
    # ------------------------------------------------------------------

    @router.post("/internal/worker/hello")
    async def worker_hello(request: Request, _w: str = Depends(ctx.verify_worker_token)) -> dict[str, Any]:
        body = await ctx.json_body(request)
        await ctx.worker_fsm.mark_online(reason=str(body.get("reason", "worker_hello")))
        return {"ok": True, "worker_state": ctx.worker_fsm.state}

    @router.post("/internal/worker/sleeping")
    async def worker_sleeping(request: Request, _w: str = Depends(ctx.verify_worker_token)) -> dict[str, Any]:
        body = await ctx.json_body(request)
        nxt = body.get("next_wake_at")
        await ctx.worker_fsm.mark_sleeping(
            next_wake_at=float(nxt) if isinstance(nxt, (int, float)) else None,
            reason="worker_sleeping",
        )
        return {"ok": True, "worker_state": ctx.worker_fsm.state}

    @router.websocket("/internal/worker/link")
    async def worker_link_ws(ws: WebSocket) -> None:
        ok, _code, _detail, _principal = ctx.auth.check_worker_headers(ws.headers)
        if not ok:
            await ws.close(code=4401)
            return

        async def _on_connected() -> None:
            await ctx.worker_fsm.mark_online(reason="worker_link")
            asyncio.create_task(ctx.replicator.sync_fleet_now())

        async def _on_sleeping(nxt: float | None) -> None:
            await ctx.worker_fsm.mark_sleeping(next_wake_at=nxt, reason="worker_link_sleeping")

        async def _on_disconnected() -> None:
            if ctx.worker_fsm.state == "online":
                await ctx.worker_fsm.mark_sleeping(reason="worker_link_closed")

        await ctx.worker_tunnel.handle_connection(
            ws,
            since_seq=ctx.store.latest_seq,
            on_connected=_on_connected,
            on_frame=ctx.replicator._handle_frame,
            on_sleeping=_on_sleeping,
            on_disconnected=_on_disconnected,
        )

    # ------------------------------------------------------------------
    # Wake backwards-compat
    # ------------------------------------------------------------------

    @router.get("/wake")
    @router.get("/wake/health")
    async def wake_health(_u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "agent-tunnel-gateway",
            **ctx.worker_fsm.snapshot(),
            "desktop_macs": ctx.cfg.desktop_macs,
            "broadcast_addrs": ctx.cfg.broadcast_addrs,
        }

    @router.post("/wake")
    async def wake_post(request: Request, _u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        body = await ctx.json_body(request)
        return await ctx.worker_fsm.ensure_waking(reason=str(body.get("reason", "wake_endpoint")))

    @router.post("/wake/schedule")
    async def wake_schedule(request: Request, _u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        body = await ctx.json_body(request)
        nxt = body.get("next_wake_at")
        return await ctx.worker_fsm.set_next_wake_at(float(nxt) if isinstance(nxt, (int, float)) else None)

    # ------------------------------------------------------------------
    # Gateway health / control
    # ------------------------------------------------------------------

    @router.get("/api/v1/health")
    async def gateway_health() -> dict[str, Any]:
        return {"status": "ok", "gateway": ctx.worker_fsm.snapshot(), "latest_seq": ctx.store.latest_seq}

    @router.get("/api/v1/gateway/status")
    async def gateway_status(_u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        return {
            **ctx.worker_fsm.snapshot(),
            "transport_mode": ctx.transport.mode,
            "pending_commands": await ctx.store.list_pending_commands(),
        }

    @router.post("/api/v1/gateway/wake")
    async def gateway_wake(_u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        return await ctx.worker_fsm.ensure_waking("manual_button")

    @router.post("/api/v1/gateway/config")
    async def gateway_config(request: Request, _u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        body = await ctx.json_body(request)
        await ctx.worker_fsm.set_wake_on_app_open(bool(body.get("wake_on_app_open", False)))
        ctx.store.broadcast({"kind": "worker_state", **ctx.worker_fsm.snapshot()})
        return ctx.worker_fsm.snapshot()

    return router
