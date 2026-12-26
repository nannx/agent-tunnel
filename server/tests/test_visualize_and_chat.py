"""End-to-end tests for dedicated Chat timeline, git-versioned Visualize folder, MCP authoring, and cleanup."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.drivers.base import AgentDriver, DriverEvent
from backend.main import create_app
from backend.models import AgentRecord, SessionRecord


class ChatVizFakeDriver(AgentDriver):
    def __init__(self, **kwargs: Any) -> None:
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
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "RUNNING", "activity": "Analyzing"})
        )
        await self.on_event(
            DriverEvent(
                "tool_use",
                self.session_id,
                self.agent_id,
                {"name": "read", "update": {"kind": "read", "rawInput": {"path": "src/screener.py"}}},
            )
        )
        await self.on_event(
            DriverEvent("text_delta", self.session_id, self.agent_id, {"delta": "Screening "})
        )
        await self.on_event(
            DriverEvent("text_delta", self.session_id, self.agent_id, {"delta": "NVDA..."})
        )
        await self.on_event(
            DriverEvent(
                "message",
                self.session_id,
                self.agent_id,
                {"text": "## Stock Candidate\n\n- **NVDA**: 3.2x volume + insider buy"},
            )
        )
        await self.on_event(
            DriverEvent("turn_complete", self.session_id, self.agent_id, {"status": "ok"})
        )

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        await self.send_turn(text)

    async def interrupt_turn(self) -> None:
        pass

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        pass

    async def stop(self) -> None:
        pass


def test_chat_timeline_git_visualize_mcp_and_delete(tmp_path: Path):
    def mock_slot0(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sname = body.get("response_format", {}).get("json_schema", {}).get("name", "")
        if sname == "Slot0VisualizeSchema":
            content = json.dumps(
                {
                    "title": "Stock Screener Report v3",
                    "mode": "report",
                    "change_summary": "Qwen 4 synthesized candidates table and next actions",
                    "body_html": (
                        "<section class='hero'><h1>Stock Screener Report v3</h1></section>"
                        "<section class='card'><button class='action-btn' data-chat-prompt='Drill into NVDA'>NVDA</button></section>"
                    ),
                }
            )
        else:
            content = json.dumps({"headline": "Active", "bullets": ["NVDA screened"], "blockers": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=True,
        dev_local_bypass=False,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_slot0_enabled=True,
        ntfy_enabled=False,
    )
    app = create_app(
        settings,
        llama_http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_slot0)),
    )
    hub = app.state.hub

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        return ChatVizFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )

    hub._driver_factory = factory
    ts_headers = {"Tailscale-User-Login": "alice@example.com"}

    with TestClient(app) as client:
        # 1. Launch session -> initial v1 Visualize Git repo + initial user_prompt chat_entry + agent turn
        res = client.post(
            "/api/v1/sessions",
            headers=ts_headers,
            json={
                "title": "Stock Research System",
                "mode": "scratch",
                "preset": "manual",
                "prompt": "Find high-volume stocks with Form 4 cluster buys",
            },
        )
        assert res.status_code == 200, res.text
        sid = res.json()["session"]["id"]

        # Verify Git repo created inside .state/visualizations/<sid>/
        viz_dir = settings.visualizations_dir / sid
        assert (viz_dir / ".git").is_dir()
        assert (viz_dir / "index.html").is_file()
        assert (viz_dir / "agent-tunnel-bridge.js").is_file()

        # Verify Chat timeline has initial user_prompt, tool_step, and agent_message
        detail = client.get(f"/api/v1/sessions/{sid}", headers=ts_headers).json()
        chat_entries = [e for e in detail["events"] if e["kind"] == "chat_entry"]
        entry_types = [e["raw_payload"]["entry_type"] for e in chat_entries]
        assert "user_prompt" in entry_types
        assert "tool_step" in entry_types
        assert "agent_message" in entry_types

        # Verify steer adds user_prompt bubble to Chat immediately
        st = client.post(
            f"/api/v1/sessions/{sid}/steer",
            headers=ts_headers,
            json={"target": "@agy", "text": "Also track unusual call sweeps", "hard_interrupt": False},
        )
        assert st.status_code == 200
        detail2 = client.get(f"/api/v1/sessions/{sid}", headers=ts_headers).json()
        user_prompts = [
            e["raw_payload"]["text"]
            for e in detail2["events"]
            if e["kind"] == "chat_entry" and e["raw_payload"]["entry_type"] == "user_prompt"
        ]
        assert "Find high-volume stocks with Form 4 cluster buys" in user_prompts
        assert "Also track unusual call sweeps" in user_prompts

        # 2. Agent authors a rich custom HTML + data.json asset via MCP board_update_visualize
        tok = app.state.store.get_cached_mcp_token(sid)
        assert tok
        upd_res = client.post(
            f"/mcp/sessions/{sid}",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "board_update_visualize",
                    "arguments": {
                        "caller": "agy",
                        "title": "Stock Signals Dashboard",
                        "mode": "report",
                        "summary": "Added interactive NVDA/MSFT table + data.json",
                        "html": "<!DOCTYPE html><html><body><h1>Custom Stock Signals</h1><button data-chat-prompt='Check MSFT'>MSFT</button></body></html>",
                        "assets": {"data.json": json.dumps({"tickers": ["NVDA", "MSFT"]})},
                    },
                },
            },
        )
        assert upd_res.status_code == 200
        upd_payload = json.loads(upd_res.json()["result"]["content"][0]["text"])
        assert upd_payload["ok"] is True
        v_agent = upd_payload["version"]
        assert "data.json" in upd_payload["files"]

        # Reject path traversal in assets
        bad_res = client.post(
            f"/mcp/sessions/{sid}",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "board_update_visualize",
                    "arguments": {
                        "caller": "agy",
                        "title": "Evil",
                        "html": "<p>x</p>",
                        "assets": {"../escape.txt": "nope"},
                    },
                },
            },
        )
        assert bad_res.json()["result"]["isError"] is True

        # 3. Serve latest HTML + data.json + historical v1 via Git + strict CSP + Tailscale auth
        assert client.get(f"/s/{sid}/viz/").status_code == 401
        r_latest = client.get(f"/s/{sid}/viz/", headers=ts_headers)
        assert r_latest.status_code == 200
        assert "Custom Stock Signals" in r_latest.text
        assert "agent-tunnel-bridge.js" in r_latest.text
        assert "frame-ancestors 'self'" in r_latest.headers.get("content-security-policy", "")

        r_data = client.get(f"/s/{sid}/viz/data.json", headers=ts_headers)
        assert r_data.status_code == 200
        assert r_data.json()["tickers"] == ["NVDA", "MSFT"]

        r_v1 = client.get(f"/s/{sid}/viz/?v=1", headers=ts_headers)
        assert r_v1.status_code == 200
        assert "Living Visualize State" in r_v1.text

        # 4. Trigger explicit Qwen 4 Slot 0 refresh -> creates next Git revision cleanly
        ref_res = client.post(f"/api/v1/sessions/{sid}/visualize/refresh", headers=ts_headers)
        assert ref_res.status_code == 200
        assert ref_res.json()["visualization"]["version"] > v_agent
        r_after = client.get(f"/s/{sid}/viz/", headers=ts_headers)
        assert "Stock Screener Report v3" in r_after.text

        # 5. Archive & Delete cleanly removes DB row, scratch dir, and .state/visualizations/<sid>/
        arc_res = client.post(f"/api/v1/sessions/{sid}/archive", headers=ts_headers)
        assert arc_res.status_code == 200 and arc_res.json()["state"] == "ARCHIVED"

        del_res = client.delete(f"/api/v1/sessions/{sid}", headers=ts_headers)
        assert del_res.status_code == 200 and del_res.json()["deleted"] is True
        assert not viz_dir.exists()
        assert client.get(f"/api/v1/sessions/{sid}", headers=ts_headers).status_code == 404


def test_large_acp_stdout_line_over_256kb_and_auto_revive_after_restart(tmp_path: Path):
    """Regression test for 64KiB StreamReader LimitOverrunError + auto-revive after crash/restart."""
    import asyncio
    import sys

    from backend.drivers.agy_acp_driver import AgyAcpDriver

    # 1. Verify ACP driver reads a single 256 KiB JSON-RPC line cleanly without LimitOverrunError
    big_script = tmp_path / "big_acp.py"
    big_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "  msg = json.loads(line)\n"
        "  m = msg.get('method')\n"
        "  if m == 'initialize':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':1}}), flush=True)\n"
        "  elif m == 'session/new':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'sessionId':'s_big'}}), flush=True)\n"
        "  elif m == 'session/prompt':\n"
        "    huge = 'X' * (256 * 1024)\n"
        "    print(json.dumps({'jsonrpc':'2.0','method':'session/update','params':{'sessionId':'s_big','update':{'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':huge}}}}), flush=True)\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'stopReason':'end_turn'}}), flush=True)\n",
        encoding="utf-8",
    )

    class BigAcpDriver(AgyAcpDriver):
        def _build_cmd(self) -> list[str]:
            return [sys.executable, str(big_script)]

    async def run_big() -> None:
        events: list[DriverEvent] = []

        async def on_ev(ev: DriverEvent) -> None:
            events.append(ev)

        drv = BigAcpDriver(
            agy_bin=sys.executable,
            session_id="sess_big",
            agent_id="agy",
            worktree_path=tmp_path,
            mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_big",
            mcp_token="tok",
            on_event=on_ev,
        )
        await drv.start()
        try:
            await drv.send_turn("emit 256kb")
            assert drv._prompt_task is not None
            await asyncio.wait_for(drv._prompt_task, timeout=10.0)
            msg_events = [e for e in events if e.kind == "message"]
            assert len(msg_events) == 1
            assert len(msg_events[0].payload["text"]) == 256 * 1024
            assert not any(e.kind == "error" for e in events)
        finally:
            await drv.stop()

    asyncio.run(run_big())

    # 2. Verify post-restart / post-crash auto-revive + agent-authored Visualize protection
    def failing_slot0(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, text="slot0 offline")

    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_slot0_enabled=True,
        ntfy_enabled=False,
    )
    app = create_app(
        settings,
        llama_http_client=httpx.AsyncClient(transport=httpx.MockTransport(failing_slot0)),
    )
    hub = app.state.hub
    spawn_count = 0

    def counting_factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        nonlocal spawn_count
        spawn_count += 1
        return ChatVizFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )

    hub._driver_factory = counting_factory

    with TestClient(app) as client:
        sid = client.post(
            "/api/v1/sessions",
            json={"title": "Revive Test", "mode": "scratch", "preset": "manual", "prompt": "initial goal"},
        ).json()["session"]["id"]
        assert spawn_count == 1

        # Author a rich v2 Visualize report by @agy
        tok = app.state.store.get_cached_mcp_token(sid)
        client.post(
            f"/mcp/sessions/{sid}",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "board_update_visualize",
                    "arguments": {
                        "caller": "agy",
                        "title": "Precious Agent Report",
                        "mode": "report",
                        "html": "<section class='hero'><h1>Precious Agent Report</h1></section>",
                    },
                },
            },
        )

        # Simulate daemon restart / crash: wipe in-memory _drivers & cached MCP token!
        hub._drivers.clear()
        app.state.store._session_tokens.clear()

        # Sending a follow-up in Chat MUST auto-revive the agent & preserve Precious Agent Report!
        steer = client.post(
            f"/api/v1/sessions/{sid}/steer",
            json={"target": "@agy", "text": "continue after restart"},
        )
        assert steer.status_code == 200
        assert steer.json()["dispatched_to"] == ["agy"]
        assert spawn_count == 2

        # Agent-authored v2 report must NOT be overwritten by a snapshot fallback!
        viz_html = client.get(f"/s/{sid}/viz/").text
        assert "Precious Agent Report" in viz_html


def test_acp_read_policy_extra_viz_root_and_recent_chat_over_600_events(tmp_path: Path):
    """Regression test: own-session viz dir reads auto-approve (outside paths still gate) & >600 events don't hide recent chat."""
    import asyncio
    from backend.drivers.base import evaluate_worktree_policy
    from backend.store import EventStore

    wt = tmp_path / "scratch" / "sess_1"
    viz = tmp_path / "visualizations" / "sess_1"
    other = tmp_path / "secret.txt"
    wt.mkdir(parents=True)
    viz.mkdir(parents=True)
    other.write_text("nope", encoding="utf-8")

    # Reading own-session visualizations/sess_1/theme.css via ACP kind='read' must auto-approve
    ok_viz, _ = evaluate_worktree_policy(
        wt, tool_name="read", paths=[str(viz / "theme.css")], extra_allowed_roots=[viz]
    )
    assert ok_viz is True

    # Reading an arbitrary path outside worktree & viz dir must STILL require approval!
    ok_other, reason = evaluate_worktree_policy(
        wt, tool_name="read", paths=[str(other)], extra_allowed_roots=[viz]
    )
    assert ok_other is False and "outside isolated session worktree" in reason

    # Editing inside worktree via ACP kind='edit' must auto-approve
    ok_edit, _ = evaluate_worktree_policy(wt, tool_name="edit", paths=[str(wt / "app.py")])
    assert ok_edit is True

    # Store with >600 events must still return the newest chat_entry via get_recent_chat_entries!
    async def check_store() -> None:
        store = EventStore(tmp_path / "many.db")
        await store.open()
        try:
            sess = SessionRecord(id="sess_many", title="Long", mode="scratch", worktree_path=str(wt))
            await store.create_session(sess)
            for idx in range(620):
                await store.append_event(
                    "sess_many",
                    "a2ui_update",
                    agent_id="agy",
                    a2ui_messages=[{"updateDataModel": {"surfaceId": "s", "path": "/x", "value": idx}}],
                )
            await store.append_event(
                "sess_many",
                "chat_entry",
                agent_id="user",
                raw_payload={"entry_type": "user_prompt", "text": "LATEST_TURN_621"},
            )
            recent = await store.get_recent_chat_entries("sess_many", limit=50)
            assert len(recent) == 1
            assert recent[0].raw_payload["text"] == "LATEST_TURN_621"
        finally:
            await store.close()

    asyncio.run(check_store())


def test_visualize_prompt_contract_and_read_theme_guide(tmp_path: Path):
    """Verify upgraded Visualize instructions reach initial + added agents and board_read_visualize exposes theme_guide."""
    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    app = create_app(settings)
    hub = app.state.hub
    drivers_by_agent: dict[str, ChatVizFakeDriver] = {}

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = ChatVizFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )
        drivers_by_agent[agent.id] = drv
        return drv

    hub._driver_factory = factory

    with TestClient(app) as client:
        res = client.post(
            "/api/v1/sessions",
            json={
                "title": "Prompt Contract Check",
                "mode": "scratch",
                "preset": "manual",
                "prompt": "Compare SQLite WAL vs DuckDB for local telemetry",
            },
        )
        assert res.status_code == 200
        sid = res.json()["session"]["id"]

        # Primary agent received all 4 Visualize rules on Turn 1
        turn1 = drivers_by_agent["agy"].turns[0]
        assert "board_read_visualize" in turn1
        assert "board_update_visualize" in turn1
        assert 'class="viz-doc"' in turn1
        assert 'data-theme="light"' in turn1
        assert "data-chat-prompt" in turn1

        # Added agent with prompt also receives Visualize instructions
        add_res = client.post(
            f"/api/v1/sessions/{sid}/agents",
            json={
                "spec": {"id": "reviewer", "provider": "agy", "role": "reviewer"},
                "prompt": "Audit benchmark assumptions",
            },
        )
        assert add_res.status_code == 200
        assert "board_read_visualize" in drivers_by_agent["reviewer"].turns[0]

        # board_read_visualize returns current HTML + theme_guide
        tok = app.state.store.get_cached_mcp_token(sid)
        read_res = client.post(
            f"/mcp/sessions/{sid}",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "board_read_visualize", "arguments": {}},
            },
        )
        assert read_res.status_code == 200
        read_payload = json.loads(read_res.json()["result"]["content"][0]["text"])
        guide = read_payload["theme_guide"]
        assert ".callout" in guide["classes"]
        assert ".badge-danger" in guide["classes"]
        assert guide["light_theme_selector"] == ':root[data-theme="light"]'

        # Served theme.css contains upgraded classes, dark/light color-scheme, min-width:0 overflow guard, & mobile media query
        css_res = client.get(f"/s/{sid}/viz/theme.css")
        assert css_res.status_code == 200
        assert ".callout" in css_res.text
        assert ".badge-danger" in css_res.text
        assert "color-scheme: dark;" in css_res.text
        assert "min-width: 0;" in css_res.text
        assert "@media (max-width: 560px)" in css_res.text


def test_auto_session_title_pass1_and_qwen4_slot0_refinement(tmp_path: Path):
    """Omitting `title` creates an instant Pass 1 title and refines it asynchronously via Qwen 4 Slot 0."""
    import time

    slot0_title_calls: list[dict[str, Any]] = []

    def mock_slot0(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        sname = body.get("response_format", {}).get("json_schema", {}).get("name", "")
        if sname == "Slot0SessionTitleSchema":
            slot0_title_calls.append(body)
            content = json.dumps({"title": '"NVDA Earnings & Options Signal Tracker."'})
        elif sname == "Slot0VisualizeSchema":
            content = json.dumps(
                {"title": "T", "mode": "report", "change_summary": "s", "body_html": "<p>ok</p>"}
            )
        else:
            content = json.dumps({"headline": "Active", "bullets": ["ok"], "blockers": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_slot0_enabled=True,
        ntfy_enabled=False,
    )
    app = create_app(
        settings,
        llama_http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_slot0)),
    )
    app.state.hub._driver_factory = lambda s, a, u, t: ChatVizFakeDriver(
        session_id=s.id,
        agent_id=a.id,
        worktree_path=Path(a.worktree_path),
        mcp_url=u,
        mcp_token=t,
        on_event=app.state.hub._handle_driver_event,
    )

    with TestClient(app) as client:
        # 1. Omit title -> instant fallback title immediately, refined to Slot 0 summary asynchronously
        res = client.post(
            "/api/v1/sessions",
            json={
                "mode": "scratch",
                "preset": "manual",
                "prompt": "please track NVDA earnings catalysts, unusual options sweeps, and insider buys over the next week",
            },
        )
        assert res.status_code == 200, res.text
        created = res.json()["session"]
        assert created["title"] and created["title"][0].isupper()
        assert len(created["title"]) <= 48

        sid = created["id"]
        deadline = time.time() + 4.0
        refined = ""
        while time.time() < deadline:
            cur = client.get(f"/api/v1/sessions/{sid}").json()["session"]
            if cur["title"] != created["title"]:
                refined = cur["title"]
                break
            time.sleep(0.05)

        assert refined == "NVDA Earnings & Options Signal Tracker"
        assert len(slot0_title_calls) == 1
        assert slot0_title_calls[0]["id_slot"] == 0
        assert slot0_title_calls[0]["tools"] == []

        # 2. Explicit title -> preserved as-is, does NOT invoke Slot 0 title summarization
        res2 = client.post(
            "/api/v1/sessions",
            json={"title": "My Custom Name", "mode": "scratch", "preset": "manual", "prompt": "hello"},
        )
        assert res2.status_code == 200
        assert res2.json()["session"]["title"] == "My Custom Name"
        time.sleep(0.15)
        assert len(slot0_title_calls) == 1


