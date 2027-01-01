"""Tests for raw_event payload capping, rolling retention pruning, and legacy table cleanup."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.models import SessionRecord
from backend.store import EventStore


@pytest.mark.asyncio
async def test_raw_event_payload_capping_and_chat_preservation(tmp_path: Path) -> None:
    db_path = tmp_path / "cap.db"
    store = EventStore(db_path, max_raw_events=50, max_raw_event_bytes=2048)
    await store.open()
    try:
        sess = SessionRecord(id="sess_cap", title="Cap", mode="scratch", worktree_path=str(tmp_path))
        await store.create_session(sess)

        huge_output = "X" * 25_000
        raw_ev = await store.append_event(
            sess.id,
            "raw_event",
            agent_id="agy",
            raw_payload={"kind": "tool_result", "tool": "bash", "rawOutput": huge_output},
        )
        assert raw_ev.raw_payload is not None
        assert raw_ev.raw_payload.get("_truncated") is True
        assert raw_ev.raw_payload.get("tool") == "bash"
        assert len(str(raw_ev.raw_payload.get("rawOutput", ""))) < 2048

        # chat_entry payloads must NEVER be truncated
        chat_ev = await store.append_event(
            sess.id,
            "chat_entry",
            agent_id="agy",
            raw_payload={"entry_type": "agent_message", "text": huge_output},
        )
        assert chat_ev.raw_payload is not None
        assert len(chat_ev.raw_payload["text"]) == 25_000
        assert "_truncated" not in chat_ev.raw_payload
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_rolling_raw_event_pruning_and_legacy_cleanup(tmp_path: Path) -> None:
    db_path = tmp_path / "prune.db"
    # Pre-seed legacy webpush_subscriptions table before opening store
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE webpush_subscriptions (id INTEGER PRIMARY KEY, endpoint TEXT)")
    con.commit()
    con.close()

    store = EventStore(db_path, max_raw_events=20)
    await store.open()
    try:
        # Legacy webpush_subscriptions table must be dropped automatically on open()
        async with store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='webpush_subscriptions'"
        ) as cur:
            assert await cur.fetchone() is None

        sess = SessionRecord(id="sess_prune", title="Prune", mode="scratch", worktree_path=str(tmp_path))
        await store.create_session(sess)

        await store.append_event(
            sess.id,
            "chat_entry",
            agent_id="user",
            raw_payload={"entry_type": "user_prompt", "text": "Keep me forever"},
        )
        await store.append_event(
            sess.id,
            "a2ui_update",
            agent_id="agy",
            raw_payload={"legacy": True},
        )
        for i in range(260):
            await store.append_event(
                sess.id,
                "raw_event",
                agent_id="agy",
                raw_payload={"kind": "tool_use", "idx": i},
            )

        # Rolling auto-prune triggered at 250 raw_events -> only <= 30 raw_events remain
        async with store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'raw_event'"
        ) as cur:
            raw_count = int((await cur.fetchone())[0])
        assert raw_count <= 30

        # Chat entry was never pruned
        chat_entries = await store.get_recent_chat_entries(sess.id)
        assert len(chat_entries) == 1
        assert chat_entries[0].raw_payload["text"] == "Keep me forever"

        # Explicit prune_events cleans legacy a2ui_update and trims raw_events cleanly
        stats = await store.prune_events(max_raw_events=5, drop_legacy_a2ui=True, vacuum=True)
        assert stats["a2ui_deleted"] == 1
        async with store.conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'raw_event'"
        ) as cur:
            assert int((await cur.fetchone())[0]) == 5
        assert len(await store.get_recent_chat_entries(sess.id)) == 1
    finally:
        await store.close()
