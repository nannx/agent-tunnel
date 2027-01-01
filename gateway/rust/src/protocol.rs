//! Canonical WorkerTunnel wire protocol types matching `protocol/worker_tunnel.json`.

use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::collections::HashMap;

include!(concat!(env!("OUT_DIR"), "/protocol_constants.rs"));

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum GatewayToWorkerFrame {
    GatewayHello {
        since_seq: i64,
    },
    HttpRequest {
        req_id: String,
        method: String,
        path: String,
        query: String,
        headers: HashMap<String, String>,
        body_b64: String,
    },
    Pong,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum WorkerToGatewayFrame {
    HttpResponse {
        req_id: String,
        #[serde(default = "default_status")]
        status: u16,
        #[serde(default)]
        headers: HashMap<String, String>,
        #[serde(default)]
        body_b64: String,
    },
    StreamFrame {
        frame: Value,
    },
    WorkerSleeping {
        #[serde(default)]
        next_wake_at: Option<f64>,
    },
    Ping,
}

fn default_status() -> u16 {
    200
}
