pub mod cache;
pub mod handlers;
pub mod rate_limit;
pub mod runner;

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use axum::middleware;
use axum::routing::{get, post};
use axum::Router;

use crate::cache::FileCache;
use crate::rate_limit::RateLimiter;
use crate::runner::{JobManager, DEFAULT_FETCH_TIMEOUT};

#[derive(Debug, Clone)]
pub struct Config {
    pub host: String,
    pub port: u16,
    pub api_token: String,
    pub repo_dir: PathBuf,
    pub data_dir: PathBuf,
    pub fetch_timeout: Duration,
}

impl Config {
    pub fn from_env() -> Self {
        let host = std::env::var("API_HOST")
            .ok()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| "127.0.0.1".to_string());
        let port = std::env::var("API_PORT")
            .ok()
            .and_then(|s| s.trim().parse::<u16>().ok())
            .unwrap_or(8080);
        let api_token = std::env::var("API_TOKEN").unwrap_or_default();

        let repo_dir = std::env::var("REPO_DIR")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(detect_repo_dir);

        let data_dir = std::env::var("MM_OUT_DIR")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| repo_dir.join("data"));

        Self {
            host,
            port,
            api_token,
            repo_dir,
            data_dir,
            fetch_timeout: DEFAULT_FETCH_TIMEOUT,
        }
    }
}

fn detect_repo_dir() -> PathBuf {
    if let Ok(cwd) = std::env::current_dir() {
        if cwd.join("scripts").join("push_data.sh").exists() {
            return cwd;
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        for ancestor in exe.ancestors() {
            if ancestor.join("scripts").join("push_data.sh").exists() {
                return ancestor.to_path_buf();
            }
        }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

#[derive(Debug, Clone)]
pub struct AppState {
    pub config: Arc<Config>,
    pub file_cache: Arc<FileCache>,
    pub rate_limiter: Arc<RateLimiter>,
    pub jobs: JobManager,
}

impl AppState {
    pub fn new(config: Config) -> Self {
        Self {
            config: Arc::new(config),
            file_cache: Arc::new(FileCache::new()),
            rate_limiter: Arc::new(RateLimiter::new()),
            jobs: JobManager::new(),
        }
    }
}

pub fn build_router(state: AppState) -> Router {
    Router::new()
        .route("/", get(handlers::get_health))
        .route("/health", get(handlers::get_health))
        .route("/api/data", get(handlers::get_data))
        .route("/api/history", get(handlers::get_history))
        .route("/api/alert-state", get(handlers::get_alert_state))
        .route("/api/alert-history", get(handlers::get_alert_history))
        .route("/api/job", get(handlers::get_job))
        .route("/api/refresh", post(handlers::post_refresh))
        .route("/api/push", post(handlers::post_push))
        .fallback(handlers::not_found)
        .method_not_allowed_fallback(handlers::not_found)
        .layer(middleware::from_fn(
            handlers::access_log_and_options_middleware,
        ))
        .with_state(state)
}
