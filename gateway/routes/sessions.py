"""Cached fleet/session reads, Visualize asset proxy, and outbox-stageable session/gate writes."""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from gateway.routes.context import VISUALIZE_CSP, GatewayContext

logger = logging.getLogger(__name__)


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
            out.append(
                {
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
                }
            )
    return out


def build_sessions_router(ctx: GatewayContext) -> APIRouter:
    router = APIRouter()

    # ------------------------------------------------------------------
    # Cached read routes
    # ------------------------------------------------------------------

    @router.get("/api/v1/fleet")
    async def fleet(_u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        await ctx.worker_fsm.on_app_open()
        up = await ctx.try_upstream_get("/api/v1/fleet", timeout=3.0, mark_sleeping_reason="fleet_fetch_failed")
        if up is not None and up.status_code == 200:
            try:
                data = up.json()
            except ValueError:
                data = None
            if isinstance(data, dict):
                if isinstance(data.get("power"), dict):
                    data["power"] = ctx.sanitize_power_payload(data["power"])
                await ctx.store.set_meta("fleet", data)
                if isinstance(data.get("sessions"), list):
                    await ctx.store.upsert_sessions_from_fleet(data["sessions"])
        meta = await ctx.store.get_meta("fleet", {}) or {}
        if not isinstance(meta, dict):
            meta = {}
        resp = dict(meta)
        if isinstance(resp.get("power"), dict):
            resp["power"] = ctx.sanitize_power_payload(resp["power"])
        resp["sessions"] = await ctx.store.list_mirror_sessions()
        resp["gateway"] = ctx.worker_fsm.snapshot()
        resp["latest_seq"] = max(int(meta.get("latest_seq", 0) or 0), ctx.store.latest_seq)
        resp["pending_commands"] = await ctx.store.list_pending_commands()
        return resp

    @router.get("/api/v1/sessions/{session_id}")
    async def session_detail(session_id: str, _u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        mirror = await ctx.store.get_mirror_session(session_id)
        provisional = bool(mirror and mirror.get("provisional"))
        pending = await ctx.store.list_pending_commands(session_id)
        staged_entries = _staged_chat_entries(session_id, pending)
        if not provisional:
            up = await ctx.try_upstream_get(
                f"/api/v1/sessions/{session_id}",
                timeout=5.0,
                mark_sleeping_reason="session_fetch_failed",
            )
            if up is not None and up.status_code == 200:
                data = up.json()
                if isinstance(data, dict):
                    if isinstance(data.get("visualizations"), list) and data["visualizations"]:
                        await ctx.store.save_viz_versions(session_id, data["visualizations"])
                    if staged_entries and isinstance(data.get("chat_entries"), list):
                        data["chat_entries"] = [*data["chat_entries"], *staged_entries]
                    data["pending_commands"] = pending
                    data["gateway"] = ctx.worker_fsm.snapshot()
                return data
        chat_entries = await ctx.store.get_recent_chat_entries(session_id)
        events = await ctx.store.get_events_since(0, session_id=session_id, limit=1000)
        versions = await ctx.store.list_viz_versions(session_id)
        chat_entries.extend(staged_entries)
        if not mirror and not chat_entries and not events and not pending:
            raise HTTPException(status_code=404, detail="Session not found")
        pending_gates, schedules = await ctx.cached_session_collections(session_id)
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
            "gateway": ctx.worker_fsm.snapshot(),
            "latest_seq": ctx.store.latest_seq,
        }

    @router.get("/api/v1/providers")
    async def providers(_u: str = Depends(ctx.verify_client_user)) -> Any:
        return await ctx.cached_or_upstream("providers", "/api/v1/providers", {"providers": []})

    @router.get("/api/v1/repos")
    async def repos(_u: str = Depends(ctx.verify_client_user)) -> Any:
        return await ctx.cached_or_upstream("repos", "/api/v1/repos", {"repos": []})

    @router.get("/api/v1/quotas")
    async def quotas(request: Request, _u: str = Depends(ctx.verify_client_user)) -> Any:
        up = await ctx.try_upstream_get(
            "/api/v1/quotas",
            query_string=request.url.query,
            timeout=5.0,
            mark_sleeping_reason="upstream_fetch_failed",
        )
        if up is not None and up.status_code == 200:
            try:
                data = up.json()
                await ctx.store.set_meta("quotas", data)
                return data
            except ValueError:
                pass
        return await ctx.store.get_meta("quotas", {"fetched_at": time.time(), "providers": []})

    @router.get("/api/v1/sessions/{session_id}/raw")
    async def session_raw(
        session_id: str,
        from_seq: int = Query(default=0, ge=0),
        to_seq: int | None = Query(default=None),
        _u: str = Depends(ctx.verify_client_user),
    ) -> dict[str, Any]:
        qs = f"from_seq={from_seq}" + (f"&to_seq={to_seq}" if to_seq is not None else "")
        up = await ctx.try_upstream_get(f"/api/v1/sessions/{session_id}/raw", query_string=qs, timeout=5.0)
        if up is not None and up.status_code == 200:
            return up.json()
        return {
            "session_id": session_id,
            "events": await ctx.store.get_raw_events_range(session_id, from_seq, to_seq),
            "blackboard": [],
        }

    @router.get("/api/v1/sessions/{session_id}/diffs")
    async def session_diffs(session_id: str, _u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        up = await ctx.try_upstream_get(f"/api/v1/sessions/{session_id}/diffs", timeout=5.0)
        if up is not None and up.status_code == 200:
            return up.json()
        return {"files": []}

    @router.get("/api/v1/sessions/{session_id}/schedules")
    async def session_schedules(
        session_id: str,
        include_inactive: bool = Query(default=False),
        _u: str = Depends(ctx.verify_client_user),
    ) -> dict[str, Any]:
        qs = "include_inactive=true" if include_inactive else ""
        up = await ctx.try_upstream_get(
            f"/api/v1/sessions/{session_id}/schedules", query_string=qs, timeout=5.0
        )
        if up is not None and up.status_code == 200:
            return up.json()
        _gates, schedules = await ctx.cached_session_collections(session_id)
        return {"session_id": session_id, "schedules": schedules}

    @router.get("/api/v1/sessions/{session_id}/visualize")
    async def session_visualize(session_id: str, _u: str = Depends(ctx.verify_client_user)) -> dict[str, Any]:
        up = await ctx.try_upstream_get(f"/api/v1/sessions/{session_id}/visualize", timeout=5.0)
        if up is not None and up.status_code == 200:
            data = up.json()
            if isinstance(data, dict) and data.get("versions"):
                await ctx.store.save_viz_versions(session_id, data["versions"])
            return data
        versions = await ctx.store.list_viz_versions(session_id)
        return {
            "session_id": session_id,
            "viz_url": f"/s/{session_id}/viz/",
            "versions": versions,
            "latest": versions[0] if versions else None,
        }

    @router.get("/s/{session_id}/viz")
    async def viz_root(session_id: str, _u: str = Depends(ctx.verify_client_user)) -> RedirectResponse:
        return RedirectResponse(url=f"/s/{session_id}/viz/", status_code=307)

    @router.get("/s/{session_id}/viz/")
    @router.get("/s/{session_id}/viz/{asset_path:path}")
    async def viz_asset(
        session_id: str,
        asset_path: str = "index.html",
        v: int | None = Query(default=None),
        _u: str = Depends(ctx.verify_client_user),
    ) -> Response:
        rel = asset_path.strip("/") or "index.html"
        if "\x00" in rel or rel.startswith(("/", "\\")) or any(
            seg in ("", ".", "..") for seg in rel.replace("\\", "/").split("/")
        ):
            raise HTTPException(status_code=404, detail="Visualization asset not found")
        up = await ctx.try_upstream_get(
            f"/s/{session_id}/viz/{rel}",
            query_string=f"v={v}" if v else "",
            timeout=5.0,
        )
        if up is not None and up.status_code == 200:
            cache_ver = v
            if cache_ver is None:
                versions = await ctx.store.list_viz_versions(session_id)
                cache_ver = int(versions[0].get("version", 1)) if versions else 1
            try:
                await ctx.store.save_viz_asset(session_id, cache_ver, rel, up.content)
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
        cached = await ctx.store.read_viz_asset(session_id, rel, version=v)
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

    @router.post("/api/v1/sessions")
    async def create_session(request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        body = await ctx.json_body(request)
        idem = request.headers.get("X-Idempotency-Key") or f"gw_{uuid.uuid4().hex}"
        direct = await ctx.try_direct_forward("POST", "/api/v1/sessions", body=body, idempotency_key=idem)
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
        await ctx.store.upsert_provisional_session(provisional)
        cmd = await ctx.outbox.enqueue_and_stage(
            idem,
            "POST",
            "/api/v1/sessions",
            body=body,
            session_id=session_id,
            staged_meta={"entry_type": "user_prompt", "text": body.get("prompt", ""), "is_initial": True, "target": "@session"},
        )
        return JSONResponse(
            {
                "session": provisional,
                "agents": [],
                "latest_seq": ctx.store.latest_seq,
                "queued": True,
                "command_id": cmd["idempotency_key"],
            }
        )

    @router.post("/api/v1/sessions/{session_id}/steer")
    async def steer_session(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        body = await ctx.json_body(request)
        return await ctx.forward_or_stage(
            "POST",
            f"/api/v1/sessions/{session_id}/steer",
            body=body,
            session_id=session_id,
            idempotency_key=request.headers.get("X-Idempotency-Key"),
            staged_meta={
                "entry_type": "user_prompt",
                "target": body.get("target", "@session"),
                "text": body.get("text", ""),
                "hard_interrupt": bool(body.get("hard_interrupt", False)),
            },
        )

    @router.post("/api/v1/gates/{gate_id}/resolve")
    async def resolve_gate(
        request: Request,
        gate_id: str,
        decision: str | None = Query(default=None),
        _u: str = Depends(ctx.verify_client_user),
    ) -> Response:
        body = await ctx.json_body(request)
        if decision:
            body = {**body, "decision": decision}
        return await ctx.forward_or_stage(
            "POST",
            f"/api/v1/gates/{gate_id}/resolve",
            query_string=f"decision={decision}" if decision else "",
            body=body,
            idempotency_key=request.headers.get("X-Idempotency-Key"),
        )

    @router.post("/api/v1/sessions/{session_id}/yolo")
    async def set_yolo(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.stage_session_write("POST", f"/api/v1/sessions/{session_id}/yolo", request, session_id=session_id)

    @router.post("/api/v1/sessions/{session_id}/archive")
    async def archive_session(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.stage_session_write("POST", f"/api/v1/sessions/{session_id}/archive", request, session_id=session_id)

    @router.delete("/api/v1/sessions/{session_id}")
    async def delete_session(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        mirror = await ctx.store.get_mirror_session(session_id)
        if mirror and mirror.get("provisional"):
            cancelled = await ctx.store.cancel_pending_commands_for_session(session_id)
            await ctx.store.prune_session_artifacts(session_id)
            ctx.store.broadcast(
                {
                    "kind": "outbox_updated",
                    "session_id": session_id,
                    "status": "CANCELLED",
                    "queued_commands": ctx.store.pending_command_count,
                }
            )
            return JSONResponse(
                {
                    "ok": True,
                    "deleted": True,
                    "cancelled_provisional": True,
                    "cancelled_commands": cancelled,
                }
            )
        resp = await ctx.stage_session_write(
            "DELETE", f"/api/v1/sessions/{session_id}", request, session_id=session_id, with_body=False
        )
        if resp.status_code < 300:
            await ctx.store.prune_session_artifacts(session_id)
        return resp

    @router.post("/api/v1/sessions/{session_id}/agents")
    async def add_agent(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.stage_session_write("POST", f"/api/v1/sessions/{session_id}/agents", request, session_id=session_id)

    @router.post("/api/v1/sessions/{session_id}/schedules")
    async def create_schedule(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.stage_session_write("POST", f"/api/v1/sessions/{session_id}/schedules", request, session_id=session_id)

    @router.delete("/api/v1/sessions/{session_id}/schedules/{schedule_id}")
    async def cancel_schedule(
        session_id: str, schedule_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)
    ) -> Response:
        return await ctx.stage_session_write(
            "DELETE",
            f"/api/v1/sessions/{session_id}/schedules/{schedule_id}",
            request,
            session_id=session_id,
            with_body=False,
        )

    @router.post("/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now")
    async def run_schedule_now(
        session_id: str, schedule_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)
    ) -> Response:
        return await ctx.stage_session_write(
            "POST",
            f"/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now",
            request,
            session_id=session_id,
        )

    @router.post("/api/v1/sessions/{session_id}/visualize/refresh")
    async def refresh_visualize(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.stage_session_write(
            "POST",
            f"/api/v1/sessions/{session_id}/visualize/refresh",
            request,
            session_id=session_id,
        )

    @router.post("/api/v1/sessions/{session_id}/land")
    async def land_session(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.proxy_live_or_wake("POST", f"/api/v1/sessions/{session_id}/land", request, wake_reason="land")

    @router.post("/api/v1/sessions/{session_id}/merge-slice")
    async def merge_slice(session_id: str, request: Request, _u: str = Depends(ctx.verify_client_user)) -> Response:
        return await ctx.proxy_live_or_wake(
            "POST", f"/api/v1/sessions/{session_id}/merge-slice", request, wake_reason="merge_slice"
        )

    return router
