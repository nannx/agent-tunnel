use std::fs;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use rusqlite::{params, Connection, OptionalExtension, Row};
use serde_json::{json, Value};
use tokio::sync::{broadcast, mpsc, oneshot};

use crate::config::GatewayConfig;

const SCHEMA_SQL: &str = r#"
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA busy_timeout=5000;
PRAGMA foreign_keys=ON;
PRAGMA cache_size=-4000;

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
"#;

const MAX_MIRROR_EVENTS: i64 = 20_000;

pub fn now_unix_f64() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn parse_json_opt(text: Option<String>) -> Value {
    match text {
        Some(s) if !s.is_empty() => serde_json::from_str(&s).unwrap_or(Value::Null),
        _ => Value::Null,
    }
}

fn session_id_of(data: &Value) -> Option<String> {
    let obj = data.as_object()?;
    if let Some(id) = obj.get("id").and_then(|v| v.as_str()).filter(|s| !s.is_empty()) {
        return Some(id.to_string());
    }
    obj.get("session")
        .and_then(|s| s.as_object())
        .and_then(|s| s.get("id"))
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
}

fn session_updated_at_of(data: &Value, fallback: f64) -> f64 {
    let Some(obj) = data.as_object() else {
        return fallback;
    };
    let candidates = [
        obj.get("updated_at"),
        obj.get("session").and_then(|s| s.get("updated_at")),
        obj.get("created_at"),
        obj.get("session").and_then(|s| s.get("created_at")),
    ];
    for cand in candidates.into_iter().flatten() {
        if let Some(f) = cand.as_f64() {
            if f.is_finite() {
                return f;
            }
        } else if let Some(s) = cand.as_str() {
            if let Ok(f) = s.parse::<f64>() {
                if f.is_finite() {
                    return f;
                }
            }
        }
    }
    fallback
}

/// Strictly validate a single path segment (rejects `/`, `\`, `\0`, `.`, `..`, or multi-component paths).
pub fn sanitize_single_segment(raw: &str) -> Result<String, String> {
    if raw.is_empty()
        || raw.contains('\0')
        || raw.contains('/')
        || raw.contains('\\')
        || raw == "."
        || raw == ".."
    {
        return Err("invalid segment".to_string());
    }
    let mut comps = Path::new(raw).components();
    match (comps.next(), comps.next()) {
        (Some(Component::Normal(_)), None) => Ok(raw.to_string()),
        _ => Err("invalid segment".to_string()),
    }
}

fn row_to_event(row: &Row<'_>) -> rusqlite::Result<Value> {
    let seq_id: i64 = row.get("seq_id")?;
    let session_id: String = row.get("session_id")?;
    let agent_id: Option<String> = row.get("agent_id")?;
    let kind: String = row.get("kind")?;
    let raw_json: Option<String> = row.get("raw_json")?;
    let created_at: f64 = row.get("created_at")?;
    Ok(json!({
        "seq_id": seq_id,
        "session_id": session_id,
        "agent_id": agent_id,
        "kind": kind,
        "raw_payload": parse_json_opt(raw_json),
        "created_at": created_at,
    }))
}

fn row_to_command(row: &Row<'_>) -> rusqlite::Result<Value> {
    let id: i64 = row.get("id")?;
    let idempotency_key: String = row.get("idempotency_key")?;
    let session_id: Option<String> = row.get("session_id")?;
    let method: String = row.get("method")?;
    let path: String = row.get("path")?;
    let query_string: String = row.get("query_string")?;
    let body_json: Option<String> = row.get("body_json")?;
    let staged_meta_json: Option<String> = row.get("staged_meta_json")?;
    let status: String = row.get("status")?;
    let attempts: i64 = row.get("attempts")?;
    let last_error: Option<String> = row.get("last_error")?;
    let response_json: Option<String> = row.get("response_json")?;
    let created_at: f64 = row.get("created_at")?;
    let updated_at: f64 = row.get("updated_at")?;

    let body = parse_json_opt(body_json.clone());
    let staged_meta = parse_json_opt(staged_meta_json);
    let response = parse_json_opt(response_json.clone());

    Ok(json!({
        "id": id,
        "idempotency_key": idempotency_key,
        "session_id": session_id,
        "method": method,
        "path": path,
        "query_string": query_string,
        "body": body,
        "body_json": body_json,
        "staged_meta": staged_meta,
        "status": status,
        "attempts": attempts,
        "last_error": last_error,
        "response": response,
        "response_json": response_json,
        "created_at": created_at,
        "updated_at": updated_at,
    }))
}

type DbJob = Box<dyn FnOnce(&mut Connection, &mut DbActorState) + Send + 'static>;

struct DbActorState {
    latest_seq: Arc<AtomicI64>,
    cached_pending_count: Arc<AtomicI64>,
    events_since_prune: usize,
}

pub struct GatewayStore {
    pub db_path: PathBuf,
    pub viz_cache_dir: PathBuf,
    db_tx: mpsc::Sender<DbJob>,
    latest_seq: Arc<AtomicI64>,
    cached_pending_count: Arc<AtomicI64>,
    broadcaster: broadcast::Sender<Value>,
}

impl GatewayStore {
    pub fn open(config: &GatewayConfig) -> Result<Arc<Self>, String> {
        let db_path = config.db_path();
        let viz_cache_dir = config.viz_cache_dir();
        if let Some(parent) = db_path.parent() {
            fs::create_dir_all(parent).map_err(|e| format!("create state dir failed: {e}"))?;
        }
        fs::create_dir_all(&viz_cache_dir)
            .map_err(|e| format!("create viz_cache dir failed: {e}"))?;

        let mut conn =
            Connection::open(&db_path).map_err(|e| format!("open sqlite failed: {e}"))?;
        conn.execute_batch(SCHEMA_SQL)
            .map_err(|e| format!("init schema failed: {e}"))?;

        let latest_seq_init: i64 = conn
            .query_row(
                "SELECT COALESCE(MAX(seq_id), 0) FROM mirror_events",
                [],
                |r| r.get(0),
            )
            .unwrap_or(0);

        let now = now_unix_f64();
        let _ = conn.execute(
            "UPDATE outbox_commands SET status = 'QUEUED', updated_at = ?1 WHERE status = 'SENDING'",
            params![now],
        );

        let pending_init: i64 = conn
            .query_row(
                "SELECT COUNT(*) FROM outbox_commands WHERE status IN ('QUEUED', 'SENDING')",
                [],
                |r| r.get(0),
            )
            .unwrap_or(0);

        let latest_seq = Arc::new(AtomicI64::new(latest_seq_init));
        let cached_pending_count = Arc::new(AtomicI64::new(pending_init));
        let (db_tx, mut db_rx) = mpsc::channel::<DbJob>(512);

        let mut actor_state = DbActorState {
            latest_seq: Arc::clone(&latest_seq),
            cached_pending_count: Arc::clone(&cached_pending_count),
            events_since_prune: 0,
        };

        std::thread::Builder::new()
            .name("gateway-sqlite".to_string())
            .spawn(move || {
                while let Some(job) = db_rx.blocking_recv() {
                    job(&mut conn, &mut actor_state);
                }
            })
            .map_err(|e| format!("spawn sqlite actor thread failed: {e}"))?;

        let (broadcaster, _) = broadcast::channel(256);

        Ok(Arc::new(Self {
            db_path,
            viz_cache_dir,
            db_tx,
            latest_seq,
            cached_pending_count,
            broadcaster,
        }))
    }

    async fn run_db<T, F>(&self, f: F) -> Result<T, String>
    where
        T: Send + 'static,
        F: FnOnce(&mut Connection, &mut DbActorState) -> T + Send + 'static,
    {
        let (tx, rx) = oneshot::channel();
        let job: DbJob = Box::new(move |conn, st| {
            let res = f(conn, st);
            let _ = tx.send(res);
        });
        self.db_tx
            .send(job)
            .await
            .map_err(|_| "sqlite actor stopped".to_string())?;
        rx.await.map_err(|_| "sqlite actor dropped reply".to_string())
    }

    pub fn latest_seq(&self) -> i64 {
        self.latest_seq.load(Ordering::Acquire)
    }

    pub fn pending_command_count(&self) -> i64 {
        self.cached_pending_count.load(Ordering::Acquire)
    }

    pub fn subscribe_client(&self) -> broadcast::Receiver<Value> {
        self.broadcaster.subscribe()
    }

    pub fn broadcast(&self, frame: Value) {
        let _ = self.broadcaster.send(frame);
    }

    // ------------------------------------------------------------------
    // Meta
    // ------------------------------------------------------------------

    pub async fn get_meta(&self, key: &str) -> Option<Value> {
        let key_owned = key.to_string();
        self.run_db(move |conn, _| {
            let raw: Option<String> = conn
                .prepare_cached("SELECT value_json FROM mirror_meta WHERE key = ?1")
                .ok()
                .and_then(|mut stmt| {
                    stmt.query_row(params![key_owned], |r| r.get(0))
                        .optional()
                        .ok()
                        .flatten()
                });
            raw.and_then(|s| serde_json::from_str(&s).ok())
        })
        .await
        .ok()
        .flatten()
    }

    pub async fn set_meta(&self, key: &str, value: &Value) -> Result<(), String> {
        let key_owned = key.to_string();
        let text = serde_json::to_string(value).map_err(|e| e.to_string())?;
        self.run_db(move |conn, _| {
            let mut stmt = conn
                .prepare_cached(
                    "INSERT INTO mirror_meta (key, value_json, updated_at) VALUES (?1, ?2, ?3) \
                     ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at",
                )
                .map_err(|e| e.to_string())?;
            stmt.execute(params![key_owned, text, now_unix_f64()])
                .map_err(|e| e.to_string())?;
            Ok(())
        })
        .await?
    }

    // ------------------------------------------------------------------
    // Sessions
    // ------------------------------------------------------------------

    pub async fn upsert_sessions_from_fleet(&self, sessions: &[Value]) -> Result<(), String> {
        let sessions_owned = sessions.to_vec();
        self.run_db(move |conn, _| {
            let base_ts = now_unix_f64();
            let tx = conn.transaction().map_err(|e| e.to_string())?;
            tx.execute("DELETE FROM mirror_sessions WHERE provisional = 0", [])
                .map_err(|e| e.to_string())?;
            {
                let mut stmt = tx
                    .prepare(
                        "INSERT OR REPLACE INTO mirror_sessions (id, data_json, provisional, updated_at) VALUES (?1, ?2, 0, ?3)",
                    )
                    .map_err(|e| e.to_string())?;
                for (idx, data) in sessions_owned.iter().enumerate() {
                    let Some(sid) = session_id_of(data) else {
                        continue;
                    };
                    let updated_at = session_updated_at_of(data, base_ts - (idx as f64) * 1e-6);
                    let json_str = serde_json::to_string(data).map_err(|e| e.to_string())?;
                    stmt.execute(params![sid, json_str, updated_at])
                        .map_err(|e| e.to_string())?;
                }
            }
            tx.commit().map_err(|e| e.to_string())?;
            Ok(())
        })
        .await?
    }

    pub async fn upsert_provisional_session(&self, session_val: &Value) -> Result<(), String> {
        let Some(sid) = session_id_of(session_val) else {
            return Ok(());
        };
        let updated_at = session_updated_at_of(session_val, now_unix_f64());
        let json_str = serde_json::to_string(session_val).map_err(|e| e.to_string())?;
        self.run_db(move |conn, _| {
            let mut stmt = conn
                .prepare_cached(
                    "INSERT OR REPLACE INTO mirror_sessions (id, data_json, provisional, updated_at) VALUES (?1, ?2, 1, ?3)",
                )
                .map_err(|e| e.to_string())?;
            stmt.execute(params![sid, json_str, updated_at])
                .map_err(|e| e.to_string())?;
            Ok(())
        })
        .await?
    }

    pub async fn clear_provisional_session(&self, session_id: &str) -> Result<(), String> {
        let sid = session_id.to_string();
        self.run_db(move |conn, _| {
            let mut stmt = conn
                .prepare_cached("UPDATE mirror_sessions SET provisional = 0 WHERE id = ?1")
                .map_err(|e| e.to_string())?;
            stmt.execute(params![sid]).map_err(|e| e.to_string())?;
            Ok(())
        })
        .await?
    }

    pub async fn prune_session_artifacts(&self, session_id: &str) -> Result<(), String> {
        let sid = session_id.to_string();
        self.run_db(move |conn, _| {
            let tx = conn.transaction().map_err(|e| e.to_string())?;
            tx.execute("DELETE FROM mirror_sessions WHERE id = ?1", params![sid])
                .map_err(|e| e.to_string())?;
            tx.execute("DELETE FROM mirror_events WHERE session_id = ?1", params![sid])
                .map_err(|e| e.to_string())?;
            tx.execute("DELETE FROM mirror_viz_meta WHERE session_id = ?1", params![sid])
                .map_err(|e| e.to_string())?;
            tx.commit().map_err(|e| e.to_string())?;
            Ok::<(), String>(())
        })
        .await??;

        if let Ok(seg) = sanitize_single_segment(session_id) {
            if let Ok(base_canon) = tokio::fs::canonicalize(&self.viz_cache_dir).await {
                let candidate = base_canon.join(seg);
                if let Ok(cand_canon) = tokio::fs::canonicalize(&candidate).await {
                    if cand_canon.starts_with(&base_canon) && cand_canon != base_canon {
                        let _ = tokio::fs::remove_dir_all(cand_canon).await;
                    }
                }
            }
        }
        Ok(())
    }

    pub async fn list_mirror_sessions(&self) -> Vec<Value> {
        self.run_db(move |conn, _| {
            let Ok(mut stmt) =
                conn.prepare_cached("SELECT data_json FROM mirror_sessions ORDER BY updated_at DESC")
            else {
                return Vec::new();
            };
            let Ok(rows) = stmt.query_map([], |r| r.get::<_, String>(0)) else {
                return Vec::new();
            };
            rows.flatten()
                .filter_map(|s| serde_json::from_str::<Value>(&s).ok())
                .collect()
        })
        .await
        .unwrap_or_default()
    }

    pub async fn get_mirror_session(&self, session_id: &str) -> Option<Value> {
        let sid = session_id.to_string();
        self.run_db(move |conn, _| {
            let raw: Option<String> = conn
                .prepare_cached("SELECT data_json FROM mirror_sessions WHERE id = ?1")
                .ok()
                .and_then(|mut stmt| {
                    stmt.query_row(params![sid], |r| r.get(0))
                        .optional()
                        .ok()
                        .flatten()
                });
            raw.and_then(|s| serde_json::from_str(&s).ok())
        })
        .await
        .ok()
        .flatten()
    }

    // ------------------------------------------------------------------
    // Events
    // ------------------------------------------------------------------

    pub async fn upsert_event(&self, ev: &Value) -> Result<i64, String> {
        let seq_id_in = ev.get("seq_id").and_then(|v| v.as_i64()).unwrap_or(0);
        let session_id = ev
            .get("session_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let agent_id = ev
            .get("agent_id")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
        let kind = ev
            .get("kind")
            .and_then(|v| v.as_str())
            .unwrap_or("raw_event")
            .to_string();
        let raw_val = ev.get("raw_payload").or_else(|| ev.get("raw_json"));
        let raw_str = match raw_val {
            Some(v) if !v.is_null() => Some(serde_json::to_string(v).map_err(|e| e.to_string())?),
            _ => None,
        };
        let created_at = ev
            .get("created_at")
            .and_then(|v| v.as_f64())
            .unwrap_or_else(now_unix_f64);

        self.run_db(move |conn, st| {
            let seq = if seq_id_in > 0 {
                let mut stmt = conn
                    .prepare_cached(
                        "INSERT OR REPLACE INTO mirror_events (seq_id, session_id, agent_id, kind, raw_json, created_at) \
                         VALUES (?1, ?2, ?3, ?4, ?5, ?6)",
                    )
                    .map_err(|e| e.to_string())?;
                stmt.execute(params![seq_id_in, session_id, agent_id, kind, raw_str, created_at])
                    .map_err(|e| e.to_string())?;
                seq_id_in
            } else {
                let mut stmt = conn
                    .prepare_cached(
                        "INSERT INTO mirror_events (session_id, agent_id, kind, raw_json, created_at) \
                         VALUES (?1, ?2, ?3, ?4, ?5)",
                    )
                    .map_err(|e| e.to_string())?;
                stmt.execute(params![session_id, agent_id, kind, raw_str, created_at])
                    .map_err(|e| e.to_string())?;
                conn.last_insert_rowid()
            };

            let prev = st.latest_seq.load(Ordering::Acquire);
            if seq > prev {
                st.latest_seq.store(seq, Ordering::Release);
            }
            st.events_since_prune += 1;
            if st.events_since_prune >= 500 {
                st.events_since_prune = 0;
                // O(log N) indexed primary-key cutoff delete
                let _ = conn.execute(
                    "DELETE FROM mirror_events WHERE seq_id < COALESCE((SELECT seq_id FROM mirror_events ORDER BY seq_id DESC LIMIT 1 OFFSET ?1), 0)",
                    params![MAX_MIRROR_EVENTS],
                );
            }
            Ok(seq)
        })
        .await?
    }

    pub async fn get_events_since(
        &self,
        since: i64,
        session_id: Option<&str>,
        limit: i64,
    ) -> Vec<Value> {
        let sid_opt = session_id.map(|s| s.to_string());
        self.run_db(move |conn, _| {
            if let Some(sid) = sid_opt {
                let Ok(mut stmt) = conn.prepare_cached(
                    "SELECT * FROM mirror_events WHERE seq_id > ?1 AND session_id = ?2 ORDER BY seq_id ASC LIMIT ?3",
                ) else {
                    return Vec::new();
                };
                let Ok(rows) = stmt.query_map(params![since, sid, limit], row_to_event) else {
                    return Vec::new();
                };
                rows.flatten().collect()
            } else {
                let Ok(mut stmt) = conn.prepare_cached(
                    "SELECT * FROM mirror_events WHERE seq_id > ?1 ORDER BY seq_id ASC LIMIT ?2",
                ) else {
                    return Vec::new();
                };
                let Ok(rows) = stmt.query_map(params![since, limit], row_to_event) else {
                    return Vec::new();
                };
                rows.flatten().collect()
            }
        })
        .await
        .unwrap_or_default()
    }

    pub async fn get_recent_chat_entries(&self, session_id: &str, limit: i64) -> Vec<Value> {
        let sid = session_id.to_string();
        self.run_db(move |conn, _| {
            let Ok(mut stmt) = conn.prepare_cached(
                "SELECT * FROM mirror_events WHERE session_id = ?1 AND kind IN ('chat_entry', 'board_event') ORDER BY seq_id DESC LIMIT ?2",
            ) else {
                return Vec::new();
            };
            let Ok(rows) = stmt.query_map(params![sid, limit], row_to_event) else {
                return Vec::new();
            };
            let mut out: Vec<Value> = rows.flatten().collect();
            out.reverse();
            out
        })
        .await
        .unwrap_or_default()
    }

    pub async fn get_raw_events_range(
        &self,
        session_id: &str,
        from_seq: i64,
        to_seq: Option<i64>,
        limit: i64,
    ) -> Vec<Value> {
        let sid = session_id.to_string();
        self.run_db(move |conn, _| {
            if let Some(to) = to_seq {
                let Ok(mut stmt) = conn.prepare_cached(
                    "SELECT * FROM mirror_events WHERE session_id = ?1 AND seq_id >= ?2 AND seq_id <= ?3 ORDER BY seq_id ASC LIMIT ?4",
                ) else {
                    return Vec::new();
                };
                let Ok(rows) = stmt.query_map(params![sid, from_seq, to, limit], row_to_event)
                else {
                    return Vec::new();
                };
                rows.flatten().collect()
            } else {
                let Ok(mut stmt) = conn.prepare_cached(
                    "SELECT * FROM mirror_events WHERE session_id = ?1 AND seq_id >= ?2 ORDER BY seq_id ASC LIMIT ?3",
                ) else {
                    return Vec::new();
                };
                let Ok(rows) = stmt.query_map(params![sid, from_seq, limit], row_to_event) else {
                    return Vec::new();
                };
                rows.flatten().collect()
            }
        })
        .await
        .unwrap_or_default()
    }

    pub async fn reset_events(&self) -> Result<(), String> {
        self.run_db(move |conn, st| {
            conn.execute("DELETE FROM mirror_events", [])
                .map_err(|e| e.to_string())?;
            st.latest_seq.store(0, Ordering::Release);
            Ok(())
        })
        .await?
    }

    // ------------------------------------------------------------------
    // Visualize cache
    // ------------------------------------------------------------------

    pub async fn save_viz_versions(&self, session_id: &str, versions: &[Value]) -> Result<(), String> {
        let sid = session_id.to_string();
        let versions_owned = versions.to_vec();
        self.run_db(move |conn, _| {
            let tx = conn.transaction().map_err(|e| e.to_string())?;
            let now = now_unix_f64();
            {
                let mut stmt = tx
                    .prepare(
                        "INSERT OR REPLACE INTO mirror_viz_meta (session_id, version, meta_json, created_at) VALUES (?1, ?2, ?3, ?4)",
                    )
                    .map_err(|e| e.to_string())?;
                for (idx, v) in versions_owned.iter().enumerate() {
                    let ver = v
                        .get("version")
                        .and_then(|x| x.as_i64())
                        .unwrap_or((idx + 1) as i64);
                    let json_str = serde_json::to_string(v).map_err(|e| e.to_string())?;
                    stmt.execute(params![sid, ver, json_str, now])
                        .map_err(|e| e.to_string())?;
                }
            }
            tx.commit().map_err(|e| e.to_string())?;
            Ok(())
        })
        .await?
    }

    pub async fn list_viz_versions(&self, session_id: &str) -> Vec<Value> {
        let sid = session_id.to_string();
        self.run_db(move |conn, _| {
            let Ok(mut stmt) = conn.prepare_cached(
                "SELECT meta_json FROM mirror_viz_meta WHERE session_id = ?1 ORDER BY version DESC",
            ) else {
                return Vec::new();
            };
            let Ok(rows) = stmt.query_map(params![sid], |r| r.get::<_, String>(0)) else {
                return Vec::new();
            };
            rows.flatten()
                .filter_map(|s| serde_json::from_str::<Value>(&s).ok())
                .collect()
        })
        .await
        .unwrap_or_default()
    }

    async fn safe_viz_path(
        &self,
        session_id: &str,
        version: i64,
        rel_path: &str,
    ) -> Result<(PathBuf, PathBuf), String> {
        if session_id.is_empty() || session_id.contains('\0') || rel_path.contains('\0') {
            return Err("invalid viz path".to_string());
        }
        if rel_path.starts_with('/') || rel_path.starts_with('\\') {
            return Err(format!("invalid viz rel_path: {rel_path:?}"));
        }
        let normalized = rel_path.replace('\\', "/");
        let parts: Vec<&str> = normalized.split('/').collect();
        if parts.is_empty() || parts.iter().any(|p| p.is_empty() || *p == "." || *p == "..") {
            return Err(format!("invalid viz rel_path: {rel_path:?}"));
        }
        let sid_seg = sanitize_single_segment(session_id)?;
        let root_canon = tokio::fs::canonicalize(&self.viz_cache_dir)
            .await
            .map_err(|e| format!("viz cache root error: {e}"))?;
        let base = root_canon.join(sid_seg).join(version.to_string());
        let mut target = base.clone();
        for p in parts {
            let comp_path = Path::new(p);
            let mut comps = comp_path.components();
            match (comps.next(), comps.next()) {
                (Some(Component::Normal(_)), None) => target.push(p),
                _ => return Err(format!("invalid viz rel_path: {rel_path:?}")),
            }
        }
        if !target.starts_with(&base) || !base.starts_with(&root_canon) {
            return Err("viz path escapes cache".to_string());
        }
        Ok((base, target))
    }

    pub async fn save_viz_asset(
        &self,
        session_id: &str,
        version: i64,
        rel_path: &str,
        content: &[u8],
    ) -> Result<(), String> {
        let (_base, target) = self.safe_viz_path(session_id, version, rel_path).await?;
        if let Some(parent) = target.parent() {
            tokio::fs::create_dir_all(parent)
                .await
                .map_err(|e| format!("mkdir viz parent failed: {e}"))?;
        }
        tokio::fs::write(&target, content)
            .await
            .map_err(|e| format!("write viz asset failed: {e}"))?;
        Ok(())
    }

    pub async fn read_viz_asset(
        &self,
        session_id: &str,
        rel_path: &str,
        version: Option<i64>,
    ) -> Option<(Vec<u8>, String)> {
        let ver = match version {
            Some(v) => v,
            None => {
                let versions = self.list_viz_versions(session_id).await;
                if !versions.is_empty() {
                    versions
                        .iter()
                        .filter_map(|v| v.get("version").and_then(|x| x.as_i64()))
                        .max()
                        .unwrap_or(1)
                } else {
                    let sid_seg = sanitize_single_segment(session_id).ok()?;
                    let base = self.viz_cache_dir.join(sid_seg);
                    let mut rd = tokio::fs::read_dir(&base).await.ok()?;
                    let mut best = 1i64;
                    while let Ok(Some(entry)) = rd.next_entry().await {
                        if entry.file_type().await.map(|t| t.is_dir()).unwrap_or(false) {
                            if let Some(v) = entry
                                .file_name()
                                .to_str()
                                .and_then(|s| s.parse::<i64>().ok())
                            {
                                if v > best {
                                    best = v;
                                }
                            }
                        }
                    }
                    best
                }
            }
        };
        let (base, target) = self.safe_viz_path(session_id, ver, rel_path).await.ok()?;
        let base_canon = tokio::fs::canonicalize(&base).await.ok()?;
        let target_canon = tokio::fs::canonicalize(&target).await.ok()?;
        if !target_canon.starts_with(&base_canon) {
            return None;
        }
        let meta = tokio::fs::metadata(&target_canon).await.ok()?;
        if !meta.is_file() {
            return None;
        }
        let data = tokio::fs::read(&target_canon).await.ok()?;
        let mime = mime_guess::from_path(rel_path)
            .first_or_octet_stream()
            .essence_str()
            .to_string();
        Some((data, mime))
    }

    // ------------------------------------------------------------------
    // Outbox
    // ------------------------------------------------------------------

    #[allow(clippy::too_many_arguments)]
    pub async fn enqueue_command_with_status(
        &self,
        idempotency_key: &str,
        method: &str,
        path: &str,
        query_string: &str,
        body: Option<&Value>,
        session_id: Option<&str>,
        staged_meta: Option<&Value>,
    ) -> Result<(Value, bool), String> {
        let idem = idempotency_key.to_string();
        let method_up = method.to_ascii_uppercase();
        let path_owned = path.to_string();
        let qs_owned = query_string.to_string();
        let sid_owned = session_id.map(|s| s.to_string());
        let body_str = match body {
            Some(v) if !v.is_null() => Some(serde_json::to_string(v).map_err(|e| e.to_string())?),
            _ => None,
        };
        let meta_str = match staged_meta {
            Some(v) if !v.is_null() => Some(serde_json::to_string(v).map_err(|e| e.to_string())?),
            _ => None,
        };

        self.run_db(move |conn, st| {
            let now = now_unix_f64();
            let existing: Option<Value> = conn
                .prepare_cached("SELECT * FROM outbox_commands WHERE idempotency_key = ?1")
                .map_err(|e| e.to_string())?
                .query_row(params![idem], row_to_command)
                .optional()
                .map_err(|e| e.to_string())?;
            if let Some(cmd) = existing {
                return Ok((cmd, false));
            }
            conn.prepare_cached(
                "INSERT INTO outbox_commands \
                 (idempotency_key, session_id, method, path, query_string, body_json, staged_meta_json, status, attempts, created_at, updated_at) \
                 VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, 'QUEUED', 0, ?8, ?9)",
            )
            .map_err(|e| e.to_string())?
            .execute(params![
                idem, sid_owned, method_up, path_owned, qs_owned, body_str, meta_str, now, now
            ])
            .map_err(|e| e.to_string())?;
            let cmd_id = conn.last_insert_rowid();
            st.cached_pending_count.fetch_add(1, Ordering::AcqRel);
            let cmd = conn
                .prepare_cached("SELECT * FROM outbox_commands WHERE id = ?1")
                .map_err(|e| e.to_string())?
                .query_row(params![cmd_id], row_to_command)
                .map_err(|e| e.to_string())?;
            Ok((cmd, true))
        })
        .await?
    }

    pub async fn list_pending_commands(&self, session_id: Option<&str>) -> Vec<Value> {
        let sid_opt = session_id.map(|s| s.to_string());
        self.run_db(move |conn, _| {
            if let Some(sid) = sid_opt {
                let Ok(mut stmt) = conn.prepare_cached(
                    "SELECT * FROM outbox_commands WHERE status IN ('QUEUED', 'SENDING') AND session_id = ?1 ORDER BY id ASC",
                ) else {
                    return Vec::new();
                };
                let Ok(rows) = stmt.query_map(params![sid], row_to_command) else {
                    return Vec::new();
                };
                rows.flatten().collect()
            } else {
                let Ok(mut stmt) = conn.prepare_cached(
                    "SELECT * FROM outbox_commands WHERE status IN ('QUEUED', 'SENDING') ORDER BY id ASC",
                ) else {
                    return Vec::new();
                };
                let Ok(rows) = stmt.query_map([], row_to_command) else {
                    return Vec::new();
                };
                rows.flatten().collect()
            }
        })
        .await
        .unwrap_or_default()
    }

    pub async fn claim_next_queued_command(&self) -> Option<Value> {
        self.run_db(move |conn, _| {
            let cmd_id: Option<i64> = conn
                .prepare_cached(
                    "SELECT id FROM outbox_commands WHERE status = 'QUEUED' ORDER BY id ASC LIMIT 1",
                )
                .ok()?
                .query_row([], |r| r.get(0))
                .optional()
                .ok()
                .flatten();
            let id = cmd_id?;
            let changed = conn
                .prepare_cached(
                    "UPDATE outbox_commands SET status = 'SENDING', attempts = attempts + 1, updated_at = ?1 WHERE id = ?2 AND status = 'QUEUED'",
                )
                .ok()?
                .execute(params![now_unix_f64(), id])
                .ok()?;
            if changed == 0 {
                return None;
            }
            conn.prepare_cached("SELECT * FROM outbox_commands WHERE id = ?1")
                .ok()?
                .query_row(params![id], row_to_command)
                .ok()
        })
        .await
        .ok()
        .flatten()
    }

    pub async fn mark_command_delivered(
        &self,
        cmd_id: i64,
        response_obj: Option<&Value>,
    ) -> Result<(), String> {
        let resp_str = match response_obj {
            Some(v) => Some(serde_json::to_string(v).map_err(|e| e.to_string())?),
            None => None,
        };
        self.run_db(move |conn, st| {
            let changed = conn
                .prepare_cached(
                    "UPDATE outbox_commands SET status = 'DELIVERED', response_json = ?1, updated_at = ?2 \
                     WHERE id = ?3 AND status IN ('QUEUED', 'SENDING')",
                )
                .map_err(|e| e.to_string())?
                .execute(params![resp_str, now_unix_f64(), cmd_id])
                .map_err(|e| e.to_string())?;
            if changed > 0 {
                let _ = st.cached_pending_count.try_update(
                    Ordering::AcqRel,
                    Ordering::Acquire,
                    |c| Some((c - 1).max(0)),
                );
            }
            Ok(())
        })
        .await?
    }

    pub async fn mark_command_failed(&self, cmd_id: i64, error: &str) -> Result<(), String> {
        let err_owned = error.to_string();
        self.run_db(move |conn, st| {
            let changed = conn
                .prepare_cached(
                    "UPDATE outbox_commands SET status = 'FAILED', last_error = ?1, updated_at = ?2 \
                     WHERE id = ?3 AND status IN ('QUEUED', 'SENDING')",
                )
                .map_err(|e| e.to_string())?
                .execute(params![err_owned, now_unix_f64(), cmd_id])
                .map_err(|e| e.to_string())?;
            if changed > 0 {
                let _ = st.cached_pending_count.try_update(
                    Ordering::AcqRel,
                    Ordering::Acquire,
                    |c| Some((c - 1).max(0)),
                );
            }
            Ok(())
        })
        .await?
    }

    pub async fn requeue_command(&self, cmd_id: i64, error: Option<&str>) -> Result<(), String> {
        let err_owned = error.map(|s| s.to_string());
        self.run_db(move |conn, _| {
            conn.prepare_cached(
                "UPDATE outbox_commands SET status = 'QUEUED', last_error = ?1, updated_at = ?2 WHERE id = ?3",
            )
            .map_err(|e| e.to_string())?
            .execute(params![err_owned, now_unix_f64(), cmd_id])
            .map_err(|e| e.to_string())?;
            Ok(())
        })
        .await?
    }

    pub async fn reset_stuck_sending_commands(&self) -> Result<(), String> {
        self.run_db(move |conn, _| {
            conn.prepare_cached(
                "UPDATE outbox_commands SET status = 'QUEUED', updated_at = ?1 WHERE status = 'SENDING'",
            )
            .map_err(|e| e.to_string())?
            .execute(params![now_unix_f64()])
            .map_err(|e| e.to_string())?;
            Ok(())
        })
        .await?
    }

    pub async fn cancel_pending_commands_for_session(
        &self,
        session_id: &str,
    ) -> Result<usize, String> {
        let sid = session_id.to_string();
        self.run_db(move |conn, st| {
            let changed = conn
                .prepare_cached(
                    "UPDATE outbox_commands SET status = 'CANCELLED', last_error = 'cancelled_offline', updated_at = ?1 \
                     WHERE session_id = ?2 AND status = 'QUEUED'",
                )
                .map_err(|e| e.to_string())?
                .execute(params![now_unix_f64(), sid])
                .map_err(|e| e.to_string())?;
            if changed > 0 {
                let dec = changed as i64;
                let _ = st.cached_pending_count.try_update(
                    Ordering::AcqRel,
                    Ordering::Acquire,
                    |c| Some((c - dec).max(0)),
                );
            }
            Ok(changed)
        })
        .await?
    }

    pub async fn count_pending_commands(&self) -> i64 {
        self.run_db(move |conn, st| {
            let c: i64 = conn
                .prepare_cached(
                    "SELECT COUNT(*) FROM outbox_commands WHERE status IN ('QUEUED', 'SENDING')",
                )
                .ok()
                .and_then(|mut s| s.query_row([], |r| r.get(0)).ok())
                .unwrap_or(0);
            st.cached_pending_count.store(c, Ordering::Release);
            c
        })
        .await
        .unwrap_or(0)
    }
}
