"""FastAPI desktop worker server composition root: auth, FastMCP, Slot 0/1, WorkerLink & routers."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.auth import RequestAuth
from backend.blackboard_mcp import ScopedBlackboardMCP
from backend.config import Settings
from backend.drivers.base import DriverEvent
from backend.idempotency import IdempotencyMiddleware
from backend.linux_supervisor import SleepInhibitor
from backend.local_gpu import LlamaWorkerRelay, LocalGpuScheduler
from backend.media import MediaService
from backend.models import (
    AgentRecord,
    ApprovalGateRecord,
    ScheduledEventRecord,
    SessionRecord,
)
from backend.notifications import NotificationDispatcher
from backend.power_manager import PowerManager
from backend.presentation.hydrator import PresentationHydrator
from backend.presentation.llama_slot0 import LlamaSlot0Client
from backend.presentation.proxy_preview import LocalPreviewProxy
from backend.presentation.visualize_repo import VISUALIZE_THEME_GUIDE, VisualizeEngine
from backend.provider_quota import ProviderQuotaService
from backend.routes.context import ServerContext
from backend.routes.control import build_control_router
from backend.routes.media import build_media_router
from backend.routes.sessions import build_sessions_router
from backend.routes.visualize import build_visualize_router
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
    storage_http_client: httpx.AsyncClient | None = None,
    quota_service: ProviderQuotaService | None = None,
    power_manager: PowerManager | None = None,
) -> FastAPI:
    _configure_logging()
    cfg = settings or Settings()

    store = EventStore(cfg.db_path)
    workspaces = WorkspaceManager(cfg)
    sleep_inhibitor = SleepInhibitor()
    slot0 = LlamaSlot0Client(cfg, http_client=llama_http_client)
    hydrator = PresentationHydrator(store, slot0)
    visualize = VisualizeEngine(cfg, store, slot0)
    media = MediaService(cfg, store, http_client=storage_http_client)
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
    blackboard_mcp = ScopedBlackboardMCP(store, settings=cfg)

    async def on_driver_event(
        session: SessionRecord, agent: AgentRecord, event: DriverEvent
    ) -> None:
        diffs = None
        if event.kind == "turn_complete" and session.mode == "repo":
            diffs = await workspaces.get_unified_diff(Path(agent.worktree_path))
        await hydrator.handle_driver_event(session, agent, event)
        if event.kind == "turn_complete":
            power.record_user_activity("agent_turn_complete")
            try:
                await media.scan_session_outbox(session, agent_id=agent.id)
            except Exception:
                logger.warning("Outbox media scan failed for %s", session.id, exc_info=True)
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
        hydrator.schedule_gate_risk(session, gate)
        await notifier.notify_approval_gate(session, gate)

    async def on_session_created(
        session: SessionRecord, agents: list[AgentRecord]
    ) -> None:
        await store.append_event(
            session.id,
            "session_state",
            raw_payload={"event": "session_created", "session": session.model_dump()},
        )
        board = await store.list_blackboard_items(session.id, limit=1)
        init_goal = board[0].summary if board else session.title
        await visualize.emit_initial_visualization(session, init_goal, agents)

    async def on_preview_detected(session: SessionRecord, port: int) -> None:
        await store.append_event(
            session.id,
            "session_state",
            raw_payload={
                "event": "preview_detected",
                "port": port,
                "preview_url": f"/preview/{session.id}/",
            },
        )

    async def on_schedule_fired(session: SessionRecord, schedule: ScheduledEventRecord) -> None:
        label = schedule.label or "Scheduled wakeup"
        await notifier.notify_milestone(
            session,
            f"Wakeup: {label}",
            f"Woke @{schedule.target_agent_id}: {schedule.prompt[:220]}",
        )

    relay_host = "127.0.0.1" if cfg.bind_host in ("", "0.0.0.0", "::") else cfg.bind_host
    if ":" in relay_host and not relay_host.startswith("["):
        relay_host = f"[{relay_host}]"
    llama_worker_relay_url = f"http://{relay_host}:{cfg.bind_port}/internal/llama-worker/v1"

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
        media=media,
        llama_worker_relay_url=llama_worker_relay_url,
        llama_worker_relay_token=worker_relay.relay_token,
    )
    blackboard_mcp.on_invoke_subagent = hub.invoke_subagent
    blackboard_mcp.on_steer_peer = hub.steer_peer_from_mcp
    blackboard_mcp.on_schedule_wakeup = hub.schedule_wakeup
    blackboard_mcp.on_list_schedules = hub.list_schedules
    blackboard_mcp.on_cancel_schedule = hub.cancel_schedule

    async def on_publish_media(
        session_id: str,
        *,
        caller: str,
        source_path: str,
        caption: str = "",
        post_to_chat: bool = True,
    ) -> dict[str, Any]:
        sess = await store.get_session(session_id)
        if not sess:
            raise KeyError(f"Session not found: {session_id}")
        return await media.publish_output_file(
            sess,
            source_path,
            agent_id=caller,
            origin="agent_mcp",
            caption=caption,
            post_to_chat=post_to_chat,
        )

    blackboard_mcp.on_publish_media = on_publish_media

    worker_link_ref: list[WorkerLinkClient | None] = [None]

    async def _on_system_resume() -> None:
        hub.notify_scheduler()
        if worker_link_ref[0] is not None:
            worker_link_ref[0].notify_resume()

    async def _on_before_sleep(wake_epoch: int | None) -> bool:
        if worker_link_ref[0] is not None:
            return await worker_link_ref[0].notify_sleeping(wake_epoch)
        return False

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
        await power.load_persisted_state()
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
            await hydrator.shutdown()
            await visualize.shutdown()
            await media.close()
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
    auth = RequestAuth(cfg)
    worker_link = WorkerLinkClient(app=app, settings=cfg, store=store)
    worker_link_ref[0] = worker_link

    app.state.settings = cfg
    app.state.store = store
    app.state.hub = hub
    app.state.driver_registry = hub.driver_registry
    app.state.hydrator = hydrator
    app.state.visualize = visualize
    app.state.media = media
    app.state.blackboard_mcp = blackboard_mcp
    app.state.worker_relay = worker_relay
    app.state.gpu_scheduler = gpu_scheduler
    app.state.quota_service = quotas
    app.state.auth = auth
    app.state.power_manager = power
    app.state.worker_link = worker_link

    app.add_middleware(IdempotencyMiddleware, store=store, auth=auth)

    ctx = ServerContext(
        cfg=cfg,
        store=store,
        hub=hub,
        visualize=visualize,
        media=media,
        quotas=quotas,
        power=power,
        sleep_inhibitor=sleep_inhibitor,
        auth=auth,
        bg_title_tasks=bg_title_tasks,
        refine_session_title=_refine_session_title,
    )

    # Mount Scoped FastMCP, Slot-1 Local GPU Relay, Preview Proxy, and Control/Session/Visualize/Media routers
    app.include_router(blackboard_mcp.router)
    app.include_router(worker_relay.router)
    app.include_router(preview_proxy.router, dependencies=[Depends(ctx.verify_tailscale_user)])
    app.include_router(build_control_router(ctx))
    app.include_router(build_sessions_router(ctx))
    app.include_router(build_visualize_router(ctx))
    app.include_router(build_media_router(ctx))

    # Optional Static Client Bundle Serving (runs cleanly API-only if client deployed separately)
    client_dist = cfg.effective_client_dist_dir
    if client_dist.is_dir():
        assets_dir = client_dist / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="client-assets")

        @app.get("/runtime-config.json")
        async def serve_runtime_config(_user: str = Depends(ctx.verify_tailscale_user)) -> Response:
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
                headers = {"Cache-Control": "no-cache"} if candidate.name in ("sw.js", "index.html", "manifest.webmanifest") else None
                return FileResponse(candidate, headers=headers)
            index = client_dist / "index.html"
            if index.is_file():
                return FileResponse(index, headers={"Cache-Control": "no-cache"})
            return JSONResponse({"status": "agent-tunnel server running (client not bundled locally)"})

    return app


app = create_app()

