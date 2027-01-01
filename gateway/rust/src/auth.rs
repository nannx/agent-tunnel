use axum::http::{HeaderMap, StatusCode};
use subtle::ConstantTimeEq;

use crate::config::GatewayConfig;

#[derive(Debug, Clone)]
pub struct AuthError {
    pub status: StatusCode,
    pub detail: String,
}

#[derive(Debug, Clone)]
pub struct GatewayAuth {
    config: GatewayConfig,
}

impl GatewayAuth {
    pub fn new(config: GatewayConfig) -> Self {
        Self { config }
    }

    pub fn token_matches(&self, token: Option<&str>) -> bool {
        let Some(expected) = self.config.gateway_token.as_deref() else {
            return false;
        };
        let Some(provided) = token else {
            return false;
        };
        if expected.is_empty() || provided.is_empty() {
            return false;
        }
        let a = expected.as_bytes();
        let b = provided.as_bytes();
        a.len() == b.len() && bool::from(a.ct_eq(b))
    }

    fn get_header<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
        headers
            .get(name)
            .and_then(|v| v.to_str().ok())
            .map(str::trim)
            .filter(|s| !s.is_empty())
    }

    pub fn check_client_headers(&self, headers: &HeaderMap) -> Result<String, AuthError> {
        if self.token_matches(Self::get_header(headers, "x-gateway-token"))
            || self.token_matches(Self::get_header(headers, "x-wake-token"))
        {
            return Ok("gateway".to_string());
        }
        let login = Self::get_header(headers, "tailscale-user-login");
        if self.config.require_tailscale_header {
            let Some(user) = login else {
                return Err(AuthError {
                    status: StatusCode::UNAUTHORIZED,
                    detail: "Missing Tailscale-User-Login header".to_string(),
                });
            };
            if !self.config.allowed_logins.is_empty()
                && !self.config.allowed_logins.iter().any(|u| u == user)
            {
                return Err(AuthError {
                    status: StatusCode::FORBIDDEN,
                    detail: "Tailscale user not in allowlist".to_string(),
                });
            }
            return Ok(user.to_string());
        }
        Ok(login.unwrap_or("local").to_string())
    }

    pub fn check_worker_headers(&self, headers: &HeaderMap) -> Result<String, AuthError> {
        if self.config.gateway_token.is_some() {
            let token = Self::get_header(headers, "x-gateway-token")
                .or_else(|| Self::get_header(headers, "x-wake-token"));
            let Some(tok) = token else {
                return Err(AuthError {
                    status: StatusCode::UNAUTHORIZED,
                    detail: "Missing X-Gateway-Token".to_string(),
                });
            };
            if !self.token_matches(Some(tok)) {
                return Err(AuthError {
                    status: StatusCode::FORBIDDEN,
                    detail: "Invalid X-Gateway-Token".to_string(),
                });
            }
            return Ok("worker".to_string());
        }
        let login = Self::get_header(headers, "tailscale-user-login");
        if self.config.require_tailscale_header && login.is_none() {
            return Err(AuthError {
                status: StatusCode::UNAUTHORIZED,
                detail: "Missing Tailscale-User-Login header".to_string(),
            });
        }
        if let Some(user) = login {
            if !self.config.allowed_logins.is_empty()
                && !self.config.allowed_logins.iter().any(|u| u == user)
            {
                return Err(AuthError {
                    status: StatusCode::FORBIDDEN,
                    detail: "Tailscale user not in allowlist".to_string(),
                });
            }
            return Ok(user.to_string());
        }
        Ok("worker".to_string())
    }
}
