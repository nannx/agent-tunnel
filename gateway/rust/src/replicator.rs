use std::collections::HashSet;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use futures_util::{SinkExt, StreamExt};
use serde_json::Value;
use tokio::sync::Notify;
use tokio::task::JoinHandle;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::{HeaderName, HeaderValue};
use tokio_tungstenite::tungstenite::Message as TungMsg;
use tracing::debug;

use crate::config::GatewayConfig;
use crate::protocol::EPHEMERAL_STREAM_KINDS;
use crate::routes::context::sanitize_power_payload;
use crate::store::GatewayStore;
use crate::transport::UpstreamTransport;
use crate::worker_fsm::WorkerLifecycleManager;

const VIZ_DEFAULT_FILES: &[&str] = &["index.html", "theme.css", "agent-tunnel-bridge.js"];

pub struct UpstreamReplicator {
    pub config: GatewayConfig,
    pub store: Arc<GatewayStore>,
    pub worker_fsm: Arc<WorkerLifecycleManager>,
    pub transport: Arc<UpstreamTransport>,
    fleet_sync_notify: Arc<Notify>,
    inflight_viz: Mutex<HashSet<String>>,
    bg_tasks: Mutex<Vec<JoinHandle<()>>>,
    viz_tasks: Mutex<Vec<JoinHandle<()>>>,
}

impl UpstreamReplicator {
    pub fn new(
        config: GatewayConfig,
        store: Arc<GatewayStore>,
        worker_fsm: Arc<WorkerLifecycleManager>,
        transport: Arc<UpstreamTransport>,
        fleet_sync_notify: Arc<Notify>,
    ) -> Arc<Self> {
        Arc::new(Self {
            config,
            store,
            worker_fsm,
            transport,
            fleet_sync_notify,
            inflight_viz: Mutex::new(HashSet::new()),
            bg_tasks: Mutex::new(Vec::new()),
            viz_tasks: Mutex::new(Vec::new()),
        })
    }

    pub fn start(self: &Arc<Self>) {
        let me_fleet = Arc::clone(self);
        let fleet_h = tokio::spawn(async move {
            me_fleet.fleet_sync_loop().await;
        });
        let me_ws = Arc::clone(self);
        let ws_h = tokio::spawn(async move {
            me_ws.run_loop().await;
        });
        let mut g = self.bg_tasks.lock().unwrap_or_else(|e| e.into_inner());
        g.push(fleet_h);
        g.push(ws_h);
    }

    pub fn shutdown(&self) {
        {
            let mut g = self.bg_tasks.lock().unwrap_or_else(|e| e.into_inner());
            for h in g.drain(..) {
                h.abort();
            }
        }
        {
            let mut v = self.viz_tasks.lock().unwrap_or_else(|e| e.into_inner());
            for h in v.drain(..) {
                h.abort();
            }
        }
    }

    pub fn trigger_sync(&self) {
        self.fleet_sync_notify.notify_one();
    }

    async fn sync_meta_endpoint(&self, key: &str, path: &str, sanitize_fleet: bool) -> Option<Value> {
        match self.transport.fetch_json(path, "", 15.0).await {
            Ok(mut data) if data.is_object() => {
                if sanitize_fleet {
                    if let Some(obj) = data.as_object_mut() {
                        if let Some(pwr) = obj.remove("power") {
                            obj.insert("power".to_string(), sanitize_power_payload(pwr));
                        }
                    }
                }
                let _ = self.store.set_meta(key, &data).await;
                Some(data)
            }
            Ok(_) => None,
            Err(e) => {
                debug!("{key} sync skipped: {e}");
                None
            }
        }
    }

    pub async fn sync_fleet_now(&self) {
        if let Some(fleet) = self.sync_meta_endpoint("fleet", "/api/v1/fleet", true).await {
            if let Some(sessions) = fleet.get("sessions").and_then(|v| v.as_array()) {
                let _ = self.store.upsert_sessions_from_fleet(sessions).await;
            }
        }
        let _ = self
            .sync_meta_endpoint("providers", "/api/v1/providers", false)
            .await;
        let _ = self
            .sync_meta_endpoint("repos", "/api/v1/repos", false)
            .await;
    }

    pub async fn sync_viz_for_session(&self, session_id: &str, version: Option<i64>) {
        let Ok(meta) = self
            .transport
            .fetch_json(&format!("/api/v1/sessions/{session_id}/visualize"), "", 15.0)
            .await
        else {
            return;
        };
        let versions: Vec<Value> = if let Some(arr) = meta.get("versions").and_then(|v| v.as_array()) {
            arr.clone()
        } else if meta.is_object() {
            vec![meta]
        } else {
            Vec::new()
        };
        if !versions.is_empty() {
            let _ = self.store.save_viz_versions(session_id, &versions).await;
        }
        let targets: Vec<(i64, Vec<String>)> = if let Some(ver) = version {
            let files = versions
                .iter()
                .find(|v| v.get("version").and_then(|x| x.as_i64()) == Some(ver))
                .and_then(|v| v.get("files"))
                .and_then(|f| f.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(|s| s.to_string()))
                        .collect::<Vec<_>>()
                })
                .filter(|v| !v.is_empty())
                .unwrap_or_else(|| VIZ_DEFAULT_FILES.iter().map(|s| s.to_string()).collect());
            vec![(ver, files)]
        } else if let Some(latest) = versions
            .iter()
            .max_by_key(|v| v.get("version").and_then(|x| x.as_i64()).unwrap_or(1))
        {
            let ver = latest.get("version").and_then(|x| x.as_i64()).unwrap_or(1);
            let files = latest
                .get("files")
                .and_then(|f| f.as_array())
                .map(|arr| {
                    arr.iter()
                        .filter_map(|x| x.as_str().map(|s| s.to_string()))
                        .collect::<Vec<_>>()
                })
                .filter(|v| !v.is_empty())
                .unwrap_or_else(|| VIZ_DEFAULT_FILES.iter().map(|s| s.to_string()).collect());
            vec![(ver, files)]
        } else {
            Vec::new()
        };

        for (ver, files) in targets {
            for rel in files {
                let path = format!("/s/{session_id}/viz/{rel}");
                let qs = format!("v={ver}");
                if let Ok(resp) = self
                    .transport
                    .request_bytes("GET", &path, &qs, None, Vec::new(), 10.0)
                    .await
                {
                    if resp.status < 400 {
                        let _ = self
                            .store
                            .save_viz_asset(session_id, ver, &rel, &resp.body)
                            .await;
                    }
                }
            }
        }
    }

    fn spawn_viz_sync(self: &Arc<Self>, session_id: String) {
        {
            let mut set = self.inflight_viz.lock().unwrap_or_else(|e| e.into_inner());
            if !set.insert(session_id.clone()) {
                return;
            }
        }
        let me = Arc::clone(self);
        let sid = session_id;
        let handle = tokio::spawn(async move {
            me.sync_viz_for_session(&sid, None).await;
            let mut set = me.inflight_viz.lock().unwrap_or_else(|e| e.into_inner());
            set.remove(&sid);
        });
        let mut tasks = self.viz_tasks.lock().unwrap_or_else(|e| e.into_inner());
        tasks.retain(|h| !h.is_finished());
        tasks.push(handle);
    }

    async fn fleet_sync_loop(self: Arc<Self>) {
        loop {
            self.fleet_sync_notify.notified().await;
            tokio::time::sleep(Duration::from_millis(250)).await;
            if self.worker_fsm.is_online() {
                self.sync_fleet_now().await;
            }
        }
    }

    async fn run_loop(self: Arc<Self>) {
        let mut state_rx = self.worker_fsm.subscribe_state();
        loop {
            if self.transport.has_live_tunnel() {
                let _ = tokio::time::timeout(Duration::from_secs(2), state_rx.changed()).await;
                continue;
            }
            if self.config.upstream_url.is_empty() {
                tokio::time::sleep(Duration::from_secs(2)).await;
                continue;
            }
            if !self.worker_fsm.is_online() {
                let _ = tokio::time::timeout(Duration::from_secs(2), state_rx.changed()).await;
                if !self.worker_fsm.is_online() {
                    continue;
                }
            }
            let url = format!(
                "{}/api/v1/stream?since={}",
                self.config.upstream_ws_url(),
                self.store.latest_seq()
            );
            let req_res = url.into_client_request().map(|mut r| {
                for (k, v) in self.transport.auth_headers(None) {
                    if let (Ok(hn), Ok(hv)) = (
                        HeaderName::from_bytes(k.as_bytes()),
                        HeaderValue::from_str(&v),
                    ) {
                        r.headers_mut().insert(hn, hv);
                    }
                }
                r
            });
            if let Ok(req) = req_res {
                if let Ok(Ok((mut ws, _))) = tokio::time::timeout(
                    Duration::from_secs(10),
                    tokio_tungstenite::connect_async(req),
                )
                .await
                {
                    self.sync_fleet_now().await;
                    loop {
                        if self.transport.has_live_tunnel() {
                            let _ = ws.close(None).await;
                            break;
                        }
                        let msg = match tokio::time::timeout(Duration::from_secs(45), ws.next()).await {
                            Ok(Some(Ok(m))) => m,
                            Ok(Some(Err(_))) | Ok(None) | Err(_) => break,
                        };
                        match msg {
                            TungMsg::Text(t) => {
                                if let Ok(frame) = serde_json::from_str::<Value>(&t) {
                                    self.handle_frame(frame).await;
                                }
                            }
                            TungMsg::Binary(b) => {
                                if let Ok(frame) = serde_json::from_slice::<Value>(&b) {
                                    self.handle_frame(frame).await;
                                }
                            }
                            TungMsg::Ping(p) => {
                                if ws.send(TungMsg::Pong(p)).await.is_err() {
                                    break;
                                }
                            }
                            TungMsg::Pong(_) => {}
                            TungMsg::Close(_) => break,
                            _ => {}
                        }
                    }
                }
            }
            if !self.transport.has_live_tunnel() {
                if !self.transport.probe_health(2.0).await {
                    if self.worker_fsm.state() != "waking" {
                        self.worker_fsm.mark_sleeping(None, "stream_closed").await;
                    }
                } else {
                    tokio::time::sleep(Duration::from_millis(500)).await;
                }
            }
        }
    }

    pub async fn handle_frame(self: &Arc<Self>, frame: Value) {
        let kind = frame.get("kind").and_then(|v| v.as_str()).unwrap_or("");
        if kind == "heartbeat" {
            self.worker_fsm.touch_last_seen();
            self.store.broadcast(frame);
            return;
        }
        if kind == "cursor_reset" {
            let _ = self.store.reset_events().await;
            self.store.broadcast(frame);
            return;
        }
        if EPHEMERAL_STREAM_KINDS.contains(&kind) {
            self.store.broadcast(frame);
            return;
        }
        if frame.get("seq_id").and_then(|v| v.as_i64()).is_some() {
            let _ = self.store.upsert_event(&frame).await;
            let out_frame = if !self.config.storage_public_url.is_empty()
                && !self.config.storage_secret.is_empty()
            {
                let sid = frame
                    .get("session_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                crate::presign::hydrate_payload_media(
                    &frame,
                    &self.config.storage_public_url,
                    &self.config.storage_secret,
                    sid,
                    self.config.storage_presign_ttl_sec,
                )
            } else {
                frame.clone()
            };
            self.store.broadcast(out_frame);
            if kind == "visualize_updated" {
                if let Some(sid) = frame.get("session_id").and_then(|v| v.as_str()) {
                    self.spawn_viz_sync(sid.to_string());
                }
            }
            let agent_id = frame.get("agent_id").and_then(|v| v.as_str());
            if matches!(kind, "session_state" | "gate_state")
                || (kind == "chat_entry" && !matches!(agent_id, None | Some("user")))
            {
                self.trigger_sync();
            }
            return;
        }
        self.store.broadcast(frame);
    }
}
