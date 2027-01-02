"""Self-hosted tailnet ntfy publisher with Android lock-screen HTTP actions."""

from __future__ import annotations

import logging

import httpx

from backend.config import Settings
from backend.models import ApprovalGateRecord, SessionRecord

logger = logging.getLogger(__name__)


class NotificationDispatcher:
    """Delivers Doze-proof mobile wakeups via self-hosted ntfy."""

    def __init__(
        self,
        settings: Settings,
        store: object | None = None,  # kept optional for backward-compatible construction
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self._external_client = http_client is not None
        self._client = http_client or httpx.AsyncClient(timeout=8.0, trust_env=False)

    async def close(self) -> None:
        if not self._external_client:
            await self._client.aclose()

    async def notify_approval_gate(
        self, session: SessionRecord, gate: ApprovalGateRecord
    ) -> None:
        base = self.settings.effective_notification_base_url
        cmd = gate.target.get("command") or ", ".join(gate.target.get("paths") or []) or gate.kind
        title = f"[{session.title}] @{gate.agent_id} needs approval"
        body = f"{cmd}\n({gate.target.get('policy_reason') or 'Action requires confirmation'})"

        # 1-tap native Android lock-screen HTTP Action Buttons. ntfy fires a
        # plain HTTP POST with no Tailscale-User-Login header, so the gateway
        # accepts these only via the shared X-Gateway-Token (ntfy `headers.*`
        # action syntax). Without it every tap 401s at the gateway.
        token = self.settings.gateway_token or self.settings.wake_service_token
        hdr = f", headers.X-Gateway-Token={token}" if token else ""
        actions = "; ".join(
            [
                f"http, Approve, {base}/api/v1/gates/{gate.id}/resolve?decision=accept, method=POST{hdr}, clear=true",
                f"http, Session OK, {base}/api/v1/gates/{gate.id}/resolve?decision=acceptForSession, method=POST{hdr}, clear=true",
                f"http, Deny, {base}/api/v1/gates/{gate.id}/resolve?decision=decline, method=POST{hdr}, clear=true",
            ]
        )
        click_url = f"{base}/?session={session.id}&gate={gate.id}"

        await self._send_ntfy(
            title=title,
            body=body,
            priority="high",
            tags="warning,robot",
            actions=actions,
            click_url=click_url,
        )

    async def notify_milestone(
        self, session: SessionRecord, title: str, body: str, priority: str = "default"
    ) -> None:
        base = self.settings.effective_notification_base_url
        click_url = f"{base}/?session={session.id}"
        await self._send_ntfy(
            title=f"[{session.title}] {title}",
            body=body,
            priority=priority,
            tags="white_check_mark",
            click_url=click_url,
        )

    async def _send_ntfy(
        self,
        *,
        title: str,
        body: str,
        priority: str = "default",
        tags: str = "robot",
        actions: str | None = None,
        click_url: str | None = None,
    ) -> None:
        if not self.settings.ntfy_enabled:
            return
        url = f"{self.settings.ntfy_base_url.rstrip('/')}/{self.settings.ntfy_topic}"
        # HTTP/1.1 header values must be ASCII; normalize common punctuation and strip other non-ASCII
        safe_title = (
            title[:120]
            .replace("\u2026", "...")
            .replace("\u2014", "-")
            .replace("\u2013", "-")
            .replace("\u2018", "'")
            .replace("\u2019", "'")
            .replace("\u201c", '"')
            .replace("\u201d", '"')
            .encode("ascii", "ignore")
            .decode("ascii")
            .strip()
            or "agent-tunnel"
        )
        headers = {
            "Title": safe_title[:120],
            "Priority": priority,
            "Tags": tags,
        }
        if actions:
            headers["Actions"] = actions
        if click_url:
            headers["Click"] = click_url
        try:
            resp = await self._client.post(url, content=body.encode("utf-8"), headers=headers)
            resp.raise_for_status()
        except Exception as exc:
            logger.warning("ntfy delivery skipped (%s)", exc)
