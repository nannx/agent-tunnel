use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::{watch, Notify};
use tokio::task::JoinHandle;
use tokio::time::Instant;
use tracing::{debug, warn};

use crate::config::{safe_duration, GatewayConfig};
use crate::store::{now_unix_f64, GatewayStore};
use crate::transport::UpstreamTransport;
use crate::wol::send_wol_packets;

pub type WolSender = Arc<dyn Fn() -> Result<usize, String> + Send + Sync>;

struct FsmInner {
    state: String,
    last_seen_at: Option<f64>,
    last_wake_at: Option<f64>,
    total_wakes: u64,
    next_wake_at: Option<f64>,
    wake_started_instant: Option<Instant>,
    wake_on_app_open: bool,
    wake_task: Option<JoinHandle<()>>,
}

impl FsmInner {
    fn snapshot(&self, pending_count: i64) -> Value {
        let elapsed = if self.state == "waking" {
            self.wake_started_instant
                .map(|s| s.elapsed().as_secs_f64())
                .unwrap_or(0.0)
        } else {
            0.0
        };
        json!({
            "enabled": true,
            "worker_state": self.state,
            "worker_last_seen_at": self.last_seen_at,
            "wake_elapsed_sec": elapsed,
            "queued_commands": pending_count,
            "wake_on_app_open": self.wake_on_app_open,
            "next_wake_at": self.next_wake_at,
            "total_wakes": self.total_wakes,
            "last_wake_at": self.last_wake_at,
        })
    }

    fn state_broadcast_frame(&self, pending_count: i64, reason: &str) -> Value {
        let mut obj = match self.snapshot(pending_count) {
            Value::Object(m) => m,
            _ => serde_json::Map::new(),
        };
        obj.insert("kind".to_string(), json!("worker_state"));
        obj.insert("state".to_string(), json!(self.state));
        obj.insert("reason".to_string(), json!(reason));
        obj.insert("last_seen_at".to_string(), json!(self.last_seen_at));
        Value::Object(obj)
    }
}

pub struct WorkerLifecycleManager {
    pub config: GatewayConfig,
    pub store: Arc<GatewayStore>,
    pub transport: Arc<UpstreamTransport>,
    wol_sender: WolSender,
    inner: Mutex<FsmInner>,
    state_tx: watch::Sender<String>,
    fleet_sync_notify: Arc<Notify>,
    outbox_notify: Arc<Notify>,
    bg_tasks: Mutex<Vec<JoinHandle<()>>>,
}

impl WorkerLifecycleManager {
    pub fn new(
        config: GatewayConfig,
        store: Arc<GatewayStore>,
        transport: Arc<UpstreamTransport>,
        wol_sender: Option<WolSender>,
        fleet_sync_notify: Arc<Notify>,
        outbox_notify: Arc<Notify>,
    ) -> Arc<Self> {
        let cfg_clone = config.clone();
        let sender: WolSender = wol_sender.unwrap_or_else(|| {
            Arc::new(move || {
                send_wol_packets(
                    &cfg_clone.desktop_macs,
                    &cfg_clone.broadcast_addrs,
                    cfg_clone.wol_port,
                )
            })
        });
        let wake_on_app_open = config.wake_on_app_open;
        let (state_tx, _) = watch::channel("sleeping".to_string());
        Arc::new(Self {
            config,
            store,
            transport,
            wol_sender: sender,
            inner: Mutex::new(FsmInner {
                state: "sleeping".to_string(),
                last_seen_at: None,
                last_wake_at: None,
                total_wakes: 0,
                next_wake_at: None,
                wake_started_instant: None,
                wake_on_app_open,
                wake_task: None,
            }),
            state_tx,
            fleet_sync_notify,
            outbox_notify,
            bg_tasks: Mutex::new(Vec::new()),
        })
    }

    pub fn subscribe_state(&self) -> watch::Receiver<String> {
        self.state_tx.subscribe()
    }

    pub fn start(self: &Arc<Self>) {
        let me_init = Arc::clone(self);
        let init_handle = tokio::spawn(async move {
            if let Some(val) = me_init
                .store
                .get_meta("wake_on_app_open")
                .await
                .and_then(|v| v.as_bool())
            {
                let mut g = me_init.inner.lock().unwrap_or_else(|e| e.into_inner());
                g.wake_on_app_open = val;
            }
            if let Some(nxt) = me_init
                .store
                .get_meta("next_wake_at")
                .await
                .and_then(|v| v.as_f64())
            {
                if nxt > now_unix_f64() {
                    let mut g = me_init.inner.lock().unwrap_or_else(|e| e.into_inner());
                    g.next_wake_at = Some(nxt);
                }
            }
            if me_init.transport.probe_health(2.0).await {
                me_init.mark_online("initial_probe").await;
            }
        });

        let me_sched = Arc::clone(self);
        let sched_handle = tokio::spawn(async move {
            loop {
                tokio::time::sleep(Duration::from_secs(1)).await;
                let due = {
                    let mut g = me_sched.inner.lock().unwrap_or_else(|e| e.into_inner());
                    if let Some(nxt) = g.next_wake_at {
                        if now_unix_f64() >= nxt {
                            g.next_wake_at = None;
                            true
                        } else {
                            false
                        }
                    } else {
                        false
                    }
                };
                if due {
                    let _ = me_sched.store.set_meta("next_wake_at", &Value::Null).await;
                    me_sched.ensure_waking("scheduled_backup");
                }
            }
        });

        let mut bg = self.bg_tasks.lock().unwrap_or_else(|e| e.into_inner());
        bg.push(init_handle);
        bg.push(sched_handle);
    }

    pub fn shutdown(&self) {
        {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(h) = g.wake_task.take() {
                h.abort();
            }
        }
        let mut bg = self.bg_tasks.lock().unwrap_or_else(|e| e.into_inner());
        for h in bg.drain(..) {
            h.abort();
        }
    }

    pub fn state(&self) -> String {
        self.inner
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .state
            .clone()
    }

    pub fn is_online(&self) -> bool {
        self.state() == "online"
    }

    pub fn wake_on_app_open(&self) -> bool {
        self.inner
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .wake_on_app_open
    }

    pub fn touch_last_seen(&self) {
        let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.last_seen_at = Some(now_unix_f64());
    }

    pub async fn set_wake_on_app_open(&self, val: bool) {
        {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            g.wake_on_app_open = val;
        }
        let _ = self.store.set_meta("wake_on_app_open", &json!(val)).await;
    }

    pub fn snapshot(&self) -> Value {
        let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        g.snapshot(self.store.pending_command_count())
    }

    fn cancel_wake_task_if_not_current(wake_task: &mut Option<JoinHandle<()>>) {
        if let Some(h) = wake_task.take() {
            let current_id = tokio::task::try_id();
            if Some(h.id()) != current_id {
                h.abort();
            }
        }
    }

    pub async fn mark_online(&self, reason: &str) {
        let now = now_unix_f64();
        let frame = {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            Self::cancel_wake_task_if_not_current(&mut g.wake_task);
            g.state = "online".to_string();
            g.last_seen_at = Some(now);
            g.last_wake_at = Some(now);
            g.wake_started_instant = None;
            g.state_broadcast_frame(self.store.pending_command_count(), reason)
        };
        let _ = self.state_tx.send("online".to_string());
        let _ = self.store.set_meta("worker_last_seen_at", &json!(now)).await;
        self.store.broadcast(frame);
        self.fleet_sync_notify.notify_one();
        self.outbox_notify.notify_one();
    }

    pub async fn mark_sleeping(&self, next_wake_at: Option<f64>, reason: &str) {
        let frame = {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            Self::cancel_wake_task_if_not_current(&mut g.wake_task);
            if let Some(nxt) = next_wake_at {
                g.next_wake_at = Some(nxt);
            }
            g.state = "sleeping".to_string();
            g.wake_started_instant = None;
            g.state_broadcast_frame(self.store.pending_command_count(), reason)
        };
        let _ = self.state_tx.send("sleeping".to_string());
        if let Some(nxt) = next_wake_at {
            let _ = self.store.set_meta("next_wake_at", &json!(nxt)).await;
        }
        self.store.broadcast(frame);
    }

    pub async fn set_next_wake_at(&self, epoch: Option<f64>) -> Value {
        let val = epoch.filter(|&e| e.is_finite() && e > 0.0);
        {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            g.next_wake_at = val;
        }
        let _ = self.store.set_meta("next_wake_at", &json!(val)).await;
        json!({"ok": true, "next_wake_at": val})
    }

    pub fn ensure_waking(self: &Arc<Self>, reason: &str) -> Value {
        let frame_to_send = {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if g.state == "online" {
                return json!({"ok": true, "status": "online", "reason": reason});
            }
            if g.state == "waking" {
                if let Some(ref h) = g.wake_task {
                    if !h.is_finished() {
                        return json!({"ok": true, "status": "waking", "reason": reason, "coalesced": true});
                    }
                }
            }
            g.state = "waking".to_string();
            g.wake_started_instant = Some(Instant::now());
            g.total_wakes += 1;
            g.state_broadcast_frame(self.store.pending_command_count(), reason)
        };
        // Broadcast "waking" BEFORE spawning wake_loop so frames never arrive out-of-order
        let _ = self.state_tx.send("waking".to_string());
        self.store.broadcast(frame_to_send);

        let me = Arc::clone(self);
        let handle = tokio::spawn(async move {
            me.wake_loop().await;
        });
        {
            let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if g.state == "waking" {
                g.wake_task = Some(handle);
            } else {
                handle.abort();
            }
        }
        json!({"ok": true, "status": "waking", "reason": reason})
    }

    pub fn on_app_open(self: &Arc<Self>) {
        let should = {
            let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            g.wake_on_app_open && matches!(g.state.as_str(), "sleeping" | "degraded")
        };
        if should {
            self.ensure_waking("app_open");
        }
    }

    async fn send_wol(&self) {
        let repeats = self.config.wol_burst_repeats.max(1);
        let interval_sec = self
            .config
            .wol_burst_interval_sec
            .max(0.05)
            .min(self.config.health_probe_interval_sec.max(0.05));
        let interval = safe_duration(interval_sec, 1.2);
        for idx in 0..repeats {
            if self.state() != "waking" {
                return;
            }
            let sender = Arc::clone(&self.wol_sender);
            match tokio::task::spawn_blocking(move || sender()).await {
                Ok(Ok(_)) => {}
                Ok(Err(e)) => warn!("WoL send failed: {e}"),
                Err(e) => debug!("WoL task join failed: {e}"),
            }
            if idx + 1 < repeats {
                tokio::time::sleep(interval).await;
            }
        }
    }

    async fn wake_loop(self: Arc<Self>) {
        let started = Instant::now();
        let timeout_dur = safe_duration(self.config.wake_timeout_sec, 90.0);
        let wol_retry_dur = safe_duration(self.config.wol_retry_interval_sec, 10.0);
        let probe_dur = safe_duration(self.config.health_probe_interval_sec, 1.5);

        let mut last_wol: Option<Instant> = None;
        let mut last_probe: Option<Instant> = None;

        while self.state() == "waking" {
            if started.elapsed() > timeout_dur {
                let frame = {
                    let mut g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
                    g.state = "degraded".to_string();
                    g.wake_started_instant = None;
                    g.state_broadcast_frame(self.store.pending_command_count(), "wake_timeout")
                };
                let _ = self.state_tx.send("degraded".to_string());
                self.store.broadcast(frame);
                return;
            }
            if last_wol.map(|t| t.elapsed() >= wol_retry_dur).unwrap_or(true) {
                self.send_wol().await;
                last_wol = Some(Instant::now());
            }
            if last_probe.map(|t| t.elapsed() >= probe_dur).unwrap_or(true) {
                last_probe = Some(Instant::now());
                if self.transport.probe_health(2.0).await {
                    self.mark_online("wake_probe").await;
                    return;
                }
                let frame = {
                    let g = self.inner.lock().unwrap_or_else(|e| e.into_inner());
                    g.state_broadcast_frame(self.store.pending_command_count(), "waking_probe")
                };
                self.store.broadcast(frame);
            }
            tokio::time::sleep(Duration::from_millis(200)).await;
        }
    }
}
