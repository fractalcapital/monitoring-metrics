use std::net::SocketAddr;

use axum::body::{to_bytes, Body};
use axum::extract::{ConnectInfo, Request, State};
use axum::http::header::{
    ACCESS_CONTROL_ALLOW_HEADERS, ACCESS_CONTROL_ALLOW_METHODS, ACCESS_CONTROL_ALLOW_ORIGIN,
    ACCESS_CONTROL_MAX_AGE, CACHE_CONTROL, CONTENT_ENCODING, CONTENT_LENGTH, CONTENT_TYPE, ETAG,
    VARY,
};
use axum::http::{HeaderMap, Method, StatusCode};
use axum::middleware::Next;
use axum::response::Response;
use chrono::Utc;
use serde_json::{json, Value};
use subtle::ConstantTimeEq;

use crate::cache::{accepts_gzip, build_cache_entry, etag_matches};
use crate::rate_limit::client_ip;
use crate::runner::{do_push, do_refresh};
use crate::AppState;

pub const ALLOWED_ORIGIN: &str = "https://mon.infidea.app";
pub const DATA_CACHE_CONTROL: &str = "public, max-age=60, stale-while-revalidate=300";
pub const MAX_BODY_BYTES: usize = 4096;
const EMPTY_ALERT_HISTORY: &[u8] = b"{\"updated_at_utc\":null,\"events\":[]}\n";

pub async fn access_log_and_options_middleware(req: Request, next: Next) -> Response {
    let method = req.method().clone();
    let path_and_query = req
        .uri()
        .path_and_query()
        .map(|pq| pq.as_str().to_string())
        .unwrap_or_else(|| req.uri().path().to_string());
    let peer = req
        .extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0.ip().to_string())
        .unwrap_or_else(|| "127.0.0.1".to_string());

    let resp = if method == Method::OPTIONS {
        handle_options(req.headers())
    } else {
        next.run(req).await
    };

    println!("{peer} \"{method} {path_and_query}\" {}", resp.status().as_u16());
    resp
}

pub fn handle_options(headers: &HeaderMap) -> Response {
    let origin = headers
        .get("origin")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let mut builder = Response::builder().status(StatusCode::NO_CONTENT);
    if origin == ALLOWED_ORIGIN {
        builder = builder
            .header(ACCESS_CONTROL_ALLOW_ORIGIN, ALLOWED_ORIGIN)
            .header(ACCESS_CONTROL_ALLOW_METHODS, "GET, HEAD, POST, OPTIONS")
            .header(ACCESS_CONTROL_ALLOW_HEADERS, "Content-Type, X-Api-Token")
            .header(ACCESS_CONTROL_MAX_AGE, "86400");
    }
    builder
        .header(CONTENT_LENGTH, "0")
        .body(Body::empty())
        .unwrap()
}

struct RawJsonOpts<'a> {
    public_cors: bool,
    cache_control: Option<&'a str>,
    etag: Option<&'a str>,
    head_only: bool,
    content_encoding: Option<&'a str>,
    vary_encoding: bool,
}

fn send_raw_json(
    status: StatusCode,
    body: Vec<u8>,
    req_headers: &HeaderMap,
    opts: RawJsonOpts<'_>,
) -> Response {
    let content_len = body.len();
    let mut builder = Response::builder()
        .status(status)
        .header(CONTENT_TYPE, "application/json; charset=utf-8");

    if let Some(cc) = opts.cache_control {
        builder = builder.header(CACHE_CONTROL, cc);
    }
    if let Some(tag) = opts.etag {
        builder = builder.header(ETAG, tag);
    }
    if let Some(enc) = opts.content_encoding {
        builder = builder.header(CONTENT_ENCODING, enc);
    }

    let mut vary_parts: Vec<&str> = Vec::new();
    if opts.vary_encoding {
        vary_parts.push("Accept-Encoding");
    }
    if opts.public_cors {
        builder = builder.header(ACCESS_CONTROL_ALLOW_ORIGIN, "*");
    } else {
        let origin = req_headers
            .get("origin")
            .and_then(|v| v.to_str().ok())
            .unwrap_or("");
        if origin == ALLOWED_ORIGIN {
            builder = builder.header(ACCESS_CONTROL_ALLOW_ORIGIN, ALLOWED_ORIGIN);
            vary_parts.push("Origin");
        }
    }
    if !vary_parts.is_empty() {
        builder = builder.header(VARY, vary_parts.join(", "));
    }

    builder = builder.header(CONTENT_LENGTH, content_len.to_string());

    let resp_body = if opts.head_only || content_len == 0 {
        Body::empty()
    } else {
        Body::from(body)
    };
    builder.body(resp_body).unwrap()
}

fn send_json(
    status: StatusCode,
    payload: &Value,
    req_headers: &HeaderMap,
    public_cors: bool,
    cache_control: Option<&str>,
    head_only: bool,
) -> Response {
    let body = serde_json::to_vec(payload).unwrap_or_else(|_| b"{}".to_vec());
    send_raw_json(
        status,
        body,
        req_headers,
        RawJsonOpts {
            public_cors,
            cache_control,
            etag: None,
            head_only,
            content_encoding: None,
            vary_encoding: false,
        },
    )
}

pub async fn get_health(method: Method, headers: HeaderMap) -> Response {
    let now = Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string();
    send_json(
        StatusCode::OK,
        &json!({
            "ok": true,
            "service": "monitoring-api",
            "time": now,
        }),
        &headers,
        true,
        Some("no-store"),
        method == Method::HEAD,
    )
}

fn serve_data_file(
    state: &AppState,
    filename: &str,
    headers: &HeaderMap,
    head_only: bool,
    empty_default: Option<&[u8]>,
) -> Response {
    let entry = match state
        .file_cache
        .read_cached_json(&state.config.data_dir, &state.config.repo_dir, filename)
    {
        Some(e) => e,
        None => match empty_default {
            Some(default_bytes) => {
                std::sync::Arc::new(build_cache_entry(default_bytes.to_vec(), None, None))
            }
            None => {
                return send_json(
                    StatusCode::NOT_FOUND,
                    &json!({
                        "ok": false,
                        "error": format!("{filename} not found"),
                    }),
                    headers,
                    true,
                    Some("no-store"),
                    head_only,
                );
            }
        },
    };

    let ae = headers.get("accept-encoding").and_then(|v| v.to_str().ok());
    let use_gz = accepts_gzip(ae) && entry.gz.is_some();
    let etag = if use_gz {
        entry.etag_gz.as_deref().unwrap_or(&entry.etag)
    } else {
        &entry.etag
    };

    let inm = headers
        .get("if-none-match")
        .and_then(|v| v.to_str().ok())
        .map(str::trim);
    if etag_matches(inm, etag) {
        return Response::builder()
            .status(StatusCode::NOT_MODIFIED)
            .header(ETAG, etag)
            .header(CACHE_CONTROL, DATA_CACHE_CONTROL)
            .header(VARY, "Accept-Encoding")
            .header(ACCESS_CONTROL_ALLOW_ORIGIN, "*")
            .header(CONTENT_LENGTH, "0")
            .body(Body::empty())
            .unwrap();
    }

    let body = if use_gz {
        entry.gz.clone().unwrap()
    } else {
        entry.raw.clone()
    };

    send_raw_json(
        StatusCode::OK,
        body,
        headers,
        RawJsonOpts {
            public_cors: true,
            cache_control: Some(DATA_CACHE_CONTROL),
            etag: Some(etag),
            head_only,
            content_encoding: if use_gz { Some("gzip") } else { None },
            vary_encoding: true,
        },
    )
}

pub async fn get_data(State(state): State<AppState>, method: Method, headers: HeaderMap) -> Response {
    serve_data_file(&state, "data.json", &headers, method == Method::HEAD, None)
}

pub async fn get_history(
    State(state): State<AppState>,
    method: Method,
    headers: HeaderMap,
) -> Response {
    serve_data_file(
        &state,
        "history.json",
        &headers,
        method == Method::HEAD,
        None,
    )
}

pub async fn get_alert_state(
    State(state): State<AppState>,
    method: Method,
    headers: HeaderMap,
) -> Response {
    serve_data_file(
        &state,
        "alert_state.json",
        &headers,
        method == Method::HEAD,
        None,
    )
}

pub async fn get_alert_history(
    State(state): State<AppState>,
    method: Method,
    headers: HeaderMap,
) -> Response {
    serve_data_file(
        &state,
        "alert_history.json",
        &headers,
        method == Method::HEAD,
        Some(EMPTY_ALERT_HISTORY),
    )
}

pub async fn get_job(State(state): State<AppState>, method: Method, headers: HeaderMap) -> Response {
    let snap = state.jobs.snapshot();
    send_json(
        StatusCode::OK,
        &snap,
        &headers,
        false,
        Some("no-store"),
        method == Method::HEAD,
    )
}

pub async fn not_found(method: Method, headers: HeaderMap) -> Response {
    send_json(
        StatusCode::NOT_FOUND,
        &json!({
            "ok": false,
            "error": "not found",
        }),
        &headers,
        false,
        None,
        method == Method::HEAD,
    )
}

fn check_token(configured: &str, provided: &str) -> bool {
    let a = configured.as_bytes();
    let b = provided.as_bytes();
    if a.len() != b.len() {
        return false;
    }
    bool::from(a.ct_eq(b))
}

async fn validate_and_parse_post(
    state: &AppState,
    endpoint: &str,
    headers: &HeaderMap,
    peer_ip: &str,
    body: Body,
) -> Result<(String, Value), Response> {
    if state.config.api_token.is_empty() {
        return Err(send_json(
            StatusCode::INTERNAL_SERVER_ERROR,
            &json!({
                "ok": false,
                "error": "API_TOKEN not configured on the server",
            }),
            headers,
            false,
            None,
            false,
        ));
    }

    let token = headers
        .get("x-api-token")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if !check_token(&state.config.api_token, token) {
        return Err(send_json(
            StatusCode::UNAUTHORIZED,
            &json!({
                "ok": false,
                "error": "bad token",
            }),
            headers,
            false,
            None,
            false,
        ));
    }

    if let Some(cl) = headers
        .get(CONTENT_LENGTH)
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<usize>().ok())
    {
        if cl > MAX_BODY_BYTES {
            return Err(send_json(
                StatusCode::BAD_REQUEST,
                &json!({
                    "ok": false,
                    "error": "body too large",
                }),
                headers,
                false,
                None,
                false,
            ));
        }
    }

    let raw = match to_bytes(body, MAX_BODY_BYTES).await {
        Ok(b) => b,
        Err(_) => {
            return Err(send_json(
                StatusCode::BAD_REQUEST,
                &json!({
                    "ok": false,
                    "error": "body too large",
                }),
                headers,
                false,
                None,
                false,
            ));
        }
    };

    let parsed: Value = if raw.is_empty() {
        json!({})
    } else {
        match std::str::from_utf8(&raw)
            .ok()
            .and_then(|s| serde_json::from_str::<Value>(s).ok())
        {
            Some(v) if v.is_object() => v,
            _ => {
                return Err(send_json(
                    StatusCode::BAD_REQUEST,
                    &json!({
                        "ok": false,
                        "error": "bad JSON",
                    }),
                    headers,
                    false,
                    None,
                    false,
                ));
            }
        }
    };

    let ip = client_ip(headers, peer_ip);
    let _ = endpoint; // kept for clarity in caller
    Ok((ip, parsed))
}

fn extract_peer_ip(req: &Request) -> String {
    req.extensions()
        .get::<ConnectInfo<SocketAddr>>()
        .map(|ci| ci.0.ip().to_string())
        .unwrap_or_else(|| "127.0.0.1".to_string())
}

pub async fn post_refresh(State(state): State<AppState>, req: Request) -> Response {
    let peer_ip = extract_peer_ip(&req);
    let headers = req.headers().clone();
    let body = req.into_body();
    let (ip, _parsed) =
        match validate_and_parse_post(&state, "/api/refresh", &headers, &peer_ip, body).await {
            Ok(v) => v,
            Err(resp) => return resp,
        };

    if let Some(msg) = state.rate_limiter.check_and_record("/api/refresh", &ip, "") {
        return send_json(
            StatusCode::TOO_MANY_REQUESTS,
            &json!({
                "ok": false,
                "error": msg,
            }),
            &headers,
            false,
            None,
            false,
        );
    }

    let repo_dir = state.config.repo_dir.clone();
    let data_dir = state.config.data_dir.clone();
    let timeout = state.config.fetch_timeout;
    let res = state
        .jobs
        .start_job("refresh", move || do_refresh(repo_dir, data_dir, timeout));

    send_json(StatusCode::OK, &res, &headers, false, None, false)
}

pub async fn post_push(State(state): State<AppState>, req: Request) -> Response {
    let peer_ip = extract_peer_ip(&req);
    let headers = req.headers().clone();
    let body = req.into_body();
    let (ip, parsed) =
        match validate_and_parse_post(&state, "/api/push", &headers, &peer_ip, body).await {
            Ok(v) => v,
            Err(resp) => return resp,
        };

    let channels: Vec<String> = parsed
        .get("channels")
        .and_then(Value::as_array)
        .map(|arr| {
            arr.iter()
                .filter_map(|v| match v {
                    Value::String(s) => Some(s.to_ascii_lowercase()),
                    _ => None,
                })
                .filter(|c| c == "feishu" || c == "bark")
                .collect()
        })
        .unwrap_or_default();

    let scope = if channels.is_empty() {
        "both".to_string()
    } else {
        let mut sorted = channels.clone();
        sorted.sort();
        sorted.join(",")
    };

    if let Some(msg) = state
        .rate_limiter
        .check_and_record("/api/push", &ip, &scope)
    {
        return send_json(
            StatusCode::TOO_MANY_REQUESTS,
            &json!({
                "ok": false,
                "error": msg,
            }),
            &headers,
            false,
            None,
            false,
        );
    }

    let mode = parsed
        .get("mode")
        .and_then(|v| match v {
            Value::String(s) => Some(s.to_ascii_lowercase()),
            _ => None,
        })
        .unwrap_or_default();

    let res = do_push(
        &state.config.repo_dir,
        &state.config.data_dir,
        &mode,
        &channels,
        state.config.fetch_timeout,
    )
    .await;

    send_json(StatusCode::OK, &res, &headers, false, None, false)
}
