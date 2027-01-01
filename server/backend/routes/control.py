"""Health, providers, repos, quotas, power management, fleet snapshot, and WebSocket stream routes."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, WebSocket, WebSocketDisconnect

from backend.models import KeepAwakeRequest, SleepNowRequest
from backend.routes.context import ServerContext


def build_control_router(ctx: ServerContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        sessions = await ctx.store.list_sessions()
        return {
            "status": "ok",
            "active_sessions": len(sessions),
            "sleep_inhibited": ctx.sleep_inhibitor.is_inhibited,
            "llm_configured": ctx.cfg.llm_configured,
            "llama_slot0_enabled": bool(ctx.cfg.llama_slot0_enabled and ctx.cfg.llm_configured),
            "latest_seq": ctx.store.latest_seq,
            "local_gpu": ctx.hub.gpu_scheduler.snapshot(),
        }

    @router.get("/api/v1/providers")
    async def list_providers(_user: str = Depends(ctx.verify_tailscale_user)) -> dict[str, Any]:
        return {"providers": [p.model_dump() for p in ctx.hub.driver_registry.list_providers()]}

    @router.get("/api/v1/repos")
    async def list_repos(_user: str = Depends(ctx.verify_tailscale_user)) -> dict[str, Any]:
        return {
            "repos": [
                {"name": p.name, "path": str(p.expanduser().resolve())}
                for p in ctx.cfg.registered_repos
                if p.expanduser().exists()
            ]
        }

    @router.get("/api/v1/quotas")
    async def get_provider_quotas(
        refresh: bool = Query(default=False),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        snap = await ctx.quotas.get_snapshot(force_refresh=refresh)
        return snap.model_dump()

    @router.get("/api/v1/power/status")
    async def get_power_status(_user: str = Depends(ctx.verify_tailscale_user)) -> dict[str, Any]:
        snap = await ctx.power.get_status(include_local_check=True)
        return snap.model_dump()

    @router.post("/api/v1/power/keep-awake")
    async def set_power_keep_awake(
        req: KeepAwakeRequest,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        await ctx.power.set_keep_awake_async(req.duration_sec, extend=req.extend)
        snap = await ctx.power.get_status(include_local_check=True)
        return snap.model_dump()

    @router.post("/api/v1/power/sleep")
    async def trigger_power_sleep(
        req: SleepNowRequest,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await ctx.power.request_sleep_now(force=req.force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.get("/api/v1/fleet")
    async def get_fleet(_user: str = Depends(ctx.verify_tailscale_user)) -> dict[str, Any]:
        sessions = await ctx.store.list_sessions()
        agents = await ctx.store.list_agents()
        pending_gates = await ctx.store.list_pending_gates()
        pending_schedules = await ctx.store.list_scheduled_events(only_pending=True)
        power_snap = await ctx.power.get_status(include_local_check=False)
        agents_by_sess: dict[str, list[dict[str, Any]]] = {}
        for a in agents:
            agents_by_sess.setdefault(a.session_id, []).append(a.model_dump())
        return {
            "latest_seq": ctx.store.latest_seq,
            "sleep_inhibited": ctx.sleep_inhibitor.is_inhibited,
            "power": power_snap.model_dump(),
            "local_gpu": ctx.hub.gpu_scheduler.snapshot(),
            "providers": [p.model_dump() for p in ctx.hub.driver_registry.list_providers()],
            "pending_gates": [g.model_dump() for g in pending_gates],
            "pending_schedules": [ctx.hub._serialize_schedule(s) for s in pending_schedules],
            "sessions": [
                {**s.model_dump(), "agents": agents_by_sess.get(s.id, [])}
                for s in sessions
            ],
        }

    @router.websocket("/api/v1/stream")
    async def ws_event_stream(
        ws: WebSocket,
        since: int = Query(default=0, ge=0),
        session_id: str | None = Query(default=None),
    ) -> None:
        ok, _code, _detail, _principal = ctx.auth.check_headers(ws.headers)
        if not ok:
            await ws.close(code=4401)
            return

        await ws.accept()
        send_lock = asyncio.Lock()

        async def safe_send(obj: dict[str, Any]) -> None:
            async with send_lock:
                try:
                    await ws.send_json(obj)
                except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError) as exc:
                    raise WebSocketDisconnect(code=1001) from exc

        try:
            await ctx.store.pump_mobile_stream(
                safe_send, since_seq=since, session_id=session_id
            )
        except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError, ConnectionError, OSError):
            return

    return router
