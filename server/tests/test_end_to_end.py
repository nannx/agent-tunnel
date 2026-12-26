"""Comprehensive automated unit & end-to-end integration tests for agent-tunnel."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.drivers.acp_driver import AcpDriver
from backend.drivers.codex_driver import CodexAppServerDriver
from backend.linux_supervisor import make_subprocess_preexec
from backend.main import create_app
from backend.models import AgentRecord, SessionRecord
from backend.presentation.a2ui_compiler import parse_wide_markdown_table, split_h2_sections

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    (repo_dir / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    (repo_dir / ".env.local").write_text("SAMPLE_KEY=123\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "initial commit"], cwd=repo_dir, check=True, capture_output=True)
    # Leave dirty uncommitted edit on main desktop checkout to prove isolation!
    (repo_dir / "DESKTOP_UNCOMMITTED.txt").write_text("do not touch\n", encoding="utf-8")


def _make_fake_driver_factory(runtime_dir: Path, llama_url: str):
    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        raise AssertionError("Use session_hub._handle_driver_event wired factory")

    return factory


def _build_test_app(tmp_path: Path):
    llama_requests: list[dict[str, Any]] = []
    ntfy_notifications: list[dict[str, Any]] = []

    def llama_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        llama_requests.append(body)
        schema_name = body["response_format"]["json_schema"]["name"]
        if schema_name == "Slot0GateRiskSchema":
            content = {"risk_level": "HIGH", "explanation": "Pushes commits to remote main branch."}
        elif schema_name == "Slot0DecisionSchema":
            content = {
                "question_summary": "Choose cookie migration strategy:",
                "options": [
                    {"id": "strict", "label": "Drop legacy cookies & enforce strict PKCE", "recommended": True},
                    {"id": "shim", "label": "Keep 7-day compatibility shim", "recommended": False},
                ],
            }
        elif schema_name == "Slot0DiffDigestSchema":
            content = {
                "summary": "Added PKCE config and passing tests.",
                "files": [{"path": "codex_test.py", "importance_rank": 1, "intent": "Adds PKCE unit test"}],
            }
        else:
            content = {
                "headline": "PKCE implementation & test suite active",
                "bullets": ["Antigravity updated auth_pkce.py", "Codex added codex_test.py"],
                "blockers": [],
            }
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(content)}}]},
        )

    def ntfy_handler(request: httpx.Request) -> httpx.Response:
        ntfy_notifications.append(
            {
                "url": str(request.url),
                "headers": dict(request.headers),
                "body": request.content.decode("utf-8"),
            }
        )
        return httpx.Response(200, json={"id": "ntfy_1"})

    settings = Settings(
        data_dir=tmp_path / "data",
        runtime_dir=tmp_path / "run",
        public_base_url="https://linux-box.tail9f.ts.net",
        require_tailscale_header=True,
        allowed_tailscale_logins=["alice@example.com"],
        dev_local_bypass=False,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_slot0_enabled=True,
        ntfy_enabled=True,
    )

    llama_client = httpx.AsyncClient(transport=httpx.MockTransport(llama_handler))
    ntfy_client = httpx.AsyncClient(transport=httpx.MockTransport(ntfy_handler))

    app = create_app(settings, llama_http_client=llama_client, ntfy_http_client=ntfy_client)

    # Wire test driver factory using our real Python fake subprocess scripts!
    hub = app.state.hub

    def test_driver_factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        common = dict(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )
        if agent.provider == "codex":
            driver = CodexAppServerDriver(codex_bin=sys.executable, **common)
            # Override command to invoke fake_codex_app_server.py via python
            async def start_fake_codex():
                driver.proc = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(FIXTURES / "fake_codex_app_server.py"),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(driver.worktree_path),
                    preexec_fn=make_subprocess_preexec(),
                )
                driver._reader_task = asyncio.create_task(driver._read_stdout_loop())
                driver._stderr_task = asyncio.create_task(driver._read_stderr_loop())
                await driver._rpc_call("initialize", {"clientInfo": {"name": "test"}})
                res = await driver._rpc_call("thread/start", {"cwd": str(driver.worktree_path)})
                driver.native_thread_id = res["thread"]["id"]

            driver.start = start_fake_codex  # type: ignore[method-assign]
            return driver

        return AcpDriver(
            command=[sys.executable, str(FIXTURES / "fake_acp_agent.py")],
            **common,
        )

    hub._driver_factory = test_driver_factory
    return app, llama_requests, ntfy_notifications


def test_driver_registry_builtins_and_custom_toml_acp_agent(tmp_path: Path):
    """Custom `[agents.<id>]` entries register cleanly via DriverRegistry and work through /api/v1/providers."""
    import time

    settings = Settings(
        data_dir=tmp_path / "data",
        runtime_dir=tmp_path / "run",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_server_url="",
        llama_slot0_enabled=False,
        ntfy_enabled=False,
        custom_agents={
            "my_acp": {
                "display_name": "My Custom ACP",
                "command": [sys.executable, str(FIXTURES / "fake_acp_agent.py")],
                "accent": "sky",
                "local_gpu": False,
            }
        },
    )
    app = create_app(settings)
    with TestClient(app) as client:
        prov_res = client.get("/api/v1/providers")
        assert prov_res.status_code == 200
        providers = {p["id"]: p for p in prov_res.json()["providers"]}
        assert {"agy", "codex", "opencode", "my_acp"}.issubset(providers)
        assert providers["opencode"]["available"] is False  # LLM not configured
        assert providers["my_acp"]["available"] is True
        assert providers["my_acp"]["builtin"] is False

        # Spawn and run a real turn against the zero-code custom ACP agent!
        sess_res = client.post(
            "/api/v1/sessions",
            json={
                "title": "Custom ACP Test",
                "mode": "scratch",
                "prompt": "hello custom acp",
                "agents": [{"id": "custom", "provider": "my_acp", "role": "worker"}],
            },
        )
        assert sess_res.status_code == 200, sess_res.text
        sid = sess_res.json()["session"]["id"]

        for _ in range(30):
            detail = client.get(f"/api/v1/sessions/{sid}").json()
            if any(a["state"] == "IDLE" for a in detail["agents"]) and any(
                "ACP echo: hello custom acp" in json.dumps(e) for e in detail["chat_entries"]
            ):
                break
            time.sleep(0.05)
        assert any("ACP echo: hello custom acp" in json.dumps(e) for e in detail["chat_entries"])


def test_deterministic_table_and_h2_parsers():
    md = "| Service | Latency | Errors | Throughput |\n| --- | --- | --- | --- |\n| Auth | 12ms | 0% | 1200/s |\n"
    parsed = parse_wide_markdown_table(md)
    assert parsed is not None
    headers, rows = parsed
    assert len(headers) == 4
    assert rows[0]["Service"] == "Auth"

    doc = "Intro text\n\n## Section One\nBody A\n\n## Section Two\nBody B"
    sections = split_h2_sections(doc)
    assert [s["title"] for s in sections] == ["Overview", "Section One", "Section Two"]


def test_full_end_to_end_multi_session_lifecycle(tmp_path: Path):
    repo_dir = tmp_path / "checkout-service"
    _init_temp_git_repo(repo_dir)
    app, llama_requests, ntfy_notifications = _build_test_app(tmp_path)
    ts_headers = {"Tailscale-User-Login": "alice@example.com"}

    with TestClient(app) as client:
        # 1. Pure Tailscale auth blocks missing header (401) and unknown user (403)
        assert client.get("/api/v1/fleet").status_code == 401
        assert client.get("/api/v1/fleet", headers={"Tailscale-User-Login": "evil@other.com"}).status_code == 403
        assert client.get("/api/v1/fleet", headers=ts_headers).status_code == 200

        # 2. Launch Repo Session #1 with Antigravity (main worktree) + Codex (child slice)
        resp1 = client.post(
            "/api/v1/sessions",
            headers=ts_headers,
            json={
                "title": "OAuth2 PKCE Migration",
                "mode": "repo",
                "repo_path": str(repo_dir),
                "prompt": "trigger_gate and ask_question",
                "agents": [
                    {"id": "agy", "provider": "agy", "role": "implementer", "worktree_mode": "session_main"},
                    {"id": "codex", "provider": "codex", "role": "tester", "worktree_mode": "child_slice"},
                ],
            },
        )
        assert resp1.status_code == 200, resp1.text
        sess1 = resp1.json()["session"]
        sess1_id = sess1["id"]

        # Verify main desktop checkout stayed completely untouched + .env.local copied to worktree
        assert (repo_dir / "DESKTOP_UNCOMMITTED.txt").exists()
        assert (Path(sess1["worktree_path"]) / ".env.local").exists()
        assert not (Path(sess1["worktree_path"]) / "DESKTOP_UNCOMMITTED.txt").exists()

        # 3. Launch parallel Repo-less Scratch Session #2 running OpenCode ACP
        resp2 = client.post(
            "/api/v1/sessions",
            headers=ts_headers,
            json={
                "title": "Competitor Research",
                "mode": "scratch",
                "prompt": "Summarize benchmark trends",
                "agents": [{"id": "qwen4", "provider": "opencode", "role": "researcher", "effort": "high"}],
            },
        )
        assert resp2.status_code == 200, resp2.text
        sess2_id = resp2.json()["session"]["id"]

        # 4. Verify Scoped MCP Blackboard Isolation & Path Lease Conflicts
        tok1 = app.state.store.get_cached_mcp_token(sess1_id)
        tok2 = app.state.store.get_cached_mcp_token(sess2_id)
        assert tok1 and tok2 and tok1 != tok2

        # Cross-session token MUST be rejected with 403
        bad_mcp = client.post(
            f"/mcp/sessions/{sess2_id}",
            headers={"Authorization": f"Bearer {tok1}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert bad_mcp.status_code == 403

        # Valid session token reserves path, second agent hits conflict on overlapping glob
        res_claim_a = client.post(
            f"/mcp/sessions/{sess1_id}",
            headers={"Authorization": f"Bearer {tok1}"},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "board_reserve_paths", "arguments": {"agent_id": "agy", "globs": ["src/auth/**"]}},
            },
        )
        assert res_claim_a.status_code == 200
        claim_a_data = json.loads(res_claim_a.json()["result"]["content"][0]["text"])
        assert claim_a_data["granted"] == ["src/auth/**"]

        res_claim_b = client.post(
            f"/mcp/sessions/{sess1_id}",
            headers={"Authorization": f"Bearer {tok1}"},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "board_reserve_paths", "arguments": {"agent_id": "codex", "globs": ["src/auth/pkce.ts"]}},
            },
        )
        claim_b_data = json.loads(res_claim_b.json()["result"]["content"][0]["text"])
        assert len(claim_b_data["conflicts"]) == 1
        assert claim_b_data["conflicts"][0]["held_by"] == "agy"

        # 5. Wait briefly for fake subprocesses to emit events & hit Codex gated command
        import time

        gates: list[dict[str, Any]] = []
        for _ in range(30):
            fleet = client.get("/api/v1/fleet", headers=ts_headers).json()
            gates = [g for g in fleet["pending_gates"] if g["session_id"] == sess1_id]
            if gates:
                break
            time.sleep(0.1)

        assert len(gates) == 1, "Expected Codex git push command to pause on mobile approval gate"
        gate = gates[0]
        assert gate["target"]["command"] == "git push origin main"

        # Verify ntfy received 1-tap lock-screen HTTP Action headers!
        assert any("Actions" in n["headers"] or "actions" in n["headers"] for n in ntfy_notifications)

        # Verify llama-server Slot 0 security firewall (id_slot=0, tools=[], strict json_schema)
        assert len(llama_requests) > 0
        for req in llama_requests:
            assert req["id_slot"] == 0
            assert req["tools"] == []
            assert req["response_format"]["type"] == "json_schema"

        # 6. Resolve gate via ntfy-style 1-tap HTTP POST query param (?decision=acceptForSession)
        res_gate = client.post(
            f"/api/v1/gates/{gate['id']}/resolve?decision=acceptForSession",
            headers=ts_headers,
        )
        assert res_gate.status_code == 200
        assert res_gate.json()["gate"]["status"] == "APPROVED_SESSION"

        # Wait for Codex turn to complete after stdin approval
        for _ in range(30):
            detail = client.get(f"/api/v1/sessions/{sess1_id}", headers=ts_headers).json()
            cdx_agent = next(a for a in detail["agents"] if a["id"] == "codex")
            if cdx_agent["state"] == "IDLE":
                break
            time.sleep(0.1)
        assert cdx_agent["state"] == "IDLE"

        # 7. Merge Codex child worktree slice into Session #1 main worktree (0 conflicts)
        merge_res = client.post(
            f"/api/v1/sessions/{sess1_id}/merge-slice",
            headers=ts_headers,
            json={"agent_id": "codex"},
        )
        assert merge_res.status_code == 200, merge_res.text
        assert merge_res.json()["merged"] is True
        assert (Path(sess1["worktree_path"]) / "codex_test.py").exists()

        # 8. Test @session broadcast steer across both agy and codex
        steer_res = client.post(
            f"/api/v1/sessions/{sess1_id}/steer",
            headers=ts_headers,
            json={"target": "@session", "text": "Also support refresh token rotation"},
        )
        assert steer_res.status_code == 200
        assert set(steer_res.json()["dispatched_to"]) == {"agy", "codex"}

        # 9. Verify WebSocket monotonic seq_id delta streaming, stale cursor auto-reset & Raw Inspector
        with client.websocket_connect("/api/v1/stream?since=99999", headers=ts_headers) as ws_stale:
            reset_frame = ws_stale.receive_json()
            assert reset_frame["kind"] == "cursor_reset"
            recovered_ev = ws_stale.receive_json()
            assert recovered_ev["seq_id"] >= 1

        with client.websocket_connect("/api/v1/stream?since=0", headers=ts_headers) as ws:
            first_ev = ws.receive_json()
            assert first_ev["seq_id"] >= 1
            assert first_ev["a2ui_messages"]

        raw_res = client.get(f"/api/v1/sessions/{sess1_id}/raw?from_seq=1", headers=ts_headers)
        assert raw_res.status_code == 200
        assert len(raw_res.json()["events"]) > 0

        # 10. Land Session #1 cleanly with keep_worktree (leaving desktop repo untouched)
        land_res = client.post(
            f"/api/v1/sessions/{sess1_id}/land",
            headers=ts_headers,
            json={"mode": "keep_worktree", "commit_message": "feat: pkce migration"},
        )
        assert land_res.status_code == 200
        assert land_res.json()["mode"] == "keep_worktree"


def test_acp_permission_gate_and_llama_offline_graceful_fallback(tmp_path: Path):
    """Proves ACP permission gate blocks cleanly until resolved AND Pass 1 A2UI works with llama-server down."""
    import time

    def failing_llama(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="llama-server restarting")

    settings = Settings(
        data_dir=tmp_path / "data",
        runtime_dir=tmp_path / "run",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_slot0_enabled=True,
        ntfy_enabled=False,
    )
    app = create_app(
        settings,
        llama_http_client=httpx.AsyncClient(transport=httpx.MockTransport(failing_llama)),
    )
    hub = app.state.hub

    def acp_only_factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        return AcpDriver(
            command=[sys.executable, str(FIXTURES / "fake_acp_agent.py")],
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )

    hub._driver_factory = acp_only_factory

    with TestClient(app) as client:
        # Also verify built client static index is served cleanly by FastAPI
        index_res = client.get("/")
        assert index_res.status_code == 200
        assert "agent-tunnel" in index_res.text

        sess = client.post(
            "/api/v1/sessions",
            json={
                "title": "ACP Gate Test",
                "mode": "scratch",
                "prompt": "trigger_acp_gate",
                "agents": [{"id": "agy", "provider": "agy"}],
            },
        ).json()["session"]
        sid = sess["id"]

        # Wait for fake ACP agent to block on sudo command permission gate
        gates = []
        for _ in range(30):
            gates = client.get("/api/v1/fleet").json()["pending_gates"]
            if gates:
                break
            time.sleep(0.1)
        assert len(gates) == 1
        assert "sudo systemctl restart nginx" in gates[0]["target"]["command"]

        # Deny from mobile -> unblocks ACP agent cleanly
        res = client.post(f"/api/v1/gates/{gates[0]['id']}/resolve", json={"decision": "decline"})
        assert res.status_code == 200
        assert res.json()["gate"]["status"] == "DENIED"

        # Verify Pass 1 deterministic A2UI messages arrived even though llama-server returned 503
        for _ in range(30):
            detail = client.get(f"/api/v1/sessions/{sid}").json()
            if any(a["state"] == "IDLE" for a in detail["agents"]):
                break
            time.sleep(0.1)
        assert any(
            "ACP gate decision: deny" in json.dumps(ev.get("a2ui_messages") or [])
            for ev in detail["events"]
        )


@pytest.mark.asyncio
async def test_real_agy_acp_binary_initialize_handshake(tmp_path: Path):
    """Live dogfood test against the real installed `agy acp --stdio` binary if present."""
    import shutil

    agy_bin = shutil.which("agy")
    if not agy_bin:
        pytest.skip("agy CLI not installed on PATH")

    from backend.drivers.agy_acp_driver import AgyAcpDriver

    events = []

    async def on_ev(ev):
        events.append(ev)

    driver = AgyAcpDriver(
        agy_bin=agy_bin,
        session_id="sess_live_acp",
        agent_id="agy",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_live_acp",
        mcp_token="tok_live",
        on_event=on_ev,
    )
    driver.proc = await asyncio.create_subprocess_exec(
        agy_bin,
        "acp",
        "--stdio",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(tmp_path),
        preexec_fn=make_subprocess_preexec(),
    )
    driver._reader_task = asyncio.create_task(driver._read_stdout_loop())
    driver._stderr_task = asyncio.create_task(driver._read_stderr_loop())
    try:
        res = await driver._rpc_call(
            "initialize",
            {"protocolVersion": 1, "clientInfo": {"name": "agent-tunnel-test", "version": "0.1.0"}},
            timeout=15.0,
        )
        assert res["agentInfo"]["name"] == "Antigravity ACP Server"
        assert res["agentCapabilities"]["mcpCapabilities"]["http"] is True
    finally:
        await driver.stop()


@pytest.mark.asyncio
async def test_real_codex_app_server_binary_initialize_handshake(tmp_path: Path):
    """Live dogfood test against the real installed `codex app-server --stdio` binary if present."""
    cfg = Settings()
    codex_path = Path(cfg.codex_bin)
    if not codex_path.is_file():
        import shutil

        found = shutil.which(cfg.codex_bin)
        if not found:
            pytest.skip("codex binary not installed")
        codex_bin = found
    else:
        codex_bin = str(codex_path)

    events = []

    async def on_ev(ev):
        events.append(ev)

    driver = CodexAppServerDriver(
        codex_bin=codex_bin,
        session_id="sess_live_codex",
        agent_id="codex",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_live_codex",
        mcp_token="tok_live",
        on_event=on_ev,
    )
    driver.proc = await asyncio.create_subprocess_exec(
        codex_bin,
        "app-server",
        "--stdio",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(tmp_path),
        preexec_fn=make_subprocess_preexec(),
    )
    driver._reader_task = asyncio.create_task(driver._read_stdout_loop())
    driver._stderr_task = asyncio.create_task(driver._read_stderr_loop())
    try:
        res = await driver._rpc_call(
            "initialize",
            {"clientInfo": {"name": "agent-tunnel-test", "version": "0.1.0"}},
            timeout=15.0,
        )
        assert "userAgent" in res
        assert "agent-tunnel-test" in res["userAgent"]
    finally:
        await driver.stop()


def test_localhost_preview_proxy_and_loopback_trust_env_bypass(tmp_path: Path, monkeypatch):
    """Proves /preview/{session_id}/ reaches 127.0.0.1 even when HTTP_PROXY is set."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class SampleHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            body = b"<h1>Live Preview OK</h1>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), SampleHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    # Poison HTTP_PROXY to confirm trust_env=False keeps loopback working
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")

    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    app = create_app(settings)
    try:
        with TestClient(app) as client:
            sess_rec = SessionRecord(
                id="sess_prev1",
                title="Preview Test",
                mode="scratch",
                worktree_path=str(tmp_path),
                preview_port=port,
            )
            assert client.portal is not None
            client.portal.call(app.state.store.create_session, sess_rec)
            res = client.get("/preview/sess_prev1/")
            assert res.status_code == 200
            assert "Live Preview OK" in res.text
    finally:
        srv.shutdown()


@pytest.mark.asyncio
async def test_real_opencode_acp_binary_initialize_and_local_config(tmp_path: Path):
    """Live test against installed .state/bin/opencode acp with 100% centralized XDG & local Qwen 4 config."""
    from backend.drivers.opencode_acp_driver import OpenCodeAcpDriver

    cfg = Settings()
    oc_path = Path(cfg.opencode_bin)
    if not oc_path.is_file():
        import shutil

        found = shutil.which(cfg.opencode_bin)
        if not found:
            pytest.skip("opencode binary not installed")
        opencode_bin = found
    else:
        opencode_bin = str(oc_path)

    events = []

    async def on_ev(ev):
        events.append(ev)

    state_dir = tmp_path / "state"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir(parents=True)

    driver = OpenCodeAcpDriver(
        opencode_bin=opencode_bin,
        state_dir=state_dir,
        llama_server_url="http://127.0.0.1:8090/v1",
        model="Qwen4-35B-A3B",
        context_limit=1048576,
        session_id="sess_live_oc",
        agent_id="qwen4",
        worktree_path=ws_dir,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_live_oc",
        mcp_token="tok_live_oc",
        on_event=on_ev,
    )
    env = driver._build_env()
    assert env["XDG_CONFIG_HOME"].startswith(str(state_dir))
    inline_cfg = json.loads(env["OPENCODE_CONFIG_CONTENT"])
    assert inline_cfg["model"] == "local-llama/Qwen4-35B-A3B"
    assert inline_cfg["enabled_providers"] == ["local-llama"]
    assert inline_cfg["provider"]["local-llama"]["models"]["Qwen4-35B-A3B"]["limit"]["context"] == 1048576

    driver.proc = await asyncio.create_subprocess_exec(
        *driver._build_cmd(),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(ws_dir),
        env=env,
        preexec_fn=make_subprocess_preexec(),
    )
    driver._reader_task = asyncio.create_task(driver._read_stdout_loop())
    driver._stderr_task = asyncio.create_task(driver._read_stderr_loop())
    try:
        res = await driver._rpc_call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "agent-tunnel-test", "version": "0.1.0"},
            },
            timeout=15.0,
        )
        assert res.get("agentCapabilities", {}).get("mcpCapabilities", {}).get("http") is True
    finally:
        await driver.stop()


def test_mcp_board_invoke_subagent_delegation_end_to_end(tmp_path: Path):
    """Proves a parent agent can invoke a peer subagent (e.g. local Qwen 4 via opencode) over session MCP."""
    from backend.drivers.base import AgentDriver, DriverEvent

    class FakeDelegatedDriver(AgentDriver):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.turns: list[str] = []

        @property
        def pid(self) -> int | None:
            return None

        async def start(self) -> None:
            await self.on_event(
                DriverEvent("state_change", self.session_id, self.agent_id, {"state": "IDLE"})
            )

        async def send_turn(self, text: str) -> None:
            self.turns.append(text)
            await self.on_event(
                DriverEvent("state_change", self.session_id, self.agent_id, {"state": "RUNNING"})
            )
            reply = f"[{self.agent_id} turn #{len(self.turns)}] analyzed: {text}"
            await self.on_event(
                DriverEvent("message", self.session_id, self.agent_id, {"text": reply})
            )
            await self.on_event(
                DriverEvent("turn_complete", self.session_id, self.agent_id, {"status": "completed"})
            )

        async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
            await self.send_turn(text)

        async def interrupt_turn(self) -> None:
            pass

        async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
            pass

        async def stop(self) -> None:
            pass

    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    spawned: dict[str, FakeDelegatedDriver] = {}

    app = create_app(settings)
    hub = app.state.hub

    def fake_factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = FakeDelegatedDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )
        spawned[agent.id] = drv
        return drv

    hub._driver_factory = fake_factory

    with TestClient(app) as client:
        created = client.post(
            "/api/v1/sessions",
            json={
                "title": "Stock Research Delegation",
                "mode": "scratch",
                "preset": "manual",
                "prompt": "Build stock screener",
            },
        )
        assert created.status_code == 200
        sid = created.json()["session"]["id"]
        tok = app.state.store.get_cached_mcp_token(sid)
        assert tok

        # Verify tools/list exposes board_invoke_subagent
        list_res = client.post(
            f"/mcp/sessions/{sid}",
            headers={"Authorization": f"Bearer {tok}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        tool_names = [t["name"] for t in list_res.json()["result"]["tools"]]
        assert "board_invoke_subagent" in tool_names
        assert "board_steer_peer" in tool_names

        # Parent @agy calls local @qwen4 (provider="opencode") synchronously via MCP
        call1 = client.post(
            f"/mcp/sessions/{sid}",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "board_invoke_subagent",
                    "arguments": {
                        "caller": "agy",
                        "provider": "opencode",
                        "agent_id": "qwen4",
                        "role": "quant_analyst",
                        "prompt": "Screen unusual call volume > 5x 20d avg",
                        "wait": True,
                    },
                },
            },
        )
        assert call1.status_code == 200
        payload1 = json.loads(call1.json()["result"]["content"][0]["text"])
        assert payload1["ok"] is True
        assert payload1["agent_id"] == "qwen4"
        assert payload1["provider"] == "opencode"
        assert "[qwen4 turn #1] analyzed: Screen unusual call volume" in payload1["response"]

        # Calling @qwen4 again reuses the existing subagent (turn #2)
        call2 = client.post(
            f"/mcp/sessions/{sid}",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "board_invoke_subagent",
                    "arguments": {
                        "caller": "agy",
                        "provider": "opencode",
                        "agent_id": "qwen4",
                        "prompt": "Now cross-check SEC Form 4 cluster buys",
                        "wait": True,
                    },
                },
            },
        )
        payload2 = json.loads(call2.json()["result"]["content"][0]["text"])
        assert payload2["ok"] is True
        assert "[qwen4 turn #2] analyzed: Now cross-check SEC Form 4" in payload2["response"]

        detail = client.get(f"/api/v1/sessions/{sid}").json()
        assert {a["id"] for a in detail["agents"]} == {"agy", "qwen4"}
        assert any("Delegated to @qwen4" in b["summary"] for b in detail["blackboard"])
