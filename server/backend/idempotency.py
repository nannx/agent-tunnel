"""Auth-first, lock-serialized HTTP idempotency middleware for mutating /api/v1/* endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from backend.auth import RequestAuth
from backend.store import EventStore

logger = logging.getLogger(__name__)


class IdempotencyMiddleware(BaseHTTPMiddleware):
    """Deduplicates POST/DELETE /api/v1/* retries keyed by `X-Idempotency-Key`."""

    def __init__(self, app: Any, *, store: EventStore, auth: RequestAuth) -> None:
        super().__init__(app)
        self.store = store
        self.auth = auth
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    def _acquire_key_lock(self, key: str) -> asyncio.Lock:
        lock, waiters = self._locks.get(key, (asyncio.Lock(), 0))
        self._locks[key] = (lock, waiters + 1)
        return lock

    def _release_key_lock(self, key: str) -> None:
        cur = self._locks.get(key)
        if cur is None:
            return
        lock, waiters = cur
        if waiters <= 1:
            self._locks.pop(key, None)
        else:
            self._locks[key] = (lock, waiters - 1)

    async def dispatch(self, request: Request, call_next: Any) -> Any:
        if request.method not in ("POST", "DELETE") or not request.url.path.startswith("/api/v1/"):
            return await call_next(request)
        key = (request.headers.get("x-idempotency-key") or "").strip()
        if not key or len(key) > 128:
            return await call_next(request)

        lock = self._acquire_key_lock(key)
        try:
            async with lock:
                rec = await self.store.get_idempotency_record(key)
                if rec is not None:
                    # Enforce auth BEFORE leaking any cached response.
                    ok, code, detail, _ = self.auth.check_headers(request.headers)
                    if not ok:
                        return JSONResponse(status_code=code, content={"detail": detail})
                    if rec["method"] == request.method and rec["path"] == request.url.path:
                        return JSONResponse(
                            content=rec["response"],
                            status_code=int(rec["status_code"]),
                            headers={"X-Idempotency-Replay": "true"},
                        )
                    return JSONResponse(
                        status_code=409,
                        content={"detail": "Idempotency key reused for different method/path"},
                    )

                response = await call_next(request)
                if 200 <= response.status_code < 300 and "application/json" in response.headers.get(
                    "content-type", ""
                ):
                    return await self._capture_and_store(key, request, response)
                return response
        finally:
            self._release_key_lock(key)

    async def _capture_and_store(self, key: str, request: Request, response: Any) -> Response:
        body_bytes = getattr(response, "body", None)
        if body_bytes is None:
            chunks: list[bytes] = []
            async for part in response.body_iterator:
                chunks.append(part if isinstance(part, bytes) else part.encode("utf-8"))
            body_bytes = b"".join(chunks)

        try:
            parsed = json.loads(body_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None

        if parsed is not None:
            try:
                await self.store.save_idempotency_record(
                    key, request.method, request.url.path, response.status_code, parsed
                )
            except Exception:
                logger.warning("Failed to persist idempotency record for key=%s", key, exc_info=True)

        headers = dict(response.headers)
        headers.pop("content-length", None)
        return Response(content=body_bytes, status_code=response.status_code, headers=headers)
