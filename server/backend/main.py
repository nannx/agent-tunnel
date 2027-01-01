"""FastAPI gateway wiring Tailscale identity auth, WSS seq_id delta stream, FastMCP, A2UI & PWA."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.auth import RequestAuth
from backend.blackboard_mcp import ScopedBlackboardMCP
from backend.config import Settings
from backend.drivers.base import DriverEvent
from backend.idempotency import IdempotencyMiddleware
from backend.linux_supervisor import SleepInhibitor
from backend.local_gpu import LlamaWorkerRelay, LocalGpuScheduler
from backend.models import (
    AddAgentRequest,
    AgentRecord,
    ApprovalGateRecord,
    BlackboardItem,
    CreateScheduleRequest,
    CreateSessionRequest,
    GateDecision,
    KeepAwakeRequest,
    LandSessionRequest,
    MergeSliceRequest,
    ResolveGateRequest,
    ScheduledEventRecord,
    SessionRecord,
    SleepNowRequest,
    SteerRequest,
    UpdateYoloModeRequest,
)
from backend.notifications import NotificationDispatcher
from backend.power_manager import PowerManager
from backend.presentation.a2ui_compiler import A2UIPresentationCompiler
from backend.presentation.llama_slot0 import LlamaSlot0Client
from backend.presentation.proxy_preview import LocalPreviewProxy
from backend.presentation.visualize_repo import VISUALIZE_CSP, VISUALIZE_THEME_GUIDE, VisualizeEngine
from backend.provider_quota import ProviderQuotaService
from backend.session_hub import DriverFactory, SessionHub
from backend.store import EventStore
from backend.worker_link import WorkerLinkClient
from backend.worktrees import WorkspaceManager

logger = logging.getLogger(__name__)


def _configure_logging() -> None:
    """Make app loggers visible in journald (uvicorn's default config only
    configures its own loggers, leaving backend.* at WARNING+ / invisible)."""
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(levelname)s %(name)s: %(message)s",
        )


def create_app(
    settings: Settings | None = None,
    *,
    driver_factory: DriverFactory | None = None,
    llama_http_client: httpx.AsyncClient | None = None,
    worker_relay_http_client: httpx.AsyncClient | None = None,
    ntfy_http_client: httpx.AsyncClient | None = None,
    quota_service: ProviderQuotaService | None = None,
    power_manager: PowerManager | None = None,
) -> FastAPI:
    _configure_logging()
    cfg = settings or Settings()

    store = EventStore(cfg.db_path)
    workspaces = WorkspaceManager(cfg)
    sleep_inhibitor = SleepInhibitor()
    slot0 = LlamaSlot0Client(cfg, http_client=llama_http_client)
    compiler = A2UIPresentationCompiler(store, slot0)
    visualize = VisualizeEngine(cfg, store, slot0)
    notifier = NotificationDispatcher(cfg, store, http_client=ntfy_http_client)
    preview_proxy = LocalPreviewProxy(store)
    worker_relay = LlamaWorkerRelay(
        upstream_base_url=cfg.llama_server_url,
        upstream_api_key=cfg.llama_api_key,
        worker_slot_id=cfg.llama_worker_slot_id,
        worker_reasoning_effort=cfg.llama_worker_reasoning_effort,
        slot_isolation=cfg.llama_slot_isolation,
        http_client=worker_relay_http_client,
    )
    gpu_scheduler = LocalGpuScheduler(
        max_concurrent=cfg.max_concurrent_local_agents,
        first_worker_slot_id=cfg.llama_worker_slot_id,
    )
    quotas = quota_service or ProviderQuotaService(cfg, gpu_scheduler=gpu_scheduler)

    async def on_board_event(session_id: str, item: BlackboardItem) -> None:
        await compiler.emit_board_item(session_id, item)

    blackboard_mcp = ScopedBlackboardMCP(store, settings=cfg, on_board_event=on_board_event)

    async def on_driver_event(
        session: SessionRecord, agent: AgentRecord, event: DriverEvent
    ) -> None:
        diffs = None
        if event.kind == "turn_complete" and session.mode == "repo":
            diffs = await workspaces.get_unified_diff(Path(agent.worktree_path))
        await compiler.handle_driver_event(session, agent, event, diffs=diffs)
        if event.kind == "turn_complete":
            power.record_user_activity("agent_turn_complete")
            diff_dicts = [
                {
                    "path": d.path,
                    "status": d.status,
                    "insertions": d.insertions,
                    "deletions": d.deletions,
                }
                for d in (diffs or [])
            ]
            if diff_dicts:
                await store.append_event(
                    session.id,
                    "chat_entry",
                    agent_id=agent.id,
                    raw_payload={
                        "entry_type": "diff",
                        "provider": agent.provider,
                        "files": [
                            {
                                "path": d.path,
                                "status": d.status,
                                "insertions": d.insertions,
                                "deletions": d.deletions,
                                "hunk": d.hunk,
                            }
                            for d in (diffs or [])
                        ],
                    },
                )
            visualize.schedule_evolution(session, diff_files=diff_dicts)
            await notifier.notify_milestone(
                session,
                f"@{agent.id} finished turn",
                f"{len(diffs or [])} file(s) modified" if diffs else "Ready for review",
            )

    async def on_gate_created(session: SessionRecord, gate: ApprovalGateRecord) -> None:
        power.record_user_activity("gate_created")
        await compiler.emit_approval_gate(session, gate)
        await notifier.notify_approval_gate(session, gate)

    async def on_session_created(
        session: SessionRecord, agents: list[AgentRecord]
    ) -> None:
        await compiler.emit_session_created(session, agents)
        board = await store.list_blackboard_items(session.id, limit=1)
        init_goal = board[0].summary if board else session.title
        await visualize.emit_initial_visualization(session, init_goal, agents)

    async def on_preview_detected(session: SessionRecord, port: int) -> None:
        await compiler.emit_live_preview(session, port)

    async def on_schedule_fired(session: SessionRecord, schedule: ScheduledEventRecord) -> None:
        label = schedule.label or "Scheduled wakeup"
        await notifier.notify_milestone(
            session,
            f"Wakeup: {label}",
            f"Woke @{schedule.target_agent_id}: {schedule.prompt[:220]}",
        )

    hub = SessionHub(
        settings=cfg,
        store=store,
        workspaces=workspaces,
        sleep_inhibitor=sleep_inhibitor,
        on_driver_event=on_driver_event,
        on_gate_created=on_gate_created,
        on_session_created=on_session_created,
        on_preview_detected=on_preview_detected,
        on_schedule_fired=on_schedule_fired,
        driver_factory=driver_factory,
        gpu_scheduler=gpu_scheduler,
        llama_worker_relay_url=f"http://{cfg.bind_host}:{cfg.bind_port}/internal/llama-worker/v1",
        llama_worker_relay_token=worker_relay.relay_token,
    )
    blackboard_mcp.on_invoke_subagent = hub.invoke_subagent
    blackboard_mcp.on_steer_peer = hub.steer_peer_from_mcp
    blackboard_mcp.on_schedule_wakeup = hub.schedule_wakeup
    blackboard_mcp.on_list_schedules = hub.list_schedules
    blackboard_mcp.on_cancel_schedule = hub.cancel_schedule

    async def _on_system_resume() -> None:
        hub.notify_scheduler()
        if worker_link_ref[0] is not None:
            worker_link_ref[0].notify_resume()

    async def _on_before_sleep(wake_epoch: int | None) -> None:
        if worker_link_ref[0] is not None:
            await worker_link_ref[0].notify_sleeping(wake_epoch)

    worker_link_ref: list[WorkerLinkClient | None] = [None]

    power = power_manager or PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=sleep_inhibitor,
        on_resume=_on_system_resume,
        on_before_sleep=_on_before_sleep,
    )

    async def on_update_visualize(
        session_id: str,
        *,
        caller: str,
        title: str,
        mode: str,
        summary: str,
        html: str,
        assets: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        visualize.mark_agent_authored(session_id)
        rec = await visualize.commit_revision(
            session_id,
            title=title,
            mode=mode,
            author=caller,
            summary=summary,
            html=html,
            assets=assets,
        )
        return {
            "ok": True,
            "version": rec.version,
            "commit_sha": rec.commit_sha,
            "files": rec.files,
            "url": f"/s/{session_id}/viz/",
        }

    async def on_read_visualize(
        session_id: str, *, version: int | None = None
    ) -> dict[str, Any]:
        versions = await store.list_visualizations(session_id, include_html=False)
        rec = await store.get_visualization(session_id, version=version)
        return {
            "viz_dir": str(visualize.repo_dir(session_id)),
            "versions": versions,
            "current": rec.model_dump() if rec else None,
            "theme_guide": VISUALIZE_THEME_GUIDE,
        }

    blackboard_mcp.on_update_visualize = on_update_visualize
    blackboard_mcp.on_read_visualize = on_read_visualize

    bg_title_tasks: set[asyncio.Task[None]] = set()

    async def _refine_session_title(session_id: str, prompt_text: str, expected_title: str) -> None:
        try:
            generated = await slot0.summarize_session_title(prompt_text)
            if not generated or generated == expected_title:
                return
            cur = await store.get_session(session_id)
            if not cur or cur.state == "ARCHIVED" or cur.title != expected_title:
                return
            await store.update_session(session_id, title=generated)
            await store.append_event(
                session_id,
                "session_state",
                raw_payload={"event": "session_title_updated", "title": generated},
            )
        except asyncio.CancelledError:
            return
        except Exception:
            logger.debug("Background title synthesis skipped for %s", session_id, exc_info=True)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cfg.ensure_dirs()
        await store.open()
        reset_agents, reset_gates = await store.reconcile_interrupted_agents()
        if reset_agents or reset_gates:
            logger.info(
                "Startup recovery: reset %d interrupted agent(s) to IDLE and cancelled %d orphaned gate(s)",
                reset_agents,
                reset_gates,
            )
        hub.start_background_monitors()
        power.start()
        if worker_link_ref[0] is not None:
            worker_link_ref[0].start()
        gateway_hello_task: asyncio.Task[Any] | None = None
        try:
            gateway_hello_task = asyncio.create_task(power.notify_gateway_hello("startup"))
        except Exception:
            logger.debug("Gateway hello startup task failed to schedule", exc_info=True)
        try:
            yield
        finally:
            if worker_link_ref[0] is not None:
                await worker_link_ref[0].shutdown()
            if gateway_hello_task is not None and not gateway_hello_task.done():
                gateway_hello_task.cancel()
                await asyncio.gather(gateway_hello_task, return_exceptions=True)
            for t in list(bg_title_tasks):
                t.cancel()
            if bg_title_tasks:
                await asyncio.gather(*bg_title_tasks, return_exceptions=True)
            bg_title_tasks.clear()
            await power.shutdown()
            await hub.shutdown()
            await compiler.shutdown()
            await visualize.shutdown()
            await slot0.close()
            await worker_relay.close()
            await quotas.close()
            await notifier.close()
            await preview_proxy.close()
            await store.close()

    app = FastAPI(title="agent-tunnel", version="0.1.0", lifespan=lifespan)
    if cfg.allowed_cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cfg.allowed_cors_origins),
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["*"],
        )
    app.state.settings = cfg
    app.state.store = store
    app.state.hub = hub
    app.state.driver_registry = hub.driver_registry
    app.state.compiler = compiler
    app.state.visualize = visualize
    app.state.blackboard_mcp = blackboard_mcp
    app.state.worker_relay = worker_relay
    app.state.gpu_scheduler = gpu_scheduler
    app.state.quota_service = quotas
    auth = RequestAuth(cfg)
    app.state.auth = auth
    app.state.power_manager = power
    worker_link = WorkerLinkClient(app=app, settings=cfg, store=store)
    worker_link_ref[0] = worker_link
    app.state.worker_link = worker_link

    app.add_middleware(IdempotencyMiddleware, store=store, auth=auth)

    # -----------------------------------------------------------------------
    # Pure Tailscale Identity & Gateway Shared-Token Authentication
    # -----------------------------------------------------------------------

    def verify_tailscale_user(request: Request) -> str:
        return auth.verify_http(request.headers)

    # Mount Scoped FastMCP (authenticated by ephemeral per-session Bearer token)
    app.include_router(blackboard_mcp.router)
    # Mount Internal Slot-1 Local GPU Worker Relay (ephemeral process Bearer token only)
    app.include_router(worker_relay.router)
    # Mount Authenticated Localhost Preview Proxy
    app.include_router(preview_proxy.router, dependencies=[Depends(verify_tailscale_user)])

    # -----------------------------------------------------------------------
    # REST Control Plane Endpoints
    # -----------------------------------------------------------------------

    @app.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        sessions = await store.list_sessions()
        return {
            "status": "ok",
            "active_sessions": len(sessions),
            "sleep_inhibited": sleep_inhibitor.is_inhibited,
            "llm_configured": cfg.llm_configured,
            "llama_slot0_enabled": bool(cfg.llama_slot0_enabled and cfg.llm_configured),
            "latest_seq": store.latest_seq,
            "local_gpu": hub.gpu_scheduler.snapshot(),
        }

    @app.get("/api/v1/providers")
    async def list_providers(_user: str = Depends(verify_tailscale_user)) -> dict[str, Any]:
        return {"providers": [p.model_dump() for p in hub.driver_registry.list_providers()]}

    @app.get("/api/v1/repos")
    async def list_repos(_user: str = Depends(verify_tailscale_user)) -> dict[str, Any]:
        return {
            "repos": [
                {"name": p.name, "path": str(p.expanduser().resolve())}
                for p in cfg.registered_repos
                if p.expanduser().exists()
            ]
        }

    @app.get("/api/v1/quotas")
    async def get_provider_quotas(
        refresh: bool = Query(default=False),
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        snap = await quotas.get_snapshot(force_refresh=refresh)
        return snap.model_dump()

    @app.get("/api/v1/power/status")
    async def get_power_status(_user: str = Depends(verify_tailscale_user)) -> dict[str, Any]:
        snap = await power.get_status(include_local_check=True)
        return snap.model_dump()

    @app.post("/api/v1/power/keep-awake")
    async def set_power_keep_awake(
        req: KeepAwakeRequest,
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        power.set_keep_awake(req.duration_sec)
        snap = await power.get_status(include_local_check=True)
        return snap.model_dump()

    @app.post("/api/v1/power/sleep")
    async def trigger_power_sleep(
        req: SleepNowRequest,
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await power.request_sleep_now(force=req.force)
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.get("/api/v1/fleet")
    async def get_fleet(_user: str = Depends(verify_tailscale_user)) -> dict[str, Any]:
        sessions = await store.list_sessions()
        agents = await store.list_agents()
        pending_gates = await store.list_pending_gates()
        pending_schedules = await store.list_scheduled_events(only_pending=True)
        power_snap = await power.get_status(include_local_check=False)
        agents_by_sess: dict[str, list[dict[str, Any]]] = {}
        for a in agents:
            agents_by_sess.setdefault(a.session_id, []).append(a.model_dump())
        return {
            "latest_seq": store.latest_seq,
            "sleep_inhibited": sleep_inhibitor.is_inhibited,
            "power": power_snap.model_dump(),
            "local_gpu": hub.gpu_scheduler.snapshot(),
            "providers": [p.model_dump() for p in hub.driver_registry.list_providers()],
            "pending_gates": [g.model_dump() for g in pending_gates],
            "pending_schedules": [hub._serialize_schedule(s) for s in pending_schedules],
            "sessions": [
                {**s.model_dump(), "agents": agents_by_sess.get(s.id, [])}
                for s in sessions
            ],
        }

    @app.post("/api/v1/sessions")
    async def create_session(
        req: CreateSessionRequest, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        power.record_user_activity("create_session")
        try:
            session, agents = await hub.create_session(req)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        if not (req.title or "").strip() and cfg.llama_slot0_enabled and cfg.llm_configured:
            task = asyncio.create_task(
                _refine_session_title(session.id, req.prompt, session.title)
            )
            bg_title_tasks.add(task)
            task.add_done_callback(bg_title_tasks.discard)
        return {
            "session": session.model_dump(),
            "agents": [a.model_dump() for a in agents],
            "latest_seq": store.latest_seq,
        }

    @app.get("/api/v1/sessions/{session_id}")
    async def get_session_detail(
        session_id: str, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        session = await store.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        return {
            "session": session.model_dump(),
            "agents": [a.model_dump() for a in await store.list_agents(session_id)],
            "pending_gates": [g.model_dump() for g in await store.list_pending_gates(session_id)],
            "schedules": [
                hub._serialize_schedule(s) for s in await store.list_scheduled_events(session_id)
            ],
            "blackboard": [b.model_dump() for b in await store.list_blackboard_items(session_id)],
            "leases": [l.model_dump() for l in await store.list_leases(session_id)],
            "visualizations": await store.list_visualizations(session_id, include_html=False),
            "chat_entries": [
                e.model_dump() for e in await store.get_recent_chat_entries(session_id, limit=500)
            ],
            "events": [
                e.model_dump()
                for e in await store.get_events_since(
                    0, session_id=session_id, only_mobile_visible=True, limit=1000
                )
            ],
        }

    @app.get("/api/v1/sessions/{session_id}/visualize")
    async def get_session_visualize_meta(
        session_id: str, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        session = await store.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        versions = await store.list_visualizations(session_id, include_html=False)
        if not versions:
            rec = await visualize.build_deterministic_snapshot(session)
            versions = [rec.model_dump(exclude={"html"})]
        return {
            "session_id": session_id,
            "viz_url": f"/s/{session_id}/viz/",
            "versions": versions,
            "latest": versions[0] if versions else None,
        }

    @app.post("/api/v1/sessions/{session_id}/visualize/refresh")
    async def refresh_session_visualize(
        session_id: str, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        power.record_user_activity("refresh_visualize")
        session = await store.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        diff_files = await hub.get_session_diffs(session_id)
        rec = await visualize.evolve_visualization(session, diff_files=diff_files, force=True)
        return {
            "ok": True,
            "visualization": rec.model_dump(exclude={"html"}) if rec else None,
            "versions": await store.list_visualizations(session_id, include_html=False),
        }

    @app.post("/api/v1/sessions/{session_id}/archive")
    async def archive_session(
        session_id: str, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            return await hub.archive_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/v1/sessions/{session_id}/yolo")
    async def set_session_yolo_mode(
        session_id: str,
        req: UpdateYoloModeRequest,
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await hub.set_session_yolo_mode(session_id, req.yolo_mode)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.delete("/api/v1/sessions/{session_id}")
    async def delete_session(
        session_id: str, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            res = await hub.delete_session(session_id)
            await visualize.delete_session_repo(session_id)
            return res
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.get("/s/{session_id}/viz")
    async def redirect_session_viz_root(
        session_id: str, _user: str = Depends(verify_tailscale_user)
    ) -> RedirectResponse:
        return RedirectResponse(url=f"/s/{session_id}/viz/", status_code=307)

    @app.get("/s/{session_id}/viz/")
    @app.get("/s/{session_id}/viz/{asset_path:path}")
    async def serve_session_viz_asset(
        session_id: str,
        asset_path: str = "index.html",
        v: int | None = Query(default=None, ge=1),
        _user: str = Depends(verify_tailscale_user),
    ) -> Response:
        rel = asset_path.strip("/") or "index.html"
        try:
            res = await visualize.read_asset(session_id, rel, version=v)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if res is None:
            raise HTTPException(status_code=404, detail="Visualization asset not found")
        data, media_type = res
        headers = {"Cache-Control": "no-store"}
        if "text/html" in media_type:
            headers["Content-Security-Policy"] = VISUALIZE_CSP
        return Response(content=data, media_type=media_type, headers=headers)

    @app.post("/api/v1/sessions/{session_id}/agents")
    async def add_agent(
        session_id: str, req: AddAgentRequest, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            agent = await hub.add_agent(session_id, req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))
        return {"agent": agent.model_dump()}

    @app.post("/api/v1/sessions/{session_id}/steer")
    async def steer_session(
        session_id: str, req: SteerRequest, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        power.record_user_activity("steer_session")
        try:
            return await hub.steer_session(session_id, req)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc))

    @app.get("/api/v1/sessions/{session_id}/schedules")
    async def list_session_schedules(
        session_id: str,
        include_inactive: bool = Query(default=False),
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await hub.list_schedules(session_id, include_inactive=include_inactive)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/v1/sessions/{session_id}/schedules")
    async def create_session_schedule(
        session_id: str,
        req: CreateScheduleRequest,
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await hub.schedule_wakeup(
                session_id,
                caller="user",
                prompt=req.prompt,
                delay_seconds=req.delay_seconds,
                run_at=req.run_at,
                label=req.label,
                repeat_interval_seconds=req.repeat_interval_seconds,
                max_runs=req.max_runs,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/v1/sessions/{session_id}/schedules/{schedule_id}")
    async def cancel_session_schedule(
        session_id: str,
        schedule_id: str,
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await hub.cancel_schedule(session_id, schedule_id, caller="user")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now")
    async def run_session_schedule_now(
        session_id: str,
        schedule_id: str,
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            return await hub.run_schedule_now(session_id, schedule_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/v1/sessions/{session_id}/merge-slice")
    async def merge_slice(
        session_id: str, req: MergeSliceRequest, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            return await hub.merge_child_slice(session_id, req.agent_id)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.post("/api/v1/sessions/{session_id}/land")
    async def land_session(
        session_id: str, req: LandSessionRequest, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        try:
            return await hub.land_session(session_id, req)
        except (KeyError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/v1/sessions/{session_id}/diffs")
    async def get_diffs(
        session_id: str, _user: str = Depends(verify_tailscale_user)
    ) -> dict[str, Any]:
        return {"files": await hub.get_session_diffs(session_id)}

    @app.get("/api/v1/sessions/{session_id}/raw")
    async def get_raw_events(
        session_id: str,
        from_seq: int = Query(default=0, ge=0),
        to_seq: int | None = Query(default=None, ge=0),
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        events = await store.get_raw_events_range(session_id, from_seq=from_seq, to_seq=to_seq)
        return {
            "session_id": session_id,
            "events": [e.model_dump() for e in events],
            "blackboard": [b.model_dump() for b in await store.list_blackboard_items(session_id)],
        }

    @app.post("/api/v1/gates/{gate_id}/resolve")
    async def resolve_gate(
        gate_id: str,
        request: Request,
        decision: GateDecision | None = Query(default=None),
        _user: str = Depends(verify_tailscale_user),
    ) -> dict[str, Any]:
        """Supports both JSON body (PWA) and query param ?decision=accept (ntfy lock-screen POST)."""
        power.record_user_activity("resolve_gate")
        feedback: str | None = None
        if decision is None:
            try:
                body = ResolveGateRequest.model_validate(await request.json())
                decision = body.decision
                feedback = body.feedback
            except Exception as exc:
                raise HTTPException(status_code=422, detail=f"Missing gate decision: {exc}")
        try:
            gate = await hub.resolve_gate(gate_id, decision, feedback=feedback)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        await compiler.emit_gate_resolved(gate)
        return {"gate": gate.model_dump()}

    # -----------------------------------------------------------------------
    # Monotonic seq_id WebSocket Delta Stream
    # -----------------------------------------------------------------------

    @app.websocket("/api/v1/stream")
    async def ws_event_stream(
        ws: WebSocket,
        since: int = Query(default=0, ge=0),
        session_id: str | None = Query(default=None),
    ) -> None:
        ok, _code, _detail, _principal = auth.check_headers(ws.headers)
        if not ok:
            await ws.close(code=4401)
            return

        await ws.accept()
        send_lock = asyncio.Lock()
        live_q = store.subscribe_live()
        live_task: asyncio.Task[None] | None = None

        async def safe_send(obj: dict[str, Any]) -> None:
            async with send_lock:
                try:
                    await ws.send_json(obj)
                except (WebSocketDisconnect, RuntimeError, ConnectionError, OSError) as exc:
                    raise WebSocketDisconnect(code=1001) from exc

        async def live_pump() -> None:
            try:
                while True:
                    frame = await live_q.get()
                    if session_id and frame.get("session_id") != session_id:
                        continue
                    await safe_send(frame)
            except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError, ConnectionError, OSError):
                return

        cursor = since
        try:
            if cursor > store.latest_seq:
                cursor = 0
                await safe_send({"kind": "cursor_reset", "latest_seq": store.latest_seq})
            while True:
                batch = await store.get_events_since(
                    cursor, session_id=session_id, only_mobile_visible=True, limit=200
                )
                for ev in batch:
                    await safe_send(ev.model_dump())
                    cursor = ev.seq_id
                # Start live ephemeral delta/status stream only after initial persisted catch-up flushes
                if live_task is None and len(batch) < 200:
                    while not live_q.empty():
                        try:
                            live_q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    live_task = asyncio.create_task(live_pump())
                await store.wait_for_events(cursor, timeout=20.0)
                if store.latest_seq == cursor:
                    await safe_send({"kind": "heartbeat", "latest_seq": cursor})
        except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError, ConnectionError, OSError):
            return
        finally:
            if live_task is not None:
                live_task.cancel()
            store.unsubscribe_live(live_q)

    # -----------------------------------------------------------------------
    # Optional Static Client Bundle Serving (runs cleanly API-only if client deployed separately)
    # -----------------------------------------------------------------------

    client_dist = cfg.effective_client_dist_dir
    if client_dist.is_dir():
        assets_dir = client_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="client-assets")

        @app.get("/runtime-config.json")
        async def serve_runtime_config(_user: str = Depends(verify_tailscale_user)) -> Response:
            cfg_file = client_dist / "runtime-config.json"
            data: dict[str, Any] = {}
            if cfg_file.is_file():
                try:
                    parsed = json.loads(cfg_file.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        data = parsed
                except Exception:
                    data = {}
            if cfg.gateway_base_url or data.get("gateway_enabled"):
                data["wake_token"] = None
            return JSONResponse(data, headers={"Cache-Control": "no-store"})

        @app.get("/{full_path:path}")
        async def serve_client(full_path: str) -> Any:
            if full_path.startswith(("api/", "mcp/", "preview/", "internal/")):
                raise HTTPException(status_code=404, detail="Not found")
            candidate = (client_dist / full_path).resolve()
            if candidate.name == "runtime-config.json":
                raise HTTPException(status_code=401, detail="Authentication required")
            if full_path and candidate.is_file() and str(candidate).startswith(str(client_dist.resolve())):
                return FileResponse(candidate)
            index = client_dist / "index.html"
            if index.is_file():
                return FileResponse(index)
            return JSONResponse({"status": "agent-tunnel server running (client not bundled locally)"})

    return app


app = create_app()
