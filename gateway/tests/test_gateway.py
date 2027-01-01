"""Comprehensive tests for the unified FastAPI 24/7 Edge Staging Gateway."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway.app import create_gateway_app
from gateway.config import GatewayConfig

TS = {"Tailscale-User-Login": "alice@example.com"}
GW = {"X-Gateway-Token": "gw-secret"}


def make_config(tmp_path: Path, **overrides) -> GatewayConfig:
    kw = dict(
        upstream_url="https://desktop.tail.ts.net",
        gateway_token="gw-secret",
        desktop_macs=["aa:bb:cc:dd:ee:ff"],
        broadcast_addrs=["255.255.255.255"],
        allowed_logins=["alice@example.com"],
        require_tailscale_header=True,
        wake_timeout_sec=5.0,
        health_probe_interval_sec=0.2,
        wol_retry_interval_sec=0.5,
        state_dir=tmp_path / "state",
    )
    kw.update(overrides)
    return GatewayConfig(**kw)


def make_upstream_state() -> dict:
    return {"online": False, "requests": []}


def upstream_handler(state: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append((request.method, str(request.url), dict(request.headers), request.content))
        if not state["online"]:
            return httpx.Response(503, json={"status": "sleeping"})
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(200, json={"status": "ok", "latest_seq": 1})
        if path == "/api/v1/fleet":
            return httpx.Response(200, json={"latest_seq": 2, "sessions": [{"id": "sess_up1", "title": "Up", "state": "ACTIVE"}], "providers": [], "repos": []})
        if path == "/api/v1/providers":
            return httpx.Response(200, json={"providers": [{"id": "agy"}]})
        if path == "/api/v1/repos":
            return httpx.Response(200, json={"repos": []})
        if path == "/api/v1/sessions" and request.method == "POST":
            try:
                body = json.loads(request.content.decode())
            except Exception:
                body = {}
            return httpx.Response(200, json={"session": {"id": body.get("session_id", "sess_up123"), "title": "Up"}, "agents": [], "latest_seq": 3})
        if path.endswith("/steer"):
            return httpx.Response(200, json={"dispatched_to": ["agy"], "session_id": path.split("/")[3]})
        if path.endswith("/resolve"):
            return httpx.Response(200, json={"gate": {"id": path.split("/")[4], "status": "APPROVED"}})
        if path.endswith("/visualize"):
            return httpx.Response(200, json={"session_id": path.split("/")[3], "versions": [{"version": 1, "title": "V1", "files": ["index.html"]}]})
        if path.startswith("/s/") and path.endswith("/index.html"):
            return httpx.Response(200, content=b"<html>upstream viz</html>", headers={"Content-Type": "text/html"})
        return httpx.Response(200, json={"ok": True, "path": path})
    return handler


class FakeWS:
    def __init__(self, frames=None):
        self.frames = frames or []
    async def __aenter__(self):
        return self
    async def __aexit__(self, *a):
        return False
    def __aiter__(self):
        return self
    async def __anext__(self):
        if self.frames:
            return json.dumps(self.frames.pop(0))
        raise ConnectionError("fake ws closed")


def make_app(tmp_path: Path, **cfg_overrides):
    state = make_upstream_state()
    wol_calls: list[int] = []
    cfg = make_config(tmp_path, **cfg_overrides)
    http = httpx.AsyncClient(transport=httpx.MockTransport(upstream_handler(state)))
    app = create_gateway_app(cfg, http_client=http, wol_sender=lambda: (wol_calls.append(1), 1)[1], ws_connector=lambda url, headers: FakeWS())
    return app, state, wol_calls


def wait_until(pred, timeout=5.0, interval=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


def upstream_paths(state, method=None):
    return [(m, u) for m, u, h, b in state["requests"] if method is None or m == method]


# ---------------------------------------------------------------------------
# Lazy-wake / health
# ---------------------------------------------------------------------------

def test_lazy_wake_fleet_session_viz_ws_no_wol(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    # seed viz file on disk
    viz = app.state.store.viz_cache_dir / "sess_viz1" / "1" / "index.html"
    viz.parent.mkdir(parents=True, exist_ok=True)
    viz.write_text("<html>cached viz</html>", encoding="utf-8")
    with TestClient(app) as client:
        r = client.get("/api/v1/fleet", headers=TS)
        assert r.status_code == 200
        assert r.json()["sessions"] == []
        assert wol == []
        r = client.get("/api/v1/sessions/sess_unknown", headers=TS)
        assert r.status_code == 404
        assert wol == []
        r = client.get("/s/sess_viz1/viz/", headers=TS)
        assert r.status_code == 200
        assert "cached viz" in r.text
        assert "Content-Security-Policy" in r.headers
        assert wol == []
        with client.websocket_connect("/api/v1/stream?since=0", headers=TS) as ws:
            frame = ws.receive_json()
            assert frame["kind"] == "worker_state"
        assert wol == []


def test_health_and_gateway_status_never_wake(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json()["status"] == "ok"
        assert client.get("/api/v1/gateway/status", headers=TS).json()["worker_state"] == "sleeping"
        assert wol == []


def test_eager_wake_config_toggle(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    with TestClient(app) as client:
        r = client.post("/api/v1/gateway/config", headers=TS, json={"wake_on_app_open": True})
        assert r.status_code == 200
        assert r.json()["wake_on_app_open"] is True
        assert client.get("/api/v1/fleet", headers=TS).status_code == 200
        assert wait_until(lambda: len(wol) >= 1)
        assert app.state.worker_fsm.state == "waking"


# ---------------------------------------------------------------------------
# Staged writes
# ---------------------------------------------------------------------------

def test_staged_session_provisional_then_hello_drains(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    with TestClient(app) as client:
        r = client.post("/api/v1/sessions", headers=TS, json={"prompt": "build the thing", "mode": "scratch"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["queued"] is True
        sid = body["session"]["id"]
        assert sid.startswith("sess_")
        assert body["session"]["provisional"] is True
        assert wait_until(lambda: len(wol) >= 1)
        # appears in fleet + detail while sleeping
        fleet = client.get("/api/v1/fleet", headers=TS).json()
        assert any(s["id"] == sid for s in fleet["sessions"])
        detail = client.get(f"/api/v1/sessions/{sid}", headers=TS).json()
        assert detail["session"]["id"] == sid
        assert any(c.get("raw_payload", {}).get("text") == "build the thing" for c in detail["chat_entries"])
        # hello drains
        state["online"] = True
        r = client.post("/internal/worker/hello", headers=GW, json={"reason": "worker_hello"})
        assert r.json()["worker_state"] == "online"
        assert wait_until(lambda: any(m == "POST" and u.endswith("/api/v1/sessions") for m, u, h, b in state["requests"]))
        m, u, h, b = next(x for x in state["requests"] if x[1].endswith("/api/v1/sessions"))
        assert h["x-idempotency-key"] == body["command_id"]
        assert json.loads(b)["session_id"] == sid


def test_staged_steer_and_gate_fifo(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    with TestClient(app) as client:
        sid = client.post("/api/v1/sessions", headers=TS, json={"prompt": "first", "mode": "scratch"}).json()["session"]["id"]
        r = client.post(f"/api/v1/sessions/{sid}/steer", headers=TS, json={"target": "@agy", "text": "steer me"})
        assert r.status_code == 200 and r.json()["queued"] is True
        r = client.post("/api/v1/gates/gate_42/resolve?decision=accept", headers=TS, json={})
        assert r.status_code == 200 and r.json()["queued"] is True
        detail = client.get(f"/api/v1/sessions/{sid}", headers=TS).json()
        assert any(c.get("raw_payload", {}).get("text") == "steer me" for c in detail["chat_entries"])
        state["online"] = True
        client.post("/internal/worker/hello", headers=GW, json={})
        assert wait_until(lambda: len([x for x in state["requests"] if "/resolve" in x[1]]) >= 1)
        seq = [u for m, u, h, b in state["requests"]]
        assert seq.index(next(u for u in seq if u.endswith("/api/v1/sessions"))) < seq.index(next(u for u in seq if u.endswith("/steer"))) < seq.index(next(u for u in seq if "/resolve" in u))
        assert "decision=accept" in seq[-1]


def test_internal_worker_sleeping(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    with TestClient(app) as client:
        r = client.post("/internal/worker/sleeping", headers=GW, json={"next_wake_at": 1234567890})
        assert r.json() == {"ok": True, "worker_state": "sleeping"}
        assert client.get("/api/v1/gateway/status", headers=TS).json()["next_wake_at"] == 1234567890
        assert client.post("/internal/worker/sleeping", headers={"X-Gateway-Token": "bad"}, json={}).status_code == 403


# ---------------------------------------------------------------------------
# Viz cache / wake compat / WS
# ---------------------------------------------------------------------------

def test_offline_viz_cache_and_traversal(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    base = app.state.store.viz_cache_dir / "sess_viz1"
    (base / "1").mkdir(parents=True)
    (base / "1" / "index.html").write_text("<html>cached</html>", encoding="utf-8")
    (base / "secret").write_text("SECRET", encoding="utf-8")
    with TestClient(app) as client:
        r = client.get("/s/sess_viz1/viz/", headers=TS)
        assert r.status_code == 200 and "cached" in r.text and "Content-Security-Policy" in r.headers
        assert client.get("/s/sess_viz1/viz/..%2Fsecret", headers=TS).status_code == 404
        assert wol == []


def test_wake_backwards_compat(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    with TestClient(app) as client:
        r = client.get("/wake/health", headers=TS)
        assert r.json()["service"] == "agent-tunnel-gateway"
        assert client.post("/wake/schedule", headers=TS, json={"next_wake_at": 9999999999}).json()["next_wake_at"] == 9999999999
        assert client.post("/wake", headers=TS, json={"reason": "pwa"}).json()["status"] == "waking"
        assert wait_until(lambda: len(wol) >= 1)


def test_gateway_ws_worker_state_replay_and_live(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    async def seed():
        await app.state.store.open()
        await app.state.store.upsert_event({"seq_id": 1, "session_id": "sess_1", "kind": "chat_entry", "agent_id": "agy", "raw_payload": {"text": "hi"}})
        await app.state.store.close()
    asyncio.run(seed())
    with TestClient(app) as client:
        with client.websocket_connect("/api/v1/stream?since=0", headers=TS) as ws:
            assert ws.receive_json()["kind"] == "worker_state"
            assert ws.receive_json()["seq_id"] == 1
            client.portal.call(app.state.store.broadcast, {"kind": "text_delta", "session_id": "sess_1", "delta": "hello"})
            assert ws.receive_json()["kind"] == "text_delta"
            client.portal.call(app.state.store.broadcast, {"kind": "staged_chat", "session_id": "sess_1"})
            assert ws.receive_json()["kind"] == "staged_chat"
            client.portal.call(app.state.store.broadcast, {"kind": "outbox_updated", "status": "QUEUED"})
            assert ws.receive_json()["kind"] == "outbox_updated"


def test_providers_offline_cached(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    async def seed():
        await app.state.store.open()
        await app.state.store.set_meta("providers", {"providers": [{"id": "cached"}]})
        await app.state.store.close()
    asyncio.run(seed())
    with TestClient(app) as client:
        assert client.get("/api/v1/providers", headers=TS).json() == {"providers": [{"id": "cached"}]}
        assert wol == []


def test_spa_deep_link_session_route_and_online_viz_write_through(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html><body>PWA SHELL</body></html>", encoding="utf-8")
    app, state, wol = make_app(tmp_path, client_dist_dir=dist)
    with TestClient(app) as client:
        # Deep link /s/<session_id> must serve SPA index.html (never 404!)
        r = client.get("/s/sess_abc123")
        assert r.status_code == 200 and "PWA SHELL" in r.text
        # Online viz fetch without ?v= must warm offline cache
        state["online"] = True
        client.post("/internal/worker/hello", headers=GW, json={})
        r_online = client.get("/s/sess_abc123/viz/", headers=TS)
        assert r_online.status_code == 200 and "upstream viz" in r_online.text
        # Now go to sleep and verify offline viz serves from warmed cache
        state["online"] = False
        client.post("/internal/worker/sleeping", headers=GW, json={})
        r_offline = client.get("/s/sess_abc123/viz/", headers=TS)
        assert r_offline.status_code == 200 and "upstream viz" in r_offline.text
        assert wol == []


def test_offline_delete_provisional_session_cancels_outbox_instead_of_queueing_delete(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    with TestClient(app) as client:
        r_cr = client.post("/api/v1/sessions", headers=TS, json={"prompt": "cancel me", "mode": "scratch"})
        sid = r_cr.json()["session"]["id"]
        client.post(f"/api/v1/sessions/{sid}/steer", headers=TS, json={"target": "@agy", "text": "also cancel"})
        assert client.get("/api/v1/gateway/status", headers=TS).json()["queued_commands"] == 2

        r_del = client.delete(f"/api/v1/sessions/{sid}", headers=TS)
        assert r_del.status_code == 200
        body = r_del.json()
        assert body["cancelled_provisional"] is True
        assert body["cancelled_commands"] == 2
        assert client.get("/api/v1/gateway/status", headers=TS).json()["queued_commands"] == 0
        assert client.get(f"/api/v1/sessions/{sid}", headers=TS).status_code == 404

        # When worker comes online, zero requests are replayed for the cancelled provisional session
        state["online"] = True
        client.post("/internal/worker/hello", headers=GW, json={})
        time.sleep(0.2)
        assert not any(u.endswith("/api/v1/sessions") or sid in u for _, u, _, _ in state["requests"])


def test_offline_session_projects_gates_and_schedules_and_prunes_viz_on_delete(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)
    async def seed():
        await app.state.store.open()
        await app.state.store.set_meta(
            "fleet",
            {
                "latest_seq": 5,
                "sessions": [{"id": "sess_g1", "title": "Gate Sess", "state": "ACTIVE", "agents": []}],
                "pending_gates": [{"id": "gate_1", "session_id": "sess_g1", "agent_id": "agy", "kind": "command", "target": {"command": "ls"}, "status": "PENDING", "created_at": 1}],
                "pending_schedules": [{"id": "sch_1", "session_id": "sess_g1", "status": "PENDING", "prompt": "check"}],
            },
        )
        await app.state.store.upsert_sessions_from_fleet([{"id": "sess_g1", "title": "Gate Sess", "state": "ACTIVE", "agents": []}])
        await app.state.store.save_viz_asset("sess_g1", 1, "index.html", b"<html>viz</html>")
        await app.state.store.close()
    asyncio.run(seed())
    with TestClient(app) as client:
        det = client.get("/api/v1/sessions/sess_g1", headers=TS).json()
        assert len(det["pending_gates"]) == 1 and det["pending_gates"][0]["id"] == "gate_1"
        assert len(det["schedules"]) == 1 and det["schedules"][0]["id"] == "sch_1"
        assert (app.state.store.viz_cache_dir / "sess_g1" / "1" / "index.html").is_file()

        # Delete session online -> prunes viz_cache/<sid>/
        state["online"] = True
        client.post("/internal/worker/hello", headers=GW, json={})
        assert client.delete("/api/v1/sessions/sess_g1", headers=TS).status_code == 200
        assert not (app.state.store.viz_cache_dir / "sess_g1").exists()


def test_worker_tunnel_heartbeat_watchdog_detects_silent_s3_drop(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, upstream_url="")
    app = create_gateway_app(cfg, wol_sender=lambda: 1, tunnel_heartbeat_timeout_sec=0.25)
    with TestClient(app) as client:
        with client.websocket_connect("/internal/worker/link", headers=GW) as ws:
            hello = ws.receive_json()
            assert hello["type"] == "gateway_hello"
            assert app.state.worker_fsm.state == "online"
            assert app.state.transport.mode == "worker_tunnel"
            # Stay completely silent past heartbeat_timeout_sec -> Gateway closes & marks sleeping!
            time.sleep(0.45)
        assert wait_until(lambda: app.state.worker_fsm.state == "sleeping", timeout=2.0)
        assert app.state.transport.mode == "none"


def test_first_class_gateway_toml_section_resolution() -> None:
    from config.loader import resolve_hook_env, resolve_server_env
    cfg = {
        "server": {"public_url": "https://desktop.tail.ts.net"},
        "gateway": {
            "enabled": True,
            "gateway_url": "https://pi.tail.ts.net:8443",
            "token": "first-class-tok",
            "wake_on_app_open": True,
            "ntfy_base_url": "https://pi.tail.ts.net:8443/ntfy",
        },
    }
    s_env = resolve_server_env(cfg)
    assert s_env["AGENT_TUNNEL_GATEWAY_BASE_URL"] == "https://pi.tail.ts.net:8443"
    assert s_env["AGENT_TUNNEL_GATEWAY_TOKEN"] == "first-class-tok"
    assert s_env["AGENT_TUNNEL_NOTIFICATION_PUBLIC_BASE_URL"] == "https://pi.tail.ts.net:8443"
    assert s_env["AGENT_TUNNEL_NTFY_BASE_URL"] == "https://pi.tail.ts.net:8443/ntfy"
    h_env = resolve_hook_env(cfg)
    assert h_env["GATEWAY_ENABLED"] == "true"
    assert h_env["GATEWAY_WAKE_ON_APP_OPEN"] == "true"
    assert h_env["GATEWAY_TOKEN"] == "first-class-tok"


@pytest.mark.asyncio
async def test_outbox_4xx_create_cascades_cancel_and_dedups_reenqueue_broadcasts(tmp_path: Path) -> None:
    from gateway.outbox import OutboxDrainer
    from gateway.store import GatewayStore
    from gateway.transport import UpstreamTransport
    from gateway.tunnel import WorkerTunnel
    from gateway.worker_fsm import WorkerLifecycleManager

    cfg = make_config(tmp_path, upstream_url="http://fake.local")
    store = GatewayStore(cfg)
    await store.open()
    requests_sent: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_sent.append(f"{request.method} {request.url.path}")
        if request.url.path == "/api/v1/sessions":
            return httpx.Response(422, json={"detail": "invalid repo_path"})
        return httpx.Response(200, json={"ok": True})

    http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    transport = UpstreamTransport(cfg, WorkerTunnel(), http_client=http)
    fsm = WorkerLifecycleManager(cfg, store, transport=transport, wol_sender=lambda: 1)
    drainer = OutboxDrainer(cfg, store, fsm, transport=transport)
    q = store.subscribe_client()
    try:
        sid = "sess_fail422"
        await store.upsert_provisional_session({"id": sid, "title": "Will fail", "provisional": True})
        c1 = await drainer.enqueue_and_stage(
            "k-create-1", "POST", "/api/v1/sessions", body={"session_id": sid, "prompt": "hi"}, session_id=sid
        )
        # Re-enqueuing the same key must NOT emit a duplicate broadcast
        c1_dup = await drainer.enqueue_and_stage(
            "k-create-1", "POST", "/api/v1/sessions", body={"session_id": sid, "prompt": "hi"}, session_id=sid
        )
        assert c1_dup["id"] == c1["id"]

        await drainer.enqueue_and_stage(
            "k-steer-1", "POST", f"/api/v1/sessions/{sid}/steer", body={"target": "@agy", "text": "follow"}, session_id=sid
        )
        assert store.pending_command_count == 2

        frames_before = []
        while not q.empty():
            frames_before.append(q.get_nowait())
        outbox_frames = [f for f in frames_before if f["kind"] == "outbox_updated"]
        assert len(outbox_frames) == 2  # no duplicate for k-create-1!
        assert all({"command_id", "idempotency_key", "session_id", "path", "status", "queued_commands"} <= f.keys() for f in outbox_frames)

        # Deliver the create_session command -> 422 -> cascades cancellation to queued steer!
        await fsm.mark_online("test")
        claimed = await store.claim_next_queued_command()
        assert claimed is not None and claimed["idempotency_key"] == "k-create-1"
        outcome = await drainer._deliver_one(claimed)
        assert outcome == "failed"
        assert requests_sent == ["POST /api/v1/sessions"]
        assert store.pending_command_count == 0
        assert await store.list_pending_commands(sid) == []
        assert await store.get_mirror_session(sid) is None
    finally:
        store.unsubscribe_client(q)
        await drainer.shutdown()
        await fsm.shutdown()
        await http.aclose()
        await store.close()


def test_runtime_config_requires_auth_and_strips_wake_token(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>PWA</html>", encoding="utf-8")
    (dist / "runtime-config.json").write_text(
        json.dumps({"server_url": "", "wake_url": "https://pi.ts.net/wake", "wake_token": "leaked-secret"}),
        encoding="utf-8",
    )
    app, _state, _wol = make_app(tmp_path, client_dist_dir=dist)
    with TestClient(app) as client:
        # Unauthenticated request must be rejected (401)
        assert client.get("/runtime-config.json").status_code == 401
        # Authenticated request succeeds and strips wake_token to None
        r = client.get("/runtime-config.json", headers=TS)
        assert r.status_code == 200
        body = r.json()
        assert body["wake_token"] is None
        assert body["gateway_enabled"] is True


def test_power_status_lazy_wake_and_strips_tokens(tmp_path: Path) -> None:
    app, state, wol = make_app(tmp_path)

    async def seed():
        await app.state.store.open()
        await app.state.store.set_meta(
            "fleet",
            {
                "latest_seq": 10,
                "sessions": [],
                "power": {
                    "auto_sleep_enabled": True,
                    "sleep_inhibited": False,
                    "can_auto_sleep_now": False,
                    "blockers": ["idle_grace"],
                    "wake_service_url": "https://pi.ts.net/wake",
                    "wake_service_token": "must-never-leak",
                },
            },
        )
        await app.state.store.close()

    asyncio.run(seed())
    with TestClient(app) as client:
        # Sleeping desktop: GET /api/v1/power/status serves cached power + gateway without triggering WoL
        r_sleep = client.get("/api/v1/power/status", headers=TS)
        assert r_sleep.status_code == 200
        p_sleep = r_sleep.json()
        assert p_sleep["cached"] is True
        assert p_sleep["worker_state"] == "sleeping"
        assert p_sleep["auto_sleep_enabled"] is True
        assert p_sleep["wake_service_token"] is None
        assert p_sleep["gateway"]["worker_state"] == "sleeping"
        assert wol == []

        # Cached fleet also strips wake_service_token
        r_fleet = client.get("/api/v1/fleet", headers=TS)
        assert r_fleet.status_code == 200
        assert r_fleet.json()["power"]["wake_service_token"] is None
        assert wol == []


@pytest.mark.asyncio
async def test_mirror_sessions_preserve_most_recent_to_most_stale_order(tmp_path: Path) -> None:
    from gateway.store import GatewayStore

    cfg = make_config(tmp_path, upstream_url="http://fake.local")
    store = GatewayStore(cfg)
    await store.open()
    try:
        # Desktop sends sessions ordered most-recent -> most-stale
        await store.upsert_sessions_from_fleet(
            [
                {"id": "sess_newest", "title": "Newest", "state": "ACTIVE", "updated_at": 1700000900.0},
                {"id": "sess_middle", "title": "Middle", "state": "ACTIVE", "updated_at": 1700000500.0},
                {"id": "sess_oldest", "title": "Oldest", "state": "ACTIVE", "updated_at": 1700000100.0},
            ]
        )
        listed = await store.list_mirror_sessions()
        assert [s["id"] for s in listed] == ["sess_newest", "sess_middle", "sess_oldest"]

        # A newer provisional session floats to the top; an older one slots into recency order
        await store.upsert_provisional_session(
            {"id": "sess_prov", "title": "Provisional", "state": "QUEUED", "provisional": True, "updated_at": 1700001200.0}
        )
        listed_with_prov = await store.list_mirror_sessions()
        assert [s["id"] for s in listed_with_prov] == [
            "sess_prov",
            "sess_newest",
            "sess_middle",
            "sess_oldest",
        ]
    finally:
        await store.close()


def test_shared_worker_tunnel_protocol_contract_and_runtime_flag() -> None:
    import sys
    from config.loader import resolve_gateway_env
    from gateway.replicator import EPHEMERAL_KINDS
    from gateway.tunnel import WorkerTunnel

    repo_root = Path(__file__).resolve().parents[2]
    if str(repo_root / "server") not in sys.path:
        sys.path.insert(0, str(repo_root / "server"))
    from backend.worker_link import derive_worker_link_ws_url

    schema_path = repo_root / "protocol" / "worker_tunnel.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    constants = schema["constants"]
    assert constants["endpoint"] == "/internal/worker/link"
    assert derive_worker_link_ws_url("https://pi.tail.ts.net:8443") == (
        "wss://pi.tail.ts.net:8443" + constants["endpoint"]
    )
    assert float(constants["heartbeat_timeout_sec"]) == WorkerTunnel().heartbeat_timeout_sec
    assert set(constants["ephemeral_stream_kinds"]) == set(EPHEMERAL_KINDS)

    # Validate all 7 golden fixtures match their $defs required keys
    for direction in ("gateway_to_worker", "worker_to_gateway"):
        defs = schema["$defs"][direction]
        examples = schema["examples"][direction]
        assert len(examples) == len(defs)
        for ex in examples:
            frame_type = ex["type"]
            assert frame_type in defs
            for req_key in defs[frame_type]["required"]:
                assert req_key in ex, f"Missing {req_key} in {direction}.{frame_type}"

    # Default gateway runtime is python; 1-flag flip selects rust
    env_default = resolve_gateway_env({"gateway": {"enabled": True}})
    assert env_default["GATEWAY_RUNTIME"] == "python"
    env_rust = resolve_gateway_env({"gateway": {"enabled": True, "runtime": "rust"}})
    assert env_rust["GATEWAY_RUNTIME"] == "rust"


@pytest.mark.asyncio
async def test_python_worker_link_to_rust_gateway_binary_e2e(tmp_path: Path) -> None:
    """Cross-process E2E: real Python WorkerLinkClient -> compiled Rust agent-tunnel-gateway binary."""
    import os
    import socket
    import subprocess
    import sys

    repo_root = Path(__file__).resolve().parents[2]
    rust_bin = repo_root / "gateway" / "rust" / "target" / "debug" / "agent-tunnel-gateway"
    if not rust_bin.is_file():
        pytest.skip("Rust debug binary not built locally")

    if str(repo_root / "server") not in sys.path:
        sys.path.insert(0, str(repo_root / "server"))
    from fastapi import FastAPI
    from backend.config import Settings
    from backend.store import EventStore
    from backend.worker_link import WorkerLinkClient

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        gw_port = s.getsockname()[1]

    env = {
        **os.environ,
        "GATEWAY_BIND_HOST": "127.0.0.1",
        "GATEWAY_BIND_PORT": str(gw_port),
        "GATEWAY_TOKEN": "cross-e2e-secret",
        "GATEWAY_REQUIRE_TAILSCALE_HEADER": "true",
        "GATEWAY_ALLOWED_LOGINS": "alice@example.com",
        "GATEWAY_STATE_DIR": str(tmp_path / "gw-state"),
        "RUST_LOG": "warn",
    }
    proc = subprocess.Popen([str(rust_bin)], env=env)
    store = EventStore(tmp_path / "srv.db")
    await store.open()
    mini_desktop = FastAPI()

    @mini_desktop.get("/api/v1/fleet")
    async def _fleet():
        return {"latest_seq": 1, "sessions": [{"id": "sess_cross1", "title": "Cross E2E", "updated_at": 1700000001.0}], "providers": [], "repos": []}

    @mini_desktop.get("/api/v1/providers")
    async def _providers():
        return {"providers": [{"id": "agy"}]}

    @mini_desktop.get("/api/v1/repos")
    async def _repos():
        return {"repos": []}

    @mini_desktop.get("/preview/{session_id}/")
    async def _preview_slash(session_id: str):
        return {"preview": session_id, "slash": True}

    settings = Settings(
        home_dir=tmp_path / "srv-home",
        gateway_base_url=f"http://127.0.0.1:{gw_port}",
        gateway_token="cross-e2e-secret",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    link = WorkerLinkClient(app=mini_desktop, settings=settings, store=store)
    try:
        # Wait for Rust binary to listen
        gw_base = f"http://127.0.0.1:{gw_port}"
        async with httpx.AsyncClient(base_url=gw_base, timeout=5.0) as client:
            for _ in range(40):
                try:
                    r = await client.get("/api/v1/health")
                    if r.status_code == 200:
                        break
                except Exception:
                    pass
                await asyncio.sleep(0.05)

            link.start()
            for _ in range(40):
                r = await client.get("/api/v1/gateway/status", headers={"Tailscale-User-Login": "alice@example.com"})
                if r.status_code == 200 and r.json().get("worker_state") == "online":
                    break
                await asyncio.sleep(0.1)

            st = (await client.get("/api/v1/gateway/status", headers={"Tailscale-User-Login": "alice@example.com"})).json()
            assert st["worker_state"] == "online"
            assert st["transport_mode"] == "worker_tunnel"
            assert st["runtime"] == "rust"

            fl = (await client.get("/api/v1/fleet", headers={"Tailscale-User-Login": "alice@example.com"})).json()
            assert fl["sessions"][0]["id"] == "sess_cross1"

            pv = await client.get("/preview/sess_cross1/", headers={"Tailscale-User-Login": "alice@example.com"})
            assert pv.status_code == 200 and pv.json() == {"preview": "sess_cross1", "slash": True}
    finally:
        await link.shutdown()
        await store.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
