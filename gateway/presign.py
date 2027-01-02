"""Stateless HMAC-SHA256 URL presigner matching `protocol/storage_presign.json`."""

from __future__ import annotations

import hashlib
import hmac
import re
import time
import uuid
from typing import Any
from urllib.parse import quote, urlencode, urlparse

DEFAULT_CHUNK_BYTES = 4 * 1024 * 1024
SINGLE_PUT_MAX_BYTES = 16 * 1024 * 1024

SAFE_INLINE_MIME_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "image/avif",
        "video/mp4",
        "video/webm",
        "video/quicktime",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "audio/mp4",
        "audio/webm",
        "application/pdf",
    }
)

_SAFE_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.\-]{0,127}$")


def origin_of(url: str | None) -> str:
    if not url or not url.strip():
        return ""
    parsed = urlparse(url.strip())
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def build_visualize_csp(storage_public_url: str | None = None) -> str:
    stg_origin = origin_of(storage_public_url)
    extra = f" {stg_origin}" if stg_origin else ""
    return (
        f"default-src 'self' 'unsafe-inline' data: blob:{extra}; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        f"connect-src 'self'{extra}; "
        f"img-src 'self' data: blob:{extra}; "
        f"media-src 'self' data: blob:{extra}; "
        "font-src 'self' data:; "
        "frame-ancestors 'self'"
    )


def sanitize_filename(raw: str) -> str:
    cleaned = "".join(
        ch for ch in (raw or "") if ord(ch) >= 0x20 and ord(ch) != 0x7F and ch not in '"\\/;?'
    ).strip().strip(".")[:160]
    return cleaned or "file.bin"


def is_safe_inline_mime(mime: str | None) -> bool:
    essence = (mime or "").split(";", 1)[0].strip().lower()
    return essence in SAFE_INLINE_MIME_TYPES


def compute_signature(
    secret: str,
    method: str,
    path: str,
    exp: int,
    max_bytes: int = 0,
    ct: str = "",
    disp: str = "",
    fn: str = "",
) -> str:
    mb = str(int(max_bytes)) if max_bytes and int(max_bytes) > 0 else ""
    canonical = "\n".join([method.upper(), path, str(int(exp)), mb, ct, disp, fn])
    return hmac.new(secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def _signed_url(
    public_url: str,
    secret: str,
    method: str,
    path: str,
    exp: int,
    *,
    max_bytes: int = 0,
    ct: str = "",
    disp: str = "",
    fn: str = "",
) -> str:
    sig = compute_signature(secret, method, path, exp, max_bytes=max_bytes, ct=ct, disp=disp, fn=fn)
    params: list[tuple[str, str]] = [("exp", str(int(exp)))]
    if max_bytes and int(max_bytes) > 0:
        params.append(("max_bytes", str(int(max_bytes))))
    if ct:
        params.append(("ct", ct))
    if disp:
        params.append(("disp", disp))
    if fn:
        params.append(("fn", fn))
    params.append(("sig", sig))
    qs = urlencode(params, quote_via=quote)
    return f"{public_url.rstrip('/')}{path}?{qs}"


def presign_upload(
    *,
    public_url: str,
    secret: str,
    session_id: str,
    filename: str,
    size_bytes: int = 0,
    max_upload_bytes: int = 500 * 1024 * 1024,
    ttl_sec: int = 3600,
    bucket: str = "in",
    media_id: str | None = None,
    force_chunked: bool = False,
) -> dict[str, Any]:
    if not _SAFE_SEGMENT_RE.match(session_id):
        raise ValueError("Invalid session_id")
    if bucket not in ("in", "out", "derived"):
        raise ValueError("Invalid bucket")
    mid = media_id or f"med_{uuid.uuid4().hex[:12]}"
    if not _SAFE_SEGMENT_RE.match(mid):
        raise ValueError("Invalid media_id")
    if size_bytes < 0:
        raise ValueError("size_bytes must be non-negative")
    if size_bytes > max_upload_bytes:
        raise ValueError(f"File size ({size_bytes}) exceeds max upload limit ({max_upload_bytes})")

    safe_name = sanitize_filename(filename)
    exp = int(time.time()) + max(60, int(ttl_sec))
    cap = size_bytes if size_bytes > 0 else max_upload_bytes
    use_chunked = force_chunked or size_bytes == 0 or size_bytes > SINGLE_PUT_MAX_BYTES

    if not use_chunked:
        path = f"/v1/blobs/{session_id}/{bucket}/{mid}"
        return {
            "media_id": mid,
            "session_id": session_id,
            "bucket": bucket,
            "filename": safe_name,
            "mode": "put",
            "upload_url": _signed_url(public_url, secret, "PUT", path, exp, max_bytes=cap),
            "chunk_size": DEFAULT_CHUNK_BYTES,
            "max_bytes": cap,
            "exp": exp,
        }

    up_path = f"/v1/uploads/{session_id}/{bucket}/{mid}"
    comp_path = f"/v1/uploads/{session_id}/{bucket}/{mid}/complete"
    return {
        "media_id": mid,
        "session_id": session_id,
        "bucket": bucket,
        "filename": safe_name,
        "mode": "chunked",
        "upload_url": _signed_url(public_url, secret, "PATCH", up_path, exp, max_bytes=cap),
        "head_url": _signed_url(public_url, secret, "HEAD", up_path, exp),
        "complete_url": _signed_url(public_url, secret, "POST", comp_path, exp),
        "chunk_size": DEFAULT_CHUNK_BYTES,
        "max_bytes": cap,
        "exp": exp,
    }


def presign_blob_get(
    *,
    public_url: str,
    secret: str,
    session_id: str,
    bucket: str,
    media_id: str,
    ct: str = "application/octet-stream",
    disp: str = "attachment",
    filename: str = "file.bin",
    ttl_sec: int = 3600,
) -> str:
    exp = int(time.time()) + max(60, int(ttl_sec))
    path = f"/v1/blobs/{session_id}/{bucket}/{media_id}"
    safe_fn = sanitize_filename(filename)
    eff_disp = "inline" if (disp == "inline" and is_safe_inline_mime(ct)) else "attachment"
    return _signed_url(
        public_url,
        secret,
        "GET",
        path,
        exp,
        ct=ct or "application/octet-stream",
        disp=eff_disp,
        fn=safe_fn,
    )


def hydrate_media_item_urls(
    item: dict[str, Any],
    *,
    public_url: str,
    secret: str,
    session_id: str,
    ttl_sec: int = 3600,
) -> dict[str, Any]:
    """Attach fresh presigned `url`, `download_url`, `thumb_url`, `poster_url` to a media descriptor."""
    if not public_url or not secret or not isinstance(item, dict):
        return item
    mid = str(item.get("media_id") or item.get("id") or "").strip()
    if not mid or not _SAFE_SEGMENT_RE.match(mid):
        return item
    sid = str(item.get("session_id") or session_id or "").strip()
    if not sid or not _SAFE_SEGMENT_RE.match(sid):
        return item
    direction = str(item.get("direction") or "")
    bucket = str(item.get("bucket") or ("out" if direction == "output" else "in"))
    if bucket not in ("in", "out", "derived"):
        bucket = "in"
    filename = sanitize_filename(str(item.get("filename") or f"{mid}.bin"))
    mime = str(item.get("mime_type") or "application/octet-stream")
    kind = str(item.get("kind") or "file")
    has_web = bool(item.get("has_web_video"))
    has_thumb = bool(item.get("has_thumb"))
    has_poster = bool(item.get("has_poster"))

    out = dict(item)
    if has_web:
        out["url"] = presign_blob_get(
            public_url=public_url,
            secret=secret,
            session_id=sid,
            bucket="derived",
            media_id=f"{mid}.web",
            ct="video/mp4",
            disp="inline",
            filename=f"{filename}.mp4" if not filename.lower().endswith(".mp4") else filename,
            ttl_sec=ttl_sec,
        )
    else:
        out["url"] = presign_blob_get(
            public_url=public_url,
            secret=secret,
            session_id=sid,
            bucket=bucket,
            media_id=mid,
            ct=mime,
            disp="inline" if is_safe_inline_mime(mime) else "attachment",
            filename=filename,
            ttl_sec=ttl_sec,
        )

    out["download_url"] = presign_blob_get(
        public_url=public_url,
        secret=secret,
        session_id=sid,
        bucket=bucket,
        media_id=mid,
        ct=mime,
        disp="attachment",
        filename=filename,
        ttl_sec=ttl_sec,
    )

    if has_thumb:
        out["thumb_url"] = presign_blob_get(
            public_url=public_url,
            secret=secret,
            session_id=sid,
            bucket="derived",
            media_id=f"{mid}.thumb",
            ct="image/webp",
            disp="inline",
            filename=f"{mid}.webp",
            ttl_sec=ttl_sec,
        )
    elif kind == "image" and is_safe_inline_mime(mime):
        out["thumb_url"] = out["url"]

    if has_poster:
        out["poster_url"] = presign_blob_get(
            public_url=public_url,
            secret=secret,
            session_id=sid,
            bucket="derived",
            media_id=f"{mid}.poster",
            ct="image/webp",
            disp="inline",
            filename=f"{mid}.poster.webp",
            ttl_sec=ttl_sec,
        )
    return out


def hydrate_payload_media_urls(
    payload: Any,
    *,
    public_url: str,
    secret: str,
    session_id: str,
    ttl_sec: int = 3600,
) -> Any:
    """Hydrate presigned URLs on `attachments` / `media` inside chat entries or stream frames."""
    if not public_url or not secret or not isinstance(payload, dict):
        return payload
    changed = False
    out = dict(payload)
    for key in ("attachments", "media"):
        val = out.get(key)
        if isinstance(val, list) and val:
            out[key] = [
                hydrate_media_item_urls(
                    it,
                    public_url=public_url,
                    secret=secret,
                    session_id=session_id,
                    ttl_sec=ttl_sec,
                )
                if isinstance(it, dict)
                else it
                for it in val
            ]
            changed = True
        elif isinstance(val, dict):
            out[key] = hydrate_media_item_urls(
                val,
                public_url=public_url,
                secret=secret,
                session_id=session_id,
                ttl_sec=ttl_sec,
            )
            changed = True
    raw = out.get("raw_payload")
    if isinstance(raw, dict):
        hydrated_raw = hydrate_payload_media_urls(
            raw,
            public_url=public_url,
            secret=secret,
            session_id=str(out.get("session_id") or session_id),
            ttl_sec=ttl_sec,
        )
        if hydrated_raw is not raw:
            out["raw_payload"] = hydrated_raw
            changed = True
    return out if changed else payload
