"""Git-versioned Visualize metadata, manual refresh, and CSP-protected asset serving routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse, Response

from backend.media import build_visualize_csp
from backend.routes.context import ServerContext


def build_visualize_router(ctx: ServerContext) -> APIRouter:
    router = APIRouter()

    @router.get("/api/v1/sessions/{session_id}/visualize")
    async def get_session_visualize_meta(
        session_id: str, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        session = await ctx.store.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        versions = await ctx.store.list_visualizations(session_id, include_html=False)
        if not versions:
            rec = await ctx.visualize.build_deterministic_snapshot(session)
            versions = [rec.model_dump(exclude={"html"})]
        return {
            "session_id": session_id,
            "viz_url": f"/s/{session_id}/viz/",
            "versions": versions,
            "latest": versions[0] if versions else None,
        }

    @router.post("/api/v1/sessions/{session_id}/visualize/refresh")
    async def refresh_session_visualize(
        session_id: str, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> dict[str, Any]:
        ctx.power.record_user_activity("refresh_visualize")
        session = await ctx.store.get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail="Session not found")
        diff_files = await ctx.hub.get_session_diffs(session_id)
        rec = await ctx.visualize.evolve_visualization(session, diff_files=diff_files, force=True)
        return {
            "ok": True,
            "visualization": rec.model_dump(exclude={"html"}) if rec else None,
            "versions": await ctx.store.list_visualizations(session_id, include_html=False),
        }

    @router.get("/s/{session_id}/viz")
    async def redirect_session_viz_root(
        session_id: str, _user: str = Depends(ctx.verify_tailscale_user)
    ) -> RedirectResponse:
        return RedirectResponse(url=f"/s/{session_id}/viz/", status_code=307)

    @router.get("/s/{session_id}/viz/")
    @router.get("/s/{session_id}/viz/{asset_path:path}")
    async def serve_session_viz_asset(
        session_id: str,
        asset_path: str = "index.html",
        v: int | None = Query(default=None, ge=1),
        _user: str = Depends(ctx.verify_tailscale_user),
    ) -> Response:
        rel = asset_path.strip("/") or "index.html"
        try:
            res = await ctx.visualize.read_asset(session_id, rel, version=v)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if res is None:
            raise HTTPException(status_code=404, detail="Visualization asset not found")
        data, media_type = res
        headers = {"Cache-Control": "no-store"}
        if "text/html" in media_type:
            headers["Content-Security-Policy"] = build_visualize_csp(ctx.cfg.storage_public_url)
        return Response(content=data, media_type=media_type, headers=headers)

    return router
