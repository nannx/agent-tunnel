"""Unified FastAPI 24/7 Edge Staging Gateway."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from gateway.auth import GatewayAuth
from gateway.config import GatewayConfig
from gateway.store import GatewayStore
from gateway.transport import UpstreamTransport
from gateway.worker_fsm import WorkerLifecycleManager
from gateway.replicator import UpstreamReplicator
from gateway.outbox import OutboxDrainer
from gateway.tunnel import WorkerTunnel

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


def create_gateway_app(
    config: GatewayConfig | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    wol_sender: Callable | None = None,
    ws_connector: Callable | None = None,
    now_fn: Callable[[], float] | None = None,
    tunnel_heartbeat_timeout_sec: float = 25.0,
) -> FastAPI:
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = config or GatewayConfig.from_env()
    store = GatewayStore(cfg)
    auth = GatewayAuth(cfg)
    worker_tunnel = WorkerTunnel(heartbeat_timeout_sec=tunnel_heartbeat_timeout_sec)
    transport = UpstreamTransport(cfg, worker_tunnel, http_client=http_client)
    worker_fsm = WorkerLifecycleManager(
        cfg, store, transport=transport, wol_sender=wol_sender, now_fn=now_fn
    )
    replicator = UpstreamReplicator(
        cfg, store, worker_fsm, transport=transport, ws_connector=ws_connector
    )
    outbox = OutboxDrainer(cfg, store, worker_fsm, transport=transport)

    async def _on_online() -> None:
        replicator.notify_online()
        outbox.notify()

    async def _on_delivered(cmd: dict, resp_json: Any) -> None:
        if cmd.get("method") == "DELETE" and str(cmd.get("path", "")).startswith("/api/v1/sessions/") and cmd.get("session_id"):
            if str(cmd["path"]).count("/") == 4:
                await store.prune_session_artifacts(str(cmd["session_id"]))
        replicator.trigger_sync()

    worker_fsm.on_online = _on_online
    outbox.on_delivered = _on_delivered

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await store.open()
        await worker_fsm.start()
        await replicator.start()
        await outbox.start()
        try:
            yield
        finally:
            await outbox.shutdown()
            await replicator.shutdown()
            await worker_fsm.shutdown()
            await transport.close()
            await store.close()

    app = FastAPI(title="agent-tunnel-gateway", version="0.2.0", lifespan=lifespan)
    if cfg.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.allowed_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["*"],
        )
    app.state.config = cfg
    app.state.store = store
    app.state.auth = auth
    app.state.worker_tunnel = worker_tunnel
    app.state.transport = transport
    app.state.worker_fsm = worker_fsm
    app.state.replicator = replicator
    app.state.outbox = outbox

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _json_body(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _is_online() -> bool:
        return worker_fsm.state == "online"

    async def _upstream_request(
        method: str,
        path: str,
        *,
        query_string: str = "",
        body: Any = None,
        timeout: float = 20.0,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return await transport.request(
            method, path, query_string=query_string, headers=headers, body=body, timeout=timeout
        )

    async def _cached_session_collections(
        session_id: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        fleet_meta = await store.get_meta("fleet", {}) or {}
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

    HOP_BY_HOP_HEADERS = {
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

    def _to_response(resp: httpx.Response) -> Response:
        filtered = {k: v for k, v in resp.headers.items() if k.lower() not in HOP_BY_HOP_HEADERS}
        return Response(content=resp.content, status_code=resp.status_code, headers=filtered)

    async def _try_upstream_get(
        path: str,
        *,
        query_string: str = "",
        timeout: float = 5.0,
        mark_sleeping_reason: str | None = None,
    ) -> httpx.Response | None:
        """Fetch from upstream only when online; narrow transport errors trigger clean offline fallback."""
        if not _is_online():
            return None
        try:
            resp = await _upstream_request("GET", path, query_string=query_string, timeout=timeout)
        except (httpx.HTTPError, OSError) as exc:
            logger.debug("Upstream GET %s unreachable: %s", path, exc)
            if mark_sleeping_reason:
                await worker_fsm.mark_sleeping(reason=mark_sleeping_reason)
            return None
        if resp.status_code in (502, 503, 504):
            if mark_sleeping_reason:
                await worker_fsm.mark_sleeping(reason=mark_sleeping_reason)
            return None
        return resp

    async def _try_direct_forward(
        method: str,
        path: str,
        *,
        query_string: str = "",
        body: Any = None,
        idempotency_key: str,
        timeout: float = 20.0,
    ) -> Response | None:
        if not _is_online():
            return None
        if await store.count_pending_commands() > 0:
            return None
        try:
            resp = await _upstream_request(
                method,
                path,
                query_string=query_string,
                body=body,
                timeout=timeout,
                headers={"X-Idempotency-Key": idempotency_key},
            )
        except (httpx.HTTPError, OSError) as exc:
            logger.debug("Direct forward %s %s unreachable: %s", method, path, exc)
            await worker_fsm.mark_sleeping(reason="upstream_unreachable")
            return None
        if 200 <= resp.status_code < 300:
            replicator.trigger_sync()
            return _to_response(resp)
        if 400 <= resp.status_code < 500:
            return _to_response(resp)
        if resp.status_code in (502, 503, 504):
            await worker_fsm.mark_sleeping(reason="upstream_unreachable")
            return None
        return _to_response(resp)

    async def _forward_or_stage(method: str, path: str, *, query_string: str = "", body: Any = None, session_id: str | None = None, staged_meta: Any = None, idempotency_key: str | None = None, wake_reason: str = "user_write") -> Response:
        idem = idempotency_key or f"gw_{uuid.uuid4().hex}"
        direct = await _try_direct_forward(method, path, query_string=query_string, body=body, idempotency_key=idem)
        if direct is not None:
            return direct
        cmd = await outbox.enqueue_and_stage(idem, method, path, query_string=query_string, body=body, session_id=session_id, staged_meta=staged_meta, wake_reason=wake_reason)
        return JSONResponse({"ok": True, "queued": True, "command_id": cmd["idempotency_key"], "outbox_id": cmd["id"], "worker_state": worker_fsm.state})

    # ------------------------------------------------------------------
    # Auth (delegated to unified GatewayAuth policy)
    # ------------------------------------------------------------------

    def verify_client_user(request: Request) -> str:
        return auth.verify_client_http(request.headers)

    def verify_worker_token(request: Request) -> str:
        return auth.verify_worker_http(request.headers)

    # ------------------------------------------------------------------
    # Internal worker routes
    # ------------------------------------------------------------------

    @app.post("/internal/worker/hello")
    async def worker_hello(request: Request, _w: str = Depends(verify_worker_token)) -> dict[str, Any]:
        body = await _json_body(request)
        await worker_fsm.mark_online(reason=str(body.get("reason", "worker_hello")))
        return {"ok": True, "worker_state": worker_fsm.state}

    @app.post("/internal/worker/sleeping")
    async def worker_sleeping(request: Request, _w: str = Depends(verify_worker_token)) -> dict[str, Any]:
        body = await _json_body(request)
        nxt = body.get("next_wake_at")
        await worker_fsm.mark_sleeping(next_wake_at=float(nxt) if isinstance(nxt, (int, float)) else None, reason="worker_sleeping")
        return {"ok": True, "worker_state": worker_fsm.state}

    @app.websocket("/internal/worker/link")
    async def worker_link_ws(ws: WebSocket) -> None:
        ok, _code, _detail, _principal = auth.check_worker_headers(ws.headers)
        if not ok:
            await ws.close(code=4401)
            return

        async def _on_connected() -> None:
            await worker_fsm.mark_online(reason="worker_link")
            asyncio.create_task(replicator.sync_fleet_now())

        async def _on_sleeping(nxt: float | None) -> None:
            await worker_fsm.mark_sleeping(next_wake_at=nxt, reason="worker_link_sleeping")

        async def _on_disconnected() -> None:
            if worker_fsm.state == "online":
                await worker_fsm.mark_sleeping(reason="worker_link_closed")

        await worker_tunnel.handle_connection(
            ws,
            since_seq=store.latest_seq,
            on_connected=_on_connected,
            on_frame=replicator._handle_frame,
            on_sleeping=_on_sleeping,
            on_disconnected=_on_disconnected,
        )

    # ------------------------------------------------------------------
    # Wake backwards-compat
    # ------------------------------------------------------------------

    @app.get("/wake")
    @app.get("/wake/health")
    async def wake_health(_u: str = Depends(verify_client_user)) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "agent-tunnel-gateway",
            **worker_fsm.snapshot(),
            "desktop_macs": cfg.desktop_macs,
            "broadcast_addrs": cfg.broadcast_addrs,
        }

    @app.post("/wake")
    async def wake_post(request: Request, _u: str = Depends(verify_client_user)) -> dict[str, Any]:
        body = await _json_body(request)
        return await worker_fsm.ensure_waking(reason=str(body.get("reason", "wake_endpoint")))

    @app.post("/wake/schedule")
    async def wake_schedule(request: Request, _u: str = Depends(verify_client_user)) -> dict[str, Any]:
        body = await _json_body(request)
        nxt = body.get("next_wake_at")
        return await worker_fsm.set_next_wake_at(float(nxt) if isinstance(nxt, (int, float)) else None)

    # ------------------------------------------------------------------
    # Gateway health / control
    # ------------------------------------------------------------------

    @app.get("/api/v1/health")
    async def gateway_health() -> dict[str, Any]:
        return {"status": "ok", "gateway": worker_fsm.snapshot(), "latest_seq": store.latest_seq}

    @app.get("/api/v1/gateway/status")
    async def gateway_status(_u: str = Depends(verify_client_user)) -> dict[str, Any]:
        return {
            **worker_fsm.snapshot(),
            "transport_mode": transport.mode,
            "pending_commands": await store.list_pending_commands(),
        }

    @app.post("/api/v1/gateway/wake")
    async def gateway_wake(_u: str = Depends(verify_client_user)) -> dict[str, Any]:
        return await worker_fsm.ensure_waking("manual_button")

    @app.post("/api/v1/gateway/config")
    async def gateway_config(request: Request, _u: str = Depends(verify_client_user)) -> dict[str, Any]:
        body = await _json_body(request)
        await worker_fsm.set_wake_on_app_open(bool(body.get("wake_on_app_open", False)))
        store.broadcast({"kind": "worker_state", **worker_fsm.snapshot()})
        return worker_fsm.snapshot()

    # ------------------------------------------------------------------
    # Cached read routes
    # ------------------------------------------------------------------

    def _sanitize_power_payload(power_obj: Any) -> Any:
        if isinstance(power_obj, dict):
            cleaned = dict(power_obj)
            if "wake_service_token" in cleaned:
                cleaned["wake_service_token"] = None
            return cleaned
        return power_obj

    @app.get("/api/v1/fleet")
    async def fleet(_u: str = Depends(verify_client_user)) -> dict[str, Any]:
        await worker_fsm.on_app_open()
        up = await _try_upstream_get("/api/v1/fleet", timeout=3.0, mark_sleeping_reason="fleet_fetch_failed")
        if up is not None and up.status_code == 200:
            try:
                data = up.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                if isinstance(data.get("power"), dict):
                    data["power"] = _sanitize_power_payload(data["power"])
                await store.set_meta("fleet", data)
                if isinstance(data.get("sessions"), list):
                    await store.upsert_sessions_from_fleet(data["sessions"])
        meta = await store.get_meta("fleet", {}) or {}
        if not isinstance(meta, dict):
            meta = {}
        resp = dict(meta)
        if isinstance(resp.get("power"), dict):
            resp["power"] = _sanitize_power_payload(resp["power"])
        resp["sessions"] = await store.list_mirror_sessions()
        resp["gateway"] = worker_fsm.snapshot()
        resp["latest_seq"] = max(int(meta.get("latest_seq", 0) or 0), store.latest_seq)
        resp["pending_commands"] = await store.list_pending_commands()
        return resp

    def _staged_chat_entries(session_id: str, pending: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for cmd in pending:
            meta = cmd.get("staged_meta")
            if isinstance(meta, dict) and "text" in meta:
                delivery = str(cmd.get("status") or "QUEUED").lower()
                raw_payload = {
                    **meta,
                    "entry_type": meta.get("entry_type", "user_prompt"),
                    "delivery_state": delivery,
                    "command_id": cmd["idempotency_key"],
                }
                out.append({
                    **meta,
                    "seq_id": -int(cmd["id"]),
                    "kind": "chat_entry",
                    "session_id": session_id,
                    "agent_id": "user",
                    "raw_payload": raw_payload,
                    "delivery_state": delivery,
                    "command_id": cmd["idempotency_key"],
                    "created_at": float(cmd.get("created_at") or time.time()),
                    "optimistic": True,
                })
        return out

    @app.get("/api/v1/sessions/{session_id}")
    async def session_detail(session_id: str, _u: str = Depends(verify_client_user)) -> dict[str, Any]:
        mirror = await store.get_mirror_session(session_id)
        provisional = bool(mirror and mirror.get("provisional"))
        pending = await store.list_pending_commands(session_id)
        staged_entries = _staged_chat_entries(session_id, pending)
        if not provisional:
            up = await _try_upstream_get(
                f"/api/v1/sessions/{session_id}",
                timeout=5.0,
                mark_sleeping_reason="session_fetch_failed",
            )
            if up is not None and up.status_code == 200:
                data = up.json()
                if isinstance(data, dict):
                    if isinstance(data.get("visualizations"), list) and data["visualizations"]:
                        await store.save_viz_versions(session_id, data["visualizations"])
                    if staged_entries and isinstance(data.get("chat_entries"), list):
                        data["chat_entries"] = [*data["chat_entries"], *staged_entries]
                    data["pending_commands"] = pending
                    data["gateway"] = worker_fsm.snapshot()
                return data
        chat_entries = await store.get_recent_chat_entries(session_id)
        events = await store.get_events_since(0, session_id=session_id, limit=1000)
        versions = await store.list_viz_versions(session_id)
        chat_entries.extend(staged_entries)
        if not mirror and not chat_entries and not events and not pending:
            raise HTTPException(status_code=404, detail="Session not found")
        pending_gates, schedules = await _cached_session_collections(session_id)
        return {
            "session": mirror or {"id": session_id},
            "agents": (mirror or {}).get("agents", []),
            "pending_gates": pending_gates,
            "schedules": schedules,
            "blackboard": [],
            "leases": [],
            "chat_entries": chat_entries,
            "events": events,
            "visualizations": versions,
            "pending_commands": pending,
            "gateway": worker_fsm.snapshot(),
            "latest_seq": store.latest_seq,
        }

    async def _cached_or_upstream(key: str, path: str, default: dict[str, Any]) -> Any:
        up = await _try_upstream_get(path, timeout=5.0, mark_sleeping_reason="upstream_fetch_failed")
        if up is not None and up.status_code == 200:
            try:
                data = up.json()
                await store.set_meta(key, data)
                return data
            except ValueError:
                pass
        return await store.get_meta(key, default)

    @app.get("/api/v1/providers")
    async def providers(_u: str = Depends(verify_client_user)) -> Any:
        return await _cached_or_upstream("providers", "/api/v1/providers", {"providers": []})

    @app.get("/api/v1/repos")
    async def repos(_u: str = Depends(verify_client_user)) -> Any:
        return await _cached_or_upstream("repos", "/api/v1/repos", {"repos": []})

    @app.get("/api/v1/quotas")
    async def quotas(_u: str = Depends(verify_client_user)) -> Any:
        return await _cached_or_upstream("quotas", "/api/v1/quotas", {"fetched_at": time.time(), "providers": []})

    @app.get("/api/v1/sessions/{session_id}/raw")
    async def session_raw(
        session_id: str,
        from_seq: int = Query(default=0, ge=0),
        to_seq: int | None = Query(default=None),
        _u: str = Depends(verify_client_user),
    ) -> dict[str, Any]:
        qs = f"from_seq={from_seq}" + (f"&to_seq={to_seq}" if to_seq is not None else "")
        up = await _try_upstream_get(f"/api/v1/sessions/{session_id}/raw", query_string=qs, timeout=5.0)
        if up is not None and up.status_code == 200:
            return up.json()
        return {
            "session_id": session_id,
            "events": await store.get_raw_events_range(session_id, from_seq, to_seq),
            "blackboard": [],
        }

    @app.get("/api/v1/sessions/{session_id}/diffs")
    async def session_diffs(session_id: str, _u: str = Depends(verify_client_user)) -> dict[str, Any]:
        up = await _try_upstream_get(f"/api/v1/sessions/{session_id}/diffs", timeout=5.0)
        if up is not None and up.status_code == 200:
            return up.json()
        return {"files": []}

    @app.get("/api/v1/sessions/{session_id}/schedules")
    async def session_schedules(session_id: str, _u: str = Depends(verify_client_user)) -> dict[str, Any]:
        up = await _try_upstream_get(f"/api/v1/sessions/{session_id}/schedules", timeout=5.0)
        if up is not None and up.status_code == 200:
            return up.json()
        _gates, schedules = await _cached_session_collections(session_id)
        return {"session_id": session_id, "schedules": schedules}

    @app.get("/api/v1/sessions/{session_id}/visualize")
    async def session_visualize(session_id: str, _u: str = Depends(verify_client_user)) -> dict[str, Any]:
        up = await _try_upstream_get(f"/api/v1/sessions/{session_id}/visualize", timeout=5.0)
        if up is not None and up.status_code == 200:
            data = up.json()
            if isinstance(data, dict) and data.get("versions"):
                await store.save_viz_versions(session_id, data["versions"])
            return data
        versions = await store.list_viz_versions(session_id)
        return {
            "session_id": session_id,
            "viz_url": f"/s/{session_id}/viz/",
            "versions": versions,
            "latest": versions[0] if versions else None,
        }

    @app.get("/s/{session_id}/viz")
    async def viz_root(session_id: str, _u: str = Depends(verify_client_user)) -> RedirectResponse:
        return RedirectResponse(url=f"/s/{session_id}/viz/", status_code=307)

    @app.get("/s/{session_id}/viz/")
    @app.get("/s/{session_id}/viz/{asset_path:path}")
    async def viz_asset(
        session_id: str,
        asset_path: str = "index.html",
        v: int | None = Query(default=None),
        _u: str = Depends(verify_client_user),
    ) -> Response:
        rel = asset_path.strip("/") or "index.html"
        up = await _try_upstream_get(
            f"/s/{session_id}/viz/{rel}",
            query_string=f"v={v}" if v else "",
            timeout=5.0,
        )
        if up is not None and up.status_code == 200:
            cache_ver = v
            if cache_ver is None:
                versions = await store.list_viz_versions(session_id)
                cache_ver = int(versions[0].get("version", 1)) if versions else 1
            try:
                await store.save_viz_asset(session_id, cache_ver, rel, up.content)
            except (ValueError, OSError) as exc:
                logger.debug("Viz cache write skipped for %s/%s: %s", session_id, rel, exc)
            is_html = "text/html" in up.headers.get("content-type", "") or rel.endswith(".html")
            headers = {"Cache-Control": "no-store"}
            if is_html:
                headers["Content-Security-Policy"] = VISUALIZE_CSP
            return Response(
                content=up.content,
                status_code=200,
                media_type=up.headers.get("content-type", "text/html"),
                headers=headers,
            )
        cached = await store.read_viz_asset(session_id, rel, version=v)
        if not cached:
            raise HTTPException(status_code=404, detail="Visualization asset not found")
        data, media_type = cached
        headers = {"Cache-Control": "no-store"}
        if "text/html" in media_type or rel.endswith(".html"):
            headers["Content-Security-Policy"] = VISUALIZE_CSP
        return Response(content=data, media_type=media_type, headers=headers)

    # ------------------------------------------------------------------
    # Outbox stageable writes
    # ------------------------------------------------------------------

    @app.post("/api/v1/sessions")
    async def create_session(request: Request, _u: str = Depends(verify_client_user)) -> Response:
        body = await _json_body(request)
        idem = request.headers.get("X-Idempotency-Key") or f"gw_{uuid.uuid4().hex}"
        direct = await _try_direct_forward("POST", "/api/v1/sessions", body=body, idempotency_key=idem)
        if direct is not None:
            return direct
        session_id = body.get("session_id") or f"sess_{uuid.uuid4().hex[:8]}"
        body = {**body, "session_id": session_id}
        now = time.time()
        provisional: dict[str, Any] = {
            "id": session_id,
            "title": body.get("title") or str(body.get("prompt", ""))[:140] or "New Session",
            "mode": body.get("mode", "repo"),
            "preset": body.get("preset", "manual"),
            "yolo_mode": bool(body.get("yolo_mode", False)),
            "state": "QUEUED",
            "provisional": True,
            "agents": [],
            "worktree_path": "",
            "routing_mode": body.get("routing_mode", "hybrid"),
            "created_at": now,
            "updated_at": now,
        }
        await store.upsert_provisional_session(provisional)
        cmd = await outbox.enqueue_and_stage(
            idem, "POST", "/api/v1/sessions", body=body, session_id=session_id,
            staged_meta={"entry_type": "user_prompt", "text": body.get("prompt", ""), "is_initial": True, "target": "@session"},
        )
        return JSONResponse({"session": provisional, "agents": [], "latest_seq": store.latest_seq, "queued": True, "command_id": cmd["idempotency_key"]})

    @app.post("/api/v1/sessions/{session_id}/steer")
    async def steer_session(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        body = await _json_body(request)
        return await _forward_or_stage(
            "POST",
            f"/api/v1/sessions/{session_id}/steer",
            body=body,
            session_id=session_id,
            idempotency_key=request.headers.get("X-Idempotency-Key"),
            staged_meta={"entry_type": "user_prompt", "target": body.get("target", "@session"), "text": body.get("text", ""), "hard_interrupt": bool(body.get("hard_interrupt", False))},
        )

    @app.post("/api/v1/gates/{gate_id}/resolve")
    async def resolve_gate(request: Request, gate_id: str, decision: str | None = Query(default=None), _u: str = Depends(verify_client_user)) -> Response:
        body = await _json_body(request)
        if decision:
            body = {**body, "decision": decision}
        return await _forward_or_stage(
            "POST",
            f"/api/v1/gates/{gate_id}/resolve",
            query_string=f"decision={decision}" if decision else "",
            body=body,
            idempotency_key=request.headers.get("X-Idempotency-Key"),
        )

    async def _stage_session_write(
        method: str,
        path: str,
        request: Request,
        *,
        session_id: str | None = None,
        with_body: bool = True,
    ) -> Response:
        body = await _json_body(request) if with_body else None
        return await _forward_or_stage(
            method,
            path,
            body=body,
            session_id=session_id,
            idempotency_key=request.headers.get("X-Idempotency-Key"),
        )

    @app.post("/api/v1/sessions/{session_id}/yolo")
    async def set_yolo(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _stage_session_write("POST", f"/api/v1/sessions/{session_id}/yolo", request, session_id=session_id)

    @app.post("/api/v1/sessions/{session_id}/archive")
    async def archive_session(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _stage_session_write("POST", f"/api/v1/sessions/{session_id}/archive", request, session_id=session_id)

    @app.delete("/api/v1/sessions/{session_id}")
    async def delete_session(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        mirror = await store.get_mirror_session(session_id)
        if mirror and mirror.get("provisional"):
            cancelled = await store.cancel_pending_commands_for_session(session_id)
            await store.prune_session_artifacts(session_id)
            store.broadcast({
                "kind": "outbox_updated",
                "session_id": session_id,
                "status": "CANCELLED",
                "queued_commands": store.pending_command_count,
            })
            return JSONResponse({
                "ok": True,
                "deleted": True,
                "cancelled_provisional": True,
                "cancelled_commands": cancelled,
            })
        resp = await _stage_session_write(
            "DELETE", f"/api/v1/sessions/{session_id}", request, session_id=session_id, with_body=False
        )
        if resp.status_code < 300:
            await store.prune_session_artifacts(session_id)
        return resp

    @app.post("/api/v1/sessions/{session_id}/agents")
    async def add_agent(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _stage_session_write("POST", f"/api/v1/sessions/{session_id}/agents", request, session_id=session_id)

    @app.post("/api/v1/sessions/{session_id}/schedules")
    async def create_schedule(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _stage_session_write("POST", f"/api/v1/sessions/{session_id}/schedules", request, session_id=session_id)

    @app.delete("/api/v1/sessions/{session_id}/schedules/{schedule_id}")
    async def cancel_schedule(
        session_id: str, schedule_id: str, request: Request, _u: str = Depends(verify_client_user)
    ) -> Response:
        return await _stage_session_write(
            "DELETE",
            f"/api/v1/sessions/{session_id}/schedules/{schedule_id}",
            request,
            session_id=session_id,
            with_body=False,
        )

    @app.post("/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now")
    async def run_schedule_now(
        session_id: str, schedule_id: str, request: Request, _u: str = Depends(verify_client_user)
    ) -> Response:
        return await _stage_session_write(
            "POST",
            f"/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now",
            request,
            session_id=session_id,
        )

    @app.post("/api/v1/sessions/{session_id}/visualize/refresh")
    async def refresh_visualize(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _stage_session_write(
            "POST",
            f"/api/v1/sessions/{session_id}/visualize/refresh",
            request,
            session_id=session_id,
        )

    # ------------------------------------------------------------------
    # Live pass-through
    # ------------------------------------------------------------------

    def _forwarded_request_headers(request: Request) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        for key in ("content-type", "accept", "x-idempotency-key"):
            val = request.headers.get(key)
            if val:
                hdrs[key] = val
        return hdrs

    async def _proxy_live_or_wake(method: str, path: str, request: Request, *, wake_reason: str) -> Response:
        if _is_online():
            body = await request.body()
            try:
                resp = await _upstream_request(
                    method,
                    path,
                    query_string=request.url.query,
                    headers=_forwarded_request_headers(request),
                    body=body,
                    timeout=20.0,
                )
                if resp.status_code not in (502, 503, 504):
                    return _to_response(resp)
            except httpx.HTTPError:
                pass
            await worker_fsm.mark_sleeping(reason=f"{wake_reason}_unreachable")
        await worker_fsm.ensure_waking(wake_reason)
        return JSONResponse({"detail": "Desktop is waking up — retry shortly", "worker_state": worker_fsm.state}, status_code=503)

    @app.post("/api/v1/power/sleep")
    async def power_sleep(request: Request, _u: str = Depends(verify_client_user)) -> Response:
        if _is_online():
            body = await request.body()
            try:
                resp = await _upstream_request(
                    "POST",
                    "/api/v1/power/sleep",
                    query_string=request.url.query,
                    headers=_forwarded_request_headers(request),
                    body=body,
                    timeout=10.0,
                )
                if 200 <= resp.status_code < 300:
                    await worker_fsm.mark_sleeping(reason="power_sleep")
                return _to_response(resp)
            except httpx.HTTPError:
                await worker_fsm.mark_sleeping(reason="power_sleep_unreachable")
        return JSONResponse({"ok": True, "already_sleeping": True})

    @app.post("/api/v1/power/keep-awake")
    async def power_keep_awake(request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _proxy_live_or_wake("POST", "/api/v1/power/keep-awake", request, wake_reason="keep_awake")

    @app.get("/api/v1/power/status")
    async def power_status(_u: str = Depends(verify_client_user)) -> dict[str, Any]:
        # Lazy-wake read: never wake a sleeping desktop for read-only power status checks.
        up = await _try_upstream_get(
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
                cleaned = _sanitize_power_payload(data)
                await store.set_meta("power_status", cleaned)
                return {
                    **cleaned,
                    "gateway": worker_fsm.snapshot(),
                    "worker_state": worker_fsm.state,
                    "cached": False,
                }
        cached_power = await store.get_meta("power_status", None)
        if not isinstance(cached_power, dict):
            fleet_meta = await store.get_meta("fleet", {}) or {}
            if isinstance(fleet_meta, dict) and isinstance(fleet_meta.get("power"), dict):
                cached_power = fleet_meta["power"]
            else:
                cached_power = {
                    "auto_sleep_enabled": False,
                    "sleep_inhibited": False,
                    "can_auto_sleep_now": False,
                    "blockers": [f"worker_{worker_fsm.state}"],
                }
        return {
            **_sanitize_power_payload(cached_power),
            "gateway": worker_fsm.snapshot(),
            "worker_state": worker_fsm.state,
            "cached": True,
        }

    @app.post("/api/v1/sessions/{session_id}/land")
    async def land_session(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _proxy_live_or_wake("POST", f"/api/v1/sessions/{session_id}/land", request, wake_reason="land")

    @app.post("/api/v1/sessions/{session_id}/merge-slice")
    async def merge_slice(session_id: str, request: Request, _u: str = Depends(verify_client_user)) -> Response:
        return await _proxy_live_or_wake("POST", f"/api/v1/sessions/{session_id}/merge-slice", request, wake_reason="merge_slice")

    @app.api_route("/preview/{session_id}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    @app.api_route("/preview/{session_id}/{subpath:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
    async def preview(session_id: str, request: Request, subpath: str = "", _u: str = Depends(verify_client_user)) -> Response:
        path = f"/preview/{session_id}" + (f"/{subpath}" if subpath else "")
        return await _proxy_live_or_wake(request.method, path, request, wake_reason="preview")

    # ------------------------------------------------------------------
    # WebSocket
    # ------------------------------------------------------------------

    @app.websocket("/api/v1/stream")
    async def ws_stream(ws: WebSocket, since: int = Query(default=0, ge=0), session_id: str | None = Query(default=None)) -> None:
        ok, _code, _detail, _principal = auth.check_client_headers(ws.headers)
        if not ok:
            await ws.close(code=4401)
            return
        await ws.accept()
        # Subscribe BEFORE replay so events arriving during catch-up are never missed.
        q = store.subscribe_client()
        try:
            await ws.send_json({"kind": "worker_state", **worker_fsm.snapshot()})
            cursor = since
            if cursor > store.latest_seq:
                cursor = 0
                await ws.send_json({"kind": "cursor_reset", "latest_seq": store.latest_seq})
            for ev in await store.get_events_since(cursor, session_id=session_id, limit=1000):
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
            store.unsubscribe_client(q)

    # ------------------------------------------------------------------
    # Authenticated runtime-config & static client
    # ------------------------------------------------------------------

    @app.get("/runtime-config.json")
    async def runtime_config(_u: str = Depends(verify_client_user)) -> Response:
        data: dict[str, Any] = {}
        if cfg.client_dist_dir:
            cfg_file = Path(cfg.client_dist_dir) / "runtime-config.json"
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
        data.setdefault("wake_on_app_open", worker_fsm.wake_on_app_open)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    if cfg.client_dist_dir and Path(cfg.client_dist_dir).is_dir():
        assets = Path(cfg.client_dist_dir) / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets)), name="client-assets")

        @app.get("/{full_path:path}")
        async def serve_client(full_path: str) -> Any:
            if full_path.startswith(("api/", "wake", "internal/", "preview/", "ntfy")):
                raise HTTPException(status_code=404, detail="Not found")
            candidate = (Path(cfg.client_dist_dir) / full_path).resolve()
            if candidate.name == "runtime-config.json":
                raise HTTPException(status_code=401, detail="Authentication required")
            if full_path and candidate.is_file() and candidate.is_relative_to(Path(cfg.client_dist_dir).resolve()):
                return FileResponse(candidate)
            index = Path(cfg.client_dist_dir) / "index.html"
            if index.is_file():
                return FileResponse(index)
            return JSONResponse({"status": "agent-tunnel gateway running (client not bundled locally)"})

    return app
