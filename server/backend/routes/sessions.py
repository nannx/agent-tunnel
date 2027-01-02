"""Session lifecycle, steering, schedules, worktree landing, raw ledger, and approval gate routes."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from backend.models import (
    AddAgentRequest,
    CreateScheduleRequest,
    CreateSessionRequest,
    GateDecision,
    LandSessionRequest,
    MergeSliceRequest,
    ResolveGateRequest,
    SteerRequest,
    UpdateYoloModeRequest,
)
from backend.routes.context import ServerContext


def build_sessions_router(ctx: ServerContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/v1/sessions")
    async def create_session(
        req: CreateSessionRequest, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        ctx.power.record_user_activity("create_session")
        try:
            session, agents = await ctx.hub.create_session(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if not (req.title or "").strip() and ctx.cfg.llama_slot0_enabled and ctx.cfg.llm_configured:
            task = asyncio.create_task(
                ctx.refine_session_title(session.id, req.prompt, session.title)
            )
            ctx.bg_title_tasks.add(task)
            task.add_done_callback(ctx.bg_title_tasks.discard)
        return {
            "session": session.model_dump(),
            "agents": [a.model_dump() for a in agents],
            "latest_seq": ctx.store.latest_seq,
        }

    def _hydrate_event(ev_dict: dict[str, Any]) -> dict[str, Any]:
        raw = ev_dict.get("raw_payload")
        if not isinstance(raw, dict):
            return ev_dict
        changed = False
        new_raw = dict(raw)
        for key in ("attachments", "media"):
            val = new_raw.get(key)
            if isinstance(val, list) and val:
                new_raw[key] = [
                    ctx.media.hydrate_chat_dict(it) if isinstance(it, dict) else it for it in val
                ]
                changed = True
            elif isinstance(val, dict):
                new_raw[key] = ctx.media.hydrate_chat_dict(val)
                changed = True
        if not changed:
            return ev_dict
        return {**ev_dict, "raw_payload": new_raw}

    @router.get("/api/v1/sessions/{session_id}")
    async def get_session_detail(
        session_id: str, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        session = await ctx.store.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        return {
            "session": session.model_dump(),
            "agents": [a.model_dump() for a in await ctx.store.list_agents(session_id)],
            "pending_gates": [g.model_dump() for g in await ctx.store.list_pending_gates(session_id)],
            "schedules": [
                ctx.hub._serialize_schedule(s) for s in await ctx.store.list_scheduled_events(session_id)
            ],
            "blackboard": [b.model_dump() for b in await ctx.store.list_blackboard_items(session_id)],
            "leases": [l.model_dump() for l in await ctx.store.list_leases(session_id)],
            "visualizations": await ctx.store.list_visualizations(session_id, include_html=False),
            "chat_entries": [
                _hydrate_event(e.model_dump())
                for e in await ctx.store.get_recent_chat_entries(session_id, limit=500)
            ],
            "events": [
                _hydrate_event(e.model_dump())
                for e in await ctx.store.get_events_since(
                    0, session_id=session_id, only_mobile_visible=True, limit=1000
                )
            ],
        }

    @router.post("/api/v1/sessions/{session_id}/archive")
    async def archive_session(
        session_id: str, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.archive_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/v1/sessions/{session_id}/yolo")
    async def set_session_yolo_mode(
        session_id: str,
        req: UpdateYoloModeRequest,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.set_session_yolo_mode(session_id, req.yolo_mode)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.delete("/api/v1/sessions/{session_id}")
    async def delete_session(
        session_id: str, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            res = await ctx.hub.delete_session(session_id)
            await ctx.visualize.delete_session_repo(session_id)
            await ctx.media.delete_session_media(session_id)
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/v1/sessions/{session_id}/agents")
    async def add_agent(
        session_id: str, req: AddAgentRequest, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            agent = await ctx.hub.add_agent(session_id, req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        return {"agent": agent.model_dump()}

    @router.post("/api/v1/sessions/{session_id}/steer")
    async def steer_session(
        session_id: str, req: SteerRequest, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        ctx.power.record_user_activity("steer_session")
        try:
            return await ctx.hub.steer_session(session_id, req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))

    @router.get("/api/v1/sessions/{session_id}/schedules")
    async def list_session_schedules(
        session_id: str,
        include_inactive: bool = Query(default=False),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.list_schedules(session_id, include_inactive=include_inactive)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/v1/sessions/{session_id}/schedules")
    async def create_session_schedule(
        session_id: str,
        req: CreateScheduleRequest,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.schedule_wakeup(
                session_id,
                caller="user",
                prompt=req.prompt,
                delay_seconds=req.delay_seconds,
                run_at=req.run_at,
                cron_expr=req.cron_expr,
                label=req.label,
                repeat_interval_seconds=req.repeat_interval_seconds,
                max_runs=req.max_runs,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.delete("/api/v1/sessions/{session_id}/schedules/{schedule_id}")
    async def cancel_session_schedule(
        session_id: str,
        schedule_id: str,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.cancel_schedule(session_id, schedule_id, caller="user")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now")
    async def run_session_schedule_now(
        session_id: str,
        schedule_id: str,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.run_schedule_now(session_id, schedule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @router.post("/api/v1/sessions/{session_id}/merge-slice")
    async def merge_slice(
        session_id: str, req: MergeSliceRequest, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.merge_child_slice(session_id, req.agent_id)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/v1/sessions/{session_id}/land")
    async def land_session(
        session_id: str, req: LandSessionRequest, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            return await ctx.hub.land_session(session_id, req)
        except (KeyError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/api/v1/sessions/{session_id}/diffs")
    async def get_diffs(
        session_id: str, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        return {"files": await ctx.hub.get_session_diffs(session_id)}

    @router.get("/api/v1/sessions/{session_id}/raw")
    async def get_raw_events(
        session_id: str,
        from_seq: int = Query(default=0, ge=0),
        to_seq: int | None = Query(default=None, ge=0),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        events = await ctx.store.get_raw_events_range(session_id, from_seq=from_seq, to_seq=to_seq)
        return {
            "session_id": session_id,
            "events": [e.model_dump() for e in events],
            "blackboard": [b.model_dump() for b in await ctx.store.list_blackboard_items(session_id)],
        }

    @router.post("/api/v1/gates/{gate_id}/resolve")
    async def resolve_gate(
        gate_id: str,
        request: Request,
        decision: GateDecision | None = Query(default=None),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        """Supports both JSON body (PWA) and query param ?decision=accept (ntfy lock-screen POST)."""
        ctx.power.record_user_activity("resolve_gate")
        feedback: str | None = None
        if decision is None:
            try:
                body = ResolveGateRequest.model_validate(await request.json())
                decision = body.decision
                feedback = body.feedback
            except Exception as exc:
                raise HTTPException(status_code=422, detail=f"Missing gate decision: {exc}")
        try:
            gate = await ctx.hub.resolve_gate(gate_id, decision, feedback=feedback)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        return {"gate": gate.model_dump()}

    return router
