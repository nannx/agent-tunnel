"""Worker lifecycle FSM: online / sleeping / waking / degraded, WoL + health probing."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from typing import Any, Awaitable, Callable

import httpx

from gateway.config import GatewayConfig
from gateway.store import GatewayStore
from gateway.transport import UpstreamTransport
from gateway.tunnel import WorkerTunnel

logger = logging.getLogger(__name__)

STATES = ("online", "sleeping", "waking", "degraded")


def _default_wol_sender(config: GatewayConfig) -> int:
    from gateway.wol import send_wol_packets

    return send_wol_packets(config.desktop_macs, config.broadcast_addrs, port=config.wol_port)


class WorkerLifecycleManager:
    def __init__(
        self,
        config: GatewayConfig,
        store: GatewayStore,
        *,
        transport: UpstreamTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
        wol_sender: Callable[..., Any] | None = None,
        now_fn: Callable[[], float] | None = None,
        on_online: Callable[[], Awaitable[None]] | None = None,
        worker_tunnel: Any = None,
    ) -> None:
        self.config = config
        self.store = store
        self._owns_transport = transport is None
        self.transport = transport or UpstreamTransport(
            config, worker_tunnel or WorkerTunnel(), http_client=http_client
        )
        self._wol_sender = wol_sender or (lambda: _default_wol_sender(config))
        self._now = now_fn or time.time
        self.on_online = on_online
        self._state: str = "sleeping"
        self._last_seen_at: float | None = None
        self._last_wake_at: float | None = None
        self._total_wakes: int = 0
        self._next_wake_at: float | None = None
        self._wake_started_at: float | None = None
        self._last_wol_at: float = 0.0
        self._wake_task: asyncio.Task[None] | None = None
        self._scheduled_task: asyncio.Task[None] | None = None
        self._initial_task: asyncio.Task[None] | None = None
        self._shutting_down = False
        self._wake_on_app_open: bool = bool(config.wake_on_app_open)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        val = await self.store.get_meta("wake_on_app_open", None)
        if isinstance(val, bool):
            self._wake_on_app_open = val
        nxt = await self.store.get_meta("next_wake_at", None)
        if isinstance(nxt, (int, float)) and nxt > self._now():
            self._next_wake_at = float(nxt)
        self._scheduled_task = asyncio.create_task(self._scheduled_loop())
        self._initial_task = asyncio.create_task(self._initial_probe())

    async def shutdown(self) -> None:
        self._shutting_down = True
        for task in (self._scheduled_task, self._initial_task, self._wake_task):
            if task and not task.done():
                task.cancel()
        tasks = [t for t in (self._scheduled_task, self._initial_task, self._wake_task) if t]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._owns_transport:
            await self.transport.close()

    @property
    def state(self) -> str:
        return self._state

    @property
    def wake_on_app_open(self) -> bool:
        return self._wake_on_app_open

    def touch_last_seen(self) -> None:
        self._last_seen_at = self._now()

    async def _persist_meta(self, key: str, value: Any) -> None:
        try:
            await self.store.set_meta(key, value)
        except Exception:
            logger.warning("Failed persisting gateway meta key=%s", key, exc_info=True)

    async def set_wake_on_app_open(self, value: bool) -> None:
        self._wake_on_app_open = bool(value)
        await self._persist_meta("wake_on_app_open", self._wake_on_app_open)

    def snapshot(self) -> dict[str, Any]:
        elapsed = 0.0
        if self._state == "waking" and self._wake_started_at:
            elapsed = max(0.0, self._now() - self._wake_started_at)
        return {
            "enabled": True,
            "worker_state": self._state,
            "worker_last_seen_at": self._last_seen_at,
            "wake_elapsed_sec": elapsed,
            "queued_commands": self.store.pending_command_count,
            "wake_on_app_open": self._wake_on_app_open,
            "next_wake_at": self._next_wake_at,
            "total_wakes": self._total_wakes,
            "last_wake_at": self._last_wake_at,
        }

    # ------------------------------------------------------------------
    # Probing / transitions
    # ------------------------------------------------------------------

    async def probe_upstream_health(self, timeout: float = 2.0) -> bool:
        return await self.transport.probe_health(timeout=timeout)

    async def mark_online(self, reason: str = "probe") -> None:
        await self._cancel_wake_loop()
        self._state = "online"
        self._last_seen_at = self._now()
        self._last_wake_at = self._last_seen_at
        self._wake_started_at = None
        await self._persist_meta("worker_last_seen_at", self._last_seen_at)
        self._broadcast_state(reason)
        if self.on_online is not None:
            try:
                res = self.on_online()
                if inspect.isawaitable(res):
                    await res
            except Exception:
                logger.exception("on_online callback failed")

    async def mark_sleeping(self, next_wake_at: float | None = None, reason: str = "worker_sleeping") -> None:
        await self._cancel_wake_loop()
        if next_wake_at is not None:
            self._next_wake_at = float(next_wake_at)
            await self._persist_meta("next_wake_at", self._next_wake_at)
        self._state = "sleeping"
        self._wake_started_at = None
        self._broadcast_state(reason)

    async def set_next_wake_at(self, epoch: float | None) -> dict[str, Any]:
        self._next_wake_at = float(epoch) if epoch and float(epoch) > 0 else None
        await self._persist_meta("next_wake_at", self._next_wake_at)
        return {"ok": True, "next_wake_at": self._next_wake_at}

    async def ensure_waking(self, reason: str = "command") -> dict[str, Any]:
        if self._state == "online":
            return {"ok": True, "status": "online", "reason": reason}
        now = self._now()
        if self._state == "waking" and self._wake_task and not self._wake_task.done():
            return {"ok": True, "status": "waking", "reason": reason, "coalesced": True}
        self._state = "waking"
        self._wake_started_at = now
        self._total_wakes += 1
        self._broadcast_state(reason)
        self._wake_task = asyncio.create_task(self._wake_loop())
        return {"ok": True, "status": "waking", "reason": reason}

    async def on_app_open(self) -> None:
        if self._wake_on_app_open and self._state in ("sleeping", "degraded"):
            await self.ensure_waking("app_open")

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _broadcast_state(self, reason: str = "") -> None:
        snap = self.snapshot()
        self.store.broadcast({
            "kind": "worker_state",
            **snap,
            "state": self._state,
            "reason": reason,
            "last_seen_at": self._last_seen_at,
        })

    async def _cancel_wake_loop(self) -> None:
        task = self._wake_task
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self._wake_task = None

    async def _initial_probe(self) -> None:
        try:
            if await self.probe_upstream_health(timeout=2.0):
                await self.mark_online("initial_probe")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("initial health probe failed", exc_info=True)

    async def _scheduled_loop(self) -> None:
        try:
            while not self._shutting_down:
                await asyncio.sleep(1.0)
                if self._next_wake_at and self._now() >= self._next_wake_at:
                    self._next_wake_at = None
                    await self._persist_meta("next_wake_at", None)
                    await self.ensure_waking("scheduled_backup")
        except asyncio.CancelledError:
            return

    async def _send_wol(self) -> None:
        repeats = max(1, int(self.config.wol_burst_repeats))
        interval = max(0.05, float(self.config.wol_burst_interval_sec))
        for idx in range(repeats):
            if self._shutting_down or self._state != "waking":
                return
            try:
                if inspect.iscoroutinefunction(self._wol_sender):
                    await self._wol_sender()
                else:
                    res = await asyncio.to_thread(self._wol_sender)
                    if inspect.isawaitable(res):
                        await res
                self._last_wol_at = self._now()
            except OSError as exc:
                logger.warning("WoL send failed: %s", exc)
            except Exception:
                logger.debug("WoL send failed", exc_info=True)
            if idx + 1 < repeats:
                await asyncio.sleep(min(interval, self.config.health_probe_interval_sec))

    async def _wake_loop(self) -> None:
        started = self._now()
        last_wol = 0.0
        last_probe = 0.0
        try:
            while not self._shutting_down and self._state == "waking":
                if self._now() - started > self.config.wake_timeout_sec:
                    self._state = "degraded"
                    self._wake_started_at = None
                    self._broadcast_state("wake_timeout")
                    return
                if self._now() - last_wol >= self.config.wol_retry_interval_sec:
                    await self._send_wol()
                    last_wol = self._now()
                if self._now() - last_probe >= self.config.health_probe_interval_sec:
                    last_probe = self._now()
                    if await self.probe_upstream_health():
                        await self.mark_online("wake_probe")
                        return
                    self._broadcast_state("waking_probe")
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("wake loop failed")
            if self._state == "waking":
                self._state = "degraded"
                self._broadcast_state("wake_loop_error")
