"""Local GPU worker turn scheduler (FIFO, 1-at-a-time on 48GB VRAM) & Slot-1 llama-server relay.

Guarantees:
1. Only `max_concurrent` (default 1) local GPU coding agent turns run at once so the unified 1M KV
   cache on dual RTX 3090s is never thrashed or OOM'd across parallel sessions.
2. Idle local agent subprocesses hold 0 GPU leases and 0 VRAM; queued turns show live queue position
   on mobile and can be cancelled instantaneously (0ms) on Interrupt, Land, or Shutdown.
3. Active turns yield their GPU lease while blocked on a user Approval Gate (`WAITING_APPROVAL`)
   or synchronous local-to-local subagent delegation, eliminating deadlocks.
4. `LlamaWorkerRelay` stamps `"id_slot": 1` on every local worker request (keeping Slot 0 100%
   reserved for mobile A2UI rendering), normalizes Qwen 4 reasoning levels, streams SSE with zero
   buffering, and enforces ephemeral loopback Bearer authentication.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

logger = logging.getLogger(__name__)

LOCAL_GPU_PROVIDERS = frozenset({"opencode"})


def is_local_gpu_provider(provider: str) -> bool:
    return provider in LOCAL_GPU_PROVIDERS


@dataclass
class GpuLease:
    session_id: str
    agent_id: str
    session_title: str
    slot_id: int
    acquired_at: float = field(default_factory=time.time)


@dataclass
class _QueuedWaiter:
    session_id: str
    agent_id: str
    session_title: str
    future: asyncio.Future[GpuLease]
    enqueued_at: float = field(default_factory=time.time)


OnQueuePositionCb = Callable[[str, str, int, str], Awaitable[None]]
OnGpuStateChangeCb = Callable[[dict[str, Any]], Awaitable[None]]


class LocalGpuScheduler:
    """Process-wide FIFO turn scheduler protecting shared local GPU VRAM & KV cache."""

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        first_worker_slot_id: int = 1,
        on_queued: OnQueuePositionCb | None = None,
        on_state_change: OnGpuStateChangeCb | None = None,
    ) -> None:
        self.max_concurrent = max(1, int(max_concurrent))
        self.first_worker_slot_id = first_worker_slot_id
        self.on_queued = on_queued
        self.on_state_change = on_state_change

        self._active: dict[tuple[str, str], GpuLease] = {}
        self._queue: list[_QueuedWaiter] = []
        self._bg_tasks: set[asyncio.Task[None]] = set()

    def _spawn_cb(self, coro: Awaitable[Any]) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    def holds_lease(self, session_id: str, agent_id: str) -> bool:
        return (session_id, agent_id) in self._active

    def is_queued(self, session_id: str, agent_id: str) -> bool:
        return any(w.session_id == session_id and w.agent_id == agent_id and not w.future.done() for w in self._queue)

    def _active_summary(self) -> str:
        if not self._active:
            return ""
        first = next(iter(self._active.values()))
        if first.session_title:
            return f"@{first.agent_id} ({first.session_title})"
        return f"@{first.agent_id}"

    def _next_free_slot_id(self) -> int:
        used = {lease.slot_id for lease in self._active.values()}
        for offset in range(self.max_concurrent):
            cand = self.first_worker_slot_id + offset
            if cand not in used:
                return cand
        return self.first_worker_slot_id

    def snapshot(self) -> dict[str, Any]:
        return {
            "max_concurrent": self.max_concurrent,
            "active": [
                {
                    "session_id": l.session_id,
                    "agent_id": l.agent_id,
                    "session_title": l.session_title,
                    "slot_id": l.slot_id,
                    "since": l.acquired_at,
                }
                for l in self._active.values()
            ],
            "queued": [
                {
                    "position": idx + 1,
                    "session_id": w.session_id,
                    "agent_id": w.agent_id,
                    "session_title": w.session_title,
                }
                for idx, w in enumerate(self._queue)
                if not w.future.done()
            ],
        }

    def _notify_state(self) -> None:
        if self.on_state_change is not None:
            self._spawn_cb(self.on_state_change(self.snapshot()))

    def _notify_queue_positions(self) -> None:
        if self.on_queued is None:
            return
        holder = self._active_summary()
        pos = 1
        for w in self._queue:
            if not w.future.done():
                self._spawn_cb(self.on_queued(w.session_id, w.agent_id, pos, holder))
                pos += 1

    def enqueue(
        self, session_id: str, agent_id: str, session_title: str = ""
    ) -> tuple[asyncio.Future[GpuLease], int, str]:
        """Synchronously register a FIFO waiter (or immediately resolved future if slot free)."""
        key = (session_id, agent_id)
        loop = asyncio.get_running_loop()

        existing = self._active.get(key)
        if existing is not None:
            fut: asyncio.Future[GpuLease] = loop.create_future()
            fut.set_result(existing)
            return fut, 0, ""

        self._queue = [w for w in self._queue if not w.future.done()]
        if len(self._active) < self.max_concurrent and not self._queue:
            lease = GpuLease(
                session_id=session_id,
                agent_id=agent_id,
                session_title=session_title,
                slot_id=self._next_free_slot_id(),
            )
            self._active[key] = lease
            self._notify_state()
            fut = loop.create_future()
            fut.set_result(lease)
            return fut, 0, ""

        # Replace any stale pending waiter for the same (session_id, agent_id)
        self.cancel_queued(session_id, agent_id)
        fut = loop.create_future()
        waiter = _QueuedWaiter(
            session_id=session_id,
            agent_id=agent_id,
            session_title=session_title,
            future=fut,
        )
        self._queue.append(waiter)
        pos = len([w for w in self._queue if not w.future.done()])
        holder = self._active_summary()
        self._notify_state()
        return fut, pos, holder

    async def await_waiter(
        self, session_id: str, agent_id: str, fut: asyncio.Future[GpuLease]
    ) -> GpuLease:
        """Await a future returned by enqueue(), cleaning up queue/lease on cancellation."""
        try:
            return await fut
        except asyncio.CancelledError:
            self._queue = [w for w in self._queue if w.future is not fut and not w.future.done()]
            if fut.done() and not fut.cancelled():
                self.release(session_id, agent_id)
            else:
                self._notify_queue_positions()
                self._notify_state()
            raise

    async def acquire(
        self, session_id: str, agent_id: str, session_title: str = ""
    ) -> GpuLease:
        fut, pos, holder = self.enqueue(session_id, agent_id, session_title=session_title)
        if pos > 0 and self.on_queued is not None:
            await self.on_queued(session_id, agent_id, pos, holder)
        return await self.await_waiter(session_id, agent_id, fut)

    def release(self, session_id: str, agent_id: str) -> bool:
        key = (session_id, agent_id)
        removed = self._active.pop(key, None)
        if removed is None:
            return False

        # Promote next live FIFO waiter(s) up to max_concurrent
        while len(self._active) < self.max_concurrent and self._queue:
            nxt = self._queue.pop(0)
            if nxt.future.done():
                continue
            lease = GpuLease(
                session_id=nxt.session_id,
                agent_id=nxt.agent_id,
                session_title=nxt.session_title,
                slot_id=self._next_free_slot_id(),
            )
            self._active[(nxt.session_id, nxt.agent_id)] = lease
            nxt.future.set_result(lease)

        self._notify_queue_positions()
        self._notify_state()
        return True

    def cancel_queued(self, session_id: str, agent_id: str | None = None) -> int:
        cancelled = 0
        kept: list[_QueuedWaiter] = []
        for w in self._queue:
            matches = w.session_id == session_id and (agent_id is None or w.agent_id == agent_id)
            if matches:
                if not w.future.done():
                    w.future.cancel()
                    cancelled += 1
            elif not w.future.done():
                kept.append(w)
        self._queue = kept
        if cancelled:
            self._notify_queue_positions()
            self._notify_state()
        return cancelled

    def release_session(self, session_id: str) -> None:
        self.cancel_queued(session_id, agent_id=None)
        held_agents = [aid for (sid, aid) in list(self._active.keys()) if sid == session_id]
        for aid in held_agents:
            self.release(session_id, aid)

    async def shutdown(self) -> None:
        for w in list(self._queue):
            if not w.future.done():
                w.future.cancel()
        self._queue.clear()
        self._active.clear()
        for t in list(self._bg_tasks):
            t.cancel()
        self._bg_tasks.clear()


class LlamaWorkerRelay:
    """Loopback OpenAI-compatible relay pinning local worker traffic strictly to Slot 1+.

    Keeps `llama-server` Slot 0 100% isolated for mobile A2UI rendering and normalizes
    Qwen 4 chat-template parameters (e.g. reasoning_effort='medium' -> 'high').
    """

    def __init__(
        self,
        *,
        upstream_base_url: str | None,
        upstream_api_key: str | None = None,
        worker_slot_id: int = 1,
        worker_reasoning_effort: str = "xhigh",
        slot_isolation: bool = True,
        relay_token: str | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.upstream_base_url = (upstream_base_url or "").strip().rstrip("/")
        self.upstream_api_key = (upstream_api_key or "").strip() or None
        self.worker_slot_id = worker_slot_id
        self.worker_reasoning_effort = (worker_reasoning_effort or "xhigh").strip().lower()
        self.slot_isolation = slot_isolation
        self.relay_token = relay_token or secrets.token_urlsafe(32)
        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
            trust_env=False,
        )
        self.router = APIRouter()
        self.router.add_api_route(
            "/internal/llama-worker/v1/chat/completions",
            self.proxy_completions,
            methods=["POST"],
        )
        self.router.add_api_route(
            "/internal/llama-worker/v1/completions",
            self.proxy_completions,
            methods=["POST"],
        )
        self.router.add_api_route(
            "/internal/llama-worker/v1/models",
            self.proxy_models,
            methods=["GET"],
        )

    async def close(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    def _verify_auth(self, authorization: str | None) -> None:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(status_code=403, detail="Forbidden internal worker relay")
        token = authorization[7:].strip()
        if not secrets.compare_digest(token, self.relay_token):
            raise HTTPException(status_code=403, detail="Invalid internal worker relay token")

    def _upstream_headers(self) -> dict[str, str]:
        if self.upstream_api_key:
            return {"Authorization": f"Bearer {self.upstream_api_key}"}
        return {}

    def rewrite_payload(self, body: dict[str, Any]) -> dict[str, Any]:
        patched = dict(body)
        if self.slot_isolation:
            # Hard Slot Isolation for llama.cpp: never allow worker requests onto Slot 0
            patched["id_slot"] = self.worker_slot_id
            patched.setdefault("cache_prompt", True)
            # Explicitly guarantee Slot 1 coding reasoning effort (default: xhigh) and
            # normalize unsupported values (Qwen 4 supports off|low|high|xhigh; rejects medium).
            raw_effort = patched.get("reasoning_effort")
            effort = (
                str(raw_effort).strip().lower()
                if raw_effort is not None and str(raw_effort).strip()
                else self.worker_reasoning_effort
            )
            if effort == "medium":
                effort = "high"
            elif effort == "none":
                effort = "off"
            patched["reasoning_effort"] = effort
        return patched

    async def proxy_models(
        self, authorization: str | None = Header(default=None)
    ) -> Response:
        self._verify_auth(authorization)
        if not self.upstream_base_url:
            return JSONResponse(
                status_code=503,
                content={"error": {"message": "External LLM endpoint not configured", "type": "configuration_error"}},
            )
        url = f"{self.upstream_base_url}/models"
        try:
            resp = await self._client.get(url, headers=self._upstream_headers() or None)
            return Response(
                content=resp.content,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "application/json"),
            )
        except httpx.HTTPError as exc:
            return JSONResponse(
                status_code=503,
                content={"error": {"message": f"External LLM endpoint unavailable: {exc}", "type": "server_error"}},
            )

    async def proxy_completions(
        self,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> Response:
        self._verify_auth(authorization)
        if not self.upstream_base_url:
            return JSONResponse(
                status_code=503,
                content={"error": {"message": "External LLM endpoint not configured", "type": "configuration_error"}},
            )
        try:
            raw_body = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}")

        if not isinstance(raw_body, dict):
            raise HTTPException(status_code=400, detail="Payload must be a JSON object")

        patched = self.rewrite_payload(raw_body)
        subpath = "chat/completions" if request.url.path.endswith("/chat/completions") else "completions"
        upstream_url = f"{self.upstream_base_url}/{subpath}"
        upstream_headers = self._upstream_headers()
        is_stream = bool(patched.get("stream"))

        if not is_stream:
            try:
                resp = await self._client.post(
                    upstream_url, json=patched, headers=upstream_headers or None
                )
                return Response(
                    content=resp.content,
                    status_code=resp.status_code,
                    media_type=resp.headers.get("content-type", "application/json"),
                )
            except httpx.HTTPError as exc:
                logger.warning("LlamaWorkerRelay upstream error: %s", exc)
                return JSONResponse(
                    status_code=503,
                    content={"error": {"message": f"External LLM endpoint unavailable: {exc}", "type": "server_error"}},
                )

        # True zero-buffering SSE streaming; closes upstream immediately if client disconnects/cancels
        try:
            req = self._client.build_request(
                "POST", upstream_url, json=patched, headers=upstream_headers or None
            )
            upstream_resp = await self._client.send(req, stream=True)
        except httpx.HTTPError as exc:
            logger.warning("LlamaWorkerRelay stream connect error: %s", exc)
            return JSONResponse(
                status_code=503,
                content={"error": {"message": f"External LLM endpoint unavailable: {exc}", "type": "server_error"}},
            )

        media_type = upstream_resp.headers.get("content-type", "text/event-stream")
        status_code = upstream_resp.status_code

        async def body_iter():
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    yield chunk
            finally:
                await upstream_resp.aclose()

        return StreamingResponse(body_iter(), status_code=status_code, media_type=media_type)
