use std::collections::HashMap;
use std::future::Future;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::extract::ws::{CloseFrame, Message, WebSocket};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use futures_util::{SinkExt, StreamExt};
use serde_json::Value;
use tokio::sync::{mpsc, oneshot};
use tracing::{debug, info, warn};
use uuid::Uuid;

use crate::config::safe_duration;
use crate::protocol::{GatewayToWorkerFrame, WorkerToGatewayFrame};

#[derive(Debug, Clone)]
pub struct UpstreamResponse {
    pub status: u16,
    pub headers: HashMap<String, String>,
    pub body: Vec<u8>,
}

impl UpstreamResponse {
    pub fn json(&self) -> Result<Value, serde_json::Error> {
        serde_json::from_slice(&self.body)
    }

    pub fn text_lossy(&self) -> String {
        String::from_utf8_lossy(&self.body).into_owned()
    }
}

#[derive(Debug, Clone)]
pub enum TransportError {
    Connect(String),
    Timeout(String),
}

impl std::fmt::Display for TransportError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TransportError::Connect(s) => write!(f, "connect error: {s}"),
            TransportError::Timeout(s) => write!(f, "timeout: {s}"),
        }
    }
}

impl std::error::Error for TransportError {}

struct ActiveConn {
    id: u64,
    tx: mpsc::Sender<Message>,
    cancel: Option<oneshot::Sender<()>>,
}

struct PendingGuard<'a> {
    tunnel: &'a WorkerTunnel,
    req_id: String,
    armed: bool,
}

impl<'a> PendingGuard<'a> {
    fn new(tunnel: &'a WorkerTunnel, req_id: String) -> Self {
        Self {
            tunnel,
            req_id,
            armed: true,
        }
    }
    fn disarm(&mut self) {
        self.armed = false;
    }
}

impl Drop for PendingGuard<'_> {
    fn drop(&mut self) {
        if self.armed {
            let mut pending = self
                .tunnel
                .pending
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            pending.remove(&self.req_id);
        }
    }
}

pub struct WorkerTunnel {
    active: Mutex<Option<ActiveConn>>,
    pending: Mutex<HashMap<String, oneshot::Sender<Result<UpstreamResponse, TransportError>>>>,
    next_conn_id: AtomicU64,
    pub heartbeat_timeout_sec: f64,
}

impl WorkerTunnel {
    pub fn new(heartbeat_timeout_sec: f64) -> Arc<Self> {
        let clamped = if heartbeat_timeout_sec.is_finite() && heartbeat_timeout_sec >= 0.1 {
            heartbeat_timeout_sec
        } else {
            25.0
        };
        Arc::new(Self {
            active: Mutex::new(None),
            pending: Mutex::new(HashMap::new()),
            next_conn_id: AtomicU64::new(1),
            heartbeat_timeout_sec: clamped,
        })
    }

    pub fn is_connected(&self) -> bool {
        self.active
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .is_some()
    }

    async fn send_on_tx(
        tx: &mpsc::Sender<Message>,
        frame: &GatewayToWorkerFrame,
    ) -> Result<(), TransportError> {
        let payload = serde_json::to_string(frame)
            .map_err(|e| TransportError::Connect(format!("serialize failed: {e}")))?;
        match tokio::time::timeout(
            Duration::from_millis(500),
            tx.send(Message::Text(payload.into())),
        )
        .await
        {
            Ok(Ok(())) => Ok(()),
            Ok(Err(_)) => Err(TransportError::Connect(
                "Worker tunnel disconnected".to_string(),
            )),
            Err(_) => Err(TransportError::Timeout(
                "Worker tunnel send queue full".to_string(),
            )),
        }
    }

    pub async fn request(
        &self,
        method: &str,
        path: &str,
        query_string: &str,
        headers: HashMap<String, String>,
        body: Vec<u8>,
        timeout_sec: f64,
    ) -> Result<UpstreamResponse, TransportError> {
        let tx = {
            let guard = self.active.lock().unwrap_or_else(|e| e.into_inner());
            guard
                .as_ref()
                .map(|c| c.tx.clone())
                .ok_or_else(|| TransportError::Connect("Worker tunnel is not connected".to_string()))?
        };

        let req_id = format!("rpc_{}", &Uuid::new_v4().simple().to_string()[..12]);
        let (resp_tx, resp_rx) = oneshot::channel();
        {
            let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
            pending.insert(req_id.clone(), resp_tx);
        }
        let mut guard = PendingGuard::new(self, req_id.clone());

        let body_b64 = if body.is_empty() {
            String::new()
        } else {
            B64.encode(&body)
        };
        let frame = GatewayToWorkerFrame::HttpRequest {
            req_id: req_id.clone(),
            method: method.to_ascii_uppercase(),
            path: path.to_string(),
            query: query_string.to_string(),
            headers,
            body_b64,
        };

        let dur = safe_duration(timeout_sec, 20.0);
        let res = tokio::time::timeout(dur, async {
            Self::send_on_tx(&tx, &frame).await?;
            match resp_rx.await {
                Ok(inner) => inner,
                Err(_) => Err(TransportError::Connect(
                    "Worker tunnel disconnected".to_string(),
                )),
            }
        })
        .await;

        match res {
            Ok(inner) => {
                if inner.is_ok() {
                    guard.disarm();
                }
                inner
            }
            Err(_) => Err(TransportError::Timeout(format!(
                "Worker tunnel request timed out: {method} {path}"
            ))),
        }
    }

    fn fail_all_pending(&self, reason: &str) {
        let mut pending = self.pending.lock().unwrap_or_else(|e| e.into_inner());
        for (_id, tx) in pending.drain() {
            let _ = tx.send(Err(TransportError::Connect(reason.to_string())));
        }
    }

    pub async fn handle_connection<
        FConn,
        FConnFut,
        FFrame,
        FFrameFut,
        FSleep,
        FSleepFut,
        FDisc,
        FDiscFut,
    >(
        self: &Arc<Self>,
        ws: WebSocket,
        since_seq: i64,
        on_connected: FConn,
        on_frame: FFrame,
        on_sleeping: FSleep,
        on_disconnected: FDisc,
    ) where
        FConn: FnOnce() -> FConnFut,
        FConnFut: Future<Output = ()>,
        FFrame: Fn(Value) -> FFrameFut,
        FFrameFut: Future<Output = ()>,
        FSleep: Fn(Option<f64>) -> FSleepFut,
        FSleepFut: Future<Output = ()>,
        FDisc: FnOnce() -> FDiscFut,
        FDiscFut: Future<Output = ()>,
    {
        let (mut ws_tx, mut ws_rx) = ws.split();
        let (out_tx, mut out_rx) = mpsc::channel::<Message>(256);
        let (cancel_tx, mut cancel_rx) = oneshot::channel::<()>();
        let conn_id = self.next_conn_id.fetch_add(1, Ordering::AcqRel);

        let old_conn = {
            let mut guard = self.active.lock().unwrap_or_else(|e| e.into_inner());
            guard.replace(ActiveConn {
                id: conn_id,
                tx: out_tx.clone(),
                cancel: Some(cancel_tx),
            })
        };
        if let Some(mut prev) = old_conn {
            self.fail_all_pending("Replaced by new worker tunnel");
            if let Some(c) = prev.cancel.take() {
                let _ = c.send(());
            }
            let _ = prev.tx.try_send(Message::Close(Some(CloseFrame {
                code: 1001,
                reason: "Replaced".into(),
            })));
        }

        let mut writer_task = tokio::spawn(async move {
            while let Some(msg) = out_rx.recv().await {
                let is_close = matches!(msg, Message::Close(_));
                if ws_tx.send(msg).await.is_err() || is_close {
                    break;
                }
            }
        });

        info!("WorkerTunnel connected (since_seq={since_seq})");
        if Self::send_on_tx(&out_tx, &GatewayToWorkerFrame::GatewayHello { since_seq })
            .await
            .is_ok()
        {
            on_connected().await;
            let hb_dur = safe_duration(self.heartbeat_timeout_sec, 25.0);
            loop {
                let next_msg = tokio::select! {
                    _ = &mut cancel_rx => {
                        debug!("WorkerTunnel conn_id={conn_id} replaced; exiting loop");
                        break;
                    }
                    res = tokio::time::timeout(hb_dur, ws_rx.next()) => res,
                };
                let msg = match next_msg {
                    Ok(Some(Ok(m))) => m,
                    Ok(Some(Err(e))) => {
                        debug!("WorkerTunnel recv error: {e}");
                        break;
                    }
                    Ok(None) => break,
                    Err(_) => {
                        warn!(
                            "WorkerTunnel heartbeat timed out after {:.1}s (silent S3/network drop); closing",
                            self.heartbeat_timeout_sec
                        );
                        let _ = out_tx.try_send(Message::Close(Some(CloseFrame {
                            code: 1001,
                            reason: "Heartbeat timeout".into(),
                        })));
                        break;
                    }
                };

                let text = match msg {
                    Message::Text(t) => t.to_string(),
                    Message::Binary(b) => match String::from_utf8(b.to_vec()) {
                        Ok(s) => s,
                        Err(_) => continue,
                    },
                    Message::Ping(p) => {
                        let _ = out_tx.try_send(Message::Pong(p));
                        continue;
                    }
                    Message::Pong(_) => continue,
                    Message::Close(_) => break,
                };

                let Ok(parsed) = serde_json::from_str::<WorkerToGatewayFrame>(&text) else {
                    continue;
                };
                match parsed {
                    WorkerToGatewayFrame::HttpResponse {
                        req_id,
                        status,
                        headers,
                        body_b64,
                    } => {
                        let tx_opt = self
                            .pending
                            .lock()
                            .unwrap_or_else(|e| e.into_inner())
                            .remove(&req_id);
                        if let Some(tx) = tx_opt {
                            let decoded = if body_b64.is_empty() {
                                Ok(Vec::new())
                            } else {
                                B64.decode(body_b64.as_bytes()).map_err(|e| {
                                    warn!("WorkerTunnel corrupted base64 for req_id={req_id}: {e}");
                                    TransportError::Connect(format!("invalid response base64: {e}"))
                                })
                            };
                            match decoded {
                                Ok(content) => {
                                    let _ = tx.send(Ok(UpstreamResponse {
                                        status,
                                        headers,
                                        body: content,
                                    }));
                                }
                                Err(err) => {
                                    let _ = tx.send(Err(err));
                                }
                            }
                        }
                    }
                    WorkerToGatewayFrame::StreamFrame { frame } => {
                        if frame.is_object() {
                            on_frame(frame).await;
                        }
                    }
                    WorkerToGatewayFrame::WorkerSleeping { next_wake_at } => {
                        on_sleeping(next_wake_at).await;
                    }
                    WorkerToGatewayFrame::Ping => {
                        let _ = Self::send_on_tx(&out_tx, &GatewayToWorkerFrame::Pong).await;
                    }
                }
            }
        }

        drop(out_tx);
        if tokio::time::timeout(Duration::from_millis(500), &mut writer_task)
            .await
            .is_err()
        {
            writer_task.abort();
        }

        let was_current = {
            let mut guard = self.active.lock().unwrap_or_else(|e| e.into_inner());
            if guard.as_ref().map(|c| c.id) == Some(conn_id) {
                *guard = None;
                true
            } else {
                false
            }
        };
        if was_current {
            self.fail_all_pending("Worker tunnel disconnected");
            on_disconnected().await;
        }
    }
}
