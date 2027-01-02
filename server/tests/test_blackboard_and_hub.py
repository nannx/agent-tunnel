"""Regression tests for MCP tool dispatch, Settings LLM helpers, and SessionHub runtime cleanup."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from backend.blackboard_mcp import (
    MCP_TOOLS_SPEC,
    SESSION_BOARD_TOOL_NAMES,
    ScopedBlackboardMCP,
)
from backend.config import Settings
from backend.drivers.acp_driver import TRUSTED_SESSION_BOARD_TOOLS
from backend.drivers.base import AgentDriver
from backend.linux_supervisor import SleepInhibitor
from backend.models import AgentRecord, SessionRecord
from backend.session_hub import SessionHub
from backend.store import EventStore
from backend.worktrees import WorkspaceManager


class _StubDriver(AgentDriver):
    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_turn(self, text: str) -> None:
        return None

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        return None

    async def interrupt_turn(self) -> None:
        return None

    async def resolve_gate(self, rpc_req_id: str, decision: Any, feedback: str | None = None) -> None:
        return None


def test_mcp_tool_names_and_handlers_stay_in_sync(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "sync.db")
    mcp = ScopedBlackboardMCP(store)
    spec_names = {t["name"] for t in MCP_TOOLS_SPEC}
    assert SESSION_BOARD_TOOL_NAMES == spec_names
    assert TRUSTED_SESSION_BOARD_TOOLS == SESSION_BOARD_TOOL_NAMES
    assert set(mcp._tool_handlers.keys()) == spec_names


def test_settings_llm_root_url_and_auth_headers(tmp_path: Path) -> None:
    s = Settings(
        home_dir=tmp_path,
        llm_backend="Strata",
        llama_server_url="http://127.0.0.1:8090/v1/",
        llama_api_key="secret-token",
    )
    assert s.is_strata_backend is True
    assert s.llm_root_url == "http://127.0.0.1:8090"
    assert s.llm_auth_headers() == {"Authorization": "Bearer secret-token"}
    assert s.llm_auth_headers(json_body=True) == {
        "Content-Type": "application/json",
        "Authorization": "Bearer secret-token",
    }

    s_llama = Settings(
        home_dir=tmp_path,
        llm_backend="llama",
        llama_server_url="http://127.0.0.1:8080",
        llama_api_key=None,
    )
    assert s_llama.is_strata_backend is False
    assert s_llama.llm_root_url == "http://127.0.0.1:8080"
    assert s_llama.llm_auth_headers() == {}


@pytest.mark.asyncio
async def test_board_steer_peer_resolves_target_provider_timeout(tmp_path: Path) -> None:
    store = EventStore(tmp_path / "steer.db")
    await store.open()
    try:
        sess = SessionRecord(
            id="sess_steer",
            title="Steer Test",
            mode="scratch",
            worktree_path=str(tmp_path / "scratch"),
        )
        await store.create_session(sess)
        await store.upsert_agent(
            AgentRecord(
                id="deepseek",
                session_id="sess_steer",
                provider="dsh",
                role="reviewer",
                worktree_path=sess.worktree_path,
            )
        )
        await store.upsert_agent(
            AgentRecord(
                id="codex",
                session_id="sess_steer",
                provider="codex",
                role="reviewer",
                worktree_path=sess.worktree_path,
            )
        )

        calls: list[dict[str, Any]] = []

        async def _fake_steer(session_id: str, **kwargs: Any) -> dict[str, Any]:
            calls.append({"session_id": session_id, **kwargs})
            return {"ok": True, "agent_id": kwargs["agent_id"]}

        mcp = ScopedBlackboardMCP(store, on_steer_peer=_fake_steer)

        res_dsh = await mcp.dispatch_tool(
            "sess_steer",
            "board_steer_peer",
            {"caller": "agy", "agent_id": "@deepseek", "text": "check diff"},
        )
        assert res_dsh["ok"] is True
        assert calls[-1]["agent_id"] == "deepseek"
        assert calls[-1]["timeout_sec"] == 600.0

        res_codex = await mcp.dispatch_tool(
            "sess_steer",
            "board_steer_peer",
            {"caller": "agy", "agent_id": "codex", "text": "check tests"},
        )
        assert res_codex["ok"] is True
        assert calls[-1]["agent_id"] == "codex"
        assert calls[-1]["timeout_sec"] == 180.0

        await mcp.dispatch_tool(
            "sess_steer",
            "board_steer_peer",
            {"caller": "agy", "agent_id": "deepseek", "text": "quick", "timeout_sec": 45},
        )
        assert calls[-1]["timeout_sec"] == 45.0
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_session_hub_teardown_evicts_per_session_caches(tmp_path: Path) -> None:
    cfg = Settings(home_dir=tmp_path)
    cfg.ensure_dirs()
    store = EventStore(cfg.db_path)
    await store.open()

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    hub = SessionHub(
        settings=cfg,
        store=store,
        workspaces=WorkspaceManager(cfg),
        sleep_inhibitor=SleepInhibitor(),
        on_driver_event=_noop,
        on_gate_created=_noop,
        on_session_created=_noop,
        on_preview_detected=_noop,
        driver_factory=lambda s, a, u, t: _StubDriver(
            session_id=s.id,
            agent_id=a.id,
            worktree_path=Path(a.worktree_path),
            mcp_url=u,
            mcp_token=t,
            on_event=_noop,
        ),
    )
    try:
        sess = SessionRecord(
            id="sess_clean",
            title="Cleanup",
            mode="scratch",
            worktree_path=str(cfg.scratch_dir / "sess_clean"),
        )
        (cfg.scratch_dir / "sess_clean").mkdir(parents=True, exist_ok=True)
        await store.create_session(sess)
        await store.upsert_agent(
            AgentRecord(
                id="agy",
                session_id="sess_clean",
                provider="agy",
                role="worker",
                worktree_path=sess.worktree_path,
            )
        )
        key = ("sess_clean", "agy")
        other_key = ("sess_other", "agy")
        hub._driver_init_locks[key] = asyncio.Lock()
        hub._driver_init_locks[other_key] = asyncio.Lock()
        hub._turn_done_events[key] = asyncio.Event()
        hub._turn_done_events[other_key] = asyncio.Event()
        hub._last_messages[key] = "hi"
        hub._last_messages[other_key] = "keep"
        hub._last_errors[key] = "err"

        await hub.archive_session("sess_clean")

        assert key not in hub._driver_init_locks
        assert key not in hub._turn_done_events
        assert key not in hub._last_messages
        assert key not in hub._last_errors
        assert other_key in hub._driver_init_locks
        assert other_key in hub._turn_done_events
        assert hub._last_messages[other_key] == "keep"
    finally:
        await hub.shutdown()
        await store.close()
