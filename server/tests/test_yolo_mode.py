"""Tests for per-session YOLO mode (policy, driver CLI/config flags, SQLite migration, and live toggle)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.config import Settings
from backend.drivers.agy_acp_driver import AgyAcpDriver
from backend.drivers.base import AgentDriver, DriverEvent, evaluate_worktree_policy
from backend.drivers.opencode_acp_driver import OpenCodeAcpDriver
from backend.main import create_app
from backend.models import AgentRecord, SessionRecord
from backend.store import EventStore


class YoloSpyDriver(AgentDriver):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.turns: list[str] = []
        self.stopped = False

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
            DriverEvent("turn_complete", self.session_id, self.agent_id, {"status": "ok"})
        )

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        await self.send_turn(text)

    async def interrupt_turn(self) -> None:
        pass

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        pass

    async def stop(self) -> None:
        self.stopped = True


def test_yolo_mode_policy_and_driver_flags(tmp_path: Path):
    wt = tmp_path / "worktree"
    outside = tmp_path / "outside.txt"
    wt.mkdir()
    outside.write_text("hi", encoding="utf-8")

    # Isolated by default
    ok, _ = evaluate_worktree_policy(wt, tool_name="read", paths=[str(outside)], yolo_mode=False)
    assert ok is False
    ok_cmd, _ = evaluate_worktree_policy(wt, tool_name="run_command", command="git push origin main", yolo_mode=False)
    assert ok_cmd is False

    # YOLO mode removes workspace boundary & approval gates
    ok_y, _ = evaluate_worktree_policy(wt, tool_name="read", paths=[str(outside)], yolo_mode=True)
    assert ok_y is True
    ok_cmd_y, _ = evaluate_worktree_policy(wt, tool_name="run_command", command="git push origin main", yolo_mode=True)
    assert ok_cmd_y is True
    ok_esc_y, _ = evaluate_worktree_policy(wt, tool_name="run_command", command="ls /etc", sandbox_escaped=True, yolo_mode=True)
    assert ok_esc_y is True

    async def noop(_ev: DriverEvent) -> None:
        pass

    common = dict(
        session_id="s1",
        agent_id="agy",
        worktree_path=wt,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/s1",
        mcp_token="tok",
        on_event=noop,
    )
    safe_agy = AgyAcpDriver(agy_bin="/bin/agy", yolo_mode=False, **common)
    yolo_agy = AgyAcpDriver(agy_bin="/bin/agy", yolo_mode=True, **common)
    assert "--sandbox" in safe_agy._build_cmd()
    assert "--dangerously-skip-permissions" not in safe_agy._build_cmd()
    assert "--sandbox" not in yolo_agy._build_cmd()
    assert "--dangerously-skip-permissions" in yolo_agy._build_cmd()

    safe_oc = OpenCodeAcpDriver(
        opencode_bin="/bin/opencode", state_dir=tmp_path / "st", llama_server_url="http://127.0.0.1:8090/v1", yolo_mode=False, **common
    )
    yolo_oc = OpenCodeAcpDriver(
        opencode_bin="/bin/opencode", state_dir=tmp_path / "st", llama_server_url="http://127.0.0.1:8090/v1", yolo_mode=True, **common
    )
    assert json.loads(safe_oc._build_env()["OPENCODE_CONFIG_CONTENT"])["permission"]["bash"] == "ask"
    assert json.loads(yolo_oc._build_env()["OPENCODE_CONFIG_CONTENT"])["permission"]["bash"] == "allow"


def test_sqlite_migrates_legacy_sessions_table_and_yolo_toggle_recycles_idle_driver(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True)
    db_path = state_dir / "agent_tunnel.db"

    # Create a legacy `sessions` table WITHOUT the `yolo_mode` column
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, mode TEXT NOT NULL,
            repo_path TEXT, base_branch TEXT, session_branch TEXT,
            worktree_path TEXT NOT NULL, routing_mode TEXT NOT NULL DEFAULT 'hybrid',
            preset TEXT NOT NULL DEFAULT 'manual', lead_agent_id TEXT,
            mcp_token_hash TEXT NOT NULL, state TEXT NOT NULL,
            preview_port INTEGER, created_at REAL NOT NULL, updated_at REAL NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()

    async def check_migration() -> None:
        st = EventStore(db_path)
        await st.open()
        try:
            async with st.conn.execute("PRAGMA table_info(sessions)") as cur:
                cols = {r["name"] for r in await cur.fetchall()}
            assert "yolo_mode" in cols
        finally:
            await st.close()

    asyncio.run(check_migration())

    settings = Settings(
        home_dir=state_dir,
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    app = create_app(settings)
    spawned: list[tuple[bool, YoloSpyDriver]] = []

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = YoloSpyDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=app.state.hub._handle_driver_event,
            yolo_mode=bool(session.yolo_mode),
        )
        spawned.append((bool(session.yolo_mode), drv))
        return drv

    app.state.hub._driver_factory = factory

    with TestClient(app) as client:
        # Create session with yolo_mode=False (default)
        res = client.post(
            "/api/v1/sessions",
            json={"title": "Safe Then Yolo", "mode": "scratch", "preset": "manual", "prompt": "Start"},
        )
        assert res.status_code == 200
        sid = res.json()["session"]["id"]
        assert res.json()["session"]["yolo_mode"] is False
        assert spawned[0][0] is False
        assert "YOLO mode ENABLED" not in spawned[0][1].turns[0]

        # Toggle YOLO mode ON -> idle driver is stopped/recycled so next turn revives with yolo_mode=True
        tog = client.post(f"/api/v1/sessions/{sid}/yolo", json={"yolo_mode": True})
        assert tog.status_code == 200
        assert tog.json()["yolo_mode"] is True
        assert tog.json()["recycled_idle_agents"] == ["agy"]
        assert spawned[0][1].stopped is True

        # Next steer auto-revives with yolo_mode=True and includes YOLO workspace note
        st = client.post(f"/api/v1/sessions/{sid}/steer", json={"target": "@agy", "text": "Inspect host"})
        assert st.status_code == 200
        assert len(spawned) == 2
        assert spawned[1][0] is True
        assert "YOLO mode ENABLED" in spawned[1][1].turns[0]

        # Create a brand-new session with yolo_mode=True directly
        res2 = client.post(
            "/api/v1/sessions",
            json={
                "title": "Direct Yolo",
                "mode": "scratch",
                "preset": "manual",
                "yolo_mode": True,
                "prompt": "Go wild",
            },
        )
        assert res2.status_code == 200
        assert res2.json()["session"]["yolo_mode"] is True
        assert spawned[2][0] is True
