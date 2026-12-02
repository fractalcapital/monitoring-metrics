use std::collections::HashMap;
use std::io::Write;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use flate2::write::GzEncoder;
use flate2::Compression;
use sha2::{Digest, Sha256};

pub const GZIP_MIN_BYTES: usize = 512;

#[derive(Debug, Clone)]
pub struct CacheEntry {
    pub mtime_ns: Option<i128>,
    pub size: Option<u64>,
    pub raw: Vec<u8>,
    pub gz: Option<Vec<u8>>,
    pub etag: String,
    pub etag_gz: Option<String>,
}

#[derive(Debug, Default)]
pub struct FileCache {
    entries: Mutex<HashMap<PathBuf, Arc<CacheEntry>>>,
}

impl FileCache {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn clear(&self) {
        self.entries.lock().unwrap().clear();
    }

    /// Read and cache a validated JSON file by `(mtime_ns, size)` to avoid repeat I/O and parsing.
    /// Checks `data_dir/filename` first, then falls back to `repo_dir/data/filename`.
    pub fn read_cached_json(
        &self,
        data_dir: &Path,
        repo_dir: &Path,
        filename: &str,
    ) -> Option<Arc<CacheEntry>> {
        let primary = data_dir.join(filename);
        let fallback = repo_dir.join("data").join(filename);
        let mut candidates = vec![primary];
        if fallback != candidates[0] {
            candidates.push(fallback);
        }

        for path in candidates {
            let meta = match std::fs::metadata(&path) {
                Ok(m) => m,
                Err(_) => {
                    self.entries.lock().unwrap().remove(&path);
                    continue;
                }
            };

            let mtime_ns =
                (meta.mtime() as i128) * 1_000_000_000 + (meta.mtime_nsec() as i128);
            let size = meta.len();

            {
                let guard = self.entries.lock().unwrap();
                if let Some(cached) = guard.get(&path) {
                    if cached.mtime_ns == Some(mtime_ns) && cached.size == Some(size) {
                        return Some(Arc::clone(cached));
                    }
                }
            }

            let raw = match std::fs::read(&path) {
                Ok(bytes) => bytes,
                Err(_) => {
                    self.entries.lock().unwrap().remove(&path);
                    continue;
                }
            };

            // Ensure valid UTF-8 and valid JSON so a corrupted file never gets served as 200.
            let valid = std::str::from_utf8(&raw)
                .ok()
                .and_then(|s| serde_json::from_str::<serde::de::IgnoredAny>(s).ok())
                .is_some();
            if !valid {
                self.entries.lock().unwrap().remove(&path);
                continue;
            }

            let entry = Arc::new(build_cache_entry(raw, Some(mtime_ns), Some(size)));
            self.entries
                .lock()
                .unwrap()
                .insert(path, Arc::clone(&entry));
            return Some(entry);
        }

        None
    }
}

pub fn build_cache_entry(
    raw: Vec<u8>,
    mtime_ns: Option<i128>,
    size: Option<u64>,
) -> CacheEntry {
    let hash = Sha256::digest(&raw);
    let mut digest = String::with_capacity(16);
    for b in &hash[..8] {
        use std::fmt::Write as _;
        let _ = write!(&mut digest, "{b:02x}");
    }

    let gz = if raw.len() >= GZIP_MIN_BYTES {
        let mut encoder = GzEncoder::new(Vec::new(), Compression::new(6));
        if encoder.write_all(&raw).is_ok() {
            encoder.finish().ok()
        } else {
            None
        }
    } else {
        None
    };

    let etag = format!("\"{digest}\"");
    let etag_gz = gz.as_ref().map(|_| format!("\"{digest}-gz\""));

    CacheEntry {
        mtime_ns,
        size,
        raw,
        gz,
        etag,
        etag_gz,
    }
}

pub fn accepts_gzip(accept_encoding: Option<&str>) -> bool {
    let ae = match accept_encoding {
        Some(v) => v.to_ascii_lowercase(),
        None => return false,
    };
    if !ae.contains("gzip") {
        return false;
    }
    for part in ae.split(',') {
        let mut segs = part.split(';').map(str::trim);
        if let Some(coding) = segs.next() {
            if coding == "gzip" {
                for param in segs {
                    if let Some(q_str) = param.strip_prefix("q=") {
                        if let Ok(q) = q_str.parse::<f64>() {
                            if q <= 0.0 {
                                return false;
                            }
                        }
                    }
                }
                return true;
            }
        }
    }
    false
}

pub fn etag_matches(if_none_match: Option<&str>, etag: &str) -> bool {
    let inm = match if_none_match {
        Some(v) if !v.is_empty() => v,
        _ => return false,
    };
    if etag.is_empty() {
        return false;
    }
    let weak = format!("W/{etag}");
    for part in inm.split(',') {
        let tag = part.trim();
        if tag == "*" || tag == etag || tag == weak {
            return true;
        }
    }
    false
}
