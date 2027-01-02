use std::path::{Component, Path, PathBuf};
use std::time::{Duration, SystemTime};

use axum::body::Body;
use futures_util::StreamExt;
use serde::Serialize;
use sha2::{Digest, Sha256};
use tokio::fs::{self, OpenOptions};
use tokio::io::AsyncWriteExt;

pub const ALLOWED_BUCKETS: &[&str] = &["in", "out", "derived"];

#[derive(Debug, Clone, Serialize)]
pub struct StoredBlobInfo {
    pub session_id: String,
    pub bucket: String,
    pub media_id: String,
    pub size_bytes: u64,
    pub sha256: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct StorageHealth {
    pub status: &'static str,
    pub disk_used_bytes: u64,
    pub sessions_count: u64,
    pub max_disk_bytes: u64,
}

#[derive(Debug)]
pub enum StoreError {
    BadPath(&'static str),
    PayloadTooLarge(u64),
    OffsetMismatch { expected: u64, provided: u64 },
    NotFound,
    Io(std::io::Error),
}

impl From<std::io::Error> for StoreError {
    fn from(e: std::io::Error) -> Self {
        if e.kind() == std::io::ErrorKind::NotFound {
            StoreError::NotFound
        } else {
            StoreError::Io(e)
        }
    }
}

pub fn validate_segment(raw: &str) -> Result<&str, StoreError> {
    if raw.is_empty()
        || raw.len() > 128
        || raw.starts_with('.')
        || raw.contains('/')
        || raw.contains('\\')
        || raw.contains('\0')
        || raw == "."
        || raw == ".."
    {
        return Err(StoreError::BadPath("Invalid path segment"));
    }
    if !raw
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
    {
        return Err(StoreError::BadPath("Unsupported characters in path segment"));
    }
    let mut comps = Path::new(raw).components();
    match (comps.next(), comps.next()) {
        (Some(Component::Normal(_)), None) => Ok(raw),
        _ => Err(StoreError::BadPath("Non-normal path segment")),
    }
}

pub fn validate_bucket(bucket: &str) -> Result<&str, StoreError> {
    if ALLOWED_BUCKETS.contains(&bucket) {
        Ok(bucket)
    } else {
        Err(StoreError::BadPath("Invalid storage bucket (expected in, out, derived)"))
    }
}

#[derive(Debug, Clone)]
pub struct DiskStore {
    root: PathBuf,
}

impl DiskStore {
    pub fn new(root: PathBuf) -> std::io::Result<Self> {
        std::fs::create_dir_all(root.join("sessions"))?;
        std::fs::create_dir_all(root.join("tmp"))?;
        Ok(Self { root })
    }

    pub fn root(&self) -> &Path {
        &self.root
    }

    pub fn blob_path(
        &self,
        session_id: &str,
        bucket: &str,
        media_id: &str,
    ) -> Result<PathBuf, StoreError> {
        let sid = validate_segment(session_id)?;
        let bkt = validate_bucket(bucket)?;
        let mid = validate_segment(media_id)?;
        Ok(self.root.join("sessions").join(sid).join(bkt).join(mid))
    }

    pub fn part_path(
        &self,
        session_id: &str,
        bucket: &str,
        media_id: &str,
    ) -> Result<PathBuf, StoreError> {
        let sid = validate_segment(session_id)?;
        let bkt = validate_bucket(bucket)?;
        let mid = validate_segment(media_id)?;
        Ok(self
            .root
            .join("tmp")
            .join(format!("{sid}__{bkt}__{mid}.part")))
    }

    pub async fn put_stream(
        &self,
        session_id: &str,
        bucket: &str,
        media_id: &str,
        body: Body,
        max_bytes: u64,
    ) -> Result<StoredBlobInfo, StoreError> {
        let final_path = self.blob_path(session_id, bucket, media_id)?;
        let part_path = self.part_path(session_id, bucket, media_id)?;
        if let Some(parent) = part_path.parent() {
            fs::create_dir_all(parent).await?;
        }

        let mut file = OpenOptions::new()
            .create(true)
            .write(true)
            .truncate(true)
            .open(&part_path)
            .await?;

        let mut stream = body.into_data_stream();
        let mut hasher = Sha256::new();
        let mut total: u64 = 0;

        while let Some(next_chunk) = stream.next().await {
            let chunk = match next_chunk {
                Ok(c) => c,
                Err(e) => {
                    let _ = fs::remove_file(&part_path).await;
                    return Err(StoreError::Io(std::io::Error::other(e.to_string())));
                }
            };
            total = total.saturating_add(chunk.len() as u64);
            if total > max_bytes {
                drop(file);
                let _ = fs::remove_file(&part_path).await;
                return Err(StoreError::PayloadTooLarge(max_bytes));
            }
            hasher.update(&chunk);
            if let Err(e) = file.write_all(&chunk).await {
                drop(file);
                let _ = fs::remove_file(&part_path).await;
                return Err(StoreError::Io(e));
            }
        }

        file.flush().await?;
        drop(file);

        if let Some(parent) = final_path.parent() {
            fs::create_dir_all(parent).await?;
        }
        fs::rename(&part_path, &final_path).await?;

        Ok(StoredBlobInfo {
            session_id: session_id.to_string(),
            bucket: bucket.to_string(),
            media_id: media_id.to_string(),
            size_bytes: total,
            sha256: hex::encode(hasher.finalize()),
        })
    }

    pub async fn upload_offset(
        &self,
        session_id: &str,
        bucket: &str,
        media_id: &str,
    ) -> Result<u64, StoreError> {
        let part_path = self.part_path(session_id, bucket, media_id)?;
        match fs::metadata(&part_path).await {
            Ok(meta) => Ok(meta.len()),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(0),
            Err(e) => Err(StoreError::Io(e)),
        }
    }

    pub async fn append_chunk(
        &self,
        session_id: &str,
        bucket: &str,
        media_id: &str,
        expected_offset: u64,
        body: Body,
        max_bytes: u64,
    ) -> Result<u64, StoreError> {
        let part_path = self.part_path(session_id, bucket, media_id)?;
        if let Some(parent) = part_path.parent() {
            fs::create_dir_all(parent).await?;
        }

        let current_len = match fs::metadata(&part_path).await {
            Ok(m) => m.len(),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => 0,
            Err(e) => return Err(StoreError::Io(e)),
        };

        if current_len != expected_offset {
            return Err(StoreError::OffsetMismatch {
                expected: current_len,
                provided: expected_offset,
            });
        }

        let mut file = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&part_path)
            .await?;

        let mut stream = body.into_data_stream();
        let mut new_len = current_len;

        while let Some(next_chunk) = stream.next().await {
            let chunk = next_chunk.map_err(|e| StoreError::Io(std::io::Error::other(e.to_string())))?;
            let candidate = new_len.saturating_add(chunk.len() as u64);
            if candidate > max_bytes {
                // Truncate back to pre-chunk offset so a failed oversized chunk leaves clean state.
                drop(file);
                if let Ok(f) = OpenOptions::new().write(true).open(&part_path).await {
                    let _ = f.set_len(current_len).await;
                }
                return Err(StoreError::PayloadTooLarge(max_bytes));
            }
            file.write_all(&chunk).await?;
            new_len = candidate;
        }
        file.flush().await?;
        Ok(new_len)
    }

    pub async fn complete_upload(
        &self,
        session_id: &str,
        bucket: &str,
        media_id: &str,
    ) -> Result<StoredBlobInfo, StoreError> {
        let part_path = self.part_path(session_id, bucket, media_id)?;
        let final_path = self.blob_path(session_id, bucket, media_id)?;

        // Compute SHA-256 streaming from disk (64 KiB buffer, O(1) RAM)
        let mut file = fs::File::open(&part_path).await?;
        let mut buf = vec![0u8; 64 * 1024];
        let mut hasher = Sha256::new();
        let mut total: u64 = 0;
        loop {
            let n = tokio::io::AsyncReadExt::read(&mut file, &mut buf).await?;
            if n == 0 {
                break;
            }
            hasher.update(&buf[..n]);
            total = total.saturating_add(n as u64);
        }
        drop(file);

        if let Some(parent) = final_path.parent() {
            fs::create_dir_all(parent).await?;
        }
        fs::rename(&part_path, &final_path).await?;

        Ok(StoredBlobInfo {
            session_id: session_id.to_string(),
            bucket: bucket.to_string(),
            media_id: media_id.to_string(),
            size_bytes: total,
            sha256: hex::encode(hasher.finalize()),
        })
    }

    pub async fn delete_blob(
        &self,
        session_id: &str,
        bucket: &str,
        media_id: &str,
    ) -> Result<bool, StoreError> {
        let path = self.blob_path(session_id, bucket, media_id)?;
        match fs::remove_file(&path).await {
            Ok(()) => Ok(true),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
            Err(e) => Err(StoreError::Io(e)),
        }
    }

    pub async fn delete_session(&self, session_id: &str) -> Result<bool, StoreError> {
        let sid = validate_segment(session_id)?;
        let dir = self.root.join("sessions").join(sid);
        let existed = match fs::remove_dir_all(&dir).await {
            Ok(()) => true,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => false,
            Err(e) => return Err(StoreError::Io(e)),
        };
        // Also remove any stray .part uploads belonging to this session
        let prefix = format!("{sid}__");
        if let Ok(mut rd) = fs::read_dir(self.root.join("tmp")).await {
            while let Ok(Some(entry)) = rd.next_entry().await {
                if let Some(name) = entry.file_name().to_str() {
                    if name.starts_with(&prefix) {
                        let _ = fs::remove_file(entry.path()).await;
                    }
                }
            }
        }
        Ok(existed)
    }

    pub async fn sweep_orphan_parts(&self, max_age: Duration) -> u64 {
        let mut removed = 0u64;
        let now = SystemTime::now();
        let Ok(mut rd) = fs::read_dir(self.root.join("tmp")).await else {
            return 0;
        };
        while let Ok(Some(entry)) = rd.next_entry().await {
            let Ok(meta) = entry.metadata().await else {
                continue;
            };
            if !meta.is_file() {
                continue;
            }
            if let Ok(modified) = meta.modified() {
                if let Ok(age) = now.duration_since(modified) {
                    if age > max_age && fs::remove_file(entry.path()).await.is_ok() {
                        removed += 1;
                    }
                }
            }
        }
        removed
    }

    pub fn compute_health_sync(&self, max_disk_bytes: u64) -> StorageHealth {
        let mut used: u64 = 0;
        let mut sessions: u64 = 0;
        let sessions_dir = self.root.join("sessions");
        if let Ok(entries) = std::fs::read_dir(&sessions_dir) {
            for entry in entries.flatten() {
                if entry.path().is_dir() {
                    sessions += 1;
                    used = used.saturating_add(dir_size_bytes(&entry.path()));
                }
            }
        }
        StorageHealth {
            status: "ok",
            disk_used_bytes: used,
            sessions_count: sessions,
            max_disk_bytes,
        }
    }
}

fn dir_size_bytes(dir: &Path) -> u64 {
    let mut total: u64 = 0;
    let Ok(entries) = std::fs::read_dir(dir) else {
        return 0;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if let Ok(meta) = entry.metadata() {
            if meta.is_file() {
                total = total.saturating_add(meta.len());
            } else if meta.is_dir() {
                total = total.saturating_add(dir_size_bytes(&path));
            }
        }
    }
    total
}
