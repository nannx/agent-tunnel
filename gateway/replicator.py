"""Upstream replicator: single WS to desktop, mirror fleet/events/viz into GatewayStore."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

import httpx
import websockets

from gateway.config import GatewayConfig
from gateway.presign import hydrate_payload_media_urls
from gateway.store import GatewayStore
from gateway.transport import UpstreamTransport
from gateway.tunnel import WorkerTunnel
from gateway.worker_fsm import WorkerLifecycleManager

logger = logging.getLogger(__name__)

EPHEMERAL_KINDS = {"text_delta", "text_clear", "agent_status"}
VIZ_DEFAULT_FILES = ["index.html", "theme.css", "agent-tunnel-bridge.js"]


def _default_ws_connector(url: str, headers: dict[str, str]):
    return websockets.connect(url, additional_headers=headers)


class UpstreamReplicator:
    def __init__(
        self,
        config: GatewayConfig,
        store: GatewayStore,
        worker_fsm: WorkerLifecycleManager,
        *,
        transport: UpstreamTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
        ws_connector: Callable[[str, dict[str, str]], Any] | None = None,
        worker_tunnel: Any = None,
    ) -> None:
        self.config = config
        self.store = store
        self.worker_fsm = worker_fsm
        self._owns_transport = transport is None
        self.transport = transport or UpstreamTransport(
            config, worker_tunnel or WorkerTunnel(), http_client=http_client
        )
        self._ws_connector = ws_connector or _default_ws_connector
        self._run_task: asyncio.Task[None] | None = None
        self._ws: Any = None
        self._shutting_down = False
        self._fleet_sync_event = asyncio.Event()
        self._online_event = asyncio.Event()
        self._fleet_sync_task: asyncio.Task[None] | None = None
        self._viz_tasks: set[asyncio.Task[None]] = set()

    def notify_online(self) -> None:
        self._online_event.set()
        self._fleet_sync_event.set()

    async def start(self) -> None:
        self._run_task = asyncio.create_task(self._run_loop())
        self._fleet_sync_task = asyncio.create_task(self._fleet_sync_loop())

    async def shutdown(self) -> None:
        self._shutting_down = True
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        for task in (self._run_task, self._fleet_sync_task, *self._viz_tasks):
            if task and not task.done():
                task.cancel()
        tasks = [t for t in (self._run_task, self._fleet_sync_task, *self._viz_tasks) if t]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._owns_transport:
            await self.transport.close()

    def trigger_sync(self) -> None:
        self._fleet_sync_event.set()

    async def _sync_meta_endpoint(self, key: str, path: str) -> dict[str, Any] | None:
        try:
            data = await self._fetch_json(path)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            logger.debug("%s sync skipped: %s", key, exc)
            return None
        if isinstance(data, dict):
            if key == "fleet" and isinstance(data.get("power"), dict) and "wake_service_token" in data["power"]:
                data = {**data, "power": {**data["power"], "wake_service_token": None}}
            await self.store.set_meta(key, data)
            return data
        return None

    async def sync_fleet_now(self) -> None:
        fleet = await self._sync_meta_endpoint("fleet", "/api/v1/fleet")
        if fleet and isinstance(fleet.get("sessions"), list):
            await self.store.upsert_sessions_from_fleet(fleet["sessions"])
        await self._sync_meta_endpoint("providers", "/api/v1/providers")
        await self._sync_meta_endpoint("repos", "/api/v1/repos")

    async def sync_viz_for_session(self, session_id: str, version: int | None = None) -> None:
        try:
            meta = await self._fetch_json(f"/api/v1/sessions/{session_id}/visualize")
            versions = meta.get("versions") or ([meta] if isinstance(meta, dict) else [])
            if versions:
                await self.store.save_viz_versions(session_id, versions)
            targets: list[tuple[int, list[str]]] = []
            if version is not None:
                matched = next((v for v in versions if int(v.get("version", -1)) == int(version)), None)
                files = list(matched.get("files") or VIZ_DEFAULT_FILES) if matched else VIZ_DEFAULT_FILES
                targets = [(int(version), files)]
            elif versions:
                latest = max(versions, key=lambda v: int(v.get("version", 1)))
                ver = int(latest.get("version", 1))
                targets = [(ver, list(latest.get("files") or VIZ_DEFAULT_FILES))]
            for ver, files in targets:
                for rel in files:
                    try:
                        resp = await self.transport.request(
                            "GET",
                            f"/s/{session_id}/viz/{rel}",
                            query_string=f"v={ver}",
                            timeout=10.0,
                        )
                        if resp.status_code < 400:
                            await self.store.save_viz_asset(session_id, ver, rel, resp.content)
                    except Exception:
                        logger.debug("viz asset sync failed %s/%s/%s", session_id, ver, rel, exc_info=True)
        except Exception:
            logger.debug("viz sync failed for %s", session_id, exc_info=True)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return self.transport.auth_headers()

    async def _fetch_json(self, path: str) -> Any:
        return await self.transport.fetch_json(path, timeout=15.0)

    async def _fleet_sync_loop(self) -> None:
        while not self._shutting_down:
            try:
                await self._fleet_sync_event.wait()
                self._fleet_sync_event.clear()
                await asyncio.sleep(0.25)  # snappy debounce
                if self.worker_fsm.state == "online":
                    await self.sync_fleet_now()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("fleet sync loop failed", exc_info=True)

    async def _run_loop(self) -> None:
        while not self._shutting_down:
            # When the outbound worker tunnel is connected, stream frames arrive directly over it.
            if self.transport.has_live_tunnel:
                self._online_event.clear()
                try:
                    await asyncio.wait_for(self._online_event.wait(), timeout=2.0)
                except TimeoutError:
                    continue
                continue
            if not self.config.upstream_url:
                await asyncio.sleep(2.0)
                continue
            if self.worker_fsm.state != "online":
                self._online_event.clear()
                try:
                    await asyncio.wait_for(self._online_event.wait(), timeout=2.0)
                except TimeoutError:
                    continue
                if self.worker_fsm.state != "online":
                    continue
            try:
                url = f"{self.config.upstream_ws_url}/api/v1/stream?since={self.store.latest_seq}"
                async with self._ws_connector(url, self._headers()) as ws:
                    self._ws = ws
                    await self.sync_fleet_now()
                    async for raw in ws:
                        try:
                            frame = json.loads(raw) if isinstance(raw, str) else json.loads(raw.decode())
                        except Exception:
                            continue
                        await self._handle_frame(frame)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("replicator WS loop error", exc_info=True)
            finally:
                self._ws = None
            if self._shutting_down:
                break
            # Probe once; if unreachable, sleep until worker is online again.
            try:
                if not await self.worker_fsm.probe_upstream_health():
                    if self.worker_fsm.state != "waking":
                        await self.worker_fsm.mark_sleeping(reason="stream_closed")
                else:
                    await asyncio.sleep(0.5)
            except Exception:
                await asyncio.sleep(1.0)

    async def _handle_frame(self, frame: dict) -> None:
        kind = frame.get("kind")
        if kind == "heartbeat":
            self.worker_fsm.touch_last_seen()
            self.store.broadcast(frame)
            return
        if kind == "cursor_reset":
            await self.store.reset_events()
            self.store.broadcast(frame)
            return
        if kind in EPHEMERAL_KINDS:
            self.store.broadcast(frame)
            return
        if isinstance(frame.get("seq_id"), int):
            await self.store.upsert_event(frame)
            broadcast_frame = frame
            if self.config.storage_public_url and self.config.storage_secret and frame.get("session_id"):
                broadcast_frame = hydrate_payload_media_urls(
                    frame,
                    public_url=self.config.storage_public_url,
                    secret=self.config.storage_secret,
                    session_id=str(frame["session_id"]),
                    ttl_sec=self.config.storage_presign_ttl_sec,
                )
            self.store.broadcast(broadcast_frame)
            if kind == "visualize_updated" and frame.get("session_id"):
                task = asyncio.create_task(self.sync_viz_for_session(str(frame["session_id"])))
                self._viz_tasks.add(task)
                task.add_done_callback(self._viz_tasks.discard)
            if kind in ("session_state", "gate_state") or (
                kind == "chat_entry" and frame.get("agent_id") not in (None, "user")
            ):
                self.trigger_sync()
            return
        self.store.broadcast(frame)
