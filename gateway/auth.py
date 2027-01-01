"""Unified authentication policy for HTTP and WebSocket routes on the Edge Gateway."""

from __future__ import annotations

import hmac
from typing import Mapping

from fastapi import HTTPException

from gateway.config import GatewayConfig


class GatewayAuth:
    """Single source of truth for client (Tailscale / token) and worker (shared token) auth."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config

    def token_matches(self, token: str | None) -> bool:
        expected = self.config.gateway_token
        if not expected or not token:
            return False
        try:
            return hmac.compare_digest(str(token), str(expected))
        except Exception:
            return False

    def _get(self, headers: Mapping[str, str], name: str) -> str | None:
        val = headers.get(name)
        if val is None:
            val = headers.get(name.lower())
        return val.strip() if isinstance(val, str) and val.strip() else None

    def check_client_headers(self, headers: Mapping[str, str]) -> tuple[bool, int, str, str]:
        """Return (ok, status_code, detail_or_user, principal)."""
        if self.token_matches(self._get(headers, "X-Gateway-Token")) or self.token_matches(
            self._get(headers, "X-Wake-Token")
        ):
            return True, 200, "ok", "gateway"
        login = self._get(headers, "Tailscale-User-Login")
        if self.config.require_tailscale_header:
            if not login:
                return False, 401, "Missing Tailscale-User-Login header", ""
            if self.config.allowed_logins and login not in self.config.allowed_logins:
                return False, 403, "Tailscale user not in allowlist", ""
            return True, 200, "ok", login
        return True, 200, "ok", login or "local"

    def check_worker_headers(self, headers: Mapping[str, str]) -> tuple[bool, int, str, str]:
        """Return (ok, status_code, detail, principal) for /internal/worker/*."""
        if self.config.gateway_token:
            token = self._get(headers, "X-Gateway-Token") or self._get(headers, "X-Wake-Token")
            if not token:
                return False, 401, "Missing X-Gateway-Token", ""
            if not self.token_matches(token):
                return False, 403, "Invalid X-Gateway-Token", ""
            return True, 200, "ok", "worker"
        login = self._get(headers, "Tailscale-User-Login")
        if self.config.require_tailscale_header and not login:
            return False, 401, "Missing Tailscale-User-Login header", ""
        if self.config.allowed_logins and login and login not in self.config.allowed_logins:
            return False, 403, "Tailscale user not in allowlist", ""
        return True, 200, "ok", login or "worker"

    def verify_client_http(self, headers: Mapping[str, str]) -> str:
        ok, code, detail, principal = self.check_client_headers(headers)
        if not ok:
            raise HTTPException(status_code=code, detail=detail)
        return principal

    def verify_worker_http(self, headers: Mapping[str, str]) -> str:
        ok, code, detail, principal = self.check_worker_headers(headers)
        if not ok:
            raise HTTPException(status_code=code, detail=detail)
        return principal
