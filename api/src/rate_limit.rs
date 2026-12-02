use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{SystemTime, UNIX_EPOCH};

use axum::http::HeaderMap;

/// (calls per 60s per IP+scope, calls per day per IP+scope, calls per day global)
#[derive(Debug, Clone, Copy)]
pub struct EndpointLimit {
    pub per_min: usize,
    pub per_day: usize,
    pub global_day: usize,
}

pub fn limit_for_endpoint(endpoint: &str) -> Option<EndpointLimit> {
    match endpoint {
        "/api/refresh" => Some(EndpointLimit {
            per_min: 1,
            per_day: 30,
            global_day: 60,
        }),
        "/api/push" => Some(EndpointLimit {
            per_min: 1,
            per_day: 10,
            global_day: 20,
        }),
        _ => None,
    }
}

/// Extract the real client IP for rate limiting.
///
/// Behind Cloudflare Tunnel the TCP peer is always cloudflared on 127.0.0.1.
/// Cloudflare overwrites `CF-Connecting-IP` with the real client IP (unlike
/// `X-Forwarded-For`, whose leftmost entry a client can spoof). Fall back to
/// the peer address for direct local access.
pub fn client_ip(headers: &HeaderMap, peer_ip: &str) -> String {
    if let Some(val) = headers.get("cf-connecting-ip").and_then(|v| v.to_str().ok()) {
        let trimmed = val.trim();
        if !trimmed.is_empty() {
            return trimmed.to_string();
        }
    }
    peer_ip.to_string()
}

#[derive(Debug, Default)]
struct RateState {
    hits: HashMap<(String, String, String), Vec<f64>>,
    global_hits: HashMap<String, Vec<f64>>,
}

#[derive(Debug, Default)]
pub struct RateLimiter {
    state: Mutex<RateState>,
}

impl RateLimiter {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn clear(&self) {
        let mut guard = self.state.lock().unwrap();
        guard.hits.clear();
        guard.global_hits.clear();
    }

    pub fn check_and_record(&self, endpoint: &str, ip: &str, scope: &str) -> Option<String> {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs_f64())
            .unwrap_or(0.0);
        self.check_and_record_at(endpoint, ip, scope, now)
    }

    pub fn check_and_record_at(
        &self,
        endpoint: &str,
        ip: &str,
        scope: &str,
        now: f64,
    ) -> Option<String> {
        let limit = limit_for_endpoint(endpoint)?;
        let mut guard = self.state.lock().unwrap();

        let key = (endpoint.to_string(), ip.to_string(), scope.to_string());
        let mut ts: Vec<f64> = guard
            .hits
            .get(&key)
            .map(|v| v.iter().copied().filter(|&t| now - t < 86_400.0).collect())
            .unwrap_or_default();

        let in_last_min = ts.iter().filter(|&&t| now - t < 60.0).count();
        if in_last_min >= limit.per_min {
            return Some(format!(
                "too fast: at most {} call(s) per minute",
                limit.per_min
            ));
        }
        if ts.len() >= limit.per_day {
            return Some(format!("daily limit reached ({}/day)", limit.per_day));
        }

        let mut gts: Vec<f64> = guard
            .global_hits
            .get(endpoint)
            .map(|v| v.iter().copied().filter(|&t| now - t < 86_400.0).collect())
            .unwrap_or_default();

        if gts.len() >= limit.global_day {
            return Some(format!("daily limit reached ({}/day)", limit.global_day));
        }

        ts.push(now);
        guard.hits.insert(key, ts);
        gts.push(now);
        guard.global_hits.insert(endpoint.to_string(), gts);

        None
    }
}
