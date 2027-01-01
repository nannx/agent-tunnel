"""Gateway SQLite WAL mirror store: meta, sessions, events, viz cache, outbox, client fan-out."""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import shutil
import time
from pathlib import Path
from typing import Any

import aiosqlite

from gateway.config import GatewayConfig

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=5000;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS mirror_meta (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mirror_sessions (
    id TEXT PRIMARY KEY,
    data_json TEXT NOT NULL,
    provisional INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS mirror_events (
    seq_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    agent_id TEXT,
    kind TEXT NOT NULL,
    a2ui_json TEXT,
    raw_json TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mirror_events_session_seq ON mirror_events(session_id, seq_id);

CREATE TABLE IF NOT EXISTS mirror_viz_meta (
    session_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    meta_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, version)
);

CREATE TABLE IF NOT EXISTS outbox_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT UNIQUE NOT NULL,
    session_id TEXT,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    query_string TEXT NOT NULL DEFAULT '',
    body_json TEXT,
    staged_meta_json TEXT,
    status TEXT NOT NULL DEFAULT 'QUEUED',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    response_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbox_status_id ON outbox_commands(status, id);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value)


def _loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return default


class GatewayStore:
    def __init__(
        self,
        config: GatewayConfig | None = None,
        *,
        db_path: Path | str | None = None,
        viz_cache_dir: Path | str | None = None,
    ) -> None:
        if config is not None:
            self.db_path = Path(config.db_path)
            self.viz_cache_dir = Path(config.viz_cache_dir)
        else:
            self.db_path = Path(db_path) if db_path else Path.home() / ".local" / "state" / "agent-tunnel-gateway" / "gateway.db"
            self.viz_cache_dir = Path(viz_cache_dir) if viz_cache_dir else self.db_path.parent / "viz_cache"
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._event_cond = asyncio.Condition()
        self._latest_seq: int = 0
        self._client_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._cached_pending_count: int = 0
        self._max_mirror_events: int = 20_000
        self._events_since_prune: int = 0

    async def open(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.viz_cache_dir.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA_SQL)
        await self._conn.commit()
        async with self._conn.execute("SELECT COALESCE(MAX(seq_id), 0) AS m FROM mirror_events") as cur:
            row = await cur.fetchone()
            self._latest_seq = int(row["m"]) if row else 0
        await self.reset_stuck_sending_commands()
        self._cached_pending_count = await self.count_pending_commands()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("GatewayStore is not open")
        return self._conn

    @property
    def latest_seq(self) -> int:
        return self._latest_seq

    # ------------------------------------------------------------------
    # Meta
    # ------------------------------------------------------------------

    async def get_meta(self, key: str, default: Any = None) -> Any:
        async with self.conn.execute("SELECT value_json FROM mirror_meta WHERE key = ?", (key,)) as cur:
            row = await cur.fetchone()
            return _loads(row["value_json"], default) if row else default

    async def set_meta(self, key: str, value: Any) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "INSERT INTO mirror_meta (key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                (key, _dumps(value), time.time()),
            )
            await self.conn.commit()

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    @staticmethod
    def _session_id_of(data: dict[str, Any]) -> str | None:
        if not isinstance(data, dict):
            return None
        return data.get("id") or (data.get("session") or {}).get("id") if isinstance(data.get("session"), dict) else data.get("id")

    @staticmethod
    def _session_updated_at_of(data: dict[str, Any], fallback: float) -> float:
        if not isinstance(data, dict):
            return fallback
        raw = data.get("updated_at")
        if raw is None and isinstance(data.get("session"), dict):
            raw = data["session"].get("updated_at")
        if raw is None:
            raw = data.get("created_at")
        if raw is None and isinstance(data.get("session"), dict):
            raw = data["session"].get("created_at")
        try:
            if raw is not None:
                return float(raw)
        except (TypeError, ValueError):
            pass
        return fallback

    async def upsert_sessions_from_fleet(self, sessions: list[dict]) -> None:
        base_ts = time.time()
        async with self._write_lock:
            await self.conn.execute("DELETE FROM mirror_sessions WHERE provisional = 0")
            for idx, data in enumerate(sessions):
                sid = self._session_id_of(data)
                if not sid:
                    continue
                updated_at = self._session_updated_at_of(data, base_ts - idx * 1e-6)
                await self.conn.execute(
                    "INSERT OR REPLACE INTO mirror_sessions (id, data_json, provisional, updated_at) VALUES (?, ?, 0, ?)",
                    (str(sid), _dumps(data), updated_at),
                )
            await self.conn.commit()

    async def upsert_provisional_session(self, session_dict: dict) -> None:
        sid = self._session_id_of(session_dict)
        if not sid:
            return
        updated_at = self._session_updated_at_of(session_dict, time.time())
        async with self._write_lock:
            await self.conn.execute(
                "INSERT OR REPLACE INTO mirror_sessions (id, data_json, provisional, updated_at) VALUES (?, ?, 1, ?)",
                (str(sid), _dumps(session_dict), updated_at),
            )
            await self.conn.commit()

    async def clear_provisional_session(self, session_id: str) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE mirror_sessions SET provisional = 0 WHERE id = ?",
                (session_id,),
            )
            await self.conn.commit()

    async def delete_mirror_session(self, session_id: str) -> None:
        async with self._write_lock:
            await self.conn.execute("DELETE FROM mirror_sessions WHERE id = ?", (session_id,))
            await self.conn.commit()

    @property
    def pending_command_count(self) -> int:
        return self._cached_pending_count

    async def prune_session_artifacts(self, session_id: str) -> None:
        """Cleanly remove mirrored session metadata, events, viz meta, and cached viz files."""
        async with self._write_lock:
            await self.conn.execute("DELETE FROM mirror_sessions WHERE id = ?", (session_id,))
            await self.conn.execute("DELETE FROM mirror_events WHERE session_id = ?", (session_id,))
            await self.conn.execute("DELETE FROM mirror_viz_meta WHERE session_id = ?", (session_id,))
            await self.conn.commit()
        safe_dir = (self.viz_cache_dir / Path(session_id).name).resolve()
        if safe_dir.is_relative_to(self.viz_cache_dir.resolve()) and safe_dir.is_dir():
            await asyncio.to_thread(shutil.rmtree, safe_dir, True)

    async def list_mirror_sessions(self) -> list[dict]:
        async with self.conn.execute("SELECT data_json FROM mirror_sessions ORDER BY updated_at DESC") as cur:
            return [_loads(r["data_json"], {}) for r in await cur.fetchall()]

    async def get_mirror_session(self, session_id: str) -> dict | None:
        async with self.conn.execute("SELECT data_json FROM mirror_sessions WHERE id = ?", (session_id,)) as cur:
            row = await cur.fetchone()
            return _loads(row["data_json"], None) if row else None

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    async def upsert_event(self, ev: dict) -> int:
        seq_id = int(ev.get("seq_id") or 0)
        raw = ev.get("raw_payload", ev.get("raw_json"))
        async with self._write_lock:
            if seq_id:
                await self.conn.execute(
                    "INSERT OR REPLACE INTO mirror_events (seq_id, session_id, agent_id, kind, raw_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                    (seq_id, str(ev.get("session_id") or ""), ev.get("agent_id"), str(ev.get("kind") or "raw_event"),
                     _dumps(raw) if raw is not None else None,
                     float(ev.get("created_at") or time.time())),
                )
            else:
                cur = await self.conn.execute(
                    "INSERT INTO mirror_events (session_id, agent_id, kind, raw_json, created_at) VALUES (?, ?, ?, ?, ?)",
                    (str(ev.get("session_id") or ""), ev.get("agent_id"), str(ev.get("kind") or "raw_event"),
                     _dumps(raw) if raw is not None else None,
                     float(ev.get("created_at") or time.time())),
                )
                seq_id = int(cur.lastrowid)
            await self.conn.commit()
            self._latest_seq = max(self._latest_seq, seq_id)
            self._events_since_prune += 1
            if self._events_since_prune >= 500:
                self._events_since_prune = 0
                await self.conn.execute(
                    "DELETE FROM mirror_events WHERE seq_id NOT IN "
                    "(SELECT seq_id FROM mirror_events ORDER BY seq_id DESC LIMIT ?)",
                    (self._max_mirror_events,),
                )
                await self.conn.commit()
        async with self._event_cond:
            self._event_cond.notify_all()
        return seq_id

    @staticmethod
    def _row_to_event(r: aiosqlite.Row) -> dict[str, Any]:
        return {
            "seq_id": int(r["seq_id"]),
            "session_id": r["session_id"],
            "agent_id": r["agent_id"],
            "kind": r["kind"],
            "raw_payload": _loads(r["raw_json"], None),
            "created_at": float(r["created_at"]),
        }

    async def get_events_since(self, since: int, *, session_id: str | None = None, limit: int = 200) -> list[dict]:
        clauses, params = ["seq_id > ?"], [since]
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        params.append(limit)
        async with self.conn.execute(
            f"SELECT * FROM mirror_events WHERE {' AND '.join(clauses)} ORDER BY seq_id ASC LIMIT ?", params
        ) as cur:
            return [self._row_to_event(r) for r in await cur.fetchall()]

    async def get_recent_chat_entries(self, session_id: str, limit: int = 500) -> list[dict]:
        async with self.conn.execute(
            "SELECT * FROM mirror_events WHERE session_id = ? AND kind IN ('chat_entry', 'board_event') ORDER BY seq_id DESC LIMIT ?",
            (session_id, limit),
        ) as cur:
            return [self._row_to_event(r) for r in reversed(await cur.fetchall())]

    async def get_raw_events_range(self, session_id: str, from_seq: int = 0, to_seq: int | None = None, *, limit: int = 1000) -> list[dict]:
        clauses, params = ["session_id = ?", "seq_id >= ?"], [session_id, from_seq]
        if to_seq is not None:
            clauses.append("seq_id <= ?")
            params.append(to_seq)
        params.append(limit)
        async with self.conn.execute(
            f"SELECT * FROM mirror_events WHERE {' AND '.join(clauses)} ORDER BY seq_id ASC LIMIT ?", params
        ) as cur:
            return [self._row_to_event(r) for r in await cur.fetchall()]

    async def reset_events(self) -> None:
        async with self._write_lock:
            await self.conn.execute("DELETE FROM mirror_events")
            await self.conn.commit()
            self._latest_seq = 0
        async with self._event_cond:
            self._event_cond.notify_all()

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

    # ------------------------------------------------------------------
    # Visualize cache
    # ------------------------------------------------------------------

    async def save_viz_versions(self, session_id: str, versions: list[dict]) -> None:
        async with self._write_lock:
            for idx, v in enumerate(versions):
                try:
                    version = int(v.get("version", idx + 1))
                except (TypeError, ValueError):
                    version = idx + 1
                await self.conn.execute(
                    "INSERT OR REPLACE INTO mirror_viz_meta (session_id, version, meta_json, created_at) VALUES (?, ?, ?, ?)",
                    (session_id, version, _dumps(v), time.time()),
                )
            await self.conn.commit()

    async def list_viz_versions(self, session_id: str) -> list[dict]:
        async with self.conn.execute(
            "SELECT meta_json FROM mirror_viz_meta WHERE session_id = ? ORDER BY version DESC", (session_id,)
        ) as cur:
            return [_loads(r["meta_json"], {}) for r in await cur.fetchall()]

    def _safe_viz_path(self, session_id: str, version: int, rel_path: str) -> Path:
        if not session_id or "\x00" in session_id or "\x00" in rel_path:
            raise ValueError("invalid viz path")
        parts = rel_path.replace("\\", "/").split("/")
        if any(p in ("", ".", "..") for p in parts) or rel_path.startswith("/") or rel_path.startswith("\\"):
            raise ValueError(f"invalid viz rel_path: {rel_path!r}")
        base = (self.viz_cache_dir / Path(session_id).name / str(int(version))).resolve()
        target = (base / "/".join(parts)).resolve()
        if not target.is_relative_to(base) or not base.is_relative_to(self.viz_cache_dir.resolve()):
            raise ValueError(f"viz path escapes cache: {rel_path!r}")
        return target

    async def save_viz_asset(self, session_id: str, version: int, rel_path: str, content: bytes) -> None:
        target = self._safe_viz_path(session_id, version, rel_path)

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        await asyncio.to_thread(_write)

    async def read_viz_asset(self, session_id: str, rel_path: str, version: int | None = None) -> tuple[bytes, str] | None:
        try:
            if version is None:
                versions = await self.list_viz_versions(session_id)
                if versions:
                    version = max(int(v.get("version", 1)) for v in versions)
                else:
                    base = self.viz_cache_dir / Path(session_id).name
                    if not base.is_dir():
                        return None
                    dirs = [d for d in base.iterdir() if d.is_dir() and d.name.isdigit()]
                    version = max((int(d.name) for d in dirs), default=1)
            target = self._safe_viz_path(session_id, version, rel_path)
        except (ValueError, OSError):
            return None
        if not target.is_file():
            return None
        mime = mimetypes.guess_type(rel_path)[0] or "application/octet-stream"
        data = await asyncio.to_thread(target.read_bytes)
        return data, mime

    # ------------------------------------------------------------------
    # Outbox
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_command(r: aiosqlite.Row) -> dict[str, Any]:
        return {
            "id": int(r["id"]),
            "idempotency_key": r["idempotency_key"],
            "session_id": r["session_id"],
            "method": r["method"],
            "path": r["path"],
            "query_string": r["query_string"],
            "body": _loads(r["body_json"], None),
            "body_json": r["body_json"],
            "staged_meta": _loads(r["staged_meta_json"], None),
            "status": r["status"],
            "attempts": int(r["attempts"]),
            "last_error": r["last_error"],
            "response": _loads(r["response_json"], None),
            "response_json": r["response_json"],
            "created_at": float(r["created_at"]),
            "updated_at": float(r["updated_at"]),
        }

    async def enqueue_command_with_status(
        self,
        idempotency_key: str,
        method: str,
        path: str,
        *,
        query_string: str = "",
        body: Any = None,
        session_id: str | None = None,
        staged_meta: Any = None,
    ) -> tuple[dict, bool]:
        """Insert a command or return the existing idempotent match as `(command, is_new)`."""
        now = time.time()
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT * FROM outbox_commands WHERE idempotency_key = ?", (idempotency_key,)
            ) as cur:
                existing = await cur.fetchone()
            if existing is not None:
                return self._row_to_command(existing), False
            cur = await self.conn.execute(
                "INSERT INTO outbox_commands (idempotency_key, session_id, method, path, query_string, body_json, staged_meta_json, status, attempts, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'QUEUED', 0, ?, ?)",
                (idempotency_key, session_id, method.upper(), path, query_string or "",
                 _dumps(body) if body is not None else None, _dumps(staged_meta) if staged_meta is not None else None, now, now),
            )
            await self.conn.commit()
            cmd_id = int(cur.lastrowid)
            self._cached_pending_count += 1
        return await self.get_command(cmd_id), True

    async def enqueue_command(self, idempotency_key: str, method: str, path: str, *, query_string: str = "", body: Any = None, session_id: str | None = None, staged_meta: Any = None) -> dict:
        cmd, _created = await self.enqueue_command_with_status(
            idempotency_key, method, path, query_string=query_string, body=body, session_id=session_id, staged_meta=staged_meta
        )
        return cmd

    async def get_command(self, cmd_id: int) -> dict:
        async with self.conn.execute("SELECT * FROM outbox_commands WHERE id = ?", (cmd_id,)) as cur:
            row = await cur.fetchone()
            return self._row_to_command(row)

    async def list_pending_commands(self, session_id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM outbox_commands WHERE status IN ('QUEUED', 'SENDING')"
        params: list[Any] = []
        if session_id:
            sql += " AND session_id = ?"
            params.append(session_id)
        sql += " ORDER BY id ASC"
        async with self.conn.execute(sql, params) as cur:
            return [self._row_to_command(r) for r in await cur.fetchall()]

    async def claim_next_queued_command(self) -> dict | None:
        async with self._write_lock:
            async with self.conn.execute(
                "SELECT * FROM outbox_commands WHERE status = 'QUEUED' ORDER BY id ASC LIMIT 1"
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return None
            await self.conn.execute(
                "UPDATE outbox_commands SET status = 'SENDING', attempts = attempts + 1, updated_at = ? WHERE id = ? AND status = 'QUEUED'",
                (time.time(), int(row["id"])),
            )
            await self.conn.commit()
            cmd_id = int(row["id"])
        return await self.get_command(cmd_id)

    async def mark_command_delivered(self, cmd_id: int, response_obj: Any = None) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE outbox_commands SET status = 'DELIVERED', response_json = ?, updated_at = ? WHERE id = ?",
                (_dumps(response_obj) if response_obj is not None else None, time.time(), cmd_id),
            )
            await self.conn.commit()
            self._cached_pending_count = max(0, self._cached_pending_count - 1)

    async def mark_command_failed(self, cmd_id: int, error: str) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE outbox_commands SET status = 'FAILED', last_error = ?, updated_at = ? WHERE id = ?",
                (str(error), time.time(), cmd_id),
            )
            await self.conn.commit()
            self._cached_pending_count = max(0, self._cached_pending_count - 1)

    async def requeue_command(self, cmd_id: int, error: str | None = None) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE outbox_commands SET status = 'QUEUED', last_error = ?, updated_at = ? WHERE id = ?",
                (str(error) if error else None, time.time(), cmd_id),
            )
            await self.conn.commit()

    async def reset_stuck_sending_commands(self) -> None:
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE outbox_commands SET status = 'QUEUED', updated_at = ? WHERE status = 'SENDING'", (time.time(),)
            )
            await self.conn.commit()

    async def cancel_pending_commands_for_session(self, session_id: str) -> int:
        """Cancel unsent QUEUED commands belonging to a session (e.g. deleting a provisional session offline)."""
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE outbox_commands SET status = 'CANCELLED', last_error = 'cancelled_offline', updated_at = ? "
                "WHERE session_id = ? AND status = 'QUEUED'",
                (time.time(), session_id),
            )
            await self.conn.commit()
            cancelled = int(cur.rowcount or 0)
            if cancelled:
                self._cached_pending_count = max(0, self._cached_pending_count - cancelled)
            return cancelled

    async def count_pending_commands(self) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) AS c FROM outbox_commands WHERE status IN ('QUEUED', 'SENDING')"
        ) as cur:
            row = await cur.fetchone()
            self._cached_pending_count = int(row["c"]) if row else 0
            return self._cached_pending_count

    # ------------------------------------------------------------------
    # Live client fan-out
    # ------------------------------------------------------------------

    def subscribe_client(self) -> asyncio.Queue[dict]:
        q: asyncio.Queue[dict] = asyncio.Queue(maxsize=256)
        self._client_subscribers.add(q)
        return q

    def unsubscribe_client(self, q: asyncio.Queue[dict]) -> None:
        self._client_subscribers.discard(q)

    def broadcast(self, frame: dict) -> None:
        for q in list(self._client_subscribers):
            try:
                q.put_nowait(frame)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(frame)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass
