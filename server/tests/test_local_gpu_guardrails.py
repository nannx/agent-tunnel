"""Exhaustive corner-case tests for 48GB VRAM local GPU serialization & Slot 0/1 isolation."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.drivers.agy_acp_driver import AgyAcpDriver
from backend.drivers.base import AgentDriver, DriverEvent
from backend.main import create_app
from backend.models import AgentRecord, SessionRecord


class ControllableLocalDriver(AgentDriver):
    """Deterministic controllable local-GPU driver for testing queue, gate-yield, and cancel races."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.prompts: list[str] = []
        self.started_event = asyncio.Event()
        self.allow_finish = asyncio.Event()
        self.gate_resolved_event = asyncio.Event()
        self.auto_finish = False
        self.emit_gate_before_finish = False

    @property
    def pid(self) -> int | None:
        return None

    async def start(self) -> None:
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "IDLE"})
        )

    async def send_turn(self, text: str) -> None:
        self.prompts.append(text)
        self.started_event.set()
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "RUNNING", "activity": "Working"})
        )
        if self.emit_gate_before_finish:
            await self.on_event(
                DriverEvent(
                    "gate_request",
                    self.session_id,
                    self.agent_id,
                    {
                        "rpc_req_id": "req_gate_1",
                        "kind": "command",
                        "target": {"command": "pytest -q", "cwd": str(self.worktree_path)},
                    },
                )
            )
            return
        if self.auto_finish:
            await self.finish_turn(f"done:{text}")

    async def finish_turn(self, reply: str = "ok") -> None:
        await self.on_event(DriverEvent("message", self.session_id, self.agent_id, {"text": reply}))
        await self.on_event(DriverEvent("turn_complete", self.session_id, self.agent_id, {"status": "ok"}))

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        await self.send_turn(text)

    async def interrupt_turn(self) -> None:
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "PAUSED"})
        )

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        self.gate_resolved_event.set()
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "RUNNING", "activity": "Resumed"})
        )
        await self.finish_turn(f"approved:{decision}")

    async def stop(self) -> None:
        pass


def test_llama_worker_relay_auth_slot_pinning_and_streaming(tmp_path: Path):
    """Proves /internal/llama-worker enforces Bearer auth, pins id_slot=1, normalizes medium->high, and streams SSE."""
    seen_payloads: list[dict[str, Any]] = []

    def mock_upstream(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "Qwen4-35B-A3B"}]})
        body = json.loads(req.content.decode("utf-8"))
        seen_payloads.append(body)
        if body.get("stream"):
            sse = (
                'data: {"choices":[{"delta":{"content":"hello "}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"qwen4"}}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "slot1-ok"}}]},
        )

    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=True,
        dev_local_bypass=False,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    app = create_app(
        settings,
        worker_relay_http_client=httpx.AsyncClient(transport=httpx.MockTransport(mock_upstream)),
    )
    token = app.state.worker_relay.relay_token

    with TestClient(app) as client:
        # 1. Missing / invalid auth must be rejected with 403
        r_unauth = client.post("/internal/llama-worker/v1/chat/completions", json={"messages": []})
        assert r_unauth.status_code == 403
        r_wrong = client.post(
            "/internal/llama-worker/v1/chat/completions",
            headers={"Authorization": "Bearer wrong-token"},
            json={"messages": []},
        )
        assert r_wrong.status_code == 403

        # 2. Valid token stamps id_slot=1 (overriding sneaky id_slot=0) & normalizes medium -> high
        r_ok = client.post(
            "/internal/llama-worker/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "model": "Qwen4-35B-A3B",
                "id_slot": 0,
                "reasoning_effort": "medium",
                "messages": [{"role": "user", "content": "hi"}],
            },
        )
        assert r_ok.status_code == 200
        assert seen_payloads[-1]["id_slot"] == 1
        assert seen_payloads[-1]["cache_prompt"] is True
        assert seen_payloads[-1]["reasoning_effort"] == "high"

        # 2b. Omitting reasoning_effort explicitly stamps default "xhigh" for max Slot 1 coding quality
        r_default = client.post(
            "/internal/llama-worker/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "model": "Qwen4-35B-A3B",
                "messages": [{"role": "user", "content": "write code"}],
            },
        )
        assert r_default.status_code == 200
        assert seen_payloads[-1]["id_slot"] == 1
        assert seen_payloads[-1]["reasoning_effort"] == "xhigh"

        # 2c. Explicit supported effort (e.g. high) is preserved
        r_high = client.post(
            "/internal/llama-worker/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "model": "Qwen4-35B-A3B",
                "reasoning_effort": "high",
                "messages": [{"role": "user", "content": "quick task"}],
            },
        )
        assert r_high.status_code == 200
        assert seen_payloads[-1]["reasoning_effort"] == "high"

        # 3. Streaming SSE passes through cleanly with id_slot=1
        r_stream = client.post(
            "/internal/llama-worker/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "Qwen4-35B-A3B", "stream": True, "messages": [{"role": "user", "content": "s"}]},
        )
        assert r_stream.status_code == 200
        assert "hello " in r_stream.text and "qwen4" in r_stream.text
        assert seen_payloads[-1]["id_slot"] == 1


@pytest.mark.asyncio
async def test_two_parallel_local_sessions_serialize_fifo_and_yield_on_gate(tmp_path: Path):
    """Proves max_concurrent_local_agents=1 serializes Session A & B, yields on WAITING_APPROVAL, and resumes cleanly."""
    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
        max_concurrent_local_agents=1,
    )
    app = create_app(settings)
    hub = app.state.hub
    drivers: dict[str, ControllableLocalDriver] = {}

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = ControllableLocalDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )
        drivers[session.title] = drv
        return drv

    hub._driver_factory = factory
    settings.ensure_dirs()
    await app.state.store.open()
    try:
        from backend.models import CreateSessionRequest

        # Launch Session A (acquires GPU Slot 1 immediately)
        sess_a, _ = await hub.create_session(
            CreateSessionRequest(title="SessA", mode="scratch", preset="local_qwen4", prompt="task A")
        )
        assert drivers["SessA"].started_event.is_set()
        assert hub.gpu_scheduler.holds_lease(sess_a.id, "qwen4")

        # Launch Session B while A holds GPU -> returns immediately with B in QUEUED state!
        sess_b, _ = await hub.create_session(
            CreateSessionRequest(title="SessB", mode="scratch", preset="local_qwen4", prompt="task B")
        )
        assert not drivers["SessB"].started_event.is_set()
        agent_b = await app.state.store.get_agent(sess_b.id, "qwen4")
        assert agent_b is not None and agent_b.state == "QUEUED"
        assert "Queued for local GPU (#1" in agent_b.current_activity

        snap = hub.gpu_scheduler.snapshot()
        assert len(snap["active"]) == 1 and snap["active"][0]["session_id"] == sess_a.id
        assert len(snap["queued"]) == 1 and snap["queued"][0]["session_id"] == sess_b.id

        # Now Session A hits an Approval Gate -> MUST yield GPU so Session B runs immediately!
        await hub._handle_driver_event(
            DriverEvent(
                "gate_request",
                sess_a.id,
                "qwen4",
                {"rpc_req_id": "req_a1", "kind": "command", "target": {"command": "pip install foo"}},
            )
        )
        await asyncio.wait_for(drivers["SessB"].started_event.wait(), timeout=2.0)
        assert not hub.gpu_scheduler.holds_lease(sess_a.id, "qwen4")
        assert hub.gpu_scheduler.holds_lease(sess_b.id, "qwen4")

        # Approve Session A's gate while B still holds GPU -> A queues cleanly without colliding on Slot 1!
        gates_a = await app.state.store.list_pending_gates(sess_a.id)
        assert len(gates_a) == 1
        await hub.resolve_gate(gates_a[0].id, "accept")
        assert not drivers["SessA"].gate_resolved_event.is_set()
        assert hub.gpu_scheduler.is_queued(sess_a.id, "qwen4")

        # Finish Session B -> Session A automatically resumes gate resolution & finishes cleanly!
        await drivers["SessB"].finish_turn("B done")
        await asyncio.wait_for(drivers["SessA"].gate_resolved_event.wait(), timeout=2.0)
        await asyncio.sleep(0.05)

        final_a = await app.state.store.get_agent(sess_a.id, "qwen4")
        final_b = await app.state.store.get_agent(sess_b.id, "qwen4")
        assert final_a and final_a.state == "IDLE"
        assert final_b and final_b.state == "IDLE"
        assert hub.gpu_scheduler.snapshot()["active"] == []
        assert hub.gpu_scheduler.snapshot()["queued"] == []
    finally:
        await hub.shutdown()
        await app.state.store.close()


@pytest.mark.asyncio
async def test_queued_cancel_pivot_and_reentrant_local_delegation_no_deadlock(tmp_path: Path):
    """Proves landing/pivoting a queued session cancels instantly AND local->local wait=True yields without deadlock."""
    from backend.models import CreateSessionRequest, LandSessionRequest, SteerRequest

    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
        max_concurrent_local_agents=1,
    )
    app = create_app(settings)
    hub = app.state.hub
    drivers: dict[tuple[str, str], ControllableLocalDriver] = {}

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = ControllableLocalDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )
        if agent.id == "qwen4_helper":
            drv.auto_finish = True
        drivers[(session.id, agent.id)] = drv
        return drv

    hub._driver_factory = factory
    settings.ensure_dirs()
    await app.state.store.open()
    try:
        sess_a, _ = await hub.create_session(
            CreateSessionRequest(title="A", mode="scratch", preset="local_qwen4", prompt="orig A")
        )
        sess_b, _ = await hub.create_session(
            CreateSessionRequest(title="B", mode="scratch", preset="local_qwen4", prompt="orig B")
        )
        sess_c, _ = await hub.create_session(
            CreateSessionRequest(title="C", mode="scratch", preset="local_qwen4", prompt="orig C")
        )

        # Land B while queued -> cancels immediately, C shifts to #1
        await hub.land_session(sess_b.id, LandSessionRequest(mode="keep_worktree"))
        snap = hub.gpu_scheduler.snapshot()
        assert [q["session_id"] for q in snap["queued"]] == [sess_c.id]

        # Pivot C while queued -> replaces queued prompt cleanly!
        await hub.steer_session(sess_c.id, SteerRequest(target="@qwen4", text="pivoted C", hard_interrupt=True))

        # Self-delegation must be rejected cleanly
        with pytest.raises(ValueError, match="cannot invoke itself"):
            await hub.invoke_subagent(
                sess_a.id, caller="qwen4", provider="opencode", agent_id="qwen4", prompt="loop", wait=True
            )

        # Local-to-local synchronous delegation (qwen4 -> qwen4_helper) while qwen4 holds lease:
        # Must temporarily yield qwen4's lease, run qwen4_helper, and restore qwen4's lease without deadlocking!
        # (First finish C's pending turn after helper or test directly in a clean state)
        await hub.land_session(sess_c.id, LandSessionRequest(mode="keep_worktree"))
        del_res = await hub.invoke_subagent(
            sess_a.id,
            caller="qwen4",
            provider="opencode",
            agent_id="qwen4_helper",
            prompt="compute volume z-score",
            wait=True,
            timeout_sec=5.0,
        )
        assert del_res["ok"] is True
        assert del_res["response"] == "done:compute volume z-score"
        # Parent qwen4 still holds its lease upon return
        assert hub.gpu_scheduler.holds_lease(sess_a.id, "qwen4")

        # Finish A -> GPU completely released
        await drivers[(sess_a.id, "qwen4")].finish_turn("A done")
        assert hub.gpu_scheduler.snapshot()["active"] == []
    finally:
        await hub.shutdown()
        await app.state.store.close()


@pytest.mark.asyncio
async def test_acp_subprocess_unexpected_eof_fails_pending_rpc_immediately(tmp_path: Path):
    """Proves a crashing ACP subprocess fails in-flight session/prompt futures immediately instead of hanging."""
    events: list[DriverEvent] = []

    async def on_ev(ev: DriverEvent) -> None:
        events.append(ev)

    # Tiny inline python script that accepts initialize + session/new, then exits abruptly on session/prompt
    crash_script = tmp_path / "crash_acp.py"
    crash_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "  msg = json.loads(line)\n"
        "  m = msg.get('method')\n"
        "  if m == 'initialize':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'protocolVersion':1}}), flush=True)\n"
        "  elif m == 'session/new':\n"
        "    print(json.dumps({'jsonrpc':'2.0','id':msg['id'],'result':{'sessionId':'s1'}}), flush=True)\n"
        "  elif m == 'session/prompt':\n"
        "    sys.exit(1)\n",
        encoding="utf-8",
    )

    class CrashingAcpDriver(AgyAcpDriver):
        def _build_cmd(self) -> list[str]:
            return [sys.executable, str(crash_script)]

    drv = CrashingAcpDriver(
        agy_bin=sys.executable,
        session_id="sess_crash",
        agent_id="qwen4",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_crash",
        mcp_token="tok",
        on_event=on_ev,
    )
    await drv.start()
    try:
        t0 = time.perf_counter()
        await drv.send_turn("trigger crash")
        assert drv._prompt_task is not None
        await asyncio.wait_for(drv._prompt_task, timeout=5.0)
        elapsed = time.perf_counter() - t0
        assert elapsed < 3.0
        assert any(e.kind == "error" and "closed stdout unexpectedly" in str(e.payload.get("error")) for e in events)
    finally:
        await drv.stop()


def test_create_app_wires_llama_worker_relay_url_into_session_hub(tmp_path: Path):
    """Proves create_app() wires both relay URL and token into SessionHub so workers use /internal/llama-worker/v1."""
    cfg = Settings(
        _env_file=None,
        home_dir=tmp_path / "state",
        bind_host="0.0.0.0",
        bind_port=9443,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_api_key="upstream-secret",
        llama_model_name="DeepSeek-V4.1-Flash-1214",
        local_agent_provider="dsh",
        llama_worker_use_relay=True,
        require_tailscale_header=False,
        ntfy_enabled=False,
    )
    app = create_app(settings=cfg)
    hub = app.state.hub
    relay = app.state.worker_relay
    assert hub._llama_worker_relay_url == "http://127.0.0.1:9443/internal/llama-worker/v1"
    assert hub._llama_worker_relay_token == relay.relay_token

    sess = SessionRecord(id="sess_relay", title="relay", mode="scratch", worktree_path=str(tmp_path))
    agent = AgentRecord(
        id="deepseek",
        session_id="sess_relay",
        provider="dsh",
        role="local_worker",
        worktree_path=str(tmp_path),
    )
    drv = hub._default_driver_factory(sess, agent, "http://127.0.0.1:9443/mcp/sessions/sess_relay", "mcp_tok")
    assert drv.llama_server_url == "http://127.0.0.1:9443/internal/llama-worker/v1"
    assert drv.llama_api_key == relay.relay_token

    # When relay is disabled, workers fall back to direct upstream URL + upstream API key (not relay token)
    cfg.llama_worker_use_relay = False
    drv_direct = hub._default_driver_factory(sess, agent, "http://127.0.0.1:9443/mcp/sessions/sess_relay", "mcp_tok")
    assert drv_direct.llama_server_url == "http://127.0.0.1:8090/v1"
    assert drv_direct.llama_api_key == "upstream-secret"
