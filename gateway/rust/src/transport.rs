use std::collections::HashMap;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use reqwest::Method;
use serde_json::Value;

use crate::config::{safe_duration, GatewayConfig};
use crate::tunnel::{TransportError, UpstreamResponse, WorkerTunnel};

pub type MockUpstreamHandler = Arc<
    dyn Fn(
            String,
            String,
            String,
            HashMap<String, String>,
            Vec<u8>,
        ) -> Pin<Box<dyn Future<Output = Result<UpstreamResponse, TransportError>> + Send>>
        + Send
        + Sync,
>;

pub struct UpstreamTransport {
    pub config: GatewayConfig,
    pub tunnel: Arc<WorkerTunnel>,
    http: reqwest::Client,
    mock_handler: Option<MockUpstreamHandler>,
}

impl UpstreamTransport {
    pub fn new(
        config: GatewayConfig,
        tunnel: Arc<WorkerTunnel>,
        mock_handler: Option<MockUpstreamHandler>,
    ) -> Arc<Self> {
        let http = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(Duration::from_secs(30))
            .pool_max_idle_per_host(4)
            .build()
            .expect("build reqwest client");
        Arc::new(Self {
            config,
            tunnel,
            http,
            mock_handler,
        })
    }

    pub fn has_live_tunnel(&self) -> bool {
        self.tunnel.is_connected()
    }

    pub fn mode(&self) -> &'static str {
        if self.tunnel.is_connected() {
            "worker_tunnel"
        } else if !self.config.upstream_url.is_empty() || self.mock_handler.is_some() {
            "direct_http"
        } else {
            "none"
        }
    }

    pub fn auth_headers(&self, extra: Option<HashMap<String, String>>) -> HashMap<String, String> {
        let mut hdrs = HashMap::new();
        if let Some(ref tok) = self.config.gateway_token {
            hdrs.insert("X-Gateway-Token".to_string(), tok.clone());
        }
        if let Some(ex) = extra {
            for (k, v) in ex {
                hdrs.insert(k, v);
            }
        }
        hdrs
    }

    pub async fn request_bytes(
        &self,
        method: &str,
        path: &str,
        query_string: &str,
        headers: Option<HashMap<String, String>>,
        body: Vec<u8>,
        timeout_sec: f64,
    ) -> Result<UpstreamResponse, TransportError> {
        let hdrs = self.auth_headers(headers);
        if self.tunnel.is_connected() {
            return self
                .tunnel
                .request(method, path, query_string, hdrs, body, timeout_sec)
                .await;
        }
        if let Some(ref mock) = self.mock_handler {
            return mock(
                method.to_ascii_uppercase(),
                path.to_string(),
                query_string.to_string(),
                hdrs,
                body,
            )
            .await;
        }
        if self.config.upstream_url.is_empty() {
            return Err(TransportError::Connect(
                "No upstream transport available (worker tunnel disconnected and upstream_url empty)"
                    .to_string(),
            ));
        }
        let mut url = format!("{}{}", self.config.upstream_url, path);
        if !query_string.is_empty() {
            url.push('?');
            url.push_str(query_string);
        }
        let req_method = Method::from_bytes(method.as_bytes())
            .map_err(|e| TransportError::Connect(format!("invalid method: {e}")))?;
        let mut rb = self
            .http
            .request(req_method, &url)
            .timeout(safe_duration(timeout_sec, 20.0));
        for (k, v) in &hdrs {
            rb = rb.header(k.as_str(), v.as_str());
        }
        if !body.is_empty() {
            rb = rb.body(body);
        }
        let resp = rb.send().await.map_err(|e| {
            if e.is_timeout() {
                TransportError::Timeout(e.to_string())
            } else {
                TransportError::Connect(e.to_string())
            }
        })?;
        let status = resp.status().as_u16();
        let mut resp_headers = HashMap::new();
        for (k, v) in resp.headers() {
            if let Ok(s) = v.to_str() {
                resp_headers.insert(k.as_str().to_string(), s.to_string());
            }
        }
        let bytes = resp
            .bytes()
            .await
            .map_err(|e| TransportError::Connect(e.to_string()))?
            .to_vec();
        Ok(UpstreamResponse {
            status,
            headers: resp_headers,
            body: bytes,
        })
    }

    pub async fn request_json_body(
        &self,
        method: &str,
        path: &str,
        query_string: &str,
        headers: Option<HashMap<String, String>>,
        body: Option<&Value>,
        timeout_sec: f64,
    ) -> Result<UpstreamResponse, TransportError> {
        let mut hdrs = headers.unwrap_or_default();
        let raw = match body {
            Some(v) if !v.is_null() => {
                if !hdrs.keys().any(|k| k.eq_ignore_ascii_case("content-type")) {
                    hdrs.insert("Content-Type".to_string(), "application/json".to_string());
                }
                serde_json::to_vec(v).unwrap_or_default()
            }
            _ => Vec::new(),
        };
        self.request_bytes(method, path, query_string, Some(hdrs), raw, timeout_sec)
            .await
    }

    pub async fn fetch_json(
        &self,
        path: &str,
        query_string: &str,
        timeout_sec: f64,
    ) -> Result<Value, TransportError> {
        let resp = self
            .request_bytes("GET", path, query_string, None, Vec::new(), timeout_sec)
            .await?;
        if resp.status >= 400 {
            return Err(TransportError::Connect(format!(
                "upstream HTTP {}",
                resp.status
            )));
        }
        resp.json()
            .map_err(|e| TransportError::Connect(format!("json decode error: {e}")))
    }

    pub async fn probe_health(&self, timeout_sec: f64) -> bool {
        if self.tunnel.is_connected() {
            return true;
        }
        if self.config.upstream_url.is_empty() && self.mock_handler.is_none() {
            return false;
        }
        match self
            .request_bytes("GET", "/api/v1/health", "", None, Vec::new(), timeout_sec)
            .await
        {
            Ok(resp) => resp.status < 400,
            Err(_) => false,
        }
    }
}
