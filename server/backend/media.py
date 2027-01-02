"""Desktop Media Pipeline: Storage-tier client, MIME sniffer, ffmpeg preprocessor, outbox scanner & presigner."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlencode, urlparse

import httpx

from backend.config import Settings
from backend.drivers.base import is_within_root
from backend.models import MediaAssetRecord, MediaAttachmentInput, SessionRecord
from backend.store import EventStore

logger = logging.getLogger(__name__)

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

# Extensions eligible for automatic publishing when an agent cites a local `file:///` path in prose
# without having explicitly called `board_publish_media`. Source code files (.py, .rs, .ts, etc.)
# are intentionally excluded so code references become clean inline code chips instead of media cards.
AUTO_PUBLISH_MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".avif",
        ".mp4",
        ".webm",
        ".mov",
        ".mp3",
        ".wav",
        ".ogg",
        ".m4a",
        ".docx",
        ".xlsx",
        ".pptx",
        ".csv",
    }
)

_MD_FILE_LINK_RE = re.compile(r"(!?)\[([^\]]+)\]\(file://([^)\s]+)\)")
_BARE_FILE_URI_RE = re.compile(r"(?<![(\w])file:///[^\s<>)\]`\"']+")


def storage_origin_of(url: str | None) -> str:
    if not url or not url.strip():
        return ""
    parsed = urlparse(url.strip())
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return ""


def build_visualize_csp(storage_public_url: str | None = None) -> str:
    stg = storage_origin_of(storage_public_url)
    extra = f" {stg}" if stg else ""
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


def safe_disk_name(media_id: str, filename: str) -> str:
    safe_fn = re.sub(r"[^a-zA-Z0-9._-]+", "_", sanitize_filename(filename)).strip("._")[:80]
    return f"{media_id}_{safe_fn}" if safe_fn else media_id


def is_safe_inline_mime(mime: str | None) -> bool:
    essence = (mime or "").split(";", 1)[0].strip().lower()
    return essence in SAFE_INLINE_MIME_TYPES


def compute_presign_signature(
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
    sig = compute_presign_signature(
        secret, method, path, exp, max_bytes=max_bytes, ct=ct, disp=disp, fn=fn
    )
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
    return f"{public_url.rstrip('/')}{path}?{urlencode(params, quote_via=quote)}"


def sniff_mime(path: Path, filename_hint: str = "") -> str:
    """Sniff magic bytes first, falling back to extension only for text/generic files."""
    try:
        with path.open("rb") as f:
            head = f.read(64)
    except OSError:
        head = b""

    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"avif", b"avis"):
            return "image/avif"
        if brand == b"M4A ":
            return "audio/mp4"
        if brand == b"qt  ":
            return "video/quicktime"
        return "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        ext = Path(filename_hint or path.name).suffix.lower()
        return "audio/webm" if ext == ".weba" else "video/webm"
    if head.startswith(b"OggS"):
        return "audio/ogg"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    if head.startswith(b"PK\x03\x04"):
        ext = Path(filename_hint or path.name).suffix.lower()
        if ext == ".docx":
            return "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if ext == ".xlsx":
            return "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if ext == ".pptx":
            return "application/vnd.openxmlformats-officedocument.presentationml.presentation"
        return "application/zip"

    # Check text-based SVG / HTML explicitly so XSS protection always sees them
    sample = head.lstrip().lower()
    if sample.startswith((b"<svg", b"<?xml")) and b"<svg" in sample:
        return "image/svg+xml"
    if sample.startswith((b"<!doctype html", b"<html")):
        return "text/html"

    guessed, _ = mimetypes.guess_type(filename_hint or path.name)
    if guessed:
        return guessed
    # Plain UTF-8 text heuristic
    if head and b"\x00" not in head:
        try:
            head.decode("utf-8")
            return "text/plain"
        except UnicodeDecodeError:
            pass
    return "application/octet-stream"


def classify_media_kind(mime: str) -> str:
    m = (mime or "").split(";", 1)[0].strip().lower()
    if m.startswith("image/"):
        return "image"
    if m.startswith("video/"):
        return "video"
    if m.startswith("audio/"):
        return "audio"
    if m in (
        "application/pdf",
        "text/plain",
        "text/markdown",
        "text/csv",
        "application/json",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ):
        return "document"
    return "file"


def sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as f:
        while True:
            chunk = f.read(64 * 1024)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


@dataclass
class PreparedAttachment:
    """Rich local attachment handle passed to AgentDrivers during a turn."""

    asset: MediaAssetRecord
    local_path: Path
    model_image_path: Path | None = None
    storyboard_path: Path | None = None
    extra_notes: list[str] = field(default_factory=list)


def format_attachments_manifest(
    attachments: list[PreparedAttachment],
    *,
    output_dir: Path | None = None,
) -> str:
    """Format a compact, deterministic local-path manifest appended to prompts for any agent CLI."""
    if not attachments:
        return ""
    lines = ["\n\n[Attached user media/files stored locally on Desktop:]"]
    for idx, att in enumerate(attachments, 1):
        a = att.asset
        size_kb = max(1, (a.size_bytes + 1023) // 1024) if a.size_bytes else 0
        dims = ""
        if a.meta.get("width") and a.meta.get("height"):
            dims += f", {a.meta['width']}x{a.meta['height']}"
        if a.meta.get("page_count"):
            dims += f", {a.meta['page_count']}p"
        if a.meta.get("duration_sec"):
            dims += f", {a.meta['duration_sec']:.1f}s"
        lines.append(
            f"{idx}. {a.filename} ({a.kind}, {a.mime_type}, {size_kb} KiB{dims}) -> {att.local_path}"
        )
        if att.storyboard_path and att.storyboard_path.is_file():
            lines.append(f"   - Video keyframe contact sheet: {att.storyboard_path}")
        for note in att.extra_notes:
            lines.append(f"   - {note}")
    if output_dir is not None:
        lines.append(
            f"[To return images/videos/files to the user, save them to {output_dir} "
            "or call `board_publish_media(source_path=...)`.]"
        )
    return "\n".join(lines)


class MediaService:
    """Manages centralized Desktop media vault, Surface Book storage sync, ffmpeg prep, and outbox scanning."""

    def __init__(
        self,
        settings: Settings,
        store: EventStore,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=120.0)
        self._ffmpeg_bin = shutil.which("ffmpeg")
        self._ffprobe_bin = shutil.which("ffprobe")
        self._pdftoppm_bin = shutil.which("pdftoppm")
        self._pdfinfo_bin = shutil.which("pdfinfo")
        self._outbox_seen: dict[str, dict[str, tuple[int, int]]] = {}
        self._published_sources: dict[str, dict[str, tuple[str, str]]] = {}

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def session_root(self, session_id: str) -> Path:
        return self.settings.media_dir / session_id

    def session_in_dir(self, session_id: str) -> Path:
        d = self.session_root(session_id) / "in"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def session_out_dir(self, session_id: str) -> Path:
        d = self.session_root(session_id) / "out"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def session_outbox_dir(self, session_id: str) -> Path:
        """Convention dropzone exposed as AGENT_TUNNEL_OUTPUT_DIR to agents."""
        d = self.session_root(session_id) / "outbox"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def session_derived_dir(self, session_id: str) -> Path:
        d = self.session_root(session_id) / "derived"
        d.mkdir(parents=True, exist_ok=True)
        return d

    # ------------------------------------------------------------------
    # Presign & URL Hydration (works in direct mode AND storage mode)
    # ------------------------------------------------------------------

    def presign_upload(
        self,
        session_id: str,
        *,
        filename: str,
        size_bytes: int = 0,
        media_id: str | None = None,
        force_chunked: bool = False,
    ) -> dict[str, Any]:
        if not self.settings.storage_configured:
            # Local direct-mode fallback upload endpoint on server itself
            mid = media_id or f"med_{uuid.uuid4().hex[:12]}"
            safe_name = sanitize_filename(filename)
            max_bytes = max(1, int(self.settings.storage_max_upload_mb)) * 1024 * 1024
            return {
                "media_id": mid,
                "session_id": session_id,
                "bucket": "in",
                "filename": safe_name,
                "mode": "local_put",
                "upload_url": f"/api/v1/sessions/{session_id}/media/upload/{mid}?filename={quote(safe_name)}",
                "chunk_size": DEFAULT_CHUNK_BYTES,
                "max_bytes": size_bytes if size_bytes > 0 else max_bytes,
                "exp": int(time.time()) + self.settings.storage_presign_ttl_sec,
            }

        pub = self.settings.storage_public_url or self.settings.storage_admin_url
        secret = self.settings.storage_secret
        mid = media_id or f"med_{uuid.uuid4().hex[:12]}"
        if not _SAFE_SEGMENT_RE.match(session_id) or not _SAFE_SEGMENT_RE.match(mid):
            raise ValueError("Invalid session_id or media_id")
        max_bytes = max(1, int(self.settings.storage_max_upload_mb)) * 1024 * 1024
        if size_bytes < 0 or size_bytes > max_bytes:
            raise ValueError(f"File size ({size_bytes}) exceeds limit ({max_bytes})")

        safe_name = sanitize_filename(filename)
        exp = int(time.time()) + max(60, int(self.settings.storage_presign_ttl_sec))
        cap = size_bytes if size_bytes > 0 else max_bytes
        use_chunked = force_chunked or size_bytes == 0 or size_bytes > SINGLE_PUT_MAX_BYTES
        if not use_chunked:
            path = f"/v1/blobs/{session_id}/in/{mid}"
            return {
                "media_id": mid,
                "session_id": session_id,
                "bucket": "in",
                "filename": safe_name,
                "mode": "put",
                "upload_url": _signed_url(pub, secret, "PUT", path, exp, max_bytes=cap),
                "chunk_size": DEFAULT_CHUNK_BYTES,
                "max_bytes": cap,
                "exp": exp,
            }
        up_path = f"/v1/uploads/{session_id}/in/{mid}"
        comp_path = f"/v1/uploads/{session_id}/in/{mid}/complete"
        return {
            "media_id": mid,
            "session_id": session_id,
            "bucket": "in",
            "filename": safe_name,
            "mode": "chunked",
            "upload_url": _signed_url(pub, secret, "PATCH", up_path, exp, max_bytes=cap),
            "head_url": _signed_url(pub, secret, "HEAD", up_path, exp),
            "complete_url": _signed_url(pub, secret, "POST", comp_path, exp),
            "chunk_size": DEFAULT_CHUNK_BYTES,
            "max_bytes": cap,
            "exp": exp,
        }

    def hydrate_chat_dict(self, item: dict[str, Any]) -> dict[str, Any]:
        """Attach signed Surface Book URLs (or local server fallback URLs) to a media descriptor."""
        out = dict(item)
        mid = str(out.get("media_id") or out.get("id") or "")
        sid = str(out.get("session_id") or "")
        if not mid or not sid:
            return out
        bucket = str(out.get("bucket") or ("out" if out.get("direction") == "output" else "in"))
        mime = str(out.get("mime_type") or "application/octet-stream")
        filename = sanitize_filename(str(out.get("filename") or f"{mid}.bin"))
        kind = str(out.get("kind") or "file")

        # Always provide stable, non-expiring same-origin embed URLs for Visualize HTML & Markdown
        out["embed_url"] = f"/s/{sid}/media/{mid}"
        if out.get("has_thumb"):
            out["thumb_embed_url"] = f"/s/{sid}/media/{mid}?variant=thumb"
        if out.get("has_poster"):
            out["poster_embed_url"] = f"/s/{sid}/media/{mid}?variant=poster"
        if out.get("has_web_video"):
            out["web_embed_url"] = f"/s/{sid}/media/{mid}?variant=web"

        if self.settings.storage_configured:
            pub = self.settings.storage_public_url or self.settings.storage_admin_url
            secret = self.settings.storage_secret
            exp = int(time.time()) + max(60, int(self.settings.storage_presign_ttl_sec))

            if out.get("has_web_video"):
                web_fn = filename if filename.lower().endswith(".mp4") else f"{filename}.mp4"
                out["url"] = _signed_url(
                    pub,
                    secret,
                    "GET",
                    f"/v1/blobs/{sid}/derived/{mid}.web",
                    exp,
                    ct="video/mp4",
                    disp="inline",
                    fn=web_fn,
                )
            else:
                out["url"] = _signed_url(
                    pub,
                    secret,
                    "GET",
                    f"/v1/blobs/{sid}/{bucket}/{mid}",
                    exp,
                    ct=mime,
                    disp="inline" if is_safe_inline_mime(mime) else "attachment",
                    fn=filename,
                )
            out["download_url"] = _signed_url(
                pub,
                secret,
                "GET",
                f"/v1/blobs/{sid}/{bucket}/{mid}",
                exp,
                ct=mime,
                disp="attachment",
                fn=filename,
            )
            if out.get("has_thumb"):
                out["thumb_url"] = _signed_url(
                    pub,
                    secret,
                    "GET",
                    f"/v1/blobs/{sid}/derived/{mid}.thumb",
                    exp,
                    ct="image/webp",
                    disp="inline",
                    fn=f"{mid}.webp",
                )
            elif kind == "image" and is_safe_inline_mime(mime):
                out["thumb_url"] = out["url"]
            if out.get("has_poster"):
                out["poster_url"] = _signed_url(
                    pub,
                    secret,
                    "GET",
                    f"/v1/blobs/{sid}/derived/{mid}.poster",
                    exp,
                    ct="image/webp",
                    disp="inline",
                    fn=f"{mid}.poster.webp",
                )
            return out

        # Direct local fallback URLs (when running without external Surface Book storage tier)
        base = f"/api/v1/sessions/{sid}/media/{mid}"
        out["url"] = f"{base}/raw?variant=web" if out.get("has_web_video") else f"{base}/raw"
        out["download_url"] = f"{base}/raw?download=1"
        if out.get("has_thumb"):
            out["thumb_url"] = f"{base}/raw?variant=thumb"
        elif kind == "image" and is_safe_inline_mime(mime):
            out["thumb_url"] = out["url"]
        if out.get("has_poster"):
            out["poster_url"] = f"{base}/raw?variant=poster"
        return out

    # ------------------------------------------------------------------
    # Storage Tier Admin HTTP Sync (Desktop <-> Surface Book)
    # ------------------------------------------------------------------

    def _admin_headers(self) -> dict[str, str]:
        return {"X-Storage-Token": self.settings.storage_secret}

    async def _storage_download(self, session_id: str, bucket: str, media_id: str, dest: Path) -> None:
        url = f"{self.settings.storage_admin_url}/v1/admin/blobs/{session_id}/{bucket}/{media_id}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".dl")
        async with self._client.stream("GET", url, headers=self._admin_headers()) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as f:
                async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                    f.write(chunk)
        tmp.replace(dest)

    async def _storage_upload(self, session_id: str, bucket: str, media_id: str, src: Path) -> None:
        if not self.settings.storage_configured:
            return
        url = f"{self.settings.storage_admin_url}/v1/admin/blobs/{session_id}/{bucket}/{media_id}"

        async def _file_chunks():
            with src.open("rb") as f:
                while True:
                    chunk = f.read(64 * 1024)
                    if not chunk:
                        break
                    yield chunk

        resp = await self._client.put(url, headers=self._admin_headers(), content=_file_chunks())
        resp.raise_for_status()

    async def delete_session_media(self, session_id: str) -> None:
        self._outbox_seen.pop(session_id, None)
        if self.settings.storage_configured:
            try:
                url = f"{self.settings.storage_admin_url}/v1/admin/sessions/{session_id}"
                await self._client.delete(url, headers=self._admin_headers(), timeout=15.0)
            except Exception as exc:
                logger.warning("Failed to purge remote storage for session %s: %s", session_id, exc)
        root = self.session_root(session_id)
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)

    # ------------------------------------------------------------------
    # ffmpeg / ffprobe Helpers (Host Desktop Workstation)
    # ------------------------------------------------------------------

    async def _run_proc(self, argv: list[str], timeout: float = 45.0) -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            return int(proc.returncode or 0), out, err
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            return -1, b"", b"timeout"

    async def _ffprobe_meta(self, path: Path) -> dict[str, Any]:
        if not self._ffprobe_bin:
            return {}
        rc, out, _ = await self._run_proc(
            [
                self._ffprobe_bin,
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            timeout=15.0,
        )
        if rc != 0:
            return {}
        try:
            data = json.loads(out.decode("utf-8", errors="replace"))
        except ValueError:
            return {}
        meta: dict[str, Any] = {}
        fmt = data.get("format") or {}
        if fmt.get("duration"):
            try:
                meta["duration_sec"] = round(float(fmt["duration"]), 2)
            except (TypeError, ValueError):
                pass
        for stream in data.get("streams") or []:
            ctype = stream.get("codec_type")
            if ctype == "video" and "width" not in meta:
                if stream.get("width"):
                    meta["width"] = int(stream["width"])
                if stream.get("height"):
                    meta["height"] = int(stream["height"])
                if stream.get("codec_name"):
                    meta["video_codec"] = str(stream["codec_name"])
                if stream.get("pix_fmt"):
                    meta["pix_fmt"] = str(stream["pix_fmt"])
            elif ctype == "audio":
                meta["has_audio"] = True
                if stream.get("codec_name"):
                    meta["audio_codec"] = str(stream["codec_name"])
        return meta

    async def _make_image_derivatives(
        self, session_id: str, media_id: str, src: Path
    ) -> tuple[Path | None, Path | None]:
        """Generate 360px WebP thumbnail & <=2048px model-ready image via ffmpeg."""
        if not self._ffmpeg_bin:
            return None, src
        derived = self.session_derived_dir(session_id)
        thumb = derived / f"{media_id}.thumb.webp"
        rc, _, _ = await self._run_proc(
            [
                self._ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(src),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(360,iw)':-2",
                "-quality",
                "78",
                str(thumb),
            ],
            timeout=20.0,
        )
        thumb_path = thumb if rc == 0 and thumb.is_file() and thumb.stat().st_size > 0 else None

        model_view = derived / f"{media_id}.model.jpg"
        rc2, _, _ = await self._run_proc(
            [
                self._ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-i",
                str(src),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(2048,iw)':'min(2048,ih)':force_original_aspect_ratio=decrease",
                "-q:v",
                "4",
                str(model_view),
            ],
            timeout=25.0,
        )
        mv_path = model_view if rc2 == 0 and model_view.is_file() and model_view.stat().st_size > 0 else src
        return thumb_path, mv_path

    async def _make_pdf_derivatives(
        self, session_id: str, media_id: str, src: Path
    ) -> tuple[Path | None, dict[str, Any]]:
        """Render page 1 of a PDF to a crisp WebP thumbnail and extract page count metadata."""
        meta: dict[str, Any] = {}

        # Extract page count via pdfinfo (fast, exact) with lightweight regex fallback
        if self._pdfinfo_bin:
            rc_i, out_i, _ = await self._run_proc([self._pdfinfo_bin, str(src)], timeout=10.0)
            if rc_i == 0:
                m_pages = re.search(r"^Pages:\s*(\d+)", out_i.decode("utf-8", errors="replace"), re.MULTILINE)
                if m_pages:
                    meta["page_count"] = int(m_pages.group(1))
        if "page_count" not in meta:
            try:
                raw_pdf = await asyncio.to_thread(src.read_bytes)
                pages = len(re.findall(rb"/Type\s*/Page\b(?!s)", raw_pdf))
                if pages > 0:
                    meta["page_count"] = pages
            except OSError:
                pass

        if not self._pdftoppm_bin:
            return None, meta

        derived = self.session_derived_dir(session_id)
        png_prefix = derived / f"{media_id}.page1"
        png_path = derived / f"{media_id}.page1.png"
        thumb = derived / f"{media_id}.thumb.webp"

        rc_r, _, _ = await self._run_proc(
            [
                self._pdftoppm_bin,
                "-png",
                "-r",
                "150",
                "-f",
                "1",
                "-l",
                "1",
                "-singlefile",
                str(src),
                str(png_prefix),
            ],
            timeout=25.0,
        )
        if rc_r != 0 or not png_path.is_file() or png_path.stat().st_size <= 0:
            png_path.unlink(missing_ok=True)
            return None, meta

        try:
            thumb_path: Path | None = None
            if self._ffmpeg_bin:
                rc_w, _, _ = await self._run_proc(
                    [
                        self._ffmpeg_bin,
                        "-y",
                        "-v",
                        "error",
                        "-i",
                        str(png_path),
                        "-frames:v",
                        "1",
                        "-vf",
                        "scale='min(720,iw)':-2",
                        "-quality",
                        "82",
                        str(thumb),
                    ],
                    timeout=20.0,
                )
                if rc_w == 0 and thumb.is_file() and thumb.stat().st_size > 0:
                    thumb_path = thumb
            if thumb_path is None:
                # Pillow fallback if ffmpeg lacks libwebp
                try:
                    def _pil_convert() -> tuple[bool, int, int]:
                        from PIL import Image  # type: ignore[import-not-found]
                        with Image.open(png_path) as im:
                            w, h = im.size
                            if w > 720:
                                nh = max(2, int(round(h * (720.0 / w))))
                                im = im.resize((720, nh))
                            im.save(thumb, "WEBP", quality=82)
                            return True, im.size[0], im.size[1]

                    ok_pil, tw, th = await asyncio.to_thread(_pil_convert)
                    if ok_pil and thumb.is_file() and thumb.stat().st_size > 0:
                        thumb_path = thumb
                        meta["width"] = tw
                        meta["height"] = th
                except Exception:
                    pass
            if thumb_path is not None and "width" not in meta:
                dims = await self._ffprobe_meta(thumb_path)
                if dims.get("width") and dims.get("height"):
                    meta["width"] = dims["width"]
                    meta["height"] = dims["height"]
            return thumb_path, meta
        finally:
            png_path.unlink(missing_ok=True)

    async def _make_video_derivatives(
        self,
        session_id: str,
        media_id: str,
        src: Path,
        meta: dict[str, Any],
        *,
        build_web_stream: bool = False,
        build_storyboard: bool = False,
    ) -> tuple[Path | None, Path | None, Path | None]:
        """Generate WebP poster, optional 2x3 keyframe storyboard, and optional web-playable faststart MP4."""
        if not self._ffmpeg_bin:
            return None, None, None
        derived = self.session_derived_dir(session_id)
        duration = float(meta.get("duration_sec") or 0.0)
        seek_sec = min(1.0, max(0.0, duration * 0.1))

        poster = derived / f"{media_id}.poster.webp"
        rc_p, _, _ = await self._run_proc(
            [
                self._ffmpeg_bin,
                "-y",
                "-v",
                "error",
                "-ss",
                f"{seek_sec:.2f}",
                "-i",
                str(src),
                "-frames:v",
                "1",
                "-vf",
                "scale='min(640,iw)':-2",
                "-quality",
                "80",
                str(poster),
            ],
            timeout=25.0,
        )
        poster_path = poster if rc_p == 0 and poster.is_file() and poster.stat().st_size > 0 else None

        storyboard_path: Path | None = None
        if build_storyboard:
            sb = derived / f"{media_id}.storyboard.jpg"
            fps_expr = f"{6.0 / max(duration, 1.0):.4f}" if duration > 0 else "1"
            rc_s, _, _ = await self._run_proc(
                [
                    self._ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(src),
                    "-vf",
                    f"fps={fps_expr},scale=384:-2,tile=3x2",
                    "-frames:v",
                    "1",
                    "-q:v",
                    "5",
                    str(sb),
                ],
                timeout=35.0,
            )
            if rc_s == 0 and sb.is_file() and sb.stat().st_size > 0:
                storyboard_path = sb

        web_path: Path | None = None
        if build_web_stream:
            web_mp4 = derived / f"{media_id}.web.mp4"
            vcodec = str(meta.get("video_codec") or "").lower()
            pix_fmt = str(meta.get("pix_fmt") or "").lower()
            is_web_h264 = vcodec == "h264" and pix_fmt == "yuv420p" and src.suffix.lower() == ".mp4"
            if is_web_h264:
                # Fast lossless remux moving moov atom to front (+faststart)
                cmd = [
                    self._ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(src),
                    "-c",
                    "copy",
                    "-movflags",
                    "+faststart",
                    str(web_mp4),
                ]
            else:
                cmd = [
                    self._ffmpeg_bin,
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(src),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-movflags",
                    "+faststart",
                    str(web_mp4),
                ]
            rc_w, _, _ = await self._run_proc(cmd, timeout=180.0)
            if rc_w == 0 and web_mp4.is_file() and web_mp4.stat().st_size > 0:
                web_path = web_mp4

        return poster_path, storyboard_path, web_path

    # ------------------------------------------------------------------
    # Input Ingestion (Storage -> Desktop Vault + Preprocess)
    # ------------------------------------------------------------------

    async def ingest_inputs(
        self,
        session_id: str,
        attachments: list[MediaAttachmentInput],
    ) -> list[PreparedAttachment]:
        prepared: list[PreparedAttachment] = []
        in_dir = self.session_in_dir(session_id)

        for att in attachments:
            mid = att.media_id
            safe_name = sanitize_filename(att.filename)
            local_path = in_dir / safe_disk_name(mid, safe_name)

            # Check existing local copy (e.g., uploaded via local fallback or already pulled)
            existing_rec = await self.store.get_media_asset(mid)
            if existing_rec and existing_rec.session_id == session_id and existing_rec.local_path:
                cand = Path(existing_rec.local_path)
                if cand.is_file():
                    local_path = cand

            if not local_path.is_file():
                if not self.settings.storage_configured:
                    raise FileNotFoundError(f"Uploaded media {mid} not found locally and storage tier is disabled")
                await self._storage_download(session_id, att.bucket, mid, local_path)

            digest, size_bytes = await asyncio.to_thread(sha256_file, local_path)
            if att.sha256 and att.sha256.lower() != digest.lower():
                raise ValueError(f"SHA-256 mismatch for media {mid}")

            mime = sniff_mime(local_path, safe_name)
            kind = classify_media_kind(mime)
            meta: dict[str, Any] = {}
            has_thumb = False
            has_poster = False
            model_image_path: Path | None = None
            storyboard_path: Path | None = None

            if kind == "image" and mime != "image/svg+xml":
                meta = await self._ffprobe_meta(local_path)
                thumb_p, mv_p = await self._make_image_derivatives(session_id, mid, local_path)
                model_image_path = mv_p or local_path
                if thumb_p is not None:
                    has_thumb = True
                    try:
                        await self._storage_upload(session_id, "derived", f"{mid}.thumb", thumb_p)
                    except Exception:
                        logger.debug("Failed uploading input thumb for %s", mid, exc_info=True)
            elif kind == "video":
                meta = await self._ffprobe_meta(local_path)
                poster_p, sb_p, _ = await self._make_video_derivatives(
                    session_id, mid, local_path, meta, build_web_stream=False, build_storyboard=True
                )
                storyboard_path = sb_p
                if poster_p is not None:
                    has_poster = True
                    try:
                        await self._storage_upload(session_id, "derived", f"{mid}.poster", poster_p)
                    except Exception:
                        logger.debug("Failed uploading input poster for %s", mid, exc_info=True)
            elif kind == "audio":
                meta = await self._ffprobe_meta(local_path)
            elif mime == "application/pdf":
                pdf_thumb, pdf_meta = await self._make_pdf_derivatives(session_id, mid, local_path)
                meta.update(pdf_meta)
                if pdf_thumb is not None:
                    has_thumb = True
                    try:
                        await self._storage_upload(session_id, "derived", f"{mid}.thumb", pdf_thumb)
                    except Exception:
                        logger.debug("Failed uploading input PDF thumb for %s", mid, exc_info=True)

            rec = MediaAssetRecord(
                id=mid,
                session_id=session_id,
                direction="input",
                bucket=att.bucket,
                origin="user_upload",
                agent_id="user",
                filename=safe_name,
                mime_type=mime,
                kind=kind,  # type: ignore[arg-type]
                size_bytes=size_bytes,
                sha256=digest,
                local_path=str(local_path),
                meta=meta,
                has_thumb=has_thumb,
                has_poster=has_poster,
                has_web_video=False,
            )
            await self.store.upsert_media_asset(rec)
            prepared.append(
                PreparedAttachment(
                    asset=rec,
                    local_path=local_path,
                    model_image_path=model_image_path,
                    storyboard_path=storyboard_path,
                )
            )
        return prepared

    # ------------------------------------------------------------------
    # Output Publishing (Desktop Agents -> Normalize -> Storage -> Chat)
    # ------------------------------------------------------------------

    async def publish_output_file(
        self,
        session: SessionRecord,
        source_path: str | Path,
        *,
        agent_id: str = "agent",
        origin: str = "agent_mcp",
        caption: str = "",
        title: str = "",
        display_filename: str | None = None,
        post_to_chat: bool = True,
    ) -> dict[str, Any]:
        src = Path(source_path)
        if not src.is_absolute():
            # Resolve relative to session worktree first, then session outbox
            cand_wt = Path(session.worktree_path) / src
            cand_ob = self.session_outbox_dir(session.id) / src
            src = cand_wt if cand_wt.is_file() else cand_ob
        src = src.resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Output media file not found: {source_path}")

        if not session.yolo_mode:
            allowed_roots = [
                Path(session.worktree_path),
                self.session_root(session.id),
                self.settings.visualizations_dir / session.id,
            ]
            if not any(is_within_root(src, root) for root in allowed_roots):
                raise PermissionError(
                    f"Output media path outside isolated session roots: {src}"
                )

        mid = f"med_{uuid.uuid4().hex[:12]}"
        safe_name = sanitize_filename(display_filename or src.name)
        out_dir = self.session_out_dir(session.id)
        dest = out_dir / safe_disk_name(mid, safe_name)

        # Copy (prefer reflink when available via shutil.copy2 fallback)
        await asyncio.to_thread(shutil.copy2, src, dest)
        digest, size_bytes = await asyncio.to_thread(sha256_file, dest)
        mime = sniff_mime(dest, safe_name)
        kind = classify_media_kind(mime)
        meta: dict[str, Any] = {}
        has_thumb = False
        has_poster = False
        has_web = False

        # Push original file to Surface Book Storage Tier
        await self._storage_upload(session.id, "out", mid, dest)

        if kind == "image" and mime != "image/svg+xml":
            meta = await self._ffprobe_meta(dest)
            thumb_p, _ = await self._make_image_derivatives(session.id, mid, dest)
            if thumb_p is not None:
                has_thumb = True
                await self._storage_upload(session.id, "derived", f"{mid}.thumb", thumb_p)
        elif kind == "video":
            meta = await self._ffprobe_meta(dest)
            poster_p, _, web_p = await self._make_video_derivatives(
                session.id, mid, dest, meta, build_web_stream=True, build_storyboard=False
            )
            if poster_p is not None:
                has_poster = True
                await self._storage_upload(session.id, "derived", f"{mid}.poster", poster_p)
            if web_p is not None:
                has_web = True
                await self._storage_upload(session.id, "derived", f"{mid}.web", web_p)
        elif kind == "audio":
            meta = await self._ffprobe_meta(dest)
        elif mime == "application/pdf":
            pdf_thumb, pdf_meta = await self._make_pdf_derivatives(session.id, mid, dest)
            meta.update(pdf_meta)
            if pdf_thumb is not None:
                has_thumb = True
                await self._storage_upload(session.id, "derived", f"{mid}.thumb", pdf_thumb)

        rec = MediaAssetRecord(
            id=mid,
            session_id=session.id,
            direction="output",
            bucket="out",
            origin=origin,
            agent_id=agent_id,
            filename=safe_name,
            mime_type=mime,
            kind=kind,  # type: ignore[arg-type]
            size_bytes=size_bytes,
            sha256=digest,
            local_path=str(dest),
            caption=caption or title,
            meta=meta,
            has_thumb=has_thumb,
            has_poster=has_poster,
            has_web_video=has_web,
        )
        await self.store.upsert_media_asset(rec)
        self._published_sources.setdefault(session.id, {})[str(src)] = (mid, digest)

        chat_item = self.hydrate_chat_dict(rec.to_chat_dict())
        if post_to_chat:
            await self.store.append_event(
                session.id,
                "chat_entry",
                agent_id=agent_id,
                raw_payload={
                    "entry_type": "media",
                    "caption": caption or title,
                    "media": [rec.to_chat_dict()],
                },
            )

        return {
            "ok": True,
            **chat_item,
        }

    async def publish_inline_bytes(
        self,
        session: SessionRecord,
        data: bytes,
        *,
        mime_type: str,
        filename: str,
        agent_id: str = "agent",
        origin: str = "agent_block",
        caption: str = "",
        post_to_chat: bool = True,
    ) -> dict[str, Any]:
        """Persist raw bytes from a native ACP image/audio output chunk into outputs."""
        tmp_dir = self.session_derived_dir(session.id)
        tmp_file = tmp_dir / f"block_{uuid.uuid4().hex[:8]}_{sanitize_filename(filename)}"
        tmp_file.write_bytes(data)
        try:
            return await self.publish_output_file(
                session,
                tmp_file,
                agent_id=agent_id,
                origin=origin,
                caption=caption,
                display_filename=filename,
                post_to_chat=post_to_chat,
            )
        finally:
            tmp_file.unlink(missing_ok=True)

    async def scan_session_outbox(
        self, session: SessionRecord, *, agent_id: str
    ) -> list[dict[str, Any]]:
        """Auto-publish any new or updated files dropped into AGENT_TUNNEL_OUTPUT_DIR."""
        outbox = self.session_outbox_dir(session.id)
        seen = self._outbox_seen.setdefault(session.id, {})
        published: list[dict[str, Any]] = []
        for p in sorted(outbox.rglob("*")):
            if not p.is_file() or p.name.startswith("."):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            if st.st_size <= 0:
                continue
            rel = p.relative_to(outbox).as_posix()
            sig = (st.st_size, st.st_mtime_ns)
            if seen.get(rel) == sig:
                continue
            seen[rel] = sig
            try:
                res = await self.publish_output_file(
                    session,
                    p,
                    agent_id=agent_id,
                    origin="outbox_scan",
                    caption="",
                    post_to_chat=True,
                )
                published.append(res)
            except Exception as exc:
                logger.warning("Failed auto-publishing outbox file %s: %s", p, exc)
        return published

    async def _find_existing_published_media(
        self, session_id: str, resolved_path: Path
    ) -> MediaAssetRecord | None:
        """Check if a local file path was already published (or ingested) in this session."""
        key = str(resolved_path)
        cached = self._published_sources.get(session_id, {}).get(key)
        if cached:
            mid, cached_sha = cached
            rec = await self.store.get_media_asset(mid)
            if rec is not None:
                if not resolved_path.is_file():
                    return rec
                try:
                    cur_sha, _ = await asyncio.to_thread(sha256_file, resolved_path)
                    if cur_sha == cached_sha:
                        return rec
                except OSError:
                    return rec

        existing = await self.store.list_media_assets(session_id)
        for rec in existing:
            if rec.local_path:
                try:
                    if str(Path(rec.local_path).resolve()) == key:
                        return rec
                except OSError:
                    if rec.local_path == key:
                        return rec

        if resolved_path.is_file():
            try:
                cur_sha, _ = await asyncio.to_thread(sha256_file, resolved_path)
                for rec in existing:
                    if rec.sha256 and rec.sha256.lower() == cur_sha.lower():
                        return rec
            except OSError:
                pass
        return None

    async def rewrite_agent_message_links(
        self,
        session: SessionRecord,
        text: str,
        *,
        agent_id: str = "agent",
    ) -> str:
        """Rewrite local `file:///` links in agent prose into web-safe Storage URLs or clean code chips.

        - If a `file:///` link points to an already-published session media asset, rewrite it to
          `/s/{session_id}/media/{media_id}` without emitting a duplicate card.
        - If it points to an unpublished media/document file (PDF, image, video, audio, office) inside
          session roots (or in YOLO mode), auto-publish it to the Storage Tier and rewrite the link.
        - If it points to a source-code file or missing local path, strip the dead desktop `file:///`
          scheme into clean inline code so mobile/web users never see broken desktop filesystem paths.
        """
        if not text or "file://" not in text:
            return text

        allowed_roots = [
            Path(session.worktree_path),
            self.session_root(session.id),
            self.settings.visualizations_dir / session.id,
        ]

        async def _resolve_file_uri(raw_uri: str, label: str, is_image_syntax: bool) -> str:
            path_part, _, fragment = raw_uri.partition("#")
            decoded = unquote(path_part)
            if not decoded.startswith("/"):
                decoded = "/" + decoded.lstrip("/")
            cand = Path(decoded)
            try:
                resolved = cand.resolve()
            except OSError:
                resolved = cand

            # 1. Reuse already-published/ingested asset in this session (zero duplicates)
            existing = await self._find_existing_published_media(session.id, resolved)
            if existing is not None:
                embed = f"/s/{session.id}/media/{existing.id}"
                prefix = "!" if (is_image_syntax and existing.kind == "image") else ""
                return f"{prefix}[{label}]({embed})"

            # 2. Auto-publish unpublished user-facing media/PDF files that exist locally
            ext = resolved.suffix.lower()
            if resolved.is_file() and ext in AUTO_PUBLISH_MEDIA_EXTENSIONS:
                in_scope = session.yolo_mode or any(
                    is_within_root(resolved, root) for root in allowed_roots
                )
                if in_scope:
                    try:
                        pub = await self.publish_output_file(
                            session,
                            resolved,
                            agent_id=agent_id,
                            origin="agent_link",
                            caption="",
                            post_to_chat=True,
                        )
                        embed = str(pub.get("embed_url") or f"/s/{session.id}/media/{pub['media_id']}")
                        prefix = "!" if (is_image_syntax and pub.get("kind") == "image") else ""
                        return f"{prefix}[{label}]({embed})"
                    except Exception:
                        logger.debug("Auto-publish from agent file:// link failed for %s", resolved, exc_info=True)

            # 3. Code/config or unreachable desktop path: strip dead `file:///` scheme cleanly
            clean_label = label.strip() or resolved.name or decoded
            if fragment and fragment not in clean_label and re.match(r"^L\d+(?:-L?\d+)?$", fragment):
                clean_label = f"{clean_label}#{fragment}"
            return f"`{clean_label}`"

        # Pass 1: Markdown links `[label](file:///...)` and `![alt](file:///...)`
        out_parts: list[str] = []
        last = 0
        for m in _MD_FILE_LINK_RE.finditer(text):
            out_parts.append(text[last : m.start()])
            is_img = m.group(1) == "!"
            label = m.group(2)
            raw_uri = m.group(3)
            out_parts.append(await _resolve_file_uri(raw_uri, label, is_img))
            last = m.end()
        out_parts.append(text[last:])
        rewritten = "".join(out_parts)

        # Pass 2: Any bare `file:///...` URIs outside markdown brackets
        if "file:///" in rewritten:
            bare_parts: list[str] = []
            last = 0
            for m in _BARE_FILE_URI_RE.finditer(rewritten):
                bare_parts.append(rewritten[last : m.start()])
                uri = m.group(0)[len("file://") :]
                base_name = Path(unquote(uri.partition("#")[0])).name or "file"
                bare_parts.append(await _resolve_file_uri(uri, base_name, False))
                last = m.end()
            bare_parts.append(rewritten[last:])
            rewritten = "".join(bare_parts)

        return rewritten

    def resolve_local_variant_path(self, rec: MediaAssetRecord, variant: str = "") -> Path | None:
        derived = self.session_derived_dir(rec.session_id)
        if variant == "thumb":
            p = derived / f"{rec.id}.thumb.webp"
            return p if p.is_file() else None
        if variant == "poster":
            p = derived / f"{rec.id}.poster.webp"
            return p if p.is_file() else None
        if variant == "web":
            p = derived / f"{rec.id}.web.mp4"
            return p if p.is_file() else None
        p = Path(rec.local_path) if rec.local_path else None
        return p if (p and p.is_file()) else None
