"""Real end-to-end integration test: real FastAPI Server <-> real FastAPI Edge Staging Gateway over real TCP/HTTP/WS."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
import websockets

from backend.config import Settings
from backend.drivers.base import AgentDriver, DriverEvent
from backend.main import create_app
from gateway.app import create_gateway_app
from gateway.config import GatewayConfig


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _FakeDriver(AgentDriver):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.turns: list[str] = []

    @property
    def pid(self) -> int | None:
        return None

    async def start(self) -> None:
        return

    async def send_turn(self, text: str) -> None:
        self.turns.append(text)
        await self.on_event(
            DriverEvent(
                session_id=self.session_id,
                agent_id=self.agent_id,
                kind="delta",
                payload={"delta": f"reply:{text[:24]}"},
            )
        )
        await self.on_event(
            DriverEvent(
                session_id=self.session_id,
                agent_id=self.agent_id,
                kind="message",
                payload={"text": f"reply:{text[:24]}"},
            )
        )
        await self.on_event(
            DriverEvent(
                session_id=self.session_id,
                agent_id=self.agent_id,
                kind="turn_complete",
                payload={"text": f"reply:{text[:24]}"},
            )
        )

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        await self.send_turn(text)

    async def interrupt_turn(self) -> None:
        return

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        return

    async def stop(self) -> None:
        return


class _BackgroundServer:
    def __init__(self, app: Any, port: int) -> None:
        self.config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if self.server.started:
                return
            time.sleep(0.05)
        raise RuntimeError("uvicorn server failed to start in time")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=8.0)


@pytest.mark.asyncio
async def test_real_gateway_and_server_sleep_stage_wake_replicate_e2e(tmp_path: Path) -> None:
    server_port = _free_port()
    gateway_port = _free_port()
    server_url = f"http://127.0.0.1:{server_port}"
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    gateway_ws_url = f"ws://127.0.0.1:{gateway_port}"
    token = "e2e-shared-secret"
    ts_headers = {"Tailscale-User-Login": "alice@example.com"}

    # Build a fake built PWA dist dir served by the gateway
    dist_dir = tmp_path / "client-dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html><body>AGENT_TUNNEL_PWA</body></html>", encoding="utf-8")

    wol_calls: list[int] = []
    gw_cfg = GatewayConfig(
        bind_host="127.0.0.1",
        bind_port=gateway_port,
        upstream_url=server_url,
        public_url=gateway_url,
        desktop_macs=["aa:bb:cc:dd:ee:ff"],
        broadcast_addrs=["127.0.0.1"],
        allowed_logins=["alice@example.com"],
        require_tailscale_header=True,
        gateway_token=token,
        wake_on_app_open=False,
        wake_timeout_sec=15.0,
        health_probe_interval_sec=0.3,
        wol_retry_interval_sec=0.8,
        state_dir=tmp_path / "gw_state",
        client_dist_dir=dist_dir,
    )
    gw_app = create_gateway_app(gw_cfg, wol_sender=lambda: (wol_calls.append(1), 1)[1])
    gw_srv = _BackgroundServer(gw_app, gateway_port)
    gw_srv.start()

    srv_bg: _BackgroundServer | None = None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # 1. Server is asleep (not even running yet!). PWA + fleet load instantly with ZERO WoL.
            r_pwa = await client.get(f"{gateway_url}/")
            assert r_pwa.status_code == 200 and "AGENT_TUNNEL_PWA" in r_pwa.text

            r_fleet = await client.get(f"{gateway_url}/api/v1/fleet", headers=ts_headers)
            assert r_fleet.status_code == 200
            fleet_data = r_fleet.json()
            assert fleet_data["gateway"]["enabled"] is True
            assert fleet_data["gateway"]["worker_state"] == "sleeping"
            assert wol_calls == []

            # 2. Create a session AND send a follow-up steer while desktop is asleep -> queued in outbox!
            r_create = await client.post(
                f"{gateway_url}/api/v1/sessions",
                headers=ts_headers,
                json={
                    "title": "Sleep Stage E2E",
                    "mode": "scratch",
                    "prompt": "initial sleeping prompt",
                    "agents": [{"id": "agy", "provider": "agy", "role": "worker"}],
                },
            )
            assert r_create.status_code == 200, r_create.text
            create_body = r_create.json()
            assert create_body["queued"] is True
            sid = create_body["session"]["id"]
            assert sid.startswith("sess_")

            # Deep-link refresh /s/<sid> serves PWA cleanly
            r_deep = await client.get(f"{gateway_url}/s/{sid}")
            assert r_deep.status_code == 200 and "AGENT_TUNNEL_PWA" in r_deep.text

            r_steer = await client.post(
                f"{gateway_url}/api/v1/sessions/{sid}/steer",
                headers=ts_headers,
                json={"target": "@agy", "text": "followup while sleeping"},
            )
            assert r_steer.status_code == 200 and r_steer.json()["queued"] is True

            # Verify queued messages appear in session detail BEFORE desktop wakes
            r_det_sleep = await client.get(f"{gateway_url}/api/v1/sessions/{sid}", headers=ts_headers)
            assert r_det_sleep.status_code == 200
            texts_sleep = [
                (c.get("raw_payload") or {}).get("text")
                for c in r_det_sleep.json()["chat_entries"]
            ]
            assert "initial sleeping prompt" in texts_sleep
            assert "followup while sleeping" in texts_sleep

            # Verify WoL was triggered
            deadline = time.time() + 3.0
            while time.time() < deadline and not wol_calls:
                await asyncio.sleep(0.05)
            assert len(wol_calls) >= 1

            # 3. Connect a real client WebSocket to the Gateway BEFORE desktop wakes up
            received_frames: list[dict[str, Any]] = []
            async with websockets.connect(
                f"{gateway_ws_url}/api/v1/stream?since=0",
                additional_headers=ts_headers,
            ) as ws:
                first_frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=3.0))
                assert first_frame["kind"] == "worker_state"
                assert first_frame["worker_state"] == "waking"

                # 4. Now boot the REAL desktop server! Its lifespan startup fires /internal/worker/hello!
                srv_cfg = Settings(
                    _env_file=None,
                    home_dir=tmp_path / "srv_state",
                    bind_host="127.0.0.1",
                    bind_port=server_port,
                    public_base_url=server_url,
                    require_tailscale_header=True,
                    allowed_tailscale_logins=["alice@example.com"],
                    dev_local_bypass=False,
                    llama_slot0_enabled=False,
                    llama_server_url=None,
                    ntfy_enabled=False,
                    power_auto_sleep_enabled=False,
                    power_check_local_activity=False,
                    gateway_base_url=gateway_url,
                    gateway_token=token,
                    wake_service_token=token,
                )
                srv_app = create_app(srv_cfg)
                hub = srv_app.state.hub
                hub._driver_factory = lambda session, agent, mcp_url, mcp_token: _FakeDriver(
                    session_id=session.id,
                    agent_id=agent.id,
                    worktree_path=Path(agent.worktree_path),
                    mcp_url=mcp_url,
                    mcp_token=mcp_token,
                    on_event=hub._handle_driver_event,
                )
                srv_bg = _BackgroundServer(srv_app, server_port)
                srv_bg.start()

                # Wait for worker_state=online, outbox DELIVERED, and replicated agent replies over WS!
                end_at = time.time() + 10.0
                saw_online = False
                saw_reply = False
                while time.time() < end_at and not (saw_online and saw_reply):
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
                        frame = json.loads(raw)
                        received_frames.append(frame)
                        if frame.get("kind") == "worker_state" and frame.get("worker_state") == "online":
                            saw_online = True
                        if (
                            frame.get("kind") == "chat_entry"
                            and (frame.get("raw_payload") or {}).get("entry_type") == "agent_message"
                            and "reply:followup while sleeping" in str((frame.get("raw_payload") or {}).get("text") or "")
                        ):
                            saw_reply = True
                    except asyncio.TimeoutError:
                        continue

                assert saw_online, f"Never saw worker_state=online; got {received_frames}"
                assert saw_reply, f"Never saw replicated agent reply; got {received_frames}"

            # 5. Fetch Visualize while online (warms cache)
            r_viz_online = await client.get(f"{gateway_url}/s/{sid}/viz/", headers=ts_headers)
            assert r_viz_online.status_code == 200 and "Sleep Stage E2E" in r_viz_online.text

            # 6. Simulate desktop going back to S3 sleep via real POST /api/v1/power/sleep
            # (mocking the OS suspend runner so pytest doesn't suspend the host)
            async def _noop_suspend() -> bool:
                return True

            srv_app.state.power_manager._suspend_runner = _noop_suspend
            r_sleep = await client.post(
                f"{gateway_url}/api/v1/power/sleep",
                headers=ts_headers,
                json={"force": True},
            )
            assert r_sleep.status_code == 200
            assert r_sleep.json()["gateway_notified"] is True
            srv_bg.stop()
            srv_bg = None
            await asyncio.sleep(0.2)

            # 7. Verify ALL reads still work offline from Gateway mirror + viz cache with ZERO new WoL!
            wol_before = len(wol_calls)
            r_fleet_off = await client.get(f"{gateway_url}/api/v1/fleet", headers=ts_headers)
            assert r_fleet_off.status_code == 200
            assert r_fleet_off.json()["gateway"]["worker_state"] == "sleeping"
            assert any(s["id"] == sid for s in r_fleet_off.json()["sessions"])

            r_det_off = await client.get(f"{gateway_url}/api/v1/sessions/{sid}", headers=ts_headers)
            assert r_det_off.status_code == 200
            off_texts = [
                (c.get("raw_payload") or {}).get("text")
                for c in r_det_off.json()["chat_entries"]
            ]
            assert any("reply:followup while sleeping" in str(t or "") for t in off_texts)

            r_viz_off = await client.get(f"{gateway_url}/s/{sid}/viz/", headers=ts_headers)
            assert r_viz_off.status_code == 200 and "Sleep Stage E2E" in r_viz_off.text
            assert len(wol_calls) == wol_before
    finally:
        if srv_bg is not None:
            srv_bg.stop()
        gw_srv.stop()


@pytest.mark.asyncio
async def test_outbound_worker_tunnel_only_zero_inbound_to_desktop(tmp_path: Path) -> None:
    """Proves Gateway with upstream_url='' (zero inbound access to desktop, e.g. tag:pi-hook ACL)
    works end-to-end purely over Desktop's outbound WSS /internal/worker/link!"""
    server_port = _free_port()
    gateway_port = _free_port()
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    gateway_ws_url = f"ws://127.0.0.1:{gateway_port}"
    token = "tunnel-only-secret"
    ts_headers = {"Tailscale-User-Login": "alice@example.com"}

    wol_calls: list[int] = []
    gw_cfg = GatewayConfig(
        bind_host="127.0.0.1",
        bind_port=gateway_port,
        upstream_url="",  # <-- ZERO inbound reachability to Desktop!
        public_url=gateway_url,
        desktop_macs=["aa:bb:cc:dd:ee:ff"],
        broadcast_addrs=["127.0.0.1"],
        allowed_logins=["alice@example.com"],
        require_tailscale_header=True,
        gateway_token=token,
        wake_on_app_open=False,
        state_dir=tmp_path / "gw_state",
    )
    gw_app = create_gateway_app(gw_cfg, wol_sender=lambda: (wol_calls.append(1), 1)[1])
    gw_srv = _BackgroundServer(gw_app, gateway_port)
    gw_srv.start()

    srv_bg: _BackgroundServer | None = None
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # Stage a create_session while desktop is asleep
            r_create = await client.post(
                f"{gateway_url}/api/v1/sessions",
                headers=ts_headers,
                json={
                    "title": "Outbound Tunnel Session",
                    "mode": "scratch",
                    "prompt": "hello over outbound tunnel",
                    "agents": [{"id": "agy", "provider": "agy", "role": "worker"}],
                },
            )
            assert r_create.status_code == 200 and r_create.json()["queued"] is True
            sid = r_create.json()["session"]["id"]

            # Boot Desktop server -> connects OUTBOUND via WSS /internal/worker/link
            srv_cfg = Settings(
                _env_file=None,
                home_dir=tmp_path / "srv_state",
                bind_host="127.0.0.1",
                bind_port=server_port,
                public_base_url=f"http://127.0.0.1:{server_port}",
                require_tailscale_header=True,
                allowed_tailscale_logins=["alice@example.com"],
                dev_local_bypass=False,
                llama_slot0_enabled=False,
                llama_server_url=None,
                ntfy_enabled=False,
                power_auto_sleep_enabled=False,
                power_check_local_activity=False,
                gateway_base_url=gateway_url,
                gateway_token=token,
                wake_service_token=token,
            )
            srv_app = create_app(srv_cfg)
            hub = srv_app.state.hub
            hub._driver_factory = lambda session, agent, mcp_url, mcp_token: _FakeDriver(
                session_id=session.id,
                agent_id=agent.id,
                worktree_path=Path(agent.worktree_path),
                mcp_url=mcp_url,
                mcp_token=mcp_token,
                on_event=hub._handle_driver_event,
            )
            srv_bg = _BackgroundServer(srv_app, server_port)
            srv_bg.start()

            # Wait for tunnel connection + outbox drain + agent reply mirrored over tunnel!
            async with websockets.connect(
                f"{gateway_ws_url}/api/v1/stream?since=0",
                additional_headers=ts_headers,
            ) as ws:
                end_at = time.time() + 10.0
                saw_reply = False
                while time.time() < end_at and not saw_reply:
                    try:
                        frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.5))
                        if (
                            frame.get("kind") == "chat_entry"
                            and (frame.get("raw_payload") or {}).get("entry_type") == "agent_message"
                            and "reply:hello over outbound" in str((frame.get("raw_payload") or {}).get("text") or "")
                        ):
                            saw_reply = True
                    except asyncio.TimeoutError:
                        continue
                assert saw_reply, "Did not receive agent reply over outbound worker tunnel!"

            # Wait briefly for outbox command #1 to transition SENDING -> DELIVERED
            deadline = time.time() + 5.0
            while time.time() < deadline:
                st = (await client.get(f"{gateway_url}/api/v1/gateway/status", headers=ts_headers)).json()
                if st["queued_commands"] == 0:
                    break
                await asyncio.sleep(0.05)
            assert st["queued_commands"] == 0

            # Live direct steer over outbound tunnel + Visualize fetch over outbound tunnel!
            r_steer = await client.post(
                f"{gateway_url}/api/v1/sessions/{sid}/steer",
                headers=ts_headers,
                json={"target": "@agy", "text": "direct online via tunnel"},
            )
            assert r_steer.status_code == 200
            assert r_steer.json().get("queued") is not True

            r_viz = await client.get(f"{gateway_url}/s/{sid}/viz/", headers=ts_headers)
            assert r_viz.status_code == 200 and "Outbound Tunnel Session" in r_viz.text

            # Stop Desktop -> tunnel disconnects -> Gateway transitions to sleeping automatically & serves cached viz!
            srv_bg.stop()
            srv_bg = None
            deadline = time.time() + 5.0
            while time.time() < deadline:
                st = (await client.get(f"{gateway_url}/api/v1/gateway/status", headers=ts_headers)).json()
                if st["worker_state"] == "sleeping":
                    break
                await asyncio.sleep(0.1)
            assert st["worker_state"] == "sleeping"

            r_viz_off = await client.get(f"{gateway_url}/s/{sid}/viz/", headers=ts_headers)
            assert r_viz_off.status_code == 200 and "Outbound Tunnel Session" in r_viz_off.text
    finally:
        if srv_bg is not None:
            srv_bg.stop()
        gw_srv.stop()
