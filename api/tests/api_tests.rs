use std::io::Read;
use std::net::SocketAddr;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use axum::body::Body;
use axum::extract::ConnectInfo;
use axum::http::{HeaderMap, HeaderValue, Method, Request, StatusCode};
use flate2::read::GzDecoder;
use http_body_util::BodyExt;
use serde_json::{json, Value};
use tempfile::TempDir;
use tower::ServiceExt;

use monitoring_api::cache::{accepts_gzip, etag_matches};
use monitoring_api::handlers::ALLOWED_ORIGIN;
use monitoring_api::rate_limit::{client_ip, RateLimiter};
use monitoring_api::runner::{parse_push_results, run_command, tail_chars};
use monitoring_api::{build_router, AppState, Config};

fn make_state(repo_dir: PathBuf, data_dir: PathBuf, token: &str) -> AppState {
    AppState::new(Config {
        host: "127.0.0.1".to_string(),
        port: 0,
        api_token: token.to_string(),
        repo_dir,
        data_dir,
        fetch_timeout: Duration::from_secs(10),
    })
}

async fn send(
    app: axum::Router,
    method: Method,
    uri: &str,
    headers: &[(&str, &str)],
    body: Vec<u8>,
) -> (StatusCode, HeaderMap, Vec<u8>) {
    let mut builder = Request::builder().method(method).uri(uri);
    for (k, v) in headers {
        builder = builder.header(*k, *v);
    }
    let req = builder.body(Body::from(body)).unwrap();
    let resp = app.oneshot(req).await.unwrap();
    let status = resp.status();
    let hdrs = resp.headers().clone();
    let bytes = resp.into_body().collect().await.unwrap().to_bytes().to_vec();
    (status, hdrs, bytes)
}

#[test]
fn test_client_ip_prefers_cf_connecting_ip() {
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-forwarded-for",
        HeaderValue::from_static("1.2.3.4, 9.9.9.9"),
    );
    headers.insert("cf-connecting-ip", HeaderValue::from_static(" 203.0.113.7 "));
    assert_eq!(client_ip(&headers, "127.0.0.1"), "203.0.113.7");

    let mut only_xff = HeaderMap::new();
    only_xff.insert("x-forwarded-for", HeaderValue::from_static("1.2.3.4"));
    assert_eq!(client_ip(&only_xff, "127.0.0.1"), "127.0.0.1");
}

#[test]
fn test_rate_limit_per_scope_and_windows() {
    let rl = RateLimiter::new();
    let t0 = 1_700_000_000.0;

    // First call allowed
    assert_eq!(rl.check_and_record_at("/api/push", "10.0.0.1", "feishu", t0), None);
    // Same scope within 60s -> blocked
    assert!(rl
        .check_and_record_at("/api/push", "10.0.0.1", "feishu", t0 + 10.0)
        .unwrap()
        .contains("per minute"));
    // Different channel scope -> allowed
    assert_eq!(
        rl.check_and_record_at("/api/push", "10.0.0.1", "bark", t0 + 10.0),
        None
    );
    // After 61s -> allowed again
    assert_eq!(
        rl.check_and_record_at("/api/push", "10.0.0.1", "feishu", t0 + 61.0),
        None
    );

    // Exhaust per-day IP limit (10/day for /api/push)
    let rl_day = RateLimiter::new();
    for i in 0..10 {
        assert_eq!(
            rl_day.check_and_record_at("/api/push", "10.0.0.2", "feishu", t0 + (i as f64) * 120.0),
            None
        );
    }
    assert!(rl_day
        .check_and_record_at("/api/push", "10.0.0.2", "feishu", t0 + 10.0 * 120.0)
        .unwrap()
        .contains("daily limit reached (10/day)"));

    // After 86401s, oldest entries expire
    assert_eq!(
        rl_day.check_and_record_at("/api/push", "10.0.0.2", "feishu", t0 + 86_401.0),
        None
    );

    // Global daily limit (20/day for /api/push)
    let rl_global = RateLimiter::new();
    for i in 0..20 {
        let ip = format!("10.0.1.{i}");
        assert_eq!(
            rl_global.check_and_record_at("/api/push", &ip, "both", t0),
            None
        );
    }
    assert!(rl_global
        .check_and_record_at("/api/push", "10.0.2.1", "both", t0)
        .unwrap()
        .contains("daily limit reached (20/day)"));
}

#[test]
fn test_parse_push_results_and_tail_chars() {
    let out = "some log\n  manual push status (feishu,bark): feishu=True bark=False\n";
    let res = parse_push_results(out).unwrap();
    assert_eq!(res.get("feishu"), Some(&true));
    assert_eq!(res.get("bark"), Some(&false));

    let out_test = "manual push test (feishu): feishu=True\r\n";
    let res2 = parse_push_results(out_test).unwrap();
    assert_eq!(res2.get("feishu"), Some(&true));
    assert_eq!(res2.get("bark"), None);

    assert!(parse_push_results("no match here").is_none());

    // UTF-8 safe tail slicing
    assert_eq!(tail_chars("你好世界abc", 4), "界abc");
    assert_eq!(tail_chars("short", 300), "short");
}

#[test]
fn test_accepts_gzip_and_etag_matches() {
    assert!(accepts_gzip(Some("gzip, deflate, br")));
    assert!(accepts_gzip(Some("br, GZIP;q=0.8")));
    assert!(!accepts_gzip(Some("gzip;q=0")));
    assert!(!accepts_gzip(Some("deflate, gzip;q=0.0")));
    assert!(!accepts_gzip(Some("br, deflate")));
    assert!(!accepts_gzip(None));

    assert!(etag_matches(Some("\"abc123\""), "\"abc123\""));
    assert!(etag_matches(Some("W/\"abc123\""), "\"abc123\""));
    assert!(etag_matches(Some("\"other\", \"abc123\""), "\"abc123\""));
    assert!(etag_matches(Some("*"), "\"abc123\""));
    assert!(!etag_matches(Some("\"other\""), "\"abc123\""));
    assert!(!etag_matches(None, "\"abc123\""));
}

#[tokio::test]
async fn test_run_timeout_kills_process_group() {
    let td = TempDir::new().unwrap();
    let out = run_command(
        "bash",
        &["-c", "sleep 30 & wait"],
        td.path(),
        &[],
        Duration::from_millis(400),
    )
    .await;
    assert!(out.code.is_none());
    assert!(out.stderr.contains("timed out"));
}

#[tokio::test]
async fn test_health_options_and_not_found() {
    let td = TempDir::new().unwrap();
    let state = make_state(td.path().to_path_buf(), td.path().to_path_buf(), "secret");
    let app = build_router(state);

    let (st, hdrs, body) = send(app.clone(), Method::GET, "/health", &[], vec![]).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(hdrs.get("access-control-allow-origin").unwrap(), "*");
    assert_eq!(hdrs.get("cache-control").unwrap(), "no-store");
    let v: Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(v["ok"], true);
    assert_eq!(v["service"], "monitoring-api");
    assert!(v["time"].as_str().unwrap().ends_with('Z'));

    let (st_h, hdrs_h, body_h) = send(app.clone(), Method::HEAD, "/", &[], vec![]).await;
    assert_eq!(st_h, StatusCode::OK);
    assert!(body_h.is_empty());
    assert!(hdrs_h
        .get("content-length")
        .unwrap()
        .to_str()
        .unwrap()
        .parse::<usize>()
        .unwrap()
        > 0);

    // OPTIONS with allowed Origin
    let (st_opt, hdrs_opt, body_opt) = send(
        app.clone(),
        Method::OPTIONS,
        "/api/push",
        &[("origin", ALLOWED_ORIGIN)],
        vec![],
    )
    .await;
    assert_eq!(st_opt, StatusCode::NO_CONTENT);
    assert!(body_opt.is_empty());
    assert_eq!(
        hdrs_opt.get("access-control-allow-origin").unwrap(),
        ALLOWED_ORIGIN
    );
    assert_eq!(
        hdrs_opt.get("access-control-allow-methods").unwrap(),
        "GET, HEAD, POST, OPTIONS"
    );
    assert_eq!(
        hdrs_opt.get("access-control-allow-headers").unwrap(),
        "Content-Type, X-Api-Token"
    );
    assert_eq!(hdrs_opt.get("access-control-max-age").unwrap(), "86400");

    // OPTIONS with untrusted Origin
    let (st_opt2, hdrs_opt2, _) = send(
        app.clone(),
        Method::OPTIONS,
        "/api/push",
        &[("origin", "https://evil.example")],
        vec![],
    )
    .await;
    assert_eq!(st_opt2, StatusCode::NO_CONTENT);
    assert!(hdrs_opt2.get("access-control-allow-origin").is_none());

    // Method mismatch -> 404 JSON (matches api_server.py)
    let (st_404, _, body_404) = send(app.clone(), Method::GET, "/api/refresh", &[], vec![]).await;
    assert_eq!(st_404, StatusCode::NOT_FOUND);
    assert_eq!(
        serde_json::from_slice::<Value>(&body_404).unwrap(),
        json!({"ok": false, "error": "not found"})
    );

    let (st_404_post, _, _) = send(app, Method::POST, "/api/data", &[], vec![]).await;
    assert_eq!(st_404_post, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn test_data_endpoints_etag_304_head_gzip_fallback_and_corrupt() {
    let td = TempDir::new().unwrap();
    let repo_dir = td.path().join("repo");
    let data_dir = td.path().join("runtime");
    std::fs::create_dir_all(repo_dir.join("data")).unwrap();
    std::fs::create_dir_all(&data_dir).unwrap();

    let data_path = data_dir.join("data.json");
    let state_path = data_dir.join("alert_state.json");
    std::fs::write(
        &data_path,
        serde_json::to_string(&json!({"updated_at_utc": "2026-11-26T00:00:00Z", "v": 1})).unwrap(),
    )
    .unwrap();
    std::fs::write(
        &state_path,
        serde_json::to_string(&json!({"updated_at_utc": "2026-11-26T00:00:00Z", "alerts": {}}))
            .unwrap(),
    )
    .unwrap();

    let app_state = make_state(repo_dir.clone(), data_dir.clone(), "secret");
    let app = build_router(app_state);

    // GET /api/data with query string
    let (st, hdrs, raw) = send(app.clone(), Method::GET, "/api/data?t=123", &[], vec![]).await;
    assert_eq!(st, StatusCode::OK);
    let body: Value = serde_json::from_slice(&raw).unwrap();
    assert_eq!(body["v"], 1);
    assert_eq!(hdrs.get("access-control-allow-origin").unwrap(), "*");
    assert!(hdrs
        .get("cache-control")
        .unwrap()
        .to_str()
        .unwrap()
        .contains("max-age=60"));
    let etag = hdrs.get("etag").unwrap().to_str().unwrap().to_string();
    assert_eq!(etag.len(), 18); // 16 hex chars + 2 quotes

    // Conditional GET -> 304 Not Modified (exact and weak)
    let (st304, hdrs304, raw304) = send(
        app.clone(),
        Method::GET,
        "/api/data",
        &[("if-none-match", &etag)],
        vec![],
    )
    .await;
    assert_eq!(st304, StatusCode::NOT_MODIFIED);
    assert_eq!(hdrs304.get("etag").unwrap(), etag.as_str());
    assert!(raw304.is_empty());

    let weak = format!("W/{etag}");
    let (st304w, _, _) = send(
        app.clone(),
        Method::GET,
        "/api/data",
        &[("if-none-match", &weak)],
        vec![],
    )
    .await;
    assert_eq!(st304w, StatusCode::NOT_MODIFIED);

    // HEAD returns 200 with Content-Length == raw.len() and empty body
    let (st_h, hdrs_h, raw_h) = send(app.clone(), Method::HEAD, "/api/data", &[], vec![]).await;
    assert_eq!(st_h, StatusCode::OK);
    assert_eq!(hdrs_h.get("etag").unwrap(), etag.as_str());
    assert_eq!(
        hdrs_h
            .get("content-length")
            .unwrap()
            .to_str()
            .unwrap()
            .parse::<usize>()
            .unwrap(),
        raw.len()
    );
    assert!(raw_h.is_empty());

    // /api/alert-state
    let (st_s, hdrs_s, raw_s) =
        send(app.clone(), Method::GET, "/api/alert-state", &[], vec![]).await;
    assert_eq!(st_s, StatusCode::OK);
    assert_eq!(hdrs_s.get("access-control-allow-origin").unwrap(), "*");
    assert_eq!(
        serde_json::from_slice::<Value>(&raw_s).unwrap()["alerts"],
        json!({})
    );

    // Corrupt primary data.json -> falls back to repo_dir/data/data.json if present
    std::fs::write(repo_dir.join("data").join("data.json"), r#"{"v":99}"#).unwrap();
    std::fs::write(&data_path, "{broken json").unwrap();
    let (st_fb, _, raw_fb) = send(app.clone(), Method::GET, "/api/data", &[], vec![]).await;
    assert_eq!(st_fb, StatusCode::OK);
    assert_eq!(serde_json::from_slice::<Value>(&raw_fb).unwrap()["v"], 99);

    // Corrupt both -> 404
    std::fs::remove_file(repo_dir.join("data").join("data.json")).unwrap();
    let (st_bad, _, _) = send(app.clone(), Method::GET, "/api/data", &[], vec![]).await;
    assert_eq!(st_bad, StatusCode::NOT_FOUND);

    // Large payload (> 512 bytes) gzip negotiation
    let series: Vec<Value> = (0..60)
        .map(|i| {
            json!({
                "date": format!("2026-01-{:02}", (i % 28) + 1),
                "value": 20.0 + (i as f64) * 0.1
            })
        })
        .collect();
    std::fs::write(
        data_dir.join("history.json"),
        serde_json::to_string(&json!({
            "updated_at_utc": "2026-11-26T00:00:00Z",
            "keep": 252,
            "series": { "vix": series }
        }))
        .unwrap(),
    )
    .unwrap();

    let (st_gz, hdr_gz, raw_gz) = send(
        app.clone(),
        Method::GET,
        "/api/history",
        &[("accept-encoding", "gzip, deflate")],
        vec![],
    )
    .await;
    assert_eq!(st_gz, StatusCode::OK);
    assert_eq!(hdr_gz.get("content-encoding").unwrap(), "gzip");
    assert!(hdr_gz
        .get("vary")
        .unwrap()
        .to_str()
        .unwrap()
        .contains("Accept-Encoding"));
    let etag_gz = hdr_gz.get("etag").unwrap().to_str().unwrap().to_string();
    assert!(etag_gz.ends_with("-gz\""));

    let mut dec = GzDecoder::new(&raw_gz[..]);
    let mut plain = String::new();
    dec.read_to_string(&mut plain).unwrap();
    let decoded: Value = serde_json::from_str(&plain).unwrap();
    assert_eq!(decoded["series"]["vix"].as_array().unwrap().len(), 60);

    // gzip;q=0 -> uncompressed
    let (st_no_gz, hdr_no_gz, _) = send(
        app.clone(),
        Method::GET,
        "/api/history",
        &[("accept-encoding", "gzip;q=0")],
        vec![],
    )
    .await;
    assert_eq!(st_no_gz, StatusCode::OK);
    assert!(hdr_no_gz.get("content-encoding").is_none());

    // 304 on gzip ETag
    let (st_gz_304, _, raw_gz_304) = send(
        app.clone(),
        Method::GET,
        "/api/history",
        &[("accept-encoding", "gzip"), ("if-none-match", &etag_gz)],
        vec![],
    )
    .await;
    assert_eq!(st_gz_304, StatusCode::NOT_MODIFIED);
    assert!(raw_gz_304.is_empty());

    // HEAD with gzip returns compressed Content-Length and empty body
    let (st_gz_h, hdr_gz_h, raw_gz_h) = send(
        app.clone(),
        Method::HEAD,
        "/api/history",
        &[("accept-encoding", "gzip")],
        vec![],
    )
    .await;
    assert_eq!(st_gz_h, StatusCode::OK);
    assert_eq!(hdr_gz_h.get("content-encoding").unwrap(), "gzip");
    assert_eq!(
        hdr_gz_h
            .get("content-length")
            .unwrap()
            .to_str()
            .unwrap()
            .parse::<usize>()
            .unwrap(),
        raw_gz.len()
    );
    assert!(raw_gz_h.is_empty());

    // /api/alert-history default when absent, then real file when present
    let (st_ah0, _, raw_ah0) =
        send(app.clone(), Method::GET, "/api/alert-history", &[], vec![]).await;
    assert_eq!(st_ah0, StatusCode::OK);
    assert_eq!(
        serde_json::from_slice::<Value>(&raw_ah0).unwrap()["events"],
        json!([])
    );

    std::fs::write(
        data_dir.join("alert_history.json"),
        serde_json::to_string(&json!({
            "updated_at_utc": "2026-11-26T00:00:00Z",
            "events": [{"key": "vix", "event": "triggered"}]
        }))
        .unwrap(),
    )
    .unwrap();
    let (st_ah1, _, raw_ah1) = send(app, Method::GET, "/api/alert-history", &[], vec![]).await;
    assert_eq!(st_ah1, StatusCode::OK);
    assert_eq!(
        serde_json::from_slice::<Value>(&raw_ah1).unwrap()["events"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
}

#[tokio::test]
async fn test_post_auth_validation_push_and_refresh_jobs() {
    let td = TempDir::new().unwrap();
    let repo_dir = td.path().join("repo");
    let data_dir = td.path().join("runtime");
    std::fs::create_dir_all(repo_dir.join("scripts")).unwrap();
    std::fs::create_dir_all(&data_dir).unwrap();

    // Mock scripts/fetch_dashboard.py
    let mock_fetch = repo_dir.join("scripts").join("fetch_dashboard.py");
    std::fs::write(
        &mock_fetch,
        r#"import os, sys
mode = os.environ.get("MANUAL_PUSH", "")
ch = os.environ.get("MANUAL_CHANNELS", "")
if mode == "test":
    print(f"manual push test ({ch}): feishu=False bark=False")
else:
    parts = " ".join(f"{c}=True" for c in ch.split(",") if c)
    print(f"manual push status ({ch}): {parts}")
"#,
    )
    .unwrap();

    // Mock scripts/push_data.sh
    let mock_push_sh = repo_dir.join("scripts").join("push_data.sh");
    std::fs::write(
        &mock_push_sh,
        r#"#!/bin/bash
sleep 0.25
printf '{"ok_marker":true}' > "$MM_OUT_DIR/data.json"
printf '{"alerts":{}}' > "$MM_OUT_DIR/alert_state.json"
printf '{"events":[]}' > "$MM_OUT_DIR/alert_history.json"
echo "FETCH_OK"
"#,
    )
    .unwrap();
    std::fs::set_permissions(&mock_push_sh, std::fs::Permissions::from_mode(0o755)).unwrap();

    // 1. Unconfigured API_TOKEN -> 500
    let app_no_tok = build_router(make_state(repo_dir.clone(), data_dir.clone(), ""));
    let (st_500, _, _) = send(app_no_tok, Method::POST, "/api/refresh", &[], vec![]).await;
    assert_eq!(st_500, StatusCode::INTERNAL_SERVER_ERROR);

    let app = build_router(make_state(repo_dir, data_dir, "tok-123"));

    // 2. Bad token -> 401
    let (st_401, _, _) = send(
        app.clone(),
        Method::POST,
        "/api/push",
        &[("x-api-token", "wrong")],
        b"{}".to_vec(),
    )
    .await;
    assert_eq!(st_401, StatusCode::UNAUTHORIZED);

    // 3. Oversized body -> 400
    let (st_big, _, body_big) = send(
        app.clone(),
        Method::POST,
        "/api/push",
        &[("x-api-token", "tok-123")],
        vec![b'a'; 5000],
    )
    .await;
    assert_eq!(st_big, StatusCode::BAD_REQUEST);
    assert_eq!(
        serde_json::from_slice::<Value>(&body_big).unwrap()["error"],
        "body too large"
    );

    // 4. Bad JSON -> 400
    let (st_bad_json, _, body_bad_json) = send(
        app.clone(),
        Method::POST,
        "/api/push",
        &[("x-api-token", "tok-123")],
        b"{not json".to_vec(),
    )
    .await;
    assert_eq!(st_bad_json, StatusCode::BAD_REQUEST);
    assert_eq!(
        serde_json::from_slice::<Value>(&body_bad_json).unwrap()["error"],
        "bad JSON"
    );

    // 5. POST /api/push status for feishu -> ok: true, private CORS on allowed origin
    let (st_push, hdr_push, body_push) = send(
        app.clone(),
        Method::POST,
        "/api/push",
        &[
            ("x-api-token", "tok-123"),
            ("cf-connecting-ip", "198.51.100.10"),
            ("origin", ALLOWED_ORIGIN),
        ],
        br#"{"mode":"status","channels":["feishu"]}"#.to_vec(),
    )
    .await;
    assert_eq!(st_push, StatusCode::OK);
    assert_eq!(
        hdr_push.get("access-control-allow-origin").unwrap(),
        ALLOWED_ORIGIN
    );
    assert_eq!(hdr_push.get("vary").unwrap(), "Origin");
    let v_push: Value = serde_json::from_slice(&body_push).unwrap();
    assert_eq!(v_push["ok"], true);
    assert_eq!(v_push["feishu"], true);
    assert_eq!(v_push["bark"], Value::Null);

    // Same IP + same channel immediately -> 429
    let (st_429, _, _) = send(
        app.clone(),
        Method::POST,
        "/api/push",
        &[
            ("x-api-token", "tok-123"),
            ("cf-connecting-ip", "198.51.100.10"),
        ],
        br#"{"mode":"status","channels":["feishu"]}"#.to_vec(),
    )
    .await;
    assert_eq!(st_429, StatusCode::TOO_MANY_REQUESTS);

    // Same IP + different channel (bark) -> allowed!
    let (st_bark, _, body_bark) = send(
        app.clone(),
        Method::POST,
        "/api/push",
        &[
            ("x-api-token", "tok-123"),
            ("cf-connecting-ip", "198.51.100.10"),
        ],
        br#"{"mode":"status","channels":["bark"]}"#.to_vec(),
    )
    .await;
    assert_eq!(st_bark, StatusCode::OK);
    let v_bark: Value = serde_json::from_slice(&body_bark).unwrap();
    assert_eq!(v_bark["ok"], true);
    assert_eq!(v_bark["bark"], true);

    // All channels failed -> ok: false with error message
    let (st_fail, _, body_fail) = send(
        app.clone(),
        Method::POST,
        "/api/push",
        &[
            ("x-api-token", "tok-123"),
            ("cf-connecting-ip", "198.51.100.11"),
        ],
        br#"{"mode":"test"}"#.to_vec(),
    )
    .await;
    assert_eq!(st_fail, StatusCode::OK);
    let v_fail: Value = serde_json::from_slice(&body_fail).unwrap();
    assert_eq!(v_fail["ok"], false);
    assert!(v_fail["error"]
        .as_str()
        .unwrap()
        .contains("all requested channels failed"));

    // 6. POST /api/refresh async job + concurrent guard + /api/job polling
    let (st_ref, _, body_ref) = send(
        app.clone(),
        Method::POST,
        "/api/refresh",
        &[
            ("x-api-token", "tok-123"),
            ("cf-connecting-ip", "198.51.100.20"),
        ],
        vec![],
    )
    .await;
    assert_eq!(st_ref, StatusCode::OK);
    assert_eq!(
        serde_json::from_slice::<Value>(&body_ref).unwrap(),
        json!({"ok": true, "status": "started", "job": "refresh"})
    );

    // Concurrent refresh from another IP -> already running
    let (st_ref2, _, body_ref2) = send(
        app.clone(),
        Method::POST,
        "/api/refresh",
        &[
            ("x-api-token", "tok-123"),
            ("cf-connecting-ip", "198.51.100.21"),
        ],
        vec![],
    )
    .await;
    assert_eq!(st_ref2, StatusCode::OK);
    assert_eq!(
        serde_json::from_slice::<Value>(&body_ref2).unwrap(),
        json!({"ok": false, "error": "a refresh job is already running"})
    );

    // Poll /api/job until completion
    let mut final_job = Value::Null;
    for _ in 0..40 {
        let (st_j, _, body_j) = send(app.clone(), Method::GET, "/api/job", &[], vec![]).await;
        assert_eq!(st_j, StatusCode::OK);
        let snap: Value = serde_json::from_slice(&body_j).unwrap();
        if snap["running"].is_null() && !snap["last_result"].is_null() {
            final_job = snap;
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    assert_eq!(final_job["last_result"]["ok"], true);
    assert_eq!(final_job["last_result"]["data"]["ok_marker"], true);
    assert!(final_job["last_result"]["alert_state"].is_object());
    assert!(final_job["last_result"]["alert_history"].is_object());
}

#[tokio::test]
async fn test_connect_info_peer_ip_rate_limiting_and_cache_hit() {
    let td = TempDir::new().unwrap();
    let repo_dir = td.path().join("repo");
    let data_dir = td.path().join("runtime");
    std::fs::create_dir_all(repo_dir.join("scripts")).unwrap();
    std::fs::create_dir_all(&data_dir).unwrap();

    // Verify FileCache returns identical Arc on cache hit and invalidates on update
    let data_path = data_dir.join("data.json");
    std::fs::write(&data_path, r#"{"v":1}"#).unwrap();
    let state = make_state(repo_dir, data_dir.clone(), "secret");

    let e1 = state
        .file_cache
        .read_cached_json(&state.config.data_dir, &state.config.repo_dir, "data.json")
        .unwrap();
    let e2 = state
        .file_cache
        .read_cached_json(&state.config.data_dir, &state.config.repo_dir, "data.json")
        .unwrap();
    assert!(Arc::ptr_eq(&e1, &e2), "unchanged file should hit cache");

    std::fs::write(&data_path, r#"{"v":2,"updated":true}"#).unwrap();
    let e3 = state
        .file_cache
        .read_cached_json(&state.config.data_dir, &state.config.repo_dir, "data.json")
        .unwrap();
    assert!(!Arc::ptr_eq(&e1, &e3), "modified file should invalidate cache");
    assert_ne!(e1.etag, e3.etag);

    // Verify ConnectInfo peer IP is used when CF-Connecting-IP is absent (and XFF is ignored)
    let app = build_router(state);
    let mut req1 = Request::builder()
        .method(Method::POST)
        .uri("/api/push")
        .header("x-api-token", "secret")
        .header("x-forwarded-for", "1.1.1.1")
        .body(Body::from(r#"{"mode":"invalid"}"#))
        .unwrap();
    req1.extensions_mut()
        .insert(ConnectInfo("203.0.113.55:44321".parse::<SocketAddr>().unwrap()));
    let resp1 = app.clone().oneshot(req1).await.unwrap();
    assert_eq!(resp1.status(), StatusCode::OK);

    // Same peer IP with different spoofed XFF -> still rate-limited (429)
    let mut req2 = Request::builder()
        .method(Method::POST)
        .uri("/api/push")
        .header("x-api-token", "secret")
        .header("x-forwarded-for", "2.2.2.2")
        .body(Body::from(r#"{"mode":"invalid"}"#))
        .unwrap();
    req2.extensions_mut()
        .insert(ConnectInfo("203.0.113.55:44322".parse::<SocketAddr>().unwrap()));
    let resp2 = app.oneshot(req2).await.unwrap();
    assert_eq!(resp2.status(), StatusCode::TOO_MANY_REQUESTS);
}
