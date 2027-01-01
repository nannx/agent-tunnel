"""Unified request authentication policy for Server REST, middleware, and WebSocket routes."""

from __future__ import annotations

import hmac
from typing import Mapping

from fastapi import HTTPException

from backend.config import Settings


class RequestAuth:
    """Single source of truth for Tailscale identity and Gateway shared-token auth."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def expected_gateway_token(self) -> str | None:
        return self.settings.gateway_token or self.settings.wake_service_token or None

    def is_valid_gateway_token(self, token: str | None) -> bool:
        expected = self.expected_gateway_token
        if not expected or not token:
            return False
        return hmac.compare_digest(str(token), str(expected))

    @staticmethod
    def _header(headers: Mapping[str, str], name: str) -> str | None:
        val = headers.get(name)
        if val is None:
            val = headers.get(name.lower())
        return val.strip() if isinstance(val, str) and val.strip() else None

    def check_headers(self, headers: Mapping[str, str]) -> tuple[bool, int, str, str]:
        """Return (ok, status_code, error_detail, principal)."""
        login = self._header(headers, "Tailscale-User-Login")
        forwarded = self._header(headers, "X-Forwarded-Tailscale-User")
        if self.settings.dev_local_bypass or not self.settings.require_tailscale_header:
            return True, 200, "", login or forwarded or "local-dev"
        if self.is_valid_gateway_token(self._header(headers, "X-Gateway-Token")):
            return True, 200, "", forwarded or "gateway"
        if not login:
            return (
                False,
                401,
                "Missing Tailscale-User-Login header (access strictly via tailscale serve)",
                "",
            )
        if self.settings.allowed_tailscale_logins and login not in self.settings.allowed_tailscale_logins:
            return False, 403, "Tailscale user not in allowlist", ""
        return True, 200, "", login

    def verify_http(self, headers: Mapping[str, str]) -> str:
        ok, code, detail, principal = self.check_headers(headers)
        if not ok:
            raise HTTPException(status_code=code, detail=detail)
        return principal
