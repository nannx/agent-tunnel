"""Unified upstream transport abstracting outbound WorkerTunnel vs direct HTTP.

Every gateway subsystem (WorkerLifecycleManager, OutboxDrainer, UpstreamReplicator,
HTTP routes) uses UpstreamTransport instead of branching on tunnel vs httpx directly.
"""

from __future__ import annotations

from typing import Any

import httpx

from gateway.config import GatewayConfig
from gateway.tunnel import WorkerTunnel


class UpstreamTransport:
    """Single routing layer for Gateway -> Desktop HTTP/RPC calls."""

    def __init__(
        self,
        config: GatewayConfig,
        tunnel: WorkerTunnel,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.tunnel = tunnel
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=30.0)

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    @property
    def has_live_tunnel(self) -> bool:
        return self.tunnel.is_connected

    @property
    def mode(self) -> str:
        if self.tunnel.is_connected:
            return "worker_tunnel"
        if self.config.upstream_url:
            return "direct_http"
        return "none"

    def auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs: dict[str, str] = {}
        if self.config.gateway_token:
            hdrs["X-Gateway-Token"] = self.config.gateway_token
        if extra:
            hdrs.update(extra)
        return hdrs

    async def request(
        self,
        method: str,
        path: str,
        *,
        query_string: str = "",
        headers: dict[str, str] | None = None,
        body: Any = None,
        timeout: float = 20.0,
    ) -> httpx.Response:
        hdrs = self.auth_headers(headers)
        if self.tunnel.is_connected:
            return await self.tunnel.request(
                method,
                path,
                query_string=query_string,
                headers=hdrs,
                body=body,
                timeout=timeout,
            )
        if not self.config.upstream_url:
            raise httpx.ConnectError("No upstream transport available (worker tunnel disconnected and upstream_url empty)")
        url = f"{self.config.upstream_url}{path}"
        if query_string:
            url += f"?{query_string}"
        if isinstance(body, (dict, list)):
            return await self._http.request(method, url, headers=hdrs, json=body, timeout=timeout)
        if isinstance(body, str) and body:
            return await self._http.request(method, url, headers=hdrs, content=body.encode("utf-8"), timeout=timeout)
        if isinstance(body, bytes):
            return await self._http.request(method, url, headers=hdrs, content=body, timeout=timeout)
        return await self._http.request(method, url, headers=hdrs, timeout=timeout)

    async def fetch_json(
        self, path: str, *, query_string: str = "", timeout: float = 5.0
    ) -> Any:
        resp = await self.request("GET", path, query_string=query_string, timeout=timeout)
        resp.raise_for_status()
        return resp.json()

    async def probe_health(self, timeout: float = 2.0) -> bool:
        if self.tunnel.is_connected:
            return True
        if not self.config.upstream_url:
            return False
        try:
            resp = await self.request("GET", "/api/v1/health", timeout=timeout)
            return resp.status_code < 400
        except Exception:
            return False
