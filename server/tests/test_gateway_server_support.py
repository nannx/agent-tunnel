"""Server-side gateway support tests: central config, pre-minted ids, idempotency, gateway auth, power hello, notifications."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.linux_supervisor import SleepInhibitor
from backend.main import create_app
from backend.models import AgentRecord, ApprovalGateRecord, CreateSessionRequest, SessionRecord, VramPreserveStatus
from backend.notifications import NotificationDispatcher
from backend.power_manager import PowerManager, derive_gateway_internal_url
from backend.store import EventStore
from backend.drivers.base import AgentDriver
from config.loader import resolve_client_config, resolve_hook_env, resolve_server_env, _derive_gateway_base_url


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class FakeDriver(AgentDriver):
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

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        self.turns.append(text)

    async def interrupt_turn(self) -> None:
        return

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        return

    async def stop(self) -> None:
        return


def make_app(tmp_path: Path, **overrides: Any):
    cfg_kwargs: dict[str, Any] = dict(
        home_dir=tmp_path / "state",
        public_base_url="https://desktop.tail.ts.net",
        require_tailscale_header=True,
        allowed_tailscale_logins=["alice@example.com"],
        dev_local_bypass=False,
        llama_slot0_enabled=False,
        llama_server_url=None,
        ntfy_enabled=False,
        power_auto_sleep_enabled=False,
        power_check_local_activity=False,
        gateway_token="gw-secret-123",
        wake_service_token="gw-secret-123",
    )
    cfg_kwargs.update(overrides)
    cfg = Settings(_env_file=None, **cfg_kwargs)
    app = create_app(cfg)
    hub = app.state.hub

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        return FakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )

    hub._driver_factory = factory
    return app


TS_HEADERS = {"Tailscale-User-Login": "alice@example.com"}
GW_HEADERS = {"X-Gateway-Token": "gw-secret-123"}


def session_payload(session_id: str | None = None, prompt: str = "hello gateway") -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": "Gateway Test",
        "mode": "scratch",
        "prompt": prompt,
        "agents": [{"id": "agy", "provider": "agy", "role": "worker"}],
    }
    if session_id:
        body["session_id"] = session_id
    return body


# ---------------------------------------------------------------------------
# Central config loader
# ---------------------------------------------------------------------------

def test_derive_gateway_base_url_helper() -> None:
    assert _derive_gateway_base_url({"gateway_url": "https://gw.tail.ts.net/", "gateway_enabled": True}) == "https://gw.tail.ts.net"
    assert _derive_gateway_base_url({"gateway_url": "", "gateway_enabled": True, "public_url": "https://pi.tail.ts.net/wake"}) == "https://pi.tail.ts.net"
    assert _derive_gateway_base_url({"gateway_url": "", "gateway_enabled": True, "public_url": "https://pi.tail.ts.net/wake/"}) == "https://pi.tail.ts.net"
    assert _derive_gateway_base_url({"gateway_url": "", "gateway_enabled": False, "public_url": "https://pi.tail.ts.net/wake"}) == ""
    assert _derive_gateway_base_url({}) == ""


def test_server_env_gateway_enabled_derives_and_ntfy_override() -> None:
    raw = {
        "server": {"public_url": "https://desktop.tail.ts.net", "ntfy_base_url": "http://127.0.0.1:2586"},
        "hook": {
            "enabled": True,
            "gateway_enabled": True,
            "public_url": "https://pi.tail.ts.net/wake",
            "wake_token": "tok123",
            "ntfy_base_url": "https://ntfy.pi.tail.ts.net",
        },
    }
    env = resolve_server_env(raw)
    assert env["AGENT_TUNNEL_GATEWAY_BASE_URL"] == "https://pi.tail.ts.net"
    assert env["AGENT_TUNNEL_NOTIFICATION_PUBLIC_BASE_URL"] == "https://pi.tail.ts.net"
    assert env["AGENT_TUNNEL_GATEWAY_TOKEN"] == "tok123"
    assert env["AGENT_TUNNEL_NTFY_BASE_URL"] == "https://ntfy.pi.tail.ts.net"
    # backwards compat
    assert env["AGENT_TUNNEL_WAKE_SERVICE_URL"] == "https://pi.tail.ts.net/wake"
    assert env["AGENT_TUNNEL_WAKE_SERVICE_TOKEN"] == "tok123"


def test_server_env_gateway_disabled_backwards_compatible() -> None:
    raw = {
        "server": {"public_url": "https://desktop.tail.ts.net", "ntfy_base_url": "http://127.0.0.1:2586"},
        "hook": {"enabled": True, "public_url": "https://pi.tail.ts.net/wake", "wake_token": "tok123"},
    }
    env = resolve_server_env(raw)
    assert "AGENT_TUNNEL_GATEWAY_BASE_URL" not in env
    assert "AGENT_TUNNEL_NOTIFICATION_PUBLIC_BASE_URL" not in env
    assert "AGENT_TUNNEL_GATEWAY_TOKEN" not in env
    assert env["AGENT_TUNNEL_NTFY_BASE_URL"] == "http://127.0.0.1:2586"
    assert env["AGENT_TUNNEL_WAKE_SERVICE_URL"] == "https://pi.tail.ts.net/wake"


def test_hook_env_and_client_config_gateway_defaults_and_lazy_wake() -> None:
    raw = {"server": {"public_url": "https://desktop.tail.ts.net"}, "hook": {"enabled": True, "public_url": "https://pi.tail.ts.net/wake", "wake_token": "tok"}}
    hook_env = resolve_hook_env(raw)
    assert hook_env["WAKE_TOKEN"] == "tok"  # backwards compat
    assert hook_env["GATEWAY_ENABLED"] == "false"
    assert hook_env["GATEWAY_WAKE_ON_APP_OPEN"] == "false"  # lazy-wake default
    assert hook_env["GATEWAY_UPSTREAM_URL"] == "https://desktop.tail.ts.net"
    assert hook_env["GATEWAY_PUBLIC_URL"] == ""
    assert hook_env["GATEWAY_TOKEN"] == "tok"
    cli = resolve_client_config(raw)
    assert cli["gateway_enabled"] is False
    assert cli["wake_on_app_open"] is False
    assert cli["wake_url"] == "https://pi.tail.ts.net/wake"

    raw2 = {
        "server": {"public_url": "https://desktop.tail.ts.net"},
        "hook": {
            "enabled": True,
            "gateway_enabled": True,
            "wake_on_app_open": True,
            "gateway_url": "https://gw.tail.ts.net",
            "upstream_url": "https://desktop.tail.ts.net:8443",
            "ntfy_base_url": "https://ntfy.gw.tail.ts.net",
            "wake_token": "tok",
        },
    }
    env2 = resolve_hook_env(raw2)
    assert env2["GATEWAY_ENABLED"] == "true"
    assert env2["GATEWAY_WAKE_ON_APP_OPEN"] == "true"
    assert env2["GATEWAY_PUBLIC_URL"] == "https://gw.tail.ts.net"
    assert env2["GATEWAY_UPSTREAM_URL"] == "https://desktop.tail.ts.net:8443"
    assert env2["GATEWAY_NTFY_BASE_URL"] == "https://ntfy.gw.tail.ts.net"
    cli2 = resolve_client_config(raw2)
    assert cli2["gateway_enabled"] is True
    assert cli2["wake_on_app_open"] is True
    assert cli2["wake_token"] is None  # never leak master gateway token into client runtime-config.json


def test_settings_central_toml_gateway_defaults(tmp_path: Path, monkeypatch) -> None:
    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        """
[server]
public_url = "https://desktop.tail.ts.net"
ntfy_base_url = "http://127.0.0.1:2586"

[hook]
enabled = true
gateway_enabled = true
public_url = "https://pi.tail.ts.net/wake"
wake_token = "gw-tok"
ntfy_base_url = "https://ntfy.pi.tail.ts.net"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_path))
    cfg = Settings(_env_file=None, home_dir=tmp_path / "state")
    assert cfg.gateway_base_url == "https://pi.tail.ts.net"
    assert cfg.gateway_token == "gw-tok"
    assert cfg.notification_public_base_url == "https://pi.tail.ts.net"
    assert cfg.ntfy_base_url == "https://ntfy.pi.tail.ts.net"
    assert cfg.wake_service_url == "https://pi.tail.ts.net/wake"


# ---------------------------------------------------------------------------
# Pre-minted session_id
# ---------------------------------------------------------------------------

def test_preminted_session_id_creation_and_duplicate(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        r1 = client.post("/api/v1/sessions", headers=TS_HEADERS, json=session_payload("sess_pre123"))
        assert r1.status_code == 200, r1.text
        assert r1.json()["session"]["id"] == "sess_pre123"
        r2 = client.post("/api/v1/sessions", headers=TS_HEADERS, json=session_payload("sess_pre123", prompt="again"))
        assert r2.status_code == 400
        assert "already exists" in r2.json()["detail"]
        # bad pattern
        r3 = client.post("/api/v1/sessions", headers=TS_HEADERS, json=session_payload("sess_x"))
        assert r3.status_code == 422


def test_model_preminted_session_id_validation() -> None:
    assert CreateSessionRequest(prompt="hi", session_id="sess_Ab-12").session_id == "sess_Ab-12"
    with pytest.raises(Exception):
        CreateSessionRequest(prompt="hi", session_id="bad")


# ---------------------------------------------------------------------------
# Store idempotency
# ---------------------------------------------------------------------------

async def test_store_idempotency_record_roundtrip(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "idem.db")
    await store.open()
    try:
        assert await store.get_idempotency_record("k1") is None
        await store.save_idempotency_record("k1", "POST", "/api/v1/sessions", 200, {"ok": True})
        rec = await store.get_idempotency_record("k1")
        assert rec["method"] == "POST"
        assert rec["path"] == "/api/v1/sessions"
        assert rec["status_code"] == 200
        assert rec["response"] == {"ok": True}
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# Idempotency middleware via HTTP
# ---------------------------------------------------------------------------

def test_idempotency_replay_sessions(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        headers = {**TS_HEADERS, "X-Idempotency-Key": "key-create-1"}
        r1 = client.post("/api/v1/sessions", headers=headers, json=session_payload("sess_idem01"))
        assert r1.status_code == 200, r1.text
        assert "X-Idempotency-Replay" not in r1.headers
        first_id = r1.json()["session"]["id"]
        r2 = client.post("/api/v1/sessions", headers=headers, json=session_payload("sess_idem01"))
        assert r2.status_code == 200
        assert r2.headers.get("X-Idempotency-Replay") == "true"
        assert r2.json()["session"]["id"] == first_id
        # only one session persisted
        async_sessions = client.get("/api/v1/fleet", headers=TS_HEADERS).json()["sessions"]
        assert len(async_sessions) == 1


def test_idempotency_replay_steer_and_409_on_path_reuse(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        r0 = client.post("/api/v1/sessions", headers=TS_HEADERS, json=session_payload("sess_steer1"))
        assert r0.status_code == 200
        headers = {**TS_HEADERS, "X-Idempotency-Key": "key-steer-1"}
        s1 = client.post("/api/v1/sessions/sess_steer1/steer", headers=headers, json={"target": "@agy", "text": "first"})
        assert s1.status_code == 200, s1.text
        assert "X-Idempotency-Replay" not in s1.headers
        s2 = client.post("/api/v1/sessions/sess_steer1/steer", headers=headers, json={"target": "@agy", "text": "first"})
        assert s2.status_code == 200
        assert s2.headers.get("X-Idempotency-Replay") == "true"
        # driver only received initial + one steer (initial dispatch + 1 steer)
        hub = app.state.hub
        driver = hub._drivers[("sess_steer1", "agy")]
        assert len(driver.turns) == 2

        # reuse same key on a different path -> 409
        s3 = client.post("/api/v1/sessions/sess_steer1/steer", headers={**TS_HEADERS, "X-Idempotency-Key": "key-steer-1"}, json={"target": "@agy", "text": "x"})
        assert s3.status_code == 200  # replay, same path
        # different key, create session, then reuse its key on steer path
        h2 = {**TS_HEADERS, "X-Idempotency-Key": "key-shared"}
        c1 = client.post("/api/v1/sessions", headers=h2, json=session_payload("sess_shared1"))
        assert c1.status_code == 200
        c2 = client.post("/api/v1/sessions/sess_shared1/steer", headers=h2, json={"target": "@agy", "text": "hi"})
        assert c2.status_code == 409


def test_idempotency_unauthenticated_cannot_replay(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        headers = {**TS_HEADERS, "X-Idempotency-Key": "key-auth-1"}
        r1 = client.post("/api/v1/sessions", headers=headers, json=session_payload("sess_auth01"))
        assert r1.status_code == 200
        # unauthenticated replay
        r2 = client.post("/api/v1/sessions", headers={"X-Idempotency-Key": "key-auth-1"}, json=session_payload("sess_auth01"))
        assert r2.status_code == 401
        # unauthenticated first, then authenticated should succeed fresh
        r3 = client.post("/api/v1/sessions", headers={"X-Idempotency-Key": "key-auth-2"}, json=session_payload("sess_auth02"))
        assert r3.status_code == 401
        r4 = client.post("/api/v1/sessions", headers={**TS_HEADERS, "X-Idempotency-Key": "key-auth-2"}, json=session_payload("sess_auth02"))
        assert r4.status_code == 200


# ---------------------------------------------------------------------------
# Gateway token auth REST + WS
# ---------------------------------------------------------------------------

def test_gateway_token_rest_auth(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/v1/fleet", headers=GW_HEADERS).status_code == 200
        assert client.get("/api/v1/fleet", headers={"X-Gateway-Token": "wrong"}).status_code == 401
        assert client.get("/api/v1/fleet").status_code == 401
        assert client.get("/api/v1/fleet", headers=TS_HEADERS).status_code == 200


def test_gateway_token_empty_config_never_bypasses(tmp_path: Path) -> None:
    app = make_app(tmp_path, gateway_token=None, wake_service_token=None)
    with TestClient(app) as client:
        assert client.get("/api/v1/fleet", headers={"X-Gateway-Token": "anything"}).status_code == 401
        assert client.get("/api/v1/fleet", headers={"X-Gateway-Token": ""}).status_code == 401


def test_gateway_token_websocket(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/stream?since=999", headers=GW_HEADERS) as ws:
            frame = ws.receive_json()
            assert frame["kind"] == "cursor_reset"
        with pytest.raises(Exception):
            with client.websocket_connect("/api/v1/stream?since=999", headers={"X-Gateway-Token": "bad"}) as ws:
                ws.receive_json()
        with pytest.raises(Exception):
            with client.websocket_connect("/api/v1/stream?since=999") as ws:
                ws.receive_json()


# ---------------------------------------------------------------------------
# PowerManager gateway hello / sleeping
# ---------------------------------------------------------------------------

def test_derive_gateway_internal_url() -> None:
    assert derive_gateway_internal_url("https://gw.tail.ts.net/", None, "hello") == "https://gw.tail.ts.net/internal/worker/hello"
    assert derive_gateway_internal_url(None, "https://pi.tail.ts.net/wake", "sleeping") == "https://pi.tail.ts.net/internal/worker/sleeping"
    assert derive_gateway_internal_url(None, "https://pi.tail.ts.net/wake/schedule", "hello") == "https://pi.tail.ts.net/internal/worker/hello"
    assert derive_gateway_internal_url(None, "https://pi.tail.ts.net:8787", "/hello") == "https://pi.tail.ts.net:8787/internal/worker/hello"
    assert derive_gateway_internal_url(None, None, "hello") is None
    assert derive_gateway_internal_url("", "", "hello") is None


async def test_power_prepare_for_sleep_and_hello(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append({
            "url": str(request.url),
            "gateway_token": request.headers.get("X-Gateway-Token"),
            "wake_token": request.headers.get("X-Wake-Token"),
            "body": json.loads(request.content.decode("utf-8")) if request.content else {},
        })
        return httpx.Response(200, json={"ok": True})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rtc_path = tmp_path / "rtc"
    rtc_path.write_text("", encoding="utf-8")
    cfg = Settings(
        home_dir=tmp_path / "state",
        power_rtc_wakealarm_path=rtc_path,
        power_check_local_activity=False,
        wake_service_url="https://pi.tail.ts.net/wake",
        wake_service_token="wake-tok",
        gateway_base_url="https://gw.tail.ts.net",
        gateway_token="gw-tok",
    )
    cfg.ensure_dirs()
    store = EventStore(cfg.db_path)
    await store.open()

    async def _vram() -> VramPreserveStatus:
        return VramPreserveStatus(tmpfs_mounted=True, ram_safe_for_warm_suspend=True)

    pm = PowerManager(settings=cfg, store=store, sleep_inhibitor=SleepInhibitor(), http_client=mock_http, vram_probe=_vram)
    try:
        prep = await pm.prepare_for_sleep()
        assert prep["gateway_notified"] is True
        assert any(c["url"] == "https://gw.tail.ts.net/internal/worker/sleeping" for c in captured)
        sleeping = next(c for c in captured if c["url"].endswith("/internal/worker/sleeping"))
        assert sleeping["gateway_token"] == "gw-tok"
        assert sleeping["wake_token"] == "gw-tok"
        assert "next_wake_at" in sleeping["body"]

        captured.clear()
        assert await pm.notify_gateway_hello("resume") is True
        assert captured[0]["url"] == "https://gw.tail.ts.net/internal/worker/hello"
        assert captured[0]["body"]["reason"] == "resume"
        assert "latest_seq" in captured[0]["body"]

        captured.clear()
        await pm.handle_resume()
        assert any(c["url"].endswith("/internal/worker/hello") for c in captured)
    finally:
        await pm.shutdown()
        await mock_http.aclose()
        await store.close()


# ---------------------------------------------------------------------------
# Notifications gateway base URL
# ---------------------------------------------------------------------------

async def test_notification_dispatcher_gateway_bases(tmp_path: Path) -> None:
    captured: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(dict(request.headers))
        return httpx.Response(200, json={"id": "1"})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg = Settings(
        home_dir=tmp_path / "state",
        public_base_url="https://desktop.tail.ts.net",
        gateway_base_url="https://gw.tail.ts.net",
        notification_public_base_url="https://notif.tail.ts.net",
        ntfy_enabled=True,
    )
    disp = NotificationDispatcher(cfg, http_client=mock_http)
    sess = SessionRecord(id="sess_n1", title="Notif", mode="scratch", worktree_path=str(tmp_path))
    gate = ApprovalGateRecord(id="gate_n1", session_id="sess_n1", agent_id="agy", rpc_req_id="r1", kind="command", target={"command": "echo hi"})
    await disp.notify_approval_gate(sess, gate)
    assert captured[-1]["click"].startswith("https://notif.tail.ts.net/")
    assert "https://notif.tail.ts.net/api/v1/gates/gate_n1/resolve" in captured[-1]["actions"]

    cfg.notification_public_base_url = None
    await disp.notify_milestone(sess, "Done", "body")
    assert captured[-1]["click"].startswith("https://gw.tail.ts.net/")

    cfg.gateway_base_url = None
    await disp.notify_milestone(sess, "Done2", "body")
    assert captured[-1]["click"].startswith("https://desktop.tail.ts.net/")
    await mock_http.aclose()


async def test_store_idempotency_roundtrips_plain_string(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "idem_str.db")
    await store.open()
    try:
        await store.save_idempotency_record("k-str", "POST", "/api/v1/sessions", 200, "plain string value")
        rec = await store.get_idempotency_record("k-str")
        assert rec is not None
        assert rec["response"] == "plain string value"
        assert rec["response_json"] == '"plain string value"'
    finally:
        await store.close()


async def test_worker_link_notify_resume_closes_stale_socket(tmp_path: Path) -> None:
    import asyncio
    from backend.worker_link import WorkerLinkClient

    store = EventStore(tmp_path / "wl.db")
    await store.open()
    cfg = Settings(
        _env_file=None,
        home_dir=tmp_path / "state",
        gateway_base_url="https://gw.tail.ts.net:8443",
    )
    app = make_app(tmp_path)
    wl = WorkerLinkClient(app=app, settings=cfg, store=store)

    closed_with: list[tuple[int, str]] = []

    class _FakeWS:
        async def close(self, code: int = 1000, reason: str = "") -> None:
            closed_with.append((code, reason))

    try:
        wl._active_ws = _FakeWS()
        wl.notify_resume()
        assert wl._reconnect_event.is_set()
        await asyncio.sleep(0)
        assert closed_with == [(1001, "system_resume")]
    finally:
        await wl.shutdown()
        await store.close()


def test_server_power_and_fleet_never_leak_wake_token(tmp_path: Path) -> None:
    app = make_app(tmp_path, gateway_token="top-secret-gw", wake_service_token="top-secret-gw")
    with TestClient(app) as client:
        r_power = client.get("/api/v1/power/status", headers=TS_HEADERS)
        assert r_power.status_code == 200
        assert r_power.json()["wake_service_token"] is None
        r_fleet = client.get("/api/v1/fleet", headers=TS_HEADERS)
        assert r_fleet.status_code == 200
        assert r_fleet.json()["power"]["wake_service_token"] is None
