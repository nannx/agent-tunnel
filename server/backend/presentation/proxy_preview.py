"""Authenticated reverse proxy forwarding /preview/{session_id}/* to agent localhost dev ports."""

from __future__ import annotations

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from backend.store import EventStore

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
}


class LocalPreviewProxy:
    """Proxies localhost dev servers spawned inside an active session over Tailscale HTTPS."""

    def __init__(self, store: EventStore) -> None:
        self.store = store
        self._client = httpx.AsyncClient(timeout=20.0, follow_redirects=False, trust_env=False)
        self.router = APIRouter()
        self.router.add_api_route(
            "/preview/{session_id}",
            self.proxy_root,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        )
        self.router.add_api_route(
            "/preview/{session_id}/{subpath:path}",
            self.proxy_request,
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def proxy_root(self, session_id: str, request: Request) -> Response:
        return await self.proxy_request(session_id, "", request)

    async def proxy_request(self, session_id: str, subpath: str, request: Request) -> Response:
        session = await self.store.get_session(session_id)
        if not session or not session.preview_port:
            raise HTTPException(
                status_code=404,
                detail="No active localhost preview server detected for this session",
            )
        qs = f"?{request.url.query}" if request.url.query else ""
        target_url = f"http://127.0.0.1:{session.preview_port}/{subpath}{qs}"
        fwd_headers = {
            k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP
        }
        body = await request.body()
        try:
            upstream = await self._client.request(
                request.method, target_url, headers=fwd_headers, content=body
            )
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Preview upstream unreachable: {exc}")

        resp_headers = {
            k: v for k, v in upstream.headers.items() if k.lower() not in HOP_BY_HOP
        }
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=resp_headers,
            media_type=upstream.headers.get("content-type"),
        )
