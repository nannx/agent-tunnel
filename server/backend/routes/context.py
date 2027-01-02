"""Shared request context and auth dependency for Desktop Server routes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable

from fastapi import Request

from backend.auth import RequestAuth
from backend.config import Settings
from backend.linux_supervisor import SleepInhibitor
from backend.media import MediaService
from backend.power_manager import PowerManager
from backend.presentation.visualize_repo import VisualizeEngine
from backend.provider_quota import ProviderQuotaService
from backend.session_hub import SessionHub
from backend.store import EventStore


@dataclass
class ServerContext:
    cfg: Settings
    store: EventStore
    hub: SessionHub
    visualize: VisualizeEngine
    media: MediaService
    quotas: ProviderQuotaService
    power: PowerManager
    sleep_inhibitor: SleepInhibitor
    auth: RequestAuth
    bg_title_tasks: set[asyncio.Task[None]]
    refine_session_title: Callable[[str, str, str], Awaitable[None]]

    def verify_tailscale_user(self, request: Request) -> str:
        return self.auth.verify_http(request.headers)
