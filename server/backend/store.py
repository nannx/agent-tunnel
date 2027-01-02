"""Async SQLite WAL persistence ledger with monotonic seq_id pub/sub streaming."""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from pathlib import Path
from typing import Any

import aiosqlite

from backend.models import (
    AgentRecord,
    ApprovalGateRecord,
    BlackboardItem,
    EventRecord,
    GateStatus,
    MediaAssetRecord,
    PathLease,
    ScheduledEventRecord,
    SessionRecord,
    SessionState,
    VisualizationRecord,
)

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=5000;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    mode TEXT NOT NULL,
    repo_path TEXT,
    base_branch TEXT,
    session_branch TEXT,
    worktree_path TEXT NOT NULL,
    routing_mode TEXT NOT NULL DEFAULT 'hybrid',
    preset TEXT NOT NULL DEFAULT 'manual',
    lead_agent_id TEXT,
    yolo_mode INTEGER NOT NULL DEFAULT 0,
    mcp_token_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    preview_port INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    id TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    role TEXT NOT NULL,
    model TEXT,
    effort TEXT,
    worktree_mode TEXT NOT NULL,
    worktree_path TEXT NOT NULL,
    branch_name TEXT,
    state TEXT NOT NULL,
    native_thread_id TEXT,
    current_activity TEXT NOT NULL DEFAULT '',
    tool_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (session_id, id)
);

CREATE TABLE IF NOT EXISTS events (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    agent_id TEXT,
    kind TEXT NOT NULL,
    raw_json TEXT,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_session_seq ON events(session_id, seq_id);
CREATE INDEX IF NOT EXISTS idx_events_kind_seq ON events(kind, seq_id);

CREATE TABLE IF NOT EXISTS approval_gates (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    rpc_req_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    target_json TEXT NOT NULL,
    risk_level TEXT NOT NULL DEFAULT 'MEDIUM',
    risk_note TEXT,
    status TEXT NOT NULL DEFAULT 'PENDING',
    created_at REAL NOT NULL,
    resolved_at REAL
);

CREATE TABLE IF NOT EXISTS path_leases (
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    glob_pattern TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, glob_pattern)
);

CREATE TABLE IF NOT EXISTS blackboard_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    sender TEXT NOT NULL,
    item_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    artifact_path TEXT,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS session_visualizations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    mode TEXT NOT NULL DEFAULT 'progress',
    author TEXT NOT NULL DEFAULT 'snapshot',
    summary TEXT NOT NULL DEFAULT '',
    commit_sha TEXT,
    files_json TEXT NOT NULL DEFAULT '["index.html"]',
    html TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    UNIQUE(session_id, version)
);

CREATE INDEX IF NOT EXISTS idx_vis_session_ver ON session_visualizations(session_id, version DESC);

CREATE TABLE IF NOT EXISTS scheduled_events (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    target_agent_id TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT 'agent',
    label TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL,
    run_at REAL NOT NULL,
    cron_expr TEXT,
    repeat_interval_sec INTEGER,
    max_runs INTEGER,
    run_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'PENDING',
    last_fired_at REAL,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_sched_status_run_at ON scheduled_events(status, run_at);
CREATE INDEX IF NOT EXISTS idx_sched_session ON scheduled_events(session_id, status, run_at);

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_idempotency_created_at ON idempotency_keys(created_at);

CREATE TABLE IF NOT EXISTS server_meta (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS media_assets (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    direction TEXT NOT NULL DEFAULT 'input',
    bucket TEXT NOT NULL DEFAULT 'in',
    origin TEXT NOT NULL DEFAULT 'user_upload',
    agent_id TEXT,
    filename TEXT NOT NULL,
    mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
    kind TEXT NOT NULL DEFAULT 'file',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    local_path TEXT NOT NULL DEFAULT '',
    caption TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}',
    has_thumb INTEGER NOT NULL DEFAULT 0,
    has_poster INTEGER NOT NULL DEFAULT 0,
    has_web_video INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_media_session_created ON media_assets(session_id, created_at ASC);
"""


MAX_RAW_EVENT_JSON_BYTES = 16_384
DEFAULT_MAX_RAW_EVENTS = 5_000


def _truncate_value(val: Any, max_str_chars: int) -> tuple[Any, bool]:
    if isinstance(val, str):
        if len(val) > max_str_chars:
            return val[:max_str_chars] + f"... [truncated {len(val) - max_str_chars} chars]", True
        return val, False
    if isinstance(val, dict):
        changed = False
        out: dict[str, Any] = {}
        for k, v in val.items():
            nv, c = _truncate_value(v, max_str_chars)
            out[k] = nv
            changed = changed or c
        return out, changed
    if isinstance(val, list):
        changed = False
        out_list: list[Any] = []
        limit = 50
        for item in val[:limit]:
            nv, c = _truncate_value(item, max_str_chars)
            out_list.append(nv)
            changed = changed or c
        if len(val) > limit:
            out_list.append(f"... [{len(val) - limit} more items truncated]")
            changed = True
        return out_list, changed
    return val, False


def _cap_raw_event_payload(
    payload: dict[str, Any] | None, *, max_bytes: int = MAX_RAW_EVENT_JSON_BYTES
) -> tuple[dict[str, Any] | None, str | None]:
    """Serialize a `raw_event` payload while bounding oversized tool stdout / rawOutput."""
    if payload is None:
        return None, None
    encoded = json.dumps(payload)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return payload, encoded

    # Progressively tighten string caps while keeping structural keys intact
    for str_cap in (4096, 1024, 256):
        trimmed, _ = _truncate_value(payload, str_cap)
        if isinstance(trimmed, dict):
            trimmed["_truncated"] = True
            trimmed["_original_bytes"] = len(encoded.encode("utf-8"))
        candidate = json.dumps(trimmed)
        if len(candidate.encode("utf-8")) <= max_bytes:
            return trimmed, candidate

    # Final hard summary fallback for pathologically huge nested payloads
    summary: dict[str, Any] = {
        "kind": payload.get("kind"),
        "_truncated": True,
        "_original_bytes": len(encoded.encode("utf-8")),
        "preview": encoded[: max(256, max_bytes // 4)],
    }
    for k in ("tool", "name", "status", "error", "call_id"):
        if k in payload:
            summary[k] = str(payload[k])[:256]
    return summary, json.dumps(summary)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class EventStore:
    """Single SQLite WAL database shared by FastAPI, FastMCP, drivers, and hydrator."""

    def __init__(
        self,
        db_path: Path,
        *,
        max_raw_events: int = DEFAULT_MAX_RAW_EVENTS,
        max_raw_event_bytes: int = MAX_RAW_EVENT_JSON_BYTES,
    ) -> None:
        self.db_path = db_path
        self._max_raw_events = max(0, int(max_raw_events))
        self._max_raw_event_bytes = max(512, int(max_raw_event_bytes))
        self._raw_events_since_prune: int = 0
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._event_cond = asyncio.Condition()
        self._latest_seq: int = 0
        self._session_tokens: dict[str, str] = {}  # plaintext cache for spawning drivers
        self._live_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe_live(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._live_subscribers.add(q)
        return q

    def unsubscribe_live(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._live_subscribers.discard(q)

    def publish_live_frame(self, frame: dict[str, Any]) -> None:
        for q in list(self._live_subscribers):
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(frame)
                except Exception:
                    pass

    async def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        # Idempotent migration for existing SQLite databases created before yolo_mode
        async with self._conn.execute("PRAGMA table_info(sessions)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        if "yolo_mode" not in cols:
            await self._conn.execute(
                "ALTER TABLE sessions ADD COLUMN yolo_mode INTEGER NOT NULL DEFAULT 0"
            )
        # Idempotent migration for scheduled_events.cron_expr
        async with self._conn.execute("PRAGMA table_info(scheduled_events)") as cur:
            sched_cols = {row["name"] for row in await cur.fetchall()}
        if "cron_expr" not in sched_cols:
            await self._conn.execute("ALTER TABLE scheduled_events ADD COLUMN cron_expr TEXT")
        # Drop retired legacy webpush_subscriptions table if present from older installs
        await self._conn.execute("DROP TABLE IF EXISTS webpush_subscriptions")
        await self._conn.commit()
        async with self._conn.execute("SELECT COALESCE(MAX(seq_id), 0) AS m FROM events") as cur:
            row = await cur.fetchone()
            self._latest_seq = int(row["m"]) if row else 0

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("EventStore is not open")
        return self._conn

    @property
    def latest_seq(self) -> int:
        return self._latest_seq

    # -----------------------------------------------------------------------
    # Generic Key-Value Server Metadata (e.g., persisted Keep-Awake deadline)
    # -----------------------------------------------------------------------

    async def get_meta(self, key: str) -> Any | None:
        async with self.conn.execute(
            "SELECT value_json FROM server_meta WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        try:
            return json.loads(row["value_json"])
        except (TypeError, ValueError):
            return None

    async def set_meta(self, key: str, value: Any) -> None:
        async with self._write_lock:
            if value is None:
                await self.conn.execute("DELETE FROM server_meta WHERE key = ?", (key,))
            else:
                await self.conn.execute(
                    """
                    INSERT INTO server_meta (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value), time.time()),
                )
            await self.conn.commit()

    # -----------------------------------------------------------------------
    # Sessions & Scoped MCP Tokens
    # -----------------------------------------------------------------------

    async def create_session(self, session: SessionRecord) -> str:
        """Persist a new session and return its ephemeral scoped MCP bearer token."""
        mcp_token = f"mcp_{session.id}_{secrets.token_urlsafe(24)}"
        token_hash = _hash_token(mcp_token)
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO sessions (
                    id, title, mode, repo_path, base_branch, session_branch,
                    worktree_path, routing_mode, preset, lead_agent_id, yolo_mode,
                    mcp_token_hash, state, preview_port, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session.id,
                    session.title,
                    session.mode,
                    session.repo_path,
                    session.base_branch,
                    session.session_branch,
                    session.worktree_path,
                    session.routing_mode,
                    session.preset,
                    session.lead_agent_id,
                    1 if session.yolo_mode else 0,
                    token_hash,
                    session.state,
                    session.preview_port,
                    session.created_at,
                    session.updated_at,
                ),
            )
            await self.conn.commit()
        self._session_tokens[session.id] = mcp_token
        return mcp_token

    def get_cached_mcp_token(self, session_id: str) -> str | None:
        return self._session_tokens.get(session_id)

    async def ensure_session_mcp_token(self, session_id: str) -> str:
        """Return active MCP token or mint & persist a fresh one after daemon restart."""
        existing = self._session_tokens.get(session_id)
        if existing:
            return existing
        mcp_token = f"mcp_{session_id}_{secrets.token_urlsafe(24)}"
        token_hash = _hash_token(mcp_token)
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE sessions SET mcp_token_hash = ?, updated_at = ? WHERE id = ?",
                (token_hash, time.time(), session_id),
            )
            await self.conn.commit()
        self._session_tokens[session_id] = mcp_token
        return mcp_token

    async def verify_mcp_token(self, session_id: str, token: str) -> bool:
        if not token:
            return False
        token_hash = _hash_token(token)
        async with self.conn.execute(
            "SELECT mcp_token_hash FROM sessions WHERE id = ?", (session_id,)
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return False
            return secrets.compare_digest(row["mcp_token_hash"], token_hash)

    async def get_session(self, session_id: str) -> SessionRecord | None:
        async with self.conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)) as cur:
            row = await cur.fetchone()
            return self._row_to_session(row) if row else None

    async def list_sessions(self, include_archived: bool = False) -> list[SessionRecord]:
        sql = "SELECT * FROM sessions"
        if not include_archived:
            sql += " WHERE state != 'ARCHIVED'"
        sql += " ORDER BY updated_at DESC"
        async with self.conn.execute(sql) as cur:
            rows = await cur.fetchall()
            return [self._row_to_session(r) for r in rows]

    async def update_session(
        self,
        session_id: str,
        *,
        title: str | None = None,
        state: SessionState | None = None,
        preview_port: int | None = None,
        routing_mode: str | None = None,
        lead_agent_id: str | None = None,
        yolo_mode: bool | None = None,
    ) -> None:
        fields: list[str] = ["updated_at = ?"]
        vals: list[Any] = [time.time()]
        if title is not None:
            fields.append("title = ?")
            vals.append(title.strip()[:140])
        if state is not None:
            fields.append("state = ?")
            vals.append(state)
        if preview_port is not None:
            fields.append("preview_port = ?")
            vals.append(preview_port if preview_port > 0 else None)
        if routing_mode is not None:
            fields.append("routing_mode = ?")
            vals.append(routing_mode)
        if lead_agent_id is not None:
            fields.append("lead_agent_id = ?")
            vals.append(lead_agent_id or None)
        if yolo_mode is not None:
            fields.append("yolo_mode = ?")
            vals.append(1 if yolo_mode else 0)
        vals.append(session_id)
        async with self._write_lock:
            await self.conn.execute(
                f"UPDATE sessions SET {', '.join(fields)} WHERE id = ?", vals
            )
            await self.conn.commit()

    # -----------------------------------------------------------------------
    # Agents
    # -----------------------------------------------------------------------

    async def upsert_agent(self, agent: AgentRecord) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO agents (
                    id, session_id, provider, role, model, effort, worktree_mode,
                    worktree_path, branch_name, state, native_thread_id,
                    current_activity, tool_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, id) DO UPDATE SET
                    state=excluded.state,
                    native_thread_id=COALESCE(excluded.native_thread_id, agents.native_thread_id),
                    current_activity=excluded.current_activity,
                    tool_count=excluded.tool_count,
                    updated_at=excluded.updated_at
                """,
                (
                    agent.id,
                    agent.session_id,
                    agent.provider,
                    agent.role,
                    agent.model,
                    agent.effort,
                    agent.worktree_mode,
                    agent.worktree_path,
                    agent.branch_name,
                    agent.state,
                    agent.native_thread_id,
                    agent.current_activity,
                    agent.tool_count,
                    agent.created_at,
                    agent.updated_at,
                ),
            )
            await self.conn.commit()

    async def list_agents(self, session_id: str | None = None) -> list[AgentRecord]:
        if session_id:
            sql = "SELECT * FROM agents WHERE session_id = ? ORDER BY created_at ASC"
            params: tuple[Any, ...] = (session_id,)
        else:
            sql = "SELECT * FROM agents ORDER BY updated_at DESC"
            params = ()
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
            return [self._row_to_agent(r) for r in rows]

    async def get_agent(self, session_id: str, agent_id: str) -> AgentRecord | None:
        async with self.conn.execute(
            "SELECT * FROM agents WHERE session_id = ? AND id = ?", (session_id, agent_id)
        ) as cur:
            row = await cur.fetchone()
            return self._row_to_agent(row) if row else None

    async def update_agent_state(
        self,
        session_id: str,
        agent_id: str,
        *,
        state: str | None = None,
        current_activity: str | None = None,
        native_thread_id: str | None = None,
        inc_tool_count: int = 0,
    ) -> None:
        fields = ["updated_at = ?"]
        vals: list[Any] = [time.time()]
        if state is not None:
            fields.append("state = ?")
            vals.append(state)
        if current_activity is not None:
            fields.append("current_activity = ?")
            vals.append(current_activity)
        if native_thread_id is not None:
            fields.append("native_thread_id = ?")
            vals.append(native_thread_id)
        if inc_tool_count:
            fields.append("tool_count = tool_count + ?")
            vals.append(inc_tool_count)
        vals.extend([session_id, agent_id])
        async with self._write_lock:
            await self.conn.execute(
                f"UPDATE agents SET {', '.join(fields)} WHERE session_id = ? AND id = ?",
                vals,
            )
            await self.conn.commit()

    # -----------------------------------------------------------------------
    # Append-Only Monotonic seq_id Event Ledger & Pub/Sub
    # -----------------------------------------------------------------------

    async def append_event(
        self,
        session_id: str,
        kind: str,
        *,
        agent_id: str | None = None,
        raw_payload: dict[str, Any] | None = None,
    ) -> EventRecord:
        now = time.time()
        stored_payload = raw_payload
        if kind == "raw_event":
            stored_payload, raw_json = _cap_raw_event_payload(
                raw_payload, max_bytes=self._max_raw_event_bytes
            )
        else:
            raw_json = json.dumps(raw_payload) if raw_payload is not None else None
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO events (session_id, agent_id, kind, raw_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (session_id, agent_id, kind, raw_json, now),
            )
            seq_id = int(cur.lastrowid)
            await self.conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id)
            )
            if kind == "raw_event" and self._max_raw_events > 0:
                self._raw_events_since_prune += 1
                if self._raw_events_since_prune >= 250:
                    self._raw_events_since_prune = 0
                    await self._prune_raw_events_locked(self._max_raw_events)
            await self.conn.commit()
            self._latest_seq = max(self._latest_seq, seq_id)

        async with self._event_cond:
            self._event_cond.notify_all()

        return EventRecord(
            seq_id=seq_id,
            session_id=session_id,
            agent_id=agent_id,
            kind=kind,  # type: ignore[arg-type]
            raw_payload=stored_payload,
            created_at=now,
        )

    async def _prune_raw_events_locked(self, max_raw_events: int) -> int:
        cur = await self.conn.execute(
            """
            DELETE FROM events
            WHERE kind = 'raw_event'
              AND seq_id NOT IN (
                  SELECT seq_id FROM events
                  WHERE kind = 'raw_event'
                  ORDER BY seq_id DESC
                  LIMIT ?
              )
            """,
            (max_raw_events,),
        )
        return int(cur.rowcount or 0)

    async def prune_events(
        self,
        *,
        max_raw_events: int | None = None,
        drop_legacy_a2ui: bool = False,
        vacuum: bool = False,
    ) -> dict[str, int]:
        """Prune old `raw_event` rows (and optionally retired `a2ui_update` rows) without touching chat history."""
        keep = self._max_raw_events if max_raw_events is None else max(0, int(max_raw_events))
        async with self._write_lock:
            raw_deleted = await self._prune_raw_events_locked(keep)
            a2ui_deleted = 0
            if drop_legacy_a2ui:
                cur = await self.conn.execute("DELETE FROM events WHERE kind = 'a2ui_update'")
                a2ui_deleted = int(cur.rowcount or 0)
            await self.conn.commit()
            if vacuum:
                await self.conn.execute("VACUUM")
        return {"raw_deleted": raw_deleted, "a2ui_deleted": a2ui_deleted}

    async def get_events_since(
        self,
        since_seq: int = 0,
        *,
        session_id: str | None = None,
        only_mobile_visible: bool = True,
        limit: int = 500,
    ) -> list[EventRecord]:
        clauses = ["seq_id > ?"]
        params: list[Any] = [since_seq]
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if only_mobile_visible:
            clauses.append(
                "kind IN ('gate_state', 'session_state', 'board_event', 'chat_entry', 'visualize_updated', 'decision_chips')"
            )
        params.append(limit)
        sql = f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY seq_id ASC LIMIT ?"
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
            return [self._row_to_event(r) for r in rows]

    async def get_recent_chat_entries(
        self, session_id: str, limit: int = 500
    ) -> list[EventRecord]:
        """Return the latest chat_entry & board_event rows in chronological order (never truncates recent turns)."""
        sql = (
            "SELECT * FROM events WHERE session_id = ? "
            "AND kind IN ('chat_entry', 'board_event') "
            "ORDER BY seq_id DESC LIMIT ?"
        )
        async with self.conn.execute(sql, (session_id, limit)) as cur:
            rows = await cur.fetchall()
            return [self._row_to_event(r) for r in reversed(rows)]

    async def get_raw_events_range(
        self, session_id: str, from_seq: int = 0, to_seq: int | None = None, limit: int = 400
    ) -> list[EventRecord]:
        clauses = ["session_id = ?", "seq_id >= ?"]
        params: list[Any] = [session_id, from_seq]
        if to_seq is not None:
            clauses.append("seq_id <= ?")
            params.append(to_seq)
        params.append(limit)
        sql = f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY seq_id ASC LIMIT ?"
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
            return [self._row_to_event(r) for r in rows]

    async def wait_for_events(self, last_seq: int, timeout: float = 25.0) -> None:
        if self._latest_seq > last_seq:
            return
        async with self._event_cond:
            if self._latest_seq > last_seq:
                return
            try:
                await asyncio.wait_for(self._event_cond.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return

    async def pump_mobile_stream(
        self,
        send_fn: Any,
        *,
        since_seq: int = 0,
        session_id: str | None = None,
        heartbeat_timeout: float = 20.0,
        batch_limit: int = 200,
    ) -> None:
        """Shared persisted-catchup + live-ephemeral + heartbeat event pump.

        Used by both direct WebSocket clients (`/api/v1/stream`) and the outbound
        `WorkerLinkClient` tunnel to guarantee identical cursor/heartbeat semantics.
        """
        live_q = self.subscribe_live()
        live_task: asyncio.Task[None] | None = None

        async def _live_forward() -> None:
            try:
                while True:
                    frame = await live_q.get()
                    if session_id and frame.get("session_id") != session_id:
                        continue
                    await send_fn(frame)
            except (asyncio.CancelledError, Exception):
                return

        cursor = since_seq
        try:
            if cursor > self.latest_seq:
                cursor = 0
                await send_fn({"kind": "cursor_reset", "latest_seq": self.latest_seq})
            while True:
                batch = await self.get_events_since(
                    cursor, session_id=session_id, only_mobile_visible=True, limit=batch_limit
                )
                for ev in batch:
                    await send_fn(ev.model_dump())
                    cursor = ev.seq_id
                # Start live ephemeral delta/status stream only after initial persisted catch-up flushes
                if live_task is None and len(batch) < batch_limit:
                    while not live_q.empty():
                        try:
                            live_q.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                    live_task = asyncio.create_task(_live_forward())
                await self.wait_for_events(cursor, timeout=heartbeat_timeout)
                if self.latest_seq == cursor:
                    await send_fn({"kind": "heartbeat", "latest_seq": cursor})
        finally:
            if live_task is not None:
                live_task.cancel()
                await asyncio.gather(live_task, return_exceptions=True)
            self.unsubscribe_live(live_q)

    # -----------------------------------------------------------------------
    # Approval Gates
    # -----------------------------------------------------------------------

    async def create_gate(self, gate: ApprovalGateRecord) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO approval_gates (
                    id, session_id, agent_id, rpc_req_id, kind, target_json,
                    risk_level, risk_note, status, created_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    gate.id,
                    gate.session_id,
                    gate.agent_id,
                    gate.rpc_req_id,
                    gate.kind,
                    json.dumps(gate.target),
                    gate.risk_level,
                    gate.risk_note,
                    gate.status,
                    gate.created_at,
                    gate.resolved_at,
                ),
            )
            await self.conn.commit()

    async def update_gate_risk(self, gate_id: str, risk_level: str, risk_note: str) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE approval_gates SET risk_level = ?, risk_note = ? WHERE id = ?",
                (risk_level, risk_note, gate_id),
            )
            await self.conn.commit()

    async def resolve_gate(self, gate_id: str, status: GateStatus) -> ApprovalGateRecord | None:
        now = time.time()
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE approval_gates SET status = ?, resolved_at = ? WHERE id = ? AND status = 'PENDING'",
                (status, now, gate_id),
            )
            await self.conn.commit()
        return await self.get_gate(gate_id)

    async def get_gate(self, gate_id: str) -> ApprovalGateRecord | None:
        async with self.conn.execute(
            "SELECT * FROM approval_gates WHERE id = ?", (gate_id,)
        ) as cur:
            row = await cur.fetchone()
            return self._row_to_gate(row) if row else None

    async def list_pending_gates(self, session_id: str | None = None) -> list[ApprovalGateRecord]:
        if session_id:
            sql = "SELECT * FROM approval_gates WHERE status = 'PENDING' AND session_id = ? ORDER BY created_at ASC"
            params: tuple[Any, ...] = (session_id,)
        else:
            sql = "SELECT * FROM approval_gates WHERE status = 'PENDING' ORDER BY created_at ASC"
            params = ()
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
            return [self._row_to_gate(r) for r in rows]

    async def cancel_pending_gates(
        self, session_id: str, agent_id: str | None = None
    ) -> int:
        """Clear orphaned PENDING gates when an agent revives after restart/crash or a session ends."""
        now = time.time()
        async with self._write_lock:
            if agent_id:
                cur = await self.conn.execute(
                    "UPDATE approval_gates SET status = 'CANCELLED', resolved_at = ? "
                    "WHERE session_id = ? AND agent_id = ? AND status = 'PENDING'",
                    (now, session_id, agent_id),
                )
            else:
                cur = await self.conn.execute(
                    "UPDATE approval_gates SET status = 'CANCELLED', resolved_at = ? "
                    "WHERE session_id = ? AND status = 'PENDING'",
                    (now, session_id),
                )
            await self.conn.commit()
            return cur.rowcount

    async def reconcile_interrupted_agents(self) -> tuple[int, int]:
        """On fresh daemon startup, reset stale RUNNING/QUEUED/WAITING_APPROVAL rows and orphaned gates."""
        now = time.time()
        async with self._write_lock:
            cur_agents = await self.conn.execute(
                "UPDATE agents SET state = 'IDLE', current_activity = ?, updated_at = ? "
                "WHERE state IN ('RUNNING', 'QUEUED', 'WAITING_APPROVAL')",
                ("Ready (resumes on next message)", now),
            )
            cur_gates = await self.conn.execute(
                "UPDATE approval_gates SET status = 'CANCELLED', resolved_at = ? "
                "WHERE status = 'PENDING'",
                (now,),
            )
            await self.conn.commit()
            return (cur_agents.rowcount or 0), (cur_gates.rowcount or 0)

    # -----------------------------------------------------------------------
    # Scoped MCP Blackboard & Advisory Path Leases
    # -----------------------------------------------------------------------

    async def add_blackboard_item(self, item: BlackboardItem) -> BlackboardItem:
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO blackboard_items (session_id, sender, item_type, summary, artifact_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    item.session_id,
                    item.sender,
                    item.item_type,
                    item.summary,
                    item.artifact_path,
                    item.created_at,
                ),
            )
            item_id = int(cur.lastrowid)
            await self.conn.commit()
        return item.model_copy(update={"id": item_id})

    async def list_blackboard_items(
        self, session_id: str, limit: int = 50
    ) -> list[BlackboardItem]:
        async with self.conn.execute(
            "SELECT * FROM blackboard_items WHERE session_id = ? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        ) as cur:
            rows = await cur.fetchall()
            return [
                BlackboardItem(
                    id=r["id"],
                    session_id=r["session_id"],
                    sender=r["sender"],
                    item_type=r["item_type"],
                    summary=r["summary"],
                    artifact_path=r["artifact_path"],
                    created_at=r["created_at"],
                )
                for r in reversed(rows)
            ]

    async def reserve_paths(
        self, session_id: str, agent_id: str, globs: list[str]
    ) -> tuple[list[str], list[dict[str, str]]]:
        """Claim advisory file globs. Returns (granted, conflicts)."""
        granted: list[str] = []
        conflicts: list[dict[str, str]] = []
        now = time.time()
        async with self._write_lock:
            existing = await self._list_leases_unlocked(session_id)
            for pattern in globs:
                owner = next(
                    (
                        l.agent_id
                        for l in existing
                        if l.agent_id != agent_id and _globs_overlap(l.glob_pattern, pattern)
                    ),
                    None,
                )
                if owner:
                    conflicts.append({"glob": pattern, "held_by": owner})
                else:
                    await self.conn.execute(
                        """
                        INSERT INTO path_leases (session_id, glob_pattern, agent_id, created_at)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(session_id, glob_pattern) DO UPDATE SET
                            agent_id=excluded.agent_id,
                            created_at=excluded.created_at
                        """,
                        (session_id, pattern, agent_id, now),
                    )
                    granted.append(pattern)
                    existing.append(
                        PathLease(
                            session_id=session_id,
                            glob_pattern=pattern,
                            agent_id=agent_id,
                            created_at=now,
                        )
                    )
            await self.conn.commit()
        return granted, conflicts

    async def release_paths(self, session_id: str, agent_id: str, globs: list[str] | None = None) -> int:
        async with self._write_lock:
            if globs:
                placeholders = ",".join("?" for _ in globs)
                cur = await self.conn.execute(
                    f"DELETE FROM path_leases WHERE session_id = ? AND agent_id = ? AND glob_pattern IN ({placeholders})",
                    [session_id, agent_id, *globs],
                )
            else:
                cur = await self.conn.execute(
                    "DELETE FROM path_leases WHERE session_id = ? AND agent_id = ?",
                    (session_id, agent_id),
                )
            await self.conn.commit()
            return cur.rowcount

    async def list_leases(self, session_id: str) -> list[PathLease]:
        return await self._list_leases_unlocked(session_id)

    async def _list_leases_unlocked(self, session_id: str) -> list[PathLease]:
        async with self.conn.execute(
            "SELECT * FROM path_leases WHERE session_id = ? ORDER BY created_at ASC",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
            return [
                PathLease(
                    session_id=r["session_id"],
                    glob_pattern=r["glob_pattern"],
                    agent_id=r["agent_id"],
                    created_at=r["created_at"],
                )
                for r in rows
            ]

    # -----------------------------------------------------------------------
    # Versioned Session Visualizations (Living Visualize HTML State)
    # -----------------------------------------------------------------------

    async def save_visualization(
        self,
        session_id: str,
        *,
        title: str,
        mode: str = "progress",
        author: str = "snapshot",
        summary: str = "",
        commit_sha: str | None = None,
        files: list[str] | None = None,
        html: str = "",
    ) -> VisualizationRecord:
        now = time.time()
        file_list = files or ["index.html"]
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS v FROM session_visualizations WHERE session_id = ?",
                (session_id,),
            ) as cur:
                row = await cur.fetchone()
                next_ver = int(row["v"]) + 1 if row else 1
            cur = await self.conn.execute(
                """
                INSERT INTO session_visualizations (
                    session_id, version, title, mode, author, summary, commit_sha, files_json, html, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    next_ver,
                    title,
                    mode,
                    author,
                    summary,
                    commit_sha,
                    json.dumps(file_list),
                    html,
                    now,
                ),
            )
            await self.conn.commit()
            vis_id = cur.lastrowid

        rec = VisualizationRecord(
            id=vis_id,
            session_id=session_id,
            version=next_ver,
            title=title,
            mode=mode,  # type: ignore[arg-type]
            author=author,
            summary=summary,
            commit_sha=commit_sha,
            files=file_list,
            html=html,
            created_at=now,
        )
        await self.append_event(
            session_id,
            "visualize_updated",
            agent_id=author,
            raw_payload={
                "version": rec.version,
                "title": rec.title,
                "mode": rec.mode,
                "author": rec.author,
                "summary": rec.summary,
                "commit_sha": rec.commit_sha,
                "files": rec.files,
                "created_at": rec.created_at,
            },
        )
        return rec

    async def list_visualizations(
        self, session_id: str, *, include_html: bool = False
    ) -> list[dict[str, Any]]:
        cols = (
            "id, session_id, version, title, mode, author, summary, commit_sha, files_json, html, created_at"
            if include_html
            else "id, session_id, version, title, mode, author, summary, commit_sha, files_json, created_at"
        )
        async with self.conn.execute(
            f"SELECT {cols} FROM session_visualizations WHERE session_id = ? ORDER BY version DESC",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d: dict[str, Any] = {
                    "id": r["id"],
                    "session_id": r["session_id"],
                    "version": r["version"],
                    "title": r["title"],
                    "mode": r["mode"],
                    "author": r["author"],
                    "summary": r["summary"],
                    "commit_sha": r["commit_sha"],
                    "files": json.loads(r["files_json"]) if r["files_json"] else ["index.html"],
                    "created_at": r["created_at"],
                }
                if include_html:
                    d["html"] = r["html"]
                out.append(d)
            return out

    async def get_visualization(
        self, session_id: str, version: int | None = None
    ) -> VisualizationRecord | None:
        if version is not None:
            sql = "SELECT * FROM session_visualizations WHERE session_id = ? AND version = ?"
            params: tuple[Any, ...] = (session_id, version)
        else:
            sql = "SELECT * FROM session_visualizations WHERE session_id = ? ORDER BY version DESC LIMIT 1"
            params = (session_id,)
        async with self.conn.execute(sql, params) as cur:
            r = await cur.fetchone()
            if not r:
                return None
            return VisualizationRecord(
                id=r["id"],
                session_id=r["session_id"],
                version=r["version"],
                title=r["title"],
                mode=r["mode"],
                author=r["author"],
                summary=r["summary"],
                commit_sha=r["commit_sha"],
                files=json.loads(r["files_json"]) if r["files_json"] else ["index.html"],
                html=r["html"],
                created_at=r["created_at"],
            )

    async def delete_session(self, session_id: str) -> bool:
        self._session_tokens.pop(session_id, None)
        async with self._write_lock:
            cur = await self.conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            await self.conn.commit()
            return cur.rowcount > 0

    # -----------------------------------------------------------------------
    # Idempotency Ledger (gateway / retry dedup)
    # -----------------------------------------------------------------------

    async def get_idempotency_record(self, key: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM idempotency_keys WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
            try:
                response = json.loads(row["response_json"])
            except (json.JSONDecodeError, TypeError):
                response = row["response_json"]
            return {
                "key": row["key"],
                "method": row["method"],
                "path": row["path"],
                "status_code": int(row["status_code"]),
                "response": response,
                "response_json": row["response_json"],
                "created_at": float(row["created_at"]),
            }

    async def save_idempotency_record(
        self, key: str, method: str, path: str, status_code: int, response_body: Any
    ) -> None:
        now = time.time()
        payload = json.dumps(response_body)
        async with self._write_lock:
            await self.conn.execute(
                "DELETE FROM idempotency_keys WHERE created_at < ?", (now - 7 * 86400.0,)
            )
            await self.conn.execute(
                """
                INSERT OR REPLACE INTO idempotency_keys
                    (key, method, path, status_code, response_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (key, method, path, int(status_code), payload, now),
            )
            await self.conn.commit()

    # -----------------------------------------------------------------------
    # Row Mappers
    # -----------------------------------------------------------------------

    @staticmethod
    def _row_to_session(row: aiosqlite.Row) -> SessionRecord:
        return SessionRecord(
            id=row["id"],
            title=row["title"],
            mode=row["mode"],
            repo_path=row["repo_path"],
            base_branch=row["base_branch"],
            session_branch=row["session_branch"],
            worktree_path=row["worktree_path"],
            routing_mode=row["routing_mode"],
            preset=row["preset"],
            lead_agent_id=row["lead_agent_id"],
            yolo_mode=bool(row["yolo_mode"]) if "yolo_mode" in row.keys() else False,
            state=row["state"],
            preview_port=row["preview_port"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_agent(row: aiosqlite.Row) -> AgentRecord:
        return AgentRecord(
            id=row["id"],
            session_id=row["session_id"],
            provider=row["provider"],
            role=row["role"],
            model=row["model"],
            effort=row["effort"],
            worktree_mode=row["worktree_mode"],
            worktree_path=row["worktree_path"],
            branch_name=row["branch_name"],
            state=row["state"],
            native_thread_id=row["native_thread_id"],
            current_activity=row["current_activity"],
            tool_count=row["tool_count"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_event(row: aiosqlite.Row) -> EventRecord:
        return EventRecord(
            seq_id=row["seq_id"],
            session_id=row["session_id"],
            agent_id=row["agent_id"],
            kind=row["kind"],
            raw_payload=json.loads(row["raw_json"]) if row["raw_json"] else None,
            created_at=row["created_at"],
        )

    # -----------------------------------------------------------------------
    # Persistent Scheduled Wakeup Timers
    # -----------------------------------------------------------------------

    async def create_scheduled_event(self, record: ScheduledEventRecord) -> ScheduledEventRecord:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO scheduled_events (
                    id, session_id, target_agent_id, created_by, label, prompt,
                    run_at, cron_expr, repeat_interval_sec, max_runs, run_count, status,
                    last_fired_at, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    record.session_id,
                    record.target_agent_id,
                    record.created_by,
                    record.label,
                    record.prompt,
                    record.run_at,
                    record.cron_expr,
                    record.repeat_interval_sec,
                    record.max_runs,
                    record.run_count,
                    record.status,
                    record.last_fired_at,
                    record.last_error,
                    record.created_at,
                    record.updated_at,
                ),
            )
            await self.conn.commit()
        return record

    async def get_scheduled_event(self, schedule_id: str) -> ScheduledEventRecord | None:
        async with self.conn.execute(
            "SELECT * FROM scheduled_events WHERE id = ?", (schedule_id,)
        ) as cur:
            row = await cur.fetchone()
            return self._row_to_schedule(row) if row else None

    async def list_scheduled_events(
        self,
        session_id: str | None = None,
        *,
        only_pending: bool = False,
        limit: int = 100,
    ) -> list[ScheduledEventRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(session_id)
        if only_pending:
            clauses.append("status = 'PENDING'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM scheduled_events {where} "
            "ORDER BY CASE WHEN status = 'PENDING' THEN 0 ELSE 1 END, "
            "CASE WHEN status = 'PENDING' THEN run_at ELSE -updated_at END ASC LIMIT ?"
        )
        params.append(limit)
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
            return [self._row_to_schedule(r) for r in rows]

    async def get_next_schedule_run_at(self) -> float | None:
        async with self.conn.execute(
            "SELECT MIN(run_at) AS next_at FROM scheduled_events WHERE status = 'PENDING'"
        ) as cur:
            row = await cur.fetchone()
            if row and row["next_at"] is not None:
                return float(row["next_at"])
            return None

    async def cancel_scheduled_event(
        self, schedule_id: str, session_id: str | None = None
    ) -> ScheduledEventRecord | None:
        now = time.time()
        async with self._write_lock:
            if session_id is not None:
                cur = await self.conn.execute(
                    "UPDATE scheduled_events SET status = 'CANCELLED', updated_at = ? "
                    "WHERE id = ? AND session_id = ? AND status = 'PENDING'",
                    (now, schedule_id, session_id),
                )
            else:
                cur = await self.conn.execute(
                    "UPDATE scheduled_events SET status = 'CANCELLED', updated_at = ? "
                    "WHERE id = ? AND status = 'PENDING'",
                    (now, schedule_id),
                )
            await self.conn.commit()
            if cur.rowcount == 0:
                return None
        return await self.get_scheduled_event(schedule_id)

    async def cancel_pending_schedules(self, session_id: str) -> int:
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE scheduled_events SET status = 'CANCELLED', updated_at = ? "
                "WHERE session_id = ? AND status = 'PENDING'",
                (now, session_id),
            )
            await self.conn.commit()
            return cur.rowcount or 0

    async def _advance_schedule_row_locked(
        self, row: aiosqlite.Row, now: float
    ) -> ScheduledEventRecord:
        new_count = int(row["run_count"]) + 1
        cron_expr = row["cron_expr"] if "cron_expr" in row.keys() else None
        repeat_sec = row["repeat_interval_sec"]
        max_runs = row["max_runs"]
        if cron_expr and (max_runs is None or new_count < int(max_runs)):
            from backend.scheduler import next_cron_run

            next_run = next_cron_run(str(cron_expr), after_ts=max(now, float(row["run_at"])))
            new_status = "PENDING"
        elif repeat_sec is not None and int(repeat_sec) >= 1 and (max_runs is None or new_count < int(max_runs)):
            next_run = max(now + int(repeat_sec), float(row["run_at"]) + int(repeat_sec))
            new_status = "PENDING"
        else:
            next_run = float(row["run_at"])
            new_status = "FIRED"
        await self.conn.execute(
            "UPDATE scheduled_events SET run_count = ?, run_at = ?, status = ?, "
            "last_fired_at = ?, last_error = NULL, updated_at = ? WHERE id = ?",
            (new_count, next_run, new_status, now, now, row["id"]),
        )
        async with self.conn.execute(
            "SELECT * FROM scheduled_events WHERE id = ?", (row["id"],)
        ) as cur:
            updated = await cur.fetchone()
            assert updated is not None
            return self._row_to_schedule(updated)

    async def claim_due_scheduled_events(
        self, now: float | None = None
    ) -> list[tuple[ScheduledEventRecord, float]]:
        """Atomically claim due PENDING schedules before dispatch (returns (updated_record, scheduled_for))."""
        ts = time.time() if now is None else now
        claimed: list[tuple[ScheduledEventRecord, float]] = []
        async with self._write_lock:
            # Auto-cancel pending schedules belonging to inactive/archived/completed sessions
            await self.conn.execute(
                """
                UPDATE scheduled_events
                SET status = 'CANCELLED', updated_at = ?
                WHERE status = 'PENDING' AND session_id IN (
                    SELECT id FROM sessions WHERE state IN ('ARCHIVED', 'COMPLETED', 'FAILED')
                )
                """,
                (ts,),
            )
            async with self.conn.execute(
                """
                SELECT se.* FROM scheduled_events se
                JOIN sessions s ON s.id = se.session_id
                WHERE se.status = 'PENDING' AND se.run_at <= ?
                  AND s.state IN ('ACTIVE', 'IDLE', 'PROVISIONING')
                ORDER BY se.run_at ASC
                """,
                (ts,),
            ) as cur:
                rows = await cur.fetchall()
            for row in rows:
                scheduled_for = float(row["run_at"])
                updated = await self._advance_schedule_row_locked(row, ts)
                claimed.append((updated, scheduled_for))
            await self.conn.commit()
        return claimed

    async def claim_scheduled_event_now(
        self, schedule_id: str, session_id: str
    ) -> tuple[ScheduledEventRecord, float] | None:
        ts = time.time()
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT * FROM scheduled_events WHERE id = ? AND session_id = ? AND status = 'PENDING'",
                (schedule_id, session_id),
            ) as cur:
                row = await cur.fetchone()
                if not row:
                    return None
                scheduled_for = float(row["run_at"])
                updated = await self._advance_schedule_row_locked(row, ts)
                await self.conn.commit()
                return updated, scheduled_for

    async def mark_schedule_error(
        self, schedule_id: str, error_text: str, *, terminal: bool = False
    ) -> None:
        now = time.time()
        async with self._write_lock:
            if terminal:
                await self.conn.execute(
                    "UPDATE scheduled_events SET status = 'FAILED', last_error = ?, updated_at = ? WHERE id = ?",
                    (error_text[:500], now, schedule_id),
                )
            else:
                await self.conn.execute(
                    "UPDATE scheduled_events SET last_error = ?, updated_at = ? WHERE id = ?",
                    (error_text[:500], now, schedule_id),
                )
            await self.conn.commit()

    @staticmethod
    def _row_to_schedule(row: aiosqlite.Row) -> ScheduledEventRecord:
        return ScheduledEventRecord(
            id=row["id"],
            session_id=row["session_id"],
            target_agent_id=row["target_agent_id"],
            created_by=row["created_by"],
            label=row["label"],
            prompt=row["prompt"],
            run_at=float(row["run_at"]),
            cron_expr=row["cron_expr"] if "cron_expr" in row.keys() else None,
            repeat_interval_sec=row["repeat_interval_sec"],
            max_runs=row["max_runs"],
            run_count=int(row["run_count"]),
            status=row["status"],
            last_fired_at=float(row["last_fired_at"]) if row["last_fired_at"] is not None else None,
            last_error=row["last_error"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_gate(row: aiosqlite.Row) -> ApprovalGateRecord:
        return ApprovalGateRecord(
            id=row["id"],
            session_id=row["session_id"],
            agent_id=row["agent_id"],
            rpc_req_id=row["rpc_req_id"],
            kind=row["kind"],
            target=json.loads(row["target_json"]),
            risk_level=row["risk_level"],
            risk_note=row["risk_note"],
            status=row["status"],
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
        )

    async def upsert_media_asset(self, rec: MediaAssetRecord) -> MediaAssetRecord:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO media_assets (
                    id, session_id, direction, bucket, origin, agent_id, filename,
                    mime_type, kind, size_bytes, sha256, local_path, caption,
                    meta_json, has_thumb, has_poster, has_web_video, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    mime_type=excluded.mime_type,
                    kind=excluded.kind,
                    size_bytes=excluded.size_bytes,
                    sha256=excluded.sha256,
                    local_path=excluded.local_path,
                    caption=excluded.caption,
                    meta_json=excluded.meta_json,
                    has_thumb=excluded.has_thumb,
                    has_poster=excluded.has_poster,
                    has_web_video=excluded.has_web_video
                """,
                (
                    rec.id,
                    rec.session_id,
                    rec.direction,
                    rec.bucket,
                    rec.origin,
                    rec.agent_id,
                    rec.filename,
                    rec.mime_type,
                    rec.kind,
                    int(rec.size_bytes),
                    rec.sha256,
                    rec.local_path,
                    rec.caption,
                    json.dumps(rec.meta or {}),
                    1 if rec.has_thumb else 0,
                    1 if rec.has_poster else 0,
                    1 if rec.has_web_video else 0,
                    float(rec.created_at),
                ),
            )
            await self.conn.commit()
        return rec

    async def get_media_asset(self, media_id: str) -> MediaAssetRecord | None:
        async with self.conn.execute(
            "SELECT * FROM media_assets WHERE id = ?", (media_id,)
        ) as cur:
            row = await cur.fetchone()
            return self._row_to_media(row) if row else None

    async def list_media_assets(self, session_id: str) -> list[MediaAssetRecord]:
        async with self.conn.execute(
            "SELECT * FROM media_assets WHERE session_id = ? ORDER BY created_at ASC, id ASC",
            (session_id,),
        ) as cur:
            rows = await cur.fetchall()
            return [self._row_to_media(r) for r in rows]

    @staticmethod
    def _row_to_media(row: aiosqlite.Row) -> MediaAssetRecord:
        try:
            meta = json.loads(row["meta_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
        except Exception:
            meta = {}
        return MediaAssetRecord(
            id=row["id"],
            session_id=row["session_id"],
            direction=row["direction"],
            bucket=row["bucket"],
            origin=row["origin"],
            agent_id=row["agent_id"],
            filename=row["filename"],
            mime_type=row["mime_type"],
            kind=row["kind"],
            size_bytes=int(row["size_bytes"] or 0),
            sha256=row["sha256"] or "",
            local_path=row["local_path"] or "",
            caption=row["caption"] or "",
            meta=meta,
            has_thumb=bool(row["has_thumb"]),
            has_poster=bool(row["has_poster"]),
            has_web_video=bool(row["has_web_video"]),
            created_at=float(row["created_at"]),
        )


def _globs_overlap(a: str, b: str) -> bool:
    """Conservative overlap test between two repository path globs."""
    norm_a = a.strip("/").rstrip("*")
    norm_b = b.strip("/").rstrip("*")
    if not norm_a or not norm_b:
        return True
    return norm_a == norm_b or norm_a.startswith(norm_b) or norm_b.startswith(norm_a)
