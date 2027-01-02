"""Media presign, URL signing, session media listing, and direct-mode local upload/serve routes."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response

from backend.media import (
    is_safe_inline_mime,
    safe_disk_name,
    sanitize_filename,
    sniff_mime,
    classify_media_kind,
)
from backend.models import MediaAssetRecord
from backend.routes.context import ServerContext


def build_media_router(ctx: ServerContext) -> APIRouter:
    router = APIRouter()

    @router.post("/api/v1/sessions/{session_id}/media/presign")
    async def presign_media_upload(
        session_id: str,
        request: Request,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        ctx.power.record_user_activity("media_presign")
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        filename = str(body.get("filename") or "file.bin")
        try:
            size_bytes = int(body.get("size_bytes") or 0)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid size_bytes")
        try:
            return ctx.media.presign_upload(
                session_id,
                filename=filename,
                size_bytes=size_bytes,
                media_id=str(body["media_id"]) if body.get("media_id") else None,
                force_chunked=bool(body.get("force_chunked", False)),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/api/v1/sessions/{session_id}/media/sign-urls")
    async def sign_media_urls(
        session_id: str,
        request: Request,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        try:
            body = await request.json()
        except Exception:
            body = {}
        items = body.get("items") if isinstance(body, dict) and isinstance(body.get("items"), list) else []
        signed = [
            ctx.media.hydrate_chat_dict({**it, "session_id": session_id})
            for it in items
            if isinstance(it, dict)
        ]
        return {"session_id": session_id, "items": signed}

    @router.get("/api/v1/sessions/{session_id}/media")
    async def list_session_media(
        session_id: str,
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> dict[str, Any]:
        records = await ctx.store.list_media_assets(session_id)
        return {
            "session_id": session_id,
            "items": [ctx.media.hydrate_chat_dict(r.to_chat_dict()) for r in records],
        }

    @router.post("/api/v1/sessions/{session_id}/media/upload")
    @router.put("/api/v1/sessions/{session_id}/media/upload")
    async def upload_media_uniform(
        session_id: str,
        request: Request,
        filename: str = Query(default="file.bin"),
        media_id: str | None = Query(default=None),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> JSONResponse:
        """Uniform upload endpoint (forwards to Storage Tier when enabled, else stores locally)."""
        ctx.power.record_user_activity("media_upload")
        mid = media_id or f"med_{uuid.uuid4().hex[:12]}"
        safe_name = sanitize_filename(filename)
        if ctx.cfg.storage_configured:
            url = f"{ctx.cfg.storage_admin_url}/v1/admin/blobs/{session_id}/in/{mid}"
            resp = await ctx.media._client.put(
                url,
                headers={"X-Storage-Token": ctx.cfg.storage_secret},
                content=request.stream(),
            )
            if resp.status_code >= 400:
                raise HTTPException(status_code=resp.status_code, detail=f"Storage error: {resp.text[:300]}")
            stored = resp.json()
            return JSONResponse(
                {
                    "media_id": mid,
                    "session_id": session_id,
                    "bucket": "in",
                    "filename": safe_name,
                    "size_bytes": int(stored.get("size_bytes") or 0),
                    "sha256": str(stored.get("sha256") or ""),
                    "embed_url": f"/s/{session_id}/media/{mid}",
                },
                status_code=201,
            )
        return await local_direct_upload(session_id, mid, request, filename=safe_name, _user=_user)

    @router.get("/s/{session_id}/media/{media_id}")
    async def serve_or_redirect_session_media(
        session_id: str,
        media_id: str,
        variant: str = Query(default=""),
        download: bool = Query(default=False),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> Response:
        """Stable non-expiring URL for Visualize HTML & Chat: 307 to Storage Tier or serve local fallback."""
        ctx.power.record_user_activity("media_stream")
        rec = await ctx.store.get_media_asset(media_id)
        if rec is None or rec.session_id != session_id:
            raise HTTPException(status_code=404, detail="Media asset not found")
        if ctx.cfg.storage_configured:
            hydrated = ctx.media.hydrate_chat_dict(rec.to_chat_dict())
            v_norm = variant.strip().lower()
            if download:
                target = hydrated.get("download_url") or hydrated.get("url")
            elif v_norm == "thumb" and hydrated.get("thumb_url"):
                target = hydrated["thumb_url"]
            elif v_norm == "poster" and hydrated.get("poster_url"):
                target = hydrated["poster_url"]
            elif v_norm == "web" and hydrated.get("url"):
                target = hydrated["url"]
            else:
                target = hydrated.get("url") or hydrated.get("download_url")
            if target:
                return RedirectResponse(url=str(target), status_code=307, headers={"Cache-Control": "no-store"})
        return await serve_local_media(session_id, media_id, variant=variant, download=download, _user=_user)

    @router.put("/api/v1/sessions/{session_id}/media/upload/{media_id}")
    async def local_direct_upload(
        session_id: str,
        media_id: str,
        request: Request,
        filename: str = Query(default="file.bin"),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> JSONResponse:
        """Direct local upload fallback when external Surface Book storage tier is not configured."""
        ctx.power.record_user_activity("media_upload")
        safe_name = sanitize_filename(filename)
        in_dir = ctx.media.session_in_dir(session_id)
        dest = in_dir / safe_disk_name(media_id, safe_name)
        max_bytes = max(1, int(ctx.cfg.storage_max_upload_mb)) * 1024 * 1024

        hasher = hashlib.sha256()
        total = 0
        tmp = dest.with_suffix(dest.suffix + ".part")
        try:
            with tmp.open("wb") as f:
                async for chunk in request.stream():
                    total += len(chunk)
                    if total > max_bytes:
                        raise HTTPException(status_code=413, detail="Upload exceeds max_upload_mb")
                    hasher.update(chunk)
                    f.write(chunk)
            tmp.replace(dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

        digest = hasher.hexdigest()
        mime = sniff_mime(dest, safe_name)
        kind = classify_media_kind(mime)
        rec = MediaAssetRecord(
            id=media_id,
            session_id=session_id,
            direction="input",
            bucket="in",
            origin="user_upload",
            agent_id="user",
            filename=safe_name,
            mime_type=mime,
            kind=kind,  # type: ignore[arg-type]
            size_bytes=total,
            sha256=digest,
            local_path=str(dest),
        )
        # Only persist metadata row if session already exists (provisional upload before session creation is fine)
        if await ctx.store.get_session(session_id) is not None:
            await ctx.store.upsert_media_asset(rec)
        return JSONResponse(
            {
                "media_id": media_id,
                "session_id": session_id,
                "bucket": "in",
                "filename": safe_name,
                "size_bytes": total,
                "sha256": digest,
                "mime_type": mime,
                "kind": kind,
            },
            status_code=201,
        )

    @router.get("/api/v1/sessions/{session_id}/media/{media_id}/raw")
    async def serve_local_media(
        session_id: str,
        media_id: str,
        variant: str = Query(default=""),
        download: bool = Query(default=False),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> Response:
        ctx.power.record_user_activity("media_stream")
        rec = await ctx.store.get_media_asset(media_id)
        if rec is None or rec.session_id != session_id:
            raise HTTPException(status_code=404, detail="Media asset not found")
        target = ctx.media.resolve_local_variant_path(rec, variant=variant)
        if target is None or not target.is_file():
            raise HTTPException(status_code=404, detail="Media file not available locally")

        if variant in ("thumb", "poster"):
            mime = "image/webp"
            disp_inline = True
        elif variant == "web":
            mime = "video/mp4"
            disp_inline = True
        else:
            mime = rec.mime_type or "application/octet-stream"
            disp_inline = (not download) and is_safe_inline_mime(mime)

        safe_fn = sanitize_filename(rec.filename)
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": (
                f'inline; filename="{safe_fn}"'
                if disp_inline
                else f'attachment; filename="{safe_fn}"'
            ),
            "Cache-Control": "private, max-age=3600",
        }
        if not disp_inline:
            headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return FileResponse(path=Path(target), media_type=mime, headers=headers)

    return router
