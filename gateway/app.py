"""Unified FastAPI 24/7 Edge Staging Gateway composition root."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from gateway.auth import GatewayAuth
from gateway.config import GatewayConfig
from gateway.outbox import OutboxDrainer
from gateway.replicator import UpstreamReplicator
from gateway.routes.context import VISUALIZE_CSP, GatewayContext
from gateway.routes.power_stream import build_power_stream_router
from gateway.routes.sessions import build_sessions_router
from gateway.routes.worker import build_worker_router
from gateway.store import GatewayStore
from gateway.transport import UpstreamTransport
from gateway.tunnel import WorkerTunnel
from gateway.worker_fsm import WorkerLifecycleManager

__all__ = ["VISUALIZE_CSP", "create_gateway_app"]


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
        if (
            cmd.get("method") == "DELETE"
            and str(cmd.get("path", "")).startswith("/api/v1/sessions/")
            and cmd.get("session_id")
        ):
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

    ctx = GatewayContext(
        cfg=cfg,
        store=store,
        auth=auth,
        worker_tunnel=worker_tunnel,
        transport=transport,
        worker_fsm=worker_fsm,
        replicator=replicator,
        outbox=outbox,
    )
    app.include_router(build_worker_router(ctx))
    app.include_router(build_sessions_router(ctx))
    app.include_router(build_power_stream_router(ctx))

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
                headers = {"Cache-Control": "no-cache"} if candidate.name in ("sw.js", "index.html", "manifest.webmanifest") else None
                return FileResponse(candidate, headers=headers)
            index = Path(cfg.client_dist_dir) / "index.html"
            if index.is_file():
                return FileResponse(index, headers={"Cache-Control": "no-cache"})
            return JSONResponse({"status": "agent-tunnel gateway running (client not bundled locally)"})

    return app
