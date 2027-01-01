"""Regression tests guaranteeing strict chronological chat ordering across ACP/Codex drivers & SessionHub."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from backend.config import Settings
from backend.drivers.acp_driver import AcpDriver
from backend.drivers.base import AgentDriver, DriverEvent
from backend.drivers.codex_driver import CodexAppServerDriver
from backend.models import AgentSpec, CreateSessionRequest, SteerRequest
from backend.session_hub import SessionHub, SleepInhibitor
from backend.store import EventStore
from backend.worktrees import WorkspaceManager


async def test_acp_driver_flushes_buffered_text_before_tool_call(tmp_path: Path) -> None:
    """Assistant text streamed before a tool_call must flush as its own message before tool_use."""
    seen: list[DriverEvent] = []

    async def on_event(ev: DriverEvent) -> None:
        seen.append(ev)

    drv = AcpDriver(
        command=["echo"],
        session_id="sess_order1",
        agent_id="agy",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp",
        mcp_token="tok",
        on_event=on_event,
    )

    # 1. Agent streams interim update text
    await drv._handle_rpc_message(
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Checking files now."},
                }
            },
        }
    )
    # 2. Agent invokes a tool -> must flush "Checking files now." BEFORE emitting tool_use
    await drv._handle_rpc_message(
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "tool_call",
                    "title": "read_file",
                    "kind": "read",
                }
            },
        }
    )
    # 3. Agent streams follow-up reply and finishes
    await drv._handle_rpc_message(
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "All checks passed."},
                }
            },
        }
    )
    await drv.flush_message_buffer()

    ordered_kinds = [
        (ev.kind, ev.payload.get("text") or ev.payload.get("name") or ev.payload.get("delta"))
        for ev in seen
    ]
    assert ordered_kinds == [
        ("text_delta", "Checking files now."),
        ("message", "Checking files now."),
        ("tool_use", "read_file"),
        ("text_delta", "All checks passed."),
        ("message", "All checks passed."),
    ]


async def test_codex_driver_mid_item_flush_does_not_duplicate_on_completion(tmp_path: Path) -> None:
    """Flushing buffered Codex deltas before a user message must not duplicate text on item/completed."""
    seen: list[DriverEvent] = []

    async def on_event(ev: DriverEvent) -> None:
        seen.append(ev)

    drv = CodexAppServerDriver(
        codex_bin="codex",
        session_id="sess_codex1",
        agent_id="codex",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp",
        mcp_token="tok",
        on_event=on_event,
    )

    await drv._handle_notification("item/agentMessage/delta", {"delta": "Hello "})
    await drv._handle_notification("item/agentMessage/delta", {"delta": "world"})
    await drv.flush_message_buffer()
    await drv._handle_notification("item/agentMessage/delta", {"delta": "!"})
    await drv._handle_notification(
        "item/completed",
        {"item": {"type": "agentMessage", "text": "Hello world!"}},
    )

    messages = [ev.payload["text"] for ev in seen if ev.kind == "message"]
    assert messages == ["Hello world", "!"]


class _StreamingFakeDriver(AgentDriver):
    """Fake driver that holds streamed assistant text in a buffer until flushed."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._buf: list[str] = []
        self.turns: list[str] = []

    @property
    def pid(self) -> int | None:
        return 12345

    async def start(self) -> None:
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "IDLE"})
        )

    async def send_turn(self, text: str) -> None:
        self.turns.append(text)

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        self.turns.append(text)

    async def interrupt_turn(self) -> None:
        await self.flush_message_buffer()

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def emit_streaming_chunk(self, chunk: str) -> None:
        self._buf.append(chunk)
        await self.on_event(
            DriverEvent("text_delta", self.session_id, self.agent_id, {"delta": chunk})
        )

    async def flush_message_buffer(self) -> None:
        if not self._buf:
            return
        text = "".join(self._buf)
        self._buf.clear()
        if text.strip():
            await self.on_event(
                DriverEvent("message", self.session_id, self.agent_id, {"text": text})
            )


async def test_steer_session_flushes_agent_stream_before_persisting_user_prompt(tmp_path: Path) -> None:
    """When a user sends a follow-up while an agent has already streamed text, agent text gets lower seq_id."""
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

    drivers: dict[str, _StreamingFakeDriver] = {}
    hub_ref: list[SessionHub] = []

    def driver_factory(session, agent, mcp_url, mcp_token):
        drv = _StreamingFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub_ref[0]._handle_driver_event,
        )
        drivers[agent.id] = drv
        return drv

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

    try:
        sess, _agents = await hub.create_session(
            CreateSessionRequest(
                mode="scratch",
                prompt="Start long download",
                preset="manual",
                agents=[AgentSpec(id="agy", provider="agy", role="lead")],
            )
        )
        # Simulate agy streaming an interim reply while a background task keeps the turn open
        await drivers["agy"].emit_streaming_chunk("Downloading in background now.")

        # User sends a follow-up before the agent's turn finishes
        await hub.steer_session(
            sess.id, SteerRequest(target="@agy", text="Any progress?", hard_interrupt=False)
        )

        # Agent later emits its final reply
        await drivers["agy"].emit_streaming_chunk("Download complete!")
        await drivers["agy"].flush_message_buffer()

        events = await store.get_recent_chat_entries(sess.id, limit=20)
        timeline = [
            (ev.raw_payload["entry_type"], ev.raw_payload.get("text"))
            for ev in events
            if ev.kind == "chat_entry" and ev.raw_payload
        ]
        assert timeline == [
            ("user_prompt", "Start long download"),
            ("agent_message", "Downloading in background now."),
            ("user_prompt", "Any progress?"),
            ("agent_message", "Download complete!"),
        ]
    finally:
        await hub.shutdown()
        await store.close()
