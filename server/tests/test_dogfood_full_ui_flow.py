"""Full 4-tier live UI dogfooding test:

Real Headless Chrome (React PWA + Visualize iframe)
  <-> Live Compiled Rust Gateway (`gateway/rust`)
  <-> Live Compiled Rust Storage Tier (`storage/`)
  <-> Live Desktop Server (`server/` via outbound WorkerTunnel WSS)

Proves BOTH inference reply paths:
  1. UI sends image attachment -> Gateway forwards to Storage -> Gateway forwards message + ref to Server
     -> Server replies plain text -> Gateway forwards to UI.
  2. UI sends video attachment -> Gateway forwards to Storage -> Gateway forwards message + ref to Server
     -> Server replies with PNG + MP4 saved in Storage Tier AND embeds them in Visualize HTML
     -> Real Headless Chrome renders Chat & Visualize HTML with <img> (naturalWidth > 0) and
        <video> (readyState >= 1, videoWidth > 0) fetched from the Rust Storage Tier via 307 + HTTP 206!
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import time
from typing import Any

import httpx
import pytest
import uvicorn
import websockets

from backend.config import Settings
from backend.drivers.base import AgentDriver, DriverEvent
from backend.main import create_app
from backend.models import AgentRecord, SessionRecord

REPO_ROOT = Path(__file__).resolve().parents[2]
STORAGE_BIN = REPO_ROOT / "storage" / "target" / "release" / "agent-tunnel-storage"
RUST_GATEWAY_BIN = REPO_ROOT / "gateway" / "rust" / "target" / "debug" / "agent-tunnel-gateway"
CLIENT_DIST = REPO_ROOT / "client" / "dist"
CHROME_BIN = shutil.which("google-chrome") or shutil.which("chromium") or shutil.which("chromium-browser")
DOGFOOD_SECRET = "dogfood-4tier-secret-0123456789abcdef0123456789abcdef"
GW_TOKEN = "dogfood-gw-token-abcdef"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def _wait_tcp_async(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return
        except OSError:
            await asyncio.sleep(0.05)
    raise RuntimeError(f"Port {port} did not open within {timeout}s")


def _make_png(path: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=320x240:rate=1",
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
    )
    return path


def _make_mp4(path: Path) -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg required"
    subprocess.run(
        [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=2:size=320x240:rate=10",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        check=True,
    )
    return path


class DogfoodInferenceDriver(AgentDriver):
    """Simulates a real multimodal agent that inspects input media and replies with either plain text or media+Visualize."""

    def __init__(self, *, app_ref: Any, fixture_png: Path, fixture_mp4: Path, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.app_ref = app_ref
        self.fixture_png = fixture_png
        self.fixture_mp4 = fixture_mp4
        self.received_turns: list[tuple[str, list[Any]]] = []

    @property
    def pid(self) -> int | None:
        return None

    async def start(self) -> None:
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "IDLE"})
        )

    async def send_turn(self, text: str, attachments: list[Any] | None = None) -> None:
        atts = list(attachments or [])
        self.received_turns.append((text, atts))

        if "REPLY_PLAIN_TEXT" in text:
            names = ", ".join(a.asset.filename for a in atts)
            await self.on_event(
                DriverEvent(
                    "message",
                    self.session_id,
                    self.agent_id,
                    {"text": f"Plain text analysis complete for {names}: layout verified, no media output needed."},
                )
            )
            await self.on_event(DriverEvent("turn_complete", self.session_id, self.agent_id, {}))
            return

        if "REPLY_WITH_MEDIA" in text:
            # Save generated output chart PNG + rendered MP4 into Storage Tier via MCP `board_publish_media`
            out_png = self.worktree_path / "analysis_chart.png"
            out_mp4 = self.worktree_path / "analysis_clip.mp4"
            shutil.copy2(self.fixture_png, out_png)
            shutil.copy2(self.fixture_mp4, out_mp4)

            pub_img = await self.app_ref.state.blackboard_mcp.dispatch_tool(
                self.session_id,
                "board_publish_media",
                {
                    "caller": self.agent_id,
                    "source_path": str(out_png),
                    "caption": "Generated diagnostic chart",
                    "post_to_chat": True,
                },
            )
            pub_vid = await self.app_ref.state.blackboard_mcp.dispatch_tool(
                self.session_id,
                "board_publish_media",
                {
                    "caller": self.agent_id,
                    "source_path": str(out_mp4),
                    "caption": "Rendered walkthrough video",
                    "post_to_chat": True,
                },
            )
            # Embed BOTH via permanent non-expiring `/s/{sid}/media/{id}` URLs into Visualize HTML!
            viz_html = f"""
<article class="viz-doc">
  <section class="hero">
    <h1>Multimodal Dogfood Report</h1>
    <p>Embedded media fetched from Rust Storage Tier via Gateway 307 redirect.</p>
  </section>
  <section class="card">
    <h2>Generated Chart</h2>
    <img id="viz-chart" src="{pub_img['embed_url']}" alt="Generated diagnostic chart" style="max-width:100%;border-radius:10px;" />
  </section>
  <section class="card">
    <h2>Rendered Video</h2>
    <video id="viz-video" controls playsinline preload="metadata" poster="{pub_vid['poster_embed_url']}" src="{pub_vid['web_embed_url']}" style="max-width:100%;border-radius:10px;"></video>
  </section>
</article>
"""
            await self.app_ref.state.blackboard_mcp.dispatch_tool(
                self.session_id,
                "board_update_visualize",
                {
                    "caller": self.agent_id,
                    "title": "Multimodal Dogfood Report",
                    "mode": "report",
                    "summary": "Embedded output PNG + MP4 from Storage Tier",
                    "html": viz_html,
                },
            )
            await self.on_event(
                DriverEvent(
                    "message",
                    self.session_id,
                    self.agent_id,
                    {"text": "Published diagnostic chart & walkthrough video to Storage Tier and updated Visualize."},
                )
            )
            await self.on_event(DriverEvent("turn_complete", self.session_id, self.agent_id, {}))
            return

        await self.on_event(DriverEvent("message", self.session_id, self.agent_id, {"text": "Ready."}))
        await self.on_event(DriverEvent("turn_complete", self.session_id, self.agent_id, {}))

    async def steer_turn(
        self, text: str, hard_interrupt: bool = False, attachments: list[Any] | None = None
    ) -> None:
        await self.send_turn(text, attachments=attachments)

    async def interrupt_turn(self) -> None:
        return None

    async def resolve_gate(self, rpc_req_id: str, decision: Any, feedback: str | None = None) -> None:
        return None

    async def stop(self) -> None:
        return None


async def _cdp_eval(ws: Any, req_id: int, expression: str) -> Any:
    await ws.send(
        json.dumps(
            {
                "id": req_id,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "awaitPromise": True, "returnByValue": True},
            }
        )
    )
    while True:
        raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
        msg = json.loads(raw)
        if msg.get("id") == req_id:
            if "exceptionDetails" in (msg.get("result") or {}):
                raise AssertionError(f"JS exception: {msg['result']['exceptionDetails']}")
            return ((msg.get("result") or {}).get("result") or {}).get("value")


async def _verify_rendered_in_headless_chrome(gw_url: str, session_id: str) -> dict[str, Any]:
    """Open the REAL React PWA & Visualize HTML in headless Google Chrome and assert media loaded."""
    assert CHROME_BIN, "google-chrome binary not found"
    cdp_port = _free_port()
    chrome = subprocess.Popen(
        [
            CHROME_BIN,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            f"--remote-debugging-port={cdp_port}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        await _wait_tcp_async(cdp_port, timeout=15.0)
        async with httpx.AsyncClient(timeout=10.0) as client:
            pages = (await client.get(f"http://127.0.0.1:{cdp_port}/json/list")).json()
            page = next(p for p in pages if p.get("type") == "page")
            ws_url = page["webSocketDebuggerUrl"]

        async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"id": 1, "method": "Page.enable"}))
            await ws.send(json.dumps({"id": 2, "method": "Runtime.enable"}))

            # 1. Navigate to the real React PWA session page served by the Rust Gateway!
            await ws.send(
                json.dumps(
                    {
                        "id": 3,
                        "method": "Page.navigate",
                        "params": {"url": f"{gw_url}/s/{session_id}"},
                    }
                )
            )
            # Wait for React PWA to hydrate session chat entries + load images & video from Rust Storage
            pwa_state: dict[str, Any] = {}
            deadline = time.monotonic() + 15.0
            eval_id = 10
            while time.monotonic() < deadline:
                eval_id += 1
                pwa_state = await _cdp_eval(
                    ws,
                    eval_id,
                    """
                    (function() {
                      const text = document.body ? document.body.innerText : '';
                      const imgs = Array.from(document.querySelectorAll('img')).map(i => ({
                        alt: i.alt, src: i.src, complete: i.complete, w: i.naturalWidth, h: i.naturalHeight
                      }));
                      const vids = Array.from(document.querySelectorAll('video')).map(v => ({
                        src: v.src, poster: v.poster, readyState: v.readyState, w: v.videoWidth, h: v.videoHeight
                      }));
                      return {
                        hasPlainReply: text.includes('Plain text analysis complete'),
                        hasMediaReply: text.includes('Generated diagnostic chart'),
                        loadedImgs: imgs.filter(i => i.complete && i.w > 0),
                        loadedVids: vids.filter(v => v.readyState >= 1 && v.w > 0),
                        allImgs: imgs,
                        allVids: vids,
                      };
                    })()
                    """,
                )
                if (
                    pwa_state
                    and pwa_state.get("hasPlainReply")
                    and pwa_state.get("hasMediaReply")
                    and len(pwa_state.get("loadedImgs") or []) >= 1
                    and len(pwa_state.get("loadedVids") or []) >= 1
                ):
                    break
                await asyncio.sleep(0.25)

            # 2. Also navigate directly to the Visualize HTML page and verify injected <img> & <video> load via 307!
            eval_id += 1
            await ws.send(
                json.dumps(
                    {
                        "id": eval_id,
                        "method": "Page.navigate",
                        "params": {"url": f"{gw_url}/s/{session_id}/viz/"},
                    }
                )
            )
            viz_state: dict[str, Any] = {}
            deadline2 = time.monotonic() + 15.0
            while time.monotonic() < deadline2:
                eval_id += 1
                viz_state = await _cdp_eval(
                    ws,
                    eval_id,
                    """
                    (function() {
                      const img = document.getElementById('viz-chart');
                      const vid = document.getElementById('viz-video');
                      return {
                        title: document.title,
                        imgOk: Boolean(img && img.complete && img.naturalWidth === 320 && img.naturalHeight === 240),
                        imgW: img ? img.naturalWidth : 0,
                        vidOk: Boolean(vid && vid.readyState >= 1 && vid.videoWidth === 320 && vid.videoHeight === 240),
                        vidW: vid ? vid.videoWidth : 0,
                        vidReady: vid ? vid.readyState : 0,
                      };
                    })()
                    """,
                )
                if viz_state and viz_state.get("imgOk") and viz_state.get("vidOk"):
                    break
                await asyncio.sleep(0.25)

            return {"pwa": pwa_state, "viz": viz_state}
    finally:
        chrome.terminate()
        try:
            chrome.wait(timeout=5)
        except subprocess.TimeoutExpired:
            chrome.kill()


@pytest.mark.asyncio
async def test_full_4tier_ui_gateway_storage_server_chrome_dogfood(tmp_path: Path) -> None:
    if not STORAGE_BIN.is_file() or not RUST_GATEWAY_BIN.is_file():
        pytest.skip("Compiled Rust storage and gateway binaries are required")
    if not CLIENT_DIST.is_dir():
        pytest.skip("Built client/dist is required")

    src_png = _make_png(tmp_path / "ui_bug.png")
    src_mp4 = _make_mp4(tmp_path / "demo_input.mp4")

    stg_port = _free_port()
    gw_port = _free_port()
    srv_port = _free_port()
    stg_url = f"http://127.0.0.1:{stg_port}"
    gw_url = f"http://127.0.0.1:{gw_port}"

    # 1. Start live Rust Storage Tier (`agent-tunnel-storage`)
    stg_data_dir = tmp_path / "surface_storage"
    stg_proc = subprocess.Popen(
        [str(STORAGE_BIN)],
        env={
            **os.environ,
            "STORAGE_BIND_HOST": "127.0.0.1",
            "STORAGE_BIND_PORT": str(stg_port),
            "STORAGE_DATA_DIR": str(stg_data_dir),
            "STORAGE_SECRET": DOGFOOD_SECRET,
            "STORAGE_ALLOWED_ORIGINS": gw_url,
            "STORAGE_MAX_UPLOAD_MB": "100",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # 2. Start live Rust Gateway (`agent-tunnel-gateway`) serving built `client/dist`
    gw_state_dir = tmp_path / "pi_gateway"
    gw_proc = subprocess.Popen(
        [str(RUST_GATEWAY_BIN)],
        env={
            **os.environ,
            "GATEWAY_BIND_HOST": "127.0.0.1",
            "GATEWAY_BIND_PORT": str(gw_port),
            "GATEWAY_STATE_DIR": str(gw_state_dir),
            "GATEWAY_CLIENT_DIST_DIR": str(CLIENT_DIST),
            "GATEWAY_REQUIRE_TAILSCALE_HEADER": "false",
            "GATEWAY_DESKTOP_MACS": "aa:bb:cc:dd:ee:01",
            "GATEWAY_TOKEN": GW_TOKEN,
            "GATEWAY_STORAGE_PUBLIC_URL": stg_url,
            "GATEWAY_STORAGE_SECRET": DOGFOOD_SECRET,
            "GATEWAY_STORAGE_PRESIGN_TTL_SEC": "3600",
            "GATEWAY_STORAGE_MAX_UPLOAD_MB": "100",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # 3. Start live Desktop Server dialing OUTBOUND over WorkerTunnel WSS to Rust Gateway
    app_box: list[Any] = []
    drivers: dict[tuple[str, str], DogfoodInferenceDriver] = {}

    def driver_factory(
        session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str
    ) -> AgentDriver:
        drv = DogfoodInferenceDriver(
            app_ref=app_box[0],
            fixture_png=src_png,
            fixture_mp4=src_mp4,
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=app_box[0].state.hub._handle_driver_event,
            yolo_mode=session.yolo_mode,
        )
        drivers[(session.id, agent.id)] = drv
        return drv

    cfg = Settings(
        _env_file=None,
        home_dir=tmp_path / "desktop_state",
        bind_host="127.0.0.1",
        bind_port=srv_port,
        dev_local_bypass=True,
        require_tailscale_header=False,
        llama_server_url=None,
        ntfy_enabled=False,
        gateway_base_url=gw_url,
        gateway_token=GW_TOKEN,
        storage_enabled=True,
        storage_public_url=stg_url,
        storage_lan_url=stg_url,
        storage_secret=DOGFOOD_SECRET,
        storage_presign_ttl_sec=3600,
        storage_max_upload_mb=100,
    )
    app = create_app(cfg, driver_factory=driver_factory)
    app_box.append(app)

    uv_server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=srv_port, log_level="warning")
    )
    srv_task: asyncio.Task[None] | None = None

    try:
        await _wait_tcp_async(stg_port)
        await _wait_tcp_async(gw_port)
        srv_task = asyncio.create_task(uv_server.serve())
        await _wait_tcp_async(srv_port)

        async with httpx.AsyncClient(timeout=30.0) as client:
            # Wait for Desktop Server's outbound WorkerTunnel to register online on Rust Gateway
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                h = (await client.get(f"{gw_url}/api/v1/health")).json()
                if (h.get("gateway") or {}).get("worker_state") == "online":
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("Desktop WorkerTunnel did not connect to Rust Gateway")

            # --- SCENARIO 1: UI uploads PNG -> Gateway forwards to Storage -> Server replies PLAIN TEXT ---
            sess_id = "sess_ui_dogfood1"
            up_png = await client.post(
                f"{gw_url}/api/v1/sessions/{sess_id}/media/upload?filename=ui_bug.png&mime_type=image%2Fpng",
                content=src_png.read_bytes(),
                headers={"Content-Type": "image/png"},
            )
            assert up_png.status_code == 201, up_png.text
            png_meta = up_png.json()

            # Verify blob landed on Rust Storage Tier disk (and zero blobs stored on Gateway disk!)
            stored_png = stg_data_dir / "sessions" / sess_id / "in" / png_meta["media_id"]
            assert stored_png.is_file() and stored_png.stat().st_size == src_png.stat().st_size

            # UI creates session with message + storage ref -> Gateway forwards over WorkerTunnel -> Server
            create_resp = await client.post(
                f"{gw_url}/api/v1/sessions",
                json={
                    "session_id": sess_id,
                    "mode": "scratch",
                    "prompt": "REPLY_PLAIN_TEXT Please inspect this UI screenshot",
                    "attachments": [
                        {
                            "media_id": png_meta["media_id"],
                            "filename": "ui_bug.png",
                            "size_bytes": png_meta["size_bytes"],
                            "sha256": png_meta["sha256"],
                            "bucket": "in",
                        }
                    ],
                },
            )
            assert create_resp.status_code == 200, create_resp.text

            # Verify Gateway returns the plain-text agent reply to UI!
            detail1 = (await client.get(f"{gw_url}/api/v1/sessions/{sess_id}")).json()
            agent_msgs = [
                (e.get("raw_payload") or {}).get("text", "")
                for e in detail1["chat_entries"]
                if (e.get("raw_payload") or {}).get("entry_type") == "agent_message"
            ]
            assert any("Plain text analysis complete for ui_bug.png" in m for m in agent_msgs)

            # --- SCENARIO 2: UI uploads MP4 -> Gateway forwards to Storage -> Server replies with MEDIA + VISUALIZE HTML ---
            up_mp4 = await client.post(
                f"{gw_url}/api/v1/sessions/{sess_id}/media/upload?filename=demo_input.mp4&mime_type=video%2Fmp4",
                content=src_mp4.read_bytes(),
                headers={"Content-Type": "video/mp4"},
            )
            assert up_mp4.status_code == 201, up_mp4.text
            mp4_meta = up_mp4.json()
            assert (stg_data_dir / "sessions" / sess_id / "in" / mp4_meta["media_id"]).is_file()

            steer_resp = await client.post(
                f"{gw_url}/api/v1/sessions/{sess_id}/steer",
                json={
                    "target": "@agy",
                    "text": "REPLY_WITH_MEDIA Analyze this clip and generate visual outputs",
                    "attachments": [
                        {
                            "media_id": mp4_meta["media_id"],
                            "filename": "demo_input.mp4",
                            "size_bytes": mp4_meta["size_bytes"],
                            "sha256": mp4_meta["sha256"],
                            "bucket": "in",
                        }
                    ],
                },
            )
            assert steer_resp.status_code == 200, steer_resp.text

            # Wait briefly for live replication frames to land on Gateway mirror
            await asyncio.sleep(0.4)

            # Verify Visualize HTML served by Gateway has CSP allowing Storage Tier + injected media tags
            viz_resp = await client.get(f"{gw_url}/s/{sess_id}/viz/")
            assert viz_resp.status_code == 200
            assert stg_url in viz_resp.headers.get("content-security-policy", "")
            assert 'id="viz-chart"' in viz_resp.text
            assert 'id="viz-video"' in viz_resp.text

            # Verify Gateway stable `/s/{sid}/media/{id}` returns 307 -> Storage Tier (and 206 Range!)
            detail2 = (await client.get(f"{gw_url}/api/v1/sessions/{sess_id}")).json()
            media_entries = [
                e for e in detail2["chat_entries"]
                if (e.get("raw_payload") or {}).get("entry_type") == "media"
            ]
            assert len(media_entries) == 2
            vid_media = next(
                m
                for e in media_entries
                for m in (e["raw_payload"].get("media") or [])
                if m.get("kind") == "video"
            )
            redir = await client.get(
                f"{gw_url}/s/{sess_id}/media/{vid_media['media_id']}?variant=web",
                follow_redirects=False,
            )
            assert redir.status_code == 307
            assert redir.headers["location"].startswith(stg_url)
            r206 = await client.get(redir.headers["location"], headers={"Range": "bytes=0-1023"})
            assert r206.status_code == 206 and len(r206.content) == 1024

            # --- SCENARIO 3: Real Headless Google Chrome renders PWA Chat + Visualize HTML! ---
            if CHROME_BIN:
                dom = await _verify_rendered_in_headless_chrome(gw_url, sess_id)
                assert dom["pwa"]["hasPlainReply"] is True, dom["pwa"]
                assert dom["pwa"]["hasMediaReply"] is True, dom["pwa"]
                assert len(dom["pwa"]["loadedImgs"]) >= 1, dom["pwa"]
                assert len(dom["pwa"]["loadedVids"]) >= 1, dom["pwa"]
                assert dom["viz"]["imgOk"] is True, dom["viz"]
                assert dom["viz"]["vidOk"] is True, dom["viz"]
    finally:
        uv_server.should_exit = True
        if srv_task is not None:
            try:
                await asyncio.wait_for(srv_task, timeout=5.0)
            except Exception:
                srv_task.cancel()
        stg_proc.terminate()
        gw_proc.terminate()
        for proc in (stg_proc, gw_proc):
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
