"""Regression tests for streaming delta sequencing, ACP idle-flush, and hard-interrupt ordering."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from backend.config import Settings
from backend.drivers.acp_driver import AcpDriver
from backend.drivers.base import AgentDriver, DriverEvent
from backend.models import AgentSpec, CreateSessionRequest
from backend.session_hub import SessionHub, SleepInhibitor
from backend.store import EventStore
from backend.worktrees import WorkspaceManager


class _ControllableAcpDriver(AcpDriver):
    """AcpDriver subclass with controllable in-memory JSON-RPC responses (no subprocess needed)."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(command=["fake-acp"], **kwargs)
        self.native_thread_id = "native_1"
        self.sent_prompts: list[str] = []
        self.cancel_count: int = 0
        self.prompt_started_events: list[asyncio.Event] = []
        self._active_prompt_fut: asyncio.Future[dict[str, Any]] | None = None
        self._auto_finish_next = False

    async def _write_json(self, msg: dict[str, Any]) -> None:
        if msg.get("method") == "session/cancel":
            self.cancel_count += 1
            if self._active_prompt_fut is not None and not self._active_prompt_fut.done():
                self._active_prompt_fut.set_result({"stopReason": "cancelled"})

    async def _rpc_call(
        self, method: str, params: dict[str, Any], timeout: float = 30.0
    ) -> dict[str, Any]:
        assert method == "session/prompt"
        text = params["prompt"][0]["text"]
        self.sent_prompts.append(text)
        ev = asyncio.Event()
        ev.set()
        self.prompt_started_events.append(ev)
        if self._auto_finish_next:
            return {"stopReason": "end_turn"}
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._active_prompt_fut = fut
        return await asyncio.wait_for(fut, timeout=timeout)

    def finish_active_prompt(self, stop_reason: str = "end_turn") -> None:
        if self._active_prompt_fut is not None and not self._active_prompt_fut.done():
            self._active_prompt_fut.set_result({"stopReason": stop_reason})


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for condition")
        await asyncio.sleep(0.01)


async def test_acp_driver_idle_flushes_text_during_long_open_turn_without_duplication(tmp_path: Path) -> None:
    """Text emitted before a long in-turn wait (e.g. schedule(120)) must flush after idle timeout."""
    seen: list[DriverEvent] = []

    async def on_event(ev: DriverEvent) -> None:
        seen.append(ev)

    drv = AcpDriver(
        command=["fake"],
        session_id="sess_idle1",
        agent_id="agy",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp",
        mcp_token="tok",
        on_event=on_event,
        idle_flush_seconds=0.06,
    )
    try:
        # Stream 2 chunks spaced closer than idle_flush_seconds -> must coalesce into ONE bubble
        await drv._handle_rpc_message(
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Waiting on "},
                    }
                },
            }
        )
        await asyncio.sleep(0.025)
        await drv._handle_rpc_message(
            {
                "method": "session/update",
                "params": {
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "background timer."},
                    }
                },
            }
        )
        # Immediately after 2nd chunk, nothing flushed yet (debounced)
        assert [ev for ev in seen if ev.kind == "message"] == []

        # After idle_flush_seconds of silence, buffer flushes automatically
        await _wait_until(lambda: any(ev.kind == "message" for ev in seen), timeout=1.0)
        messages = [ev.payload["text"] for ev in seen if ev.kind == "message"]
        assert messages == ["Waiting on background timer."]

        # Later tool_call and explicit flush must NOT duplicate the already-flushed message
        await drv._handle_rpc_message(
            {
                "method": "session/update",
                "params": {"update": {"sessionUpdate": "tool_call", "title": "board_read_state"}},
            }
        )
        await drv.flush_message_buffer()
        assert [ev.payload["text"] for ev in seen if ev.kind == "message"] == [
            "Waiting on background timer."
        ]
    finally:
        await drv.stop()


async def test_acp_driver_hard_interrupt_cancels_active_turn_and_coalesces_queued_messages(
    tmp_path: Path,
) -> None:
    """Reproduces sess_dc736294: hard_interrupt must cancel the running turn, return promptly,
    and deliver queued unanswered prompts + the interrupt immediately instead of trapping it
    behind older queued prompts."""
    seen: list[DriverEvent] = []

    async def on_event(ev: DriverEvent) -> None:
        seen.append(ev)

    drv = _ControllableAcpDriver(
        session_id="sess_int1",
        agent_id="agy",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp",
        mcp_token="tok",
        on_event=on_event,
        idle_flush_seconds=0.0,
    )
    try:
        # 1. Turn 1 is actively running (simulating a long schedule wait)
        await drv.send_turn("Initial plan")
        await _wait_until(lambda: len(drv.sent_prompts) == 1)
        assert drv.sent_prompts == ["Initial plan"]

        # 2. User sends 3 non-interrupt follow-ups while Turn 1 is still busy
        await drv.steer_turn("Add detailed dogfooding", hard_interrupt=False)
        await drv.steer_turn("Evaluate glimmer so far?", hard_interrupt=False)
        await drv.steer_turn("Focus on code quality", hard_interrupt=False)
        await asyncio.sleep(0.02)
        assert len(drv.sent_prompts) == 1  # Still blocked on Turn 1

        # 3. User sends hard_interrupt -> must cancel Turn 1 immediately (well under 2.0s timeout)
        t0 = asyncio.get_running_loop().time()
        await drv.steer_turn("Reply to my messages first!", hard_interrupt=True)
        elapsed = asyncio.get_running_loop().time() - t0
        assert elapsed < 0.5
        assert drv.cancel_count == 1

        # 4. Very next session/prompt must contain ALL earlier unanswered messages + the interrupt
        await _wait_until(lambda: len(drv.sent_prompts) == 2)
        next_prompt = drv.sent_prompts[1]
        assert "Add detailed dogfooding" in next_prompt
        assert "Evaluate glimmer so far?" in next_prompt
        assert "Focus on code quality" in next_prompt
        assert "Reply to my messages first!" in next_prompt
        assert next_prompt.index("Add detailed dogfooding") < next_prompt.index("Evaluate glimmer so far?")
        assert next_prompt.index("Focus on code quality") < next_prompt.index("Reply to my messages first!")

        # 5. Cancelled Turn 1 must NOT have emitted a spurious turn_complete
        assert [ev for ev in seen if ev.kind == "turn_complete"] == []

        # 6. Once the interrupt turn finishes, turn_complete IS emitted cleanly
        drv.finish_active_prompt("end_turn")
        await _wait_until(lambda: any(ev.kind == "turn_complete" for ev in seen))
        assert len([ev for ev in seen if ev.kind == "turn_complete"]) == 1
    finally:
        await drv.stop()


async def test_acp_driver_coalesces_multiple_non_interrupt_followups_and_preserves_standalone_cancel(
    tmp_path: Path,
) -> None:
    """Multiple queued non-interrupt steers coalesce cleanly, and standalone interrupt_turn emits turn_complete."""
    seen: list[DriverEvent] = []

    async def on_event(ev: DriverEvent) -> None:
        seen.append(ev)

    drv = _ControllableAcpDriver(
        session_id="sess_int2",
        agent_id="agy",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp",
        mcp_token="tok",
        on_event=on_event,
        idle_flush_seconds=0.0,
    )
    try:
        await drv.send_turn("Turn 1")
        await _wait_until(lambda: len(drv.sent_prompts) == 1)

        await drv.steer_turn("Follow-up A", hard_interrupt=False)
        await drv.steer_turn("Follow-up B", hard_interrupt=False)

        # Completing Turn 1 while follow-ups are queued must NOT prematurely emit turn_complete
        drv.finish_active_prompt("end_turn")
        await _wait_until(lambda: len(drv.sent_prompts) == 2)
        assert [ev for ev in seen if ev.kind == "turn_complete"] == []
        assert "Follow-up A" in drv.sent_prompts[1]
        assert "Follow-up B" in drv.sent_prompts[1]

        # Standalone interrupt_turn() cancels Turn 2 and DOES emit turn_complete
        await drv.interrupt_turn()
        await _wait_until(lambda: any(ev.kind == "turn_complete" for ev in seen))
        assert drv.cancel_count == 1
    finally:
        await drv.stop()


class _DeltaFakeDriver(AgentDriver):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

    @property
    def pid(self) -> int | None:
        return 12345

    async def start(self) -> None:
        await self.on_event(DriverEvent("state_change", self.session_id, self.agent_id, {"state": "IDLE"}))

    async def send_turn(self, text: str) -> None:
        return None

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        return None

    async def interrupt_turn(self) -> None:
        return None

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        return None

    async def stop(self) -> None:
        return None


async def test_session_hub_stamps_monotonic_delta_seq_and_stream_epoch_on_live_frames(
    tmp_path: Path,
) -> None:
    """Every text_delta and text_clear live frame must carry strictly increasing delta_seq & stream_epoch."""
    cfg = Settings(
        _env_file=None,
        home_dir=tmp_path / "state",
        dev_local_bypass=True,
        require_tailscale_header=False,
        llama_server_url=None,
        ntfy_enabled=False,
    )
    store = EventStore(cfg.db_path)
    await store.open()
    workspaces = WorkspaceManager(cfg)
    hub_ref: list[SessionHub] = []

    def driver_factory(session, agent, mcp_url, mcp_token):
        return _DeltaFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub_ref[0]._handle_driver_event,
        )

    async def noop(*_args, **_kwargs) -> None:
        return None

    hub = SessionHub(
        settings=cfg,
        store=store,
        workspaces=workspaces,
        sleep_inhibitor=SleepInhibitor(),
        on_driver_event=noop,
        on_gate_created=noop,
        on_session_created=noop,
        on_preview_detected=noop,
        driver_factory=driver_factory,
    )
    hub_ref.append(hub)

    q = store.subscribe_live()
    try:
        sess, _agents = await hub.create_session(
            CreateSessionRequest(
                mode="scratch",
                prompt="hello",
                preset="manual",
                agents=[AgentSpec(id="agy", provider="agy", role="lead")],
            )
        )
        # Drain initial state_change frames
        while not q.empty():
            q.get_nowait()

        await hub._handle_driver_event(DriverEvent("text_delta", sess.id, "agy", {"delta": "Hi "}))
        await hub._handle_driver_event(DriverEvent("text_delta", sess.id, "agy", {"delta": "there"}))
        await hub._handle_driver_event(DriverEvent("message", sess.id, "agy", {"text": "Hi there"}))

        frames = []
        while not q.empty():
            frames.append(q.get_nowait())

        stream_frames = [f for f in frames if f.get("kind") in ("text_delta", "text_clear")]
        assert [f["kind"] for f in stream_frames] == ["text_delta", "text_delta", "text_clear"]
        epochs = {f["stream_epoch"] for f in stream_frames}
        assert len(epochs) == 1
        assert all(isinstance(e, str) and len(e) >= 6 for e in epochs)
        seqs = [f["delta_seq"] for f in stream_frames]
        assert seqs == sorted(seqs) and len(set(seqs)) == 3
    finally:
        store.unsubscribe_live(q)
        await hub.shutdown()
        await store.close()
