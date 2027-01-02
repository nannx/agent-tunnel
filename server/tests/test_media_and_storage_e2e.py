"""End-to-end integration & live dogfooding tests across Rust Storage, Rust/Python Gateways, Desktop Server & ffmpeg."""

from __future__ import annotations

import asyncio
import base64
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

from backend.config import Settings
from backend.drivers.acp_driver import AcpDriver
from backend.drivers.base import AgentDriver, DriverEvent
from backend.drivers.codex_driver import CodexAppServerDriver
from backend.drivers.dsh_acp_driver import DshAcpDriver
from backend.main import create_app
from backend.media import (
    compute_presign_signature,
    sniff_mime,
)
from backend.models import AgentRecord, SessionRecord
from config.loader import (
    load_central_config,
    resolve_client_config,
    resolve_gateway_env,
    resolve_server_env,
    resolve_storage_env,
)
from gateway.presign import compute_signature as gw_compute_signature

REPO_ROOT = Path(__file__).resolve().parents[2]
STORAGE_BIN = REPO_ROOT / "storage" / "target" / "release" / "agent-tunnel-storage"
RUST_GATEWAY_BIN = REPO_ROOT / "gateway" / "rust" / "target" / "debug" / "agent-tunnel-gateway"
TEST_SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_tcp(host: str, port: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"Service did not start on {host}:{port} within {timeout}s")


def _make_real_png(path: Path) -> Path:
    """Create a real valid 320x240 PNG image via ffmpeg (or minimal valid PNG fallback)."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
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
    # Minimal 1x1 PNG fallback
    png_b64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    path.write_bytes(base64.b64decode(png_b64))
    return path


def _make_real_mp4(path: Path, *, pix_fmt: str = "yuv420p") -> Path:
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "ffmpeg is required for live video dogfooding test"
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
            pix_fmt,
            "-c:a",
            "aac",
            "-shortest",
            str(path),
        ],
        check=True,
    )
    return path


class RecordingMultimodalDriver(AgentDriver):
    """Test driver that records received attachments and supports triggering turn_complete / media_output."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.turns: list[tuple[str, list[Any]]] = []

    @property
    def pid(self) -> int | None:
        return None

    async def start(self) -> None:
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "IDLE"})
        )

    async def send_turn(self, text: str, attachments: list[Any] | None = None) -> None:
        self.turns.append((text, list(attachments or [])))
        await self.on_event(
            DriverEvent("message", self.session_id, self.agent_id, {"text": f"Processed {len(attachments or [])} file(s)."})
        )
        await self.on_event(
            DriverEvent("turn_complete", self.session_id, self.agent_id, {})
        )

    async def steer_turn(
        self, text: str, hard_interrupt: bool = False, attachments: list[Any] | None = None
    ) -> None:
        await self.send_turn(text, attachments=attachments)

    async def interrupt_turn(self) -> None:
        return None

    async def resolve_gate(self, rpc_req_id: str, decision: Any, feedback: str | None = None) -> None:
        return None

    async def emit_native_png(self, png_bytes: bytes) -> None:
        await self.on_event(
            DriverEvent(
                "media_output",
                self.session_id,
                self.agent_id,
                {
                    "type": "image",
                    "mime_type": "image/png",
                    "filename": "native_chart.png",
                    "data_b64": base64.b64encode(png_bytes).decode("ascii"),
                },
            )
        )

    async def stop(self) -> None:
        return None


def test_python_presign_matches_golden_protocol_vectors() -> None:
    proto = json.loads((REPO_ROOT / "protocol" / "storage_presign.json").read_text(encoding="utf-8"))
    secret = proto["golden_vectors"]["secret"]
    for case in proto["golden_vectors"]["cases"]:
        srv_sig = compute_presign_signature(
            secret,
            case["method"],
            case["path"],
            int(case["exp"]),
            max_bytes=int(case["max_bytes"]),
            ct=case["ct"],
            disp=case["disp"],
            fn=case["fn"],
        )
        gw_sig = gw_compute_signature(
            secret,
            case["method"],
            case["path"],
            int(case["exp"]),
            max_bytes=int(case["max_bytes"]),
            ct=case["ct"],
            disp=case["disp"],
            fn=case["fn"],
        )
        assert srv_sig == case["sig"], f"server sig mismatch for {case['name']}"
        assert gw_sig == case["sig"], f"gateway sig mismatch for {case['name']}"


def test_central_config_resolves_storage_and_vision(tmp_path: Path) -> None:
    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        """
[network]
tailnet_login = "user@example.com"

[server]
public_url = "https://desktop.tail.ts.net"
macs = ["aa:bb:cc:dd:ee:01"]

[llm]
enabled = true
base_url = "http://127.0.0.1:8090/v1"
model = "Muse-Glimmer"

[llm.models."Muse-Glimmer"]
mmproj = ".state/models/mmproj.gguf"

[gateway]
enabled = true
public_url = "https://pi.tail.ts.net:8443"
token = "gw-secret"

[storage]
enabled = true
ssh_target = "user@storage-box"
public_url = "https://storage-box.tail.ts.net:8443"
lan_url = "http://192.168.1.60:8788"
secret = "storage-secret-hex"
max_upload_mb = 750
max_disk_gb = 120
""",
        encoding="utf-8",
    )
    cfg = load_central_config(toml_path)
    stg_env = resolve_storage_env(cfg)
    gw_env = resolve_gateway_env(cfg)
    srv_env = resolve_server_env(cfg)
    cli_cfg = resolve_client_config(cfg)

    assert stg_env["STORAGE_ENABLED"] == "true"
    assert stg_env["STORAGE_SECRET"] == "storage-secret-hex"
    assert "https://pi.tail.ts.net:8443" in stg_env["STORAGE_ALLOWED_ORIGINS"]
    assert gw_env["GATEWAY_STORAGE_PUBLIC_URL"] == "https://storage-box.tail.ts.net:8443"
    assert gw_env["GATEWAY_STORAGE_SECRET"] == "storage-secret-hex"
    assert srv_env["AGENT_TUNNEL_STORAGE_ENABLED"] == "true"
    assert srv_env["AGENT_TUNNEL_STORAGE_LAN_URL"] == "http://192.168.1.60:8788"
    assert srv_env["AGENT_TUNNEL_LOCAL_LLM_VISION"] == "true"
    assert cli_cfg["storage_enabled"] is True
    assert "storage_secret" not in cli_cfg


def test_driver_multimodal_adapters_and_vision_gating(tmp_path: Path) -> None:
    png = _make_real_png(tmp_path / "sample.png")
    sb = _make_real_png(tmp_path / "storyboard.jpg")

    from backend.media import PreparedAttachment
    from backend.models import MediaAssetRecord

    img_att = PreparedAttachment(
        asset=MediaAssetRecord(
            id="med_i1",
            session_id="sess_t",
            filename="sample.png",
            mime_type="image/png",
            kind="image",
            size_bytes=png.stat().st_size,
        ),
        local_path=png,
        model_image_path=png,
    )
    vid_att = PreparedAttachment(
        asset=MediaAssetRecord(
            id="med_v1",
            session_id="sess_t",
            filename="clip.mp4",
            mime_type="video/mp4",
            kind="video",
            size_bytes=12345,
        ),
        local_path=tmp_path / "clip.mp4",
        storyboard_path=sb,
    )

    # 1. ACP driver builds image blocks only when promptCapabilities.image is true
    async def noop_event(_e: DriverEvent) -> None:
        return None

    acp = AcpDriver(
        command=["echo"],
        session_id="sess_t",
        agent_id="agy",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:1",
        mcp_token="tok",
        on_event=noop_event,
    )
    acp.prompt_capabilities = {"image": True, "embeddedContext": True}
    blocks = acp._build_acp_prompt_blocks("Analyze these", [img_att, vid_att])
    assert blocks[0]["type"] == "text"
    assert sum(1 for b in blocks if b["type"] == "image") == 2

    acp.prompt_capabilities = {"image": False}
    blocks_no_img = acp._build_acp_prompt_blocks("Analyze these", [img_att, vid_att])
    assert len(blocks_no_img) == 1 and blocks_no_img[0]["type"] == "text"

    # 2. Codex driver sends localImage items for image & video storyboard
    codex_items = CodexAppServerDriver._build_codex_input("Check", [img_att, vid_att])
    assert [i["type"] for i in codex_items] == ["text", "localImage", "localImage"]

    # 3. DshAcpDriver gates `input: [text, image]` on Settings.local_llm_vision
    cfg_text_only = Settings(
        _env_file=None, home_dir=tmp_path / "s1", local_llm_vision=False, llama_model_name="DeepSeek-V4.1"
    )
    dsh_text = DshAcpDriver(
        dsh_bin="dsh",
        state_dir=tmp_path / "s1",
        llama_server_url="http://127.0.0.1:8090/v1",
        settings=cfg_text_only,
        session_id="sess_t",
        agent_id="deepseek",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:1",
        mcp_token="tok",
        on_event=noop_event,
    )
    assert "- image" not in dsh_text._render_patch_yaml()

    cfg_vision = Settings(
        _env_file=None, home_dir=tmp_path / "s2", local_llm_vision=True, llama_model_name="Muse-Glimmer"
    )
    dsh_vision = DshAcpDriver(
        dsh_bin="dsh",
        state_dir=tmp_path / "s2",
        llama_server_url="http://127.0.0.1:8090/v1",
        settings=cfg_vision,
        session_id="sess_t",
        agent_id="glimmer",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:1",
        mcp_token="tok",
        on_event=noop_event,
    )
    assert "- image" in dsh_vision._render_patch_yaml()


@pytest.mark.asyncio
async def test_live_4tier_rust_storage_gateway_server_video_and_image_e2e(tmp_path: Path) -> None:
    """LIVE DOGFOODING: Real Rust storage binary + Rust gateway binary + Desktop server + real ffmpeg video/PNG!"""
    if not STORAGE_BIN.is_file():
        pytest.skip(f"Rust storage binary not built at {STORAGE_BIN}")

    # 1. Start LIVE compiled Rust `agent-tunnel-storage` process on ephemeral port
    stg_port = _free_port()
    stg_url = f"http://127.0.0.1:{stg_port}"
    stg_data_dir = tmp_path / "storage_data"
    stg_env = {
        **os.environ,
        "STORAGE_BIND_HOST": "127.0.0.1",
        "STORAGE_BIND_PORT": str(stg_port),
        "STORAGE_DATA_DIR": str(stg_data_dir),
        "STORAGE_SECRET": TEST_SECRET,
        "STORAGE_ALLOWED_ORIGINS": "http://127.0.0.1:8787,http://test",
        "STORAGE_MAX_UPLOAD_MB": "100",
    }
    stg_proc = subprocess.Popen(
        [str(STORAGE_BIN)],
        env=stg_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # 2. Optionally start LIVE Rust Gateway binary pointed at that Storage Tier (desktop sleeping / offline test!)
    gw_proc: subprocess.Popen[bytes] | None = None
    gw_url = ""
    if RUST_GATEWAY_BIN.is_file():
        gw_port = _free_port()
        gw_url = f"http://127.0.0.1:{gw_port}"
        gw_env = {
            **os.environ,
            "GATEWAY_BIND_HOST": "127.0.0.1",
            "GATEWAY_BIND_PORT": str(gw_port),
            "GATEWAY_STATE_DIR": str(tmp_path / "gw_state"),
            "GATEWAY_REQUIRE_TAILSCALE_HEADER": "false",
            "GATEWAY_DESKTOP_MACS": "aa:bb:cc:dd:ee:01",
            "GATEWAY_STORAGE_PUBLIC_URL": stg_url,
            "GATEWAY_STORAGE_SECRET": TEST_SECRET,
            "GATEWAY_STORAGE_PRESIGN_TTL_SEC": "3600",
            "GATEWAY_STORAGE_MAX_UPLOAD_MB": "100",
        }
        gw_proc = subprocess.Popen(
            [str(RUST_GATEWAY_BIN)],
            env=gw_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    try:
        _wait_tcp("127.0.0.1", stg_port)
        if gw_proc is not None:
            _wait_tcp("127.0.0.1", int(gw_url.rsplit(":", 1)[1]))

        # Generate real media fixtures using host ffmpeg
        src_png = _make_real_png(tmp_path / "input_photo.png")
        src_mp4 = _make_real_mp4(tmp_path / "input_clip.mp4")
        out_raw_mp4 = _make_real_mp4(tmp_path / "agent_render_444.mp4", pix_fmt="yuv444p")
        out_svg = tmp_path / "agent_diagram.svg"
        out_svg.write_text('<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', encoding="utf-8")

        # 3. Boot Desktop Server configured against the LIVE Rust Storage binary
        drivers: dict[tuple[str, str], RecordingMultimodalDriver] = {}

        def driver_factory(
            session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str
        ) -> AgentDriver:
            drv = RecordingMultimodalDriver(
                session_id=session.id,
                agent_id=agent.id,
                worktree_path=Path(agent.worktree_path),
                mcp_url=mcp_url,
                mcp_token=mcp_token,
                on_event=app.state.hub._handle_driver_event,
                yolo_mode=session.yolo_mode,
            )
            drivers[(session.id, agent.id)] = drv
            return drv

        cfg = Settings(
            _env_file=None,
            home_dir=tmp_path / "server_state",
            dev_local_bypass=True,
            require_tailscale_header=False,
            llama_server_url=None,
            ntfy_enabled=False,
            storage_enabled=True,
            storage_public_url=stg_url,
            storage_lan_url=stg_url,
            storage_secret=TEST_SECRET,
            storage_presign_ttl_sec=3600,
            storage_max_upload_mb=100,
        )
        app = create_app(cfg, driver_factory=driver_factory)

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(timeout=30.0) as net, httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://server.test"
            ) as srv:
                # Health check on live Rust Storage
                hz = await net.get(f"{stg_url}/healthz")
                assert hz.status_code == 200 and hz.json()["status"] == "ok"

                # 4. Presign upload via LIVE Rust Gateway (offline/stateless!) if built, else server
                sess_id = "sess_dogfood1"
                if gw_url:
                    p_img = (
                        await net.post(
                            f"{gw_url}/api/v1/sessions/{sess_id}/media/presign",
                            json={"filename": "input_photo.png", "size_bytes": src_png.stat().st_size},
                        )
                    ).json()
                    p_vid = (
                        await net.post(
                            f"{gw_url}/api/v1/sessions/{sess_id}/media/presign",
                            json={
                                "filename": "input_clip.mp4",
                                "size_bytes": src_mp4.stat().st_size,
                                "force_chunked": True,
                            },
                        )
                    ).json()
                else:
                    p_img = (
                        await srv.post(
                            f"/api/v1/sessions/{sess_id}/media/presign",
                            json={"filename": "input_photo.png", "size_bytes": src_png.stat().st_size},
                        )
                    ).json()
                    p_vid = (
                        await srv.post(
                            f"/api/v1/sessions/{sess_id}/media/presign",
                            json={
                                "filename": "input_clip.mp4",
                                "size_bytes": src_mp4.stat().st_size,
                                "force_chunked": True,
                            },
                        )
                    ).json()

                assert p_img["mode"] == "put"
                assert p_vid["mode"] == "chunked"

                # 5a. Direct single PUT upload of real PNG to LIVE Rust Storage
                put_resp = await net.put(p_img["upload_url"], content=src_png.read_bytes())
                assert put_resp.status_code == 201
                img_info = put_resp.json()

                # 5b. Direct multi-chunk resumable PATCH + HEAD + complete upload of real MP4 to LIVE Rust Storage
                vid_bytes = src_mp4.read_bytes()
                mid_split = len(vid_bytes) // 2
                r1 = await net.patch(
                    p_vid["upload_url"],
                    headers={"Upload-Offset": "0"},
                    content=vid_bytes[:mid_split],
                )
                assert r1.status_code == 204
                assert int(r1.headers["upload-offset"]) == mid_split

                rh = await net.head(p_vid["head_url"])
                assert rh.status_code == 204
                assert int(rh.headers["upload-offset"]) == mid_split

                r2 = await net.patch(
                    p_vid["upload_url"],
                    headers={"Upload-Offset": str(mid_split)},
                    content=vid_bytes[mid_split:],
                )
                assert r2.status_code == 204
                assert int(r2.headers["upload-offset"]) == len(vid_bytes)

                rc = await net.post(p_vid["complete_url"])
                assert rc.status_code == 201
                vid_info = rc.json()
                assert vid_info["size_bytes"] == len(vid_bytes)

                # 6. Create session with BOTH attachments (empty prompt allowed!)
                create_res = await srv.post(
                    "/api/v1/sessions",
                    json={
                        "session_id": sess_id,
                        "mode": "scratch",
                        "prompt": "",
                        "attachments": [
                            {
                                "media_id": p_img["media_id"],
                                "filename": "input_photo.png",
                                "size_bytes": img_info["size_bytes"],
                                "sha256": img_info["sha256"],
                            },
                            {
                                "media_id": p_vid["media_id"],
                                "filename": "input_clip.mp4",
                                "size_bytes": vid_info["size_bytes"],
                                "sha256": vid_info["sha256"],
                            },
                        ],
                    },
                )
                assert create_res.status_code == 200, create_res.text

                # Verify driver received manifest + 2 prepared attachments (with real ffmpeg storyboard!)
                drv = drivers[(sess_id, "agy")]
                assert len(drv.turns) == 1
                turn_text, turn_atts = drv.turns[0]
                assert "input_photo.png" in turn_text and "input_clip.mp4" in turn_text
                assert len(turn_atts) == 2
                assert turn_atts[0].asset.kind == "image" and turn_atts[0].asset.has_thumb is True
                assert turn_atts[1].asset.kind == "video" and turn_atts[1].asset.has_poster is True
                assert turn_atts[1].storyboard_path is not None and turn_atts[1].storyboard_path.is_file()

                # 7. Output Channel A: MCP `board_publish_media` on yuv444p MP4 -> normalized to yuv420p +faststart web stream!
                session_rec = await app.state.store.get_session(sess_id)
                assert session_rec is not None
                work_mp4 = Path(session_rec.worktree_path) / "render.mp4"
                shutil.copy2(out_raw_mp4, work_mp4)
                mcp_res = await app.state.blackboard_mcp.dispatch_tool(
                    sess_id,
                    "board_publish_media",
                    {
                        "caller": "agy",
                        "source_path": "render.mp4",
                        "caption": "Rendered simulation clip",
                        "post_to_chat": True,
                    },
                )
                assert mcp_res["ok"] is True
                assert mcp_res["kind"] == "video"
                assert mcp_res["has_poster"] is True
                assert mcp_res["has_web_video"] is True

                # Verify HTTP 206 Partial Content scrubbing directly against LIVE Rust Storage!
                range_resp = await net.get(mcp_res["url"], headers={"Range": "bytes=0-1023"})
                assert range_resp.status_code == 206
                assert range_resp.headers["content-range"].startswith("bytes 0-1023/")
                assert range_resp.headers["content-type"] == "video/mp4"
                assert "inline" in range_resp.headers["content-disposition"]
                assert len(range_resp.content) == 1024

                # Verify poster WebP fetches cleanly from LIVE Rust Storage!
                poster_resp = await net.get(mcp_res["poster_url"])
                assert poster_resp.status_code == 200
                assert poster_resp.content[:4] == b"RIFF" and poster_resp.content[8:12] == b"WEBP"

                # 8. Output Channel B: AGENT_TUNNEL_OUTPUT_DIR outbox auto-scan (SVG + PNG) on turn_complete!
                outbox_dir = app.state.media.session_outbox_dir(sess_id)
                shutil.copy2(out_svg, outbox_dir / "diagram.svg")
                shutil.copy2(src_png, outbox_dir / "chart.png")
                await srv.post(
                    f"/api/v1/sessions/{sess_id}/steer",
                    json={"target": "@agy", "text": "Finish up"},
                )

                # 9. Output Channel C: Native ACP inline image block capture
                await drv.emit_native_png(src_png.read_bytes())

                # 10. List all session media & verify XSS enforcement on SVG output!
                media_list = (await srv.get(f"/api/v1/sessions/{sess_id}/media")).json()["items"]
                names = {it["filename"]: it for it in media_list}
                assert {"input_photo.png", "input_clip.mp4", "render.mp4", "diagram.svg", "chart.png", "native_chart.png"} <= set(names)

                svg_item = names["diagram.svg"]
                assert sniff_mime(Path(out_svg), "diagram.svg") == "image/svg+xml"
                svg_resp = await net.get(svg_item["url"])
                assert svg_resp.status_code == 200
                assert "attachment" in svg_resp.headers["content-disposition"]
                assert svg_resp.headers["x-content-type-options"] == "nosniff"
                assert svg_resp.headers["content-security-policy"] == "default-src 'none'; sandbox"

                # 11. Verify Visualize CSP includes the live Storage origin!
                viz_resp = await srv.get(f"/s/{sess_id}/viz/")
                assert viz_resp.status_code == 200
                csp = viz_resp.headers.get("content-security-policy", "")
                assert stg_url in csp and "media-src" in csp

                # 12. Verify chat_entries contain hydrated signed media URLs
                detail = (await srv.get(f"/api/v1/sessions/{sess_id}")).json()
                media_entries = [
                    e for e in detail["chat_entries"]
                    if (e.get("raw_payload") or {}).get("entry_type") == "media"
                ]
                assert len(media_entries) >= 3
                assert all(
                    m.get("url", "").startswith(stg_url)
                    for e in media_entries
                    for m in (e["raw_payload"].get("media") or [])
                )

                # 13. Cascade DELETE session purges blobs from LIVE Rust Storage!
                del_resp = await srv.delete(f"/api/v1/sessions/{sess_id}")
                assert del_resp.status_code == 200
                after_del = await net.get(
                    f"{stg_url}/v1/admin/blobs/{sess_id}/out/{mcp_res['media_id']}",
                    headers={"X-Storage-Token": TEST_SECRET},
                )
                assert after_del.status_code == 404
    finally:
        stg_proc.terminate()
        try:
            stg_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            stg_proc.kill()
        if gw_proc is not None:
            gw_proc.terminate()
            try:
                gw_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                gw_proc.kill()


def _minimal_pdf_bytes() -> bytes:
    """Valid 1-page PDF with Hello World text (renderable by pdftoppm)."""
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n"
        b"4 0 obj << /Length 44 >> stream\nBT /F1 18 Tf 24 80 Td (Hello PDF) Tj ET\nendstream endobj\n"
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
        b"xref\n0 6\n"
        b"0000000000 65535 f \n"
        b"0000000009 00000 n \n"
        b"0000000058 00000 n \n"
        b"0000000115 00000 n \n"
        b"0000000241 00000 n \n"
        b"0000000335 00000 n \n"
        b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n405\n%%EOF\n"
    )


@pytest.mark.asyncio
async def test_pdf_thumbnail_and_agent_file_uri_rewrite(tmp_path: Path) -> None:
    """Verify PDF page-1 WebP thumbnails, deduplicated file:// rewriting, and auto-publishing."""
    cfg = Settings(
        _env_file=None,
        home_dir=tmp_path / "server_state",
        dev_local_bypass=True,
        require_tailscale_header=False,
        llama_server_url=None,
        ntfy_enabled=False,
        storage_enabled=False,
    )
    app = create_app(cfg)

    async with app.router.lifespan_context(app):
        work_dir = tmp_path / "work"
        work_dir.mkdir(parents=True, exist_ok=True)
        sess = SessionRecord(
            id="sess_pdfrewrite",
            title="PDF & file:// rewrite test",
            mode="scratch",
            worktree_path=str(work_dir),
            yolo_mode=False,
        )
        await app.state.store.create_session(sess)

        # 1. Publish a PDF explicitly via publish_output_file -> generates Page-1 WebP thumb & page_count
        pdf_file = work_dir / "resume.pdf"
        pdf_file.write_bytes(_minimal_pdf_bytes())
        pub = await app.state.media.publish_output_file(
            sess, pdf_file, agent_id="agy", caption="Improved resume", post_to_chat=True
        )
        assert pub["ok"] is True
        assert pub["mime_type"] == "application/pdf"
        assert pub["meta"].get("page_count") == 1
        if shutil.which("pdftoppm"):
            assert pub["has_thumb"] is True
            assert "thumb_url" in pub
            thumb_local = app.state.media.resolve_local_variant_path(
                await app.state.store.get_media_asset(pub["media_id"]), "thumb"
            )
            assert thumb_local is not None and thumb_local.is_file()
            assert thumb_local.read_bytes()[:4] == b"RIFF"

        # 2. Prepare an UNPUBLISHED image inside session worktree + a code file
        chart_file = work_dir / "chart.png"
        chart_file.write_bytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
            )
        )
        code_file = work_dir / "sessions.rs"
        code_file.write_text("fn main() {}\n")

        raw_msg = (
            f"Published [resume.pdf](file://{pdf_file}), "
            f"created ![chart](file://{chart_file}), "
            f"and updated [sessions.rs](file://{code_file}#L1-L5)."
        )
        rewritten = await app.state.media.rewrite_agent_message_links(
            sess, raw_msg, agent_id="agy"
        )

        # Zero raw desktop file:// paths remain!
        assert "file://" not in rewritten
        # Already-published PDF reused cleanly without duplicate media entry
        assert f"[resume.pdf](/s/{sess.id}/media/{pub['media_id']})" in rewritten
        # Unpublished PNG auto-published and rewritten as inline markdown image!
        assets = await app.state.store.list_media_assets(sess.id)
        by_name = {a.filename: a for a in assets}
        assert list(by_name.keys()).count("resume.pdf") == 1
        assert "chart.png" in by_name
        assert f"![chart](/s/{sess.id}/media/{by_name['chart.png'].id})" in rewritten
        # Source code file NOT auto-published, stripped cleanly to inline code chip
        assert "sessions.rs" not in by_name
        assert "`sessions.rs#L1-L5`" in rewritten

