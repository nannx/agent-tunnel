"""Power control, live preview proxy, client WebSocket stream, and runtime-config routes."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response

from gateway.routes.context import GatewayContext


def build_power_stream_router(ctx: GatewayContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/v1/power/sleep")
    async def power_sleep(request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        if ctx.is_online():
            body = await request.body()
            try:
                resp = await ctx.upstream_request(
                    "POST",
                    "/api/v1/power/sleep",
                    query_string=request.url.query,
                    headers=ctx.forwarded_request_headers(request),
                    body=body,
                    timeout=10.0,
                )
                if 200 <= resp.status_code < 300:
                    await ctx.worker_fsm.mark_sleeping(reason="power_sleep")
                return ctx.to_response(resp)
            except httpx.HTTPError:
                await ctx.worker_fsm.mark_sleeping(reason="power_sleep_unreachable")
        return JSONResponse({"ok": True, "already_sleeping": True})

    @router.post("/api/v1/power/keep-awake")
    async def power_keep_awake(request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.proxy_live_or_wake("POST", "/api/v1/power/keep-awake", request, wake_reason="keep_awake")

    @router.get("/api/v1/power/status")
    async def power_status(_u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        # Lazy-wake read: never wake a sleeping desktop for read-only power status checks.
        up = await ctx.try_upstream_get(
            "/api/v1/power/status",
            timeout=5.0,
            mark_sleeping_reason="power_status_failed",
        )
        if up is not None and up.status_code == 200:
            try:
                data = up.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                cleaned = ctx.sanitize_power_payload(data)
                await ctx.store.set_meta("power_status", cleaned)
                return {
                    **cleaned,
                    "gateway": ctx.worker_fsm.snapshot(),
                    "worker_state": ctx.worker_fsm.state,
                    "cached": False,
                }
        cached_power = await ctx.store.get_meta("power_status", None)
        if not isinstance(cached_power, dict):
            fleet_meta = await ctx.store.get_meta("fleet", {}) or {}
            if isinstance(fleet_meta, dict) and isinstance(fleet_meta.get("power"), dict):
                cached_power = fleet_meta["power"]
            else:
                cached_power = {
                    "auto_sleep_enabled": False,
                    "sleep_inhibited": False,
                    "can_auto_sleep_now": False,
                    "blockers": [f"worker_{ctx.worker_fsm.state}"],
                }
        return {
            **ctx.sanitize_power_payload(cached_power),
            "gateway": ctx.worker_fsm.snapshot(),
            "worker_state": ctx.worker_fsm.state,
            "cached": True,
        }

    @router.api_route("/preview/{session_id}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    @router.api_route("/preview/{session_id}/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    async def preview(
        session_id: str,
        request: Request,
        subpath: str = "",
        _u: str = Depends(ctx.verify_client_user),
    ) -> Response:
        path = f"/preview/{session_id}" + (f"/{subpath}" if subpath else "")
        return await ctx.proxy_live_or_wake(request.method, path, request, wake_reason="preview")

    @router.websocket("/api/v1/stream")
    async def ws_stream(
        ws: WebSocket,
        since: int = Query(default=0, ge=0),
        session_id: str | None = Query(default=None),
    ) -> None:
        ok, _code, _detail, _principal = ctx.auth.check_client_headers(ws.headers)
        if not ok:
            await ws.close(code=4401)
            return
        await ws.accept()
        # Subscribe BEFORE replay so events arriving during catch-up are never missed.
        q = ctx.store.subscribe_client()
        try:
            await ws.send_json({"kind": "worker_state", **ctx.worker_fsm.snapshot()})
            cursor = since
            if cursor > ctx.store.latest_seq:
                cursor = 0
                await ws.send_json({"kind": "cursor_reset", "latest_seq": ctx.store.latest_seq})
            for ev in await ctx.store.get_events_since(cursor, session_id=session_id, limit=1000):
                if ev.get("seq_id", 0) > cursor:
                    await ws.send_json(ev)
                    cursor = ev["seq_id"]
            while True:
                try:
                    frame = await asyncio.wait_for(q.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    await ws.send_json({"kind": "heartbeat", "latest_seq": cursor})
                    continue
                if isinstance(frame.get("seq_id"), int):
                    if frame["seq_id"] <= cursor:
                        continue
                    cursor = frame["seq_id"]
                if session_id and frame.get("kind") != "worker_state":
                    frame_sid = frame.get("session_id")
                    if frame_sid and frame_sid != session_id:
                        continue
                await ws.send_json(frame)
        except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError, ConnectionError, OSError):
            return
        finally:
            ctx.store.unsubscribe_client(q)

    @router.get("/runtime-config.json")
    async def runtime_config(_u: str = Depends(ctx.verify_client_user)) -> Response:
        data: dict[str, Any] = {}
        if ctx.cfg.client_dist_dir:
            cfg_file = Path(ctx.cfg.client_dist_dir) / "runtime-config.json"
            if cfg_file.is_file():
                try:
                    parsed = json.loads(cfg_file.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        data = parsed
                except Exception:
                    data = {}
        # Defense-in-depth: never expose master GATEWAY_TOKEN to browser clients on the gateway origin
        data["wake_token"] = None
        data.setdefault("server_url", "")
        data.setdefault("gateway_enabled", True)
        data.setdefault("wake_on_app_open", ctx.worker_fsm.wake_on_app_open)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    return router
