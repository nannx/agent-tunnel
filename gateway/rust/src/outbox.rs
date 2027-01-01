use std::collections::HashMap;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::Notify;
use tokio::task::JoinHandle;
use tracing::warn;

use crate::store::GatewayStore;
use crate::transport::UpstreamTransport;
use crate::worker_fsm::WorkerLifecycleManager;

pub struct OutboxDrainer {
    pub store: Arc<GatewayStore>,
    pub worker_fsm: Arc<WorkerLifecycleManager>,
    pub transport: Arc<UpstreamTransport>,
    wake_notify: Arc<Notify>,
    fleet_sync_notify: Arc<Notify>,
    task: Mutex<Option<JoinHandle<()>>>,
}

impl OutboxDrainer {
    pub fn new(
        store: Arc<GatewayStore>,
        worker_fsm: Arc<WorkerLifecycleManager>,
        transport: Arc<UpstreamTransport>,
        wake_notify: Arc<Notify>,
        fleet_sync_notify: Arc<Notify>,
    ) -> Arc<Self> {
        Arc::new(Self {
            store,
            worker_fsm,
            transport,
            wake_notify,
            fleet_sync_notify,
            task: Mutex::new(None),
        })
    }

    pub fn start(self: &Arc<Self>) {
        let me = Arc::clone(self);
        let h = tokio::spawn(async move {
            let _ = me.store.reset_stuck_sending_commands().await;
            me.drain_loop().await;
        });
        {
            let mut g = self.task.lock().unwrap_or_else(|e| e.into_inner());
            *g = Some(h);
        }
        self.wake_notify.notify_one();
    }

    pub fn shutdown(&self) {
        let mut g = self.task.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(h) = g.take() {
            h.abort();
        }
    }

    pub fn notify(&self) {
        self.wake_notify.notify_one();
    }

    fn broadcast_outbox_update(&self, cmd: &Value, status: &str, error: Option<&str>) {
        let mut frame = json!({
            "kind": "outbox_updated",
            "command": cmd,
            "command_id": cmd.get("id").cloned().unwrap_or(Value::Null),
            "idempotency_key": cmd.get("idempotency_key").cloned().unwrap_or(Value::Null),
            "session_id": cmd.get("session_id").cloned().unwrap_or(Value::Null),
            "path": cmd.get("path").cloned().unwrap_or(Value::Null),
            "status": status,
            "queued_commands": self.store.pending_command_count(),
        });
        if let Some(err) = error {
            if let Some(obj) = frame.as_object_mut() {
                obj.insert("error".to_string(), json!(err));
            }
        }
        self.store.broadcast(frame);
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn enqueue_and_stage(
        &self,
        idempotency_key: &str,
        method: &str,
        path: &str,
        query_string: &str,
        body: Option<&Value>,
        session_id: Option<&str>,
        staged_meta: Option<&Value>,
        wake_reason: &str,
    ) -> Result<Value, String> {
        let (cmd, is_new) = self
            .store
            .enqueue_command_with_status(
                idempotency_key,
                method,
                path,
                query_string,
                body,
                session_id,
                staged_meta,
            )
            .await?;
        let status = cmd
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("QUEUED");
        if is_new {
            self.broadcast_outbox_update(&cmd, status, None);
            if path.trim_end_matches('/').ends_with("/steer") {
                self.store.broadcast(json!({
                    "kind": "staged_chat",
                    "command": cmd,
                    "session_id": session_id,
                    "body": body,
                }));
            }
        }
        if matches!(status, "QUEUED" | "SENDING") {
            if !self.worker_fsm.is_online() {
                self.worker_fsm.ensure_waking(wake_reason);
            }
            self.notify();
        }
        Ok(cmd)
    }

    async fn drain_loop(self: Arc<Self>) {
        loop {
            while self.worker_fsm.is_online() {
                let Some(cmd) = self.store.claim_next_queued_command().await else {
                    break;
                };
                let outcome = self.deliver_one(&cmd).await;
                if outcome == "requeue" {
                    break;
                }
            }
            let _ = tokio::time::timeout(Duration::from_secs(1), self.wake_notify.notified()).await;
        }
    }

    pub async fn deliver_one(&self, cmd: &Value) -> &'static str {
        let cmd_id = cmd.get("id").and_then(|v| v.as_i64()).unwrap_or(0);
        let idem = cmd
            .get("idempotency_key")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let method = cmd.get("method").and_then(|v| v.as_str()).unwrap_or("POST");
        let path = cmd.get("path").and_then(|v| v.as_str()).unwrap_or("/");
        let query = cmd
            .get("query_string")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let body = cmd.get("body").filter(|v| !v.is_null());

        let mut hdrs = HashMap::new();
        hdrs.insert("X-Idempotency-Key".to_string(), idem.to_string());

        let resp = match self
            .transport
            .request_json_body(method, path, query, Some(hdrs), body, 30.0)
            .await
        {
            Ok(r) => r,
            Err(e) => {
                let _ = self.store.requeue_command(cmd_id, Some(&e.to_string())).await;
                self.worker_fsm
                    .mark_sleeping(None, "upstream_unreachable")
                    .await;
                self.worker_fsm.ensure_waking("outbox_retry");
                return "requeue";
            }
        };

        if (200..300).contains(&resp.status) {
            let resp_json = resp
                .json()
                .unwrap_or_else(|_| json!({"text": resp.text_lossy()}));
            let _ = self
                .store
                .mark_command_delivered(cmd_id, Some(&resp_json))
                .await;
            if path == "/api/v1/sessions" {
                let sid = resp_json
                    .get("session")
                    .and_then(|s| s.get("id"))
                    .and_then(|v| v.as_str())
                    .or_else(|| cmd.get("session_id").and_then(|v| v.as_str()));
                if let Some(s) = sid {
                    let _ = self.store.clear_provisional_session(s).await;
                }
            }
            if method.eq_ignore_ascii_case("DELETE")
                && path.starts_with("/api/v1/sessions/")
                && path.matches('/').count() == 4
            {
                if let Some(sid) = cmd.get("session_id").and_then(|v| v.as_str()) {
                    let _ = self.store.prune_session_artifacts(sid).await;
                }
            }
            self.broadcast_outbox_update(cmd, "DELIVERED", None);
            self.fleet_sync_notify.notify_one();
            return "delivered";
        }

        if (400..500).contains(&resp.status) && !matches!(resp.status, 408 | 429) {
            let text = resp.text_lossy();
            let truncated: String = text.chars().take(500).collect();
            let err_msg = format!("{}: {}", resp.status, truncated);
            let _ = self.store.mark_command_failed(cmd_id, &err_msg).await;
            if path == "/api/v1/sessions" {
                if let Some(sid) = cmd.get("session_id").and_then(|v| v.as_str()) {
                    let _ = self.store.cancel_pending_commands_for_session(sid).await;
                    let _ = self.store.prune_session_artifacts(sid).await;
                }
            }
            self.broadcast_outbox_update(cmd, "FAILED", Some(&err_msg));
            return "failed";
        }

        let text = resp.text_lossy();
        let truncated: String = text.chars().take(500).collect();
        let err_msg = format!("{}: {}", resp.status, truncated);
        warn!("Outbox command {cmd_id} got upstream {err_msg}; requeuing");
        let _ = self.store.requeue_command(cmd_id, Some(&err_msg)).await;
        self.worker_fsm
            .mark_sleeping(None, "upstream_unreachable")
            .await;
        self.worker_fsm.ensure_waking("outbox_retry");
        "requeue"
    }
}
