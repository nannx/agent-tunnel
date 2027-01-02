"""Tests verifying centralized `agent-tunnel.toml` wiring across server, hook, and client."""

from __future__ import annotations

from pathlib import Path

from backend.config import Settings
from config.loader import (
    load_central_config,
    resolve_client_config,
    resolve_hook_env,
    resolve_llama_launch_spec,
    resolve_server_env,
)


def test_central_toml_resolves_server_hook_and_client(tmp_path: Path, monkeypatch) -> None:
    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        """
[network]
tailnet_login = "alice@example.com"

[server]
host = "workstation"
public_url = "https://workstation.tail.ts.net"
lan_ip = "192.168.10.50"
macs = ["aa:bb:cc:dd:ee:01", "aa:bb:cc:dd:ee:02"]
bind_port = 8443
registered_repos = ["/tmp/repo-a"]

[server.power]
auto_sleep_enabled = true
idle_timeout_sec = 900
vram_tmpfs_path = "/run/nvidia-vram"

[hook]
enabled = true
ssh_target = "pi@192.168.10.5"
public_url = "https://pi.tail.ts.net/wake"
broadcast_addrs = ["192.168.10.255"]
wake_token = "shared-secret"

[client]
server_url = "https://workstation.tail.ts.net"
public_url = "https://ui.tail.ts.net"
""",
        encoding="utf-8",
    )

    raw = load_central_config(toml_path)
    srv_env = resolve_server_env(raw)
    hook_env = resolve_hook_env(raw)
    cli_cfg = resolve_client_config(raw)

    assert srv_env["AGENT_TUNNEL_PUBLIC_BASE_URL"] == "https://workstation.tail.ts.net"
    assert srv_env["AGENT_TUNNEL_POWER_AUTO_SLEEP_ENABLED"] == "true"
    assert srv_env["AGENT_TUNNEL_POWER_IDLE_TIMEOUT_SEC"] == "900"
    assert srv_env["AGENT_TUNNEL_WAKE_SERVICE_URL"] == "https://pi.tail.ts.net/wake"
    assert "https://ui.tail.ts.net" in srv_env["AGENT_TUNNEL_ALLOWED_CORS_ORIGINS"]

    assert hook_env["WAKE_DESKTOP_MACS"] == "aa:bb:cc:dd:ee:01,aa:bb:cc:dd:ee:02"
    assert hook_env["WAKE_DESKTOP_IP"] == "192.168.10.50"
    assert hook_env["WAKE_ALLOWED_LOGINS"] == "alice@example.com"
    assert "https://workstation.tail.ts.net" in hook_env["WAKE_ALLOWED_ORIGINS"]
    assert "https://ui.tail.ts.net" in hook_env["WAKE_ALLOWED_ORIGINS"]
    assert hook_env["WAKE_TOKEN"] == "shared-secret"

    assert cli_cfg["server_url"] == "https://workstation.tail.ts.net"
    assert cli_cfg["wake_url"] == "https://pi.tail.ts.net/wake"
    assert cli_cfg["wake_token"] == "shared-secret"

    # Verify Settings() picks up AGENT_TUNNEL_CONFIG automatically and lets env vars override
    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_path))
    monkeypatch.setenv("AGENT_TUNNEL_POWER_IDLE_TIMEOUT_SEC", "1234")
    settings = Settings(_env_file=None)
    assert settings.public_base_url == "https://workstation.tail.ts.net"
    assert settings.allowed_tailscale_logins == ["alice@example.com"]
    assert settings.allowed_cors_origins == ["https://ui.tail.ts.net"]
    assert settings.wake_service_url == "https://pi.tail.ts.net/wake"
    assert settings.wake_service_token == "shared-secret"
    assert settings.power_auto_sleep_enabled is True
    assert settings.power_idle_timeout_sec == 1234


async def test_server_orthogonal_without_llm_configured(tmp_path: Path) -> None:
    import httpx
    from backend.main import create_app
    from backend.models import Slot0SessionTitleSchema
    from backend.presentation.llama_slot0 import LlamaSlot0Client
    from backend.provider_quota import ProviderQuotaService

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"Unexpected outbound HTTP call when no LLM configured: {request.url}")

    guard_http = httpx.AsyncClient(transport=httpx.MockTransport(fail_if_called))
    cfg = Settings(
        _env_file=None,
        home_dir=tmp_path / "state",
        dev_local_bypass=True,
        require_tailscale_header=False,
        llama_server_url=None,
        ntfy_enabled=False,
    )
    assert cfg.llm_configured is False

    slot0 = LlamaSlot0Client(cfg, http_client=guard_http)
    assert await slot0.complete_structured(Slot0SessionTitleSchema, "Test prompt") is None

    quotas = ProviderQuotaService(cfg, http_client=guard_http)
    card = await quotas._probe_local_gpu()
    assert card.status == "unavailable"

    app = create_app(cfg, llama_http_client=guard_http, worker_relay_http_client=guard_http)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            h = await client.get("/api/v1/health")
            assert h.status_code == 200
            body = h.json()
            assert body["status"] == "ok"
            assert body["llm_configured"] is False
            assert body["llama_slot0_enabled"] is False

            relay = await client.post(
                "/internal/llama-worker/v1/chat/completions",
                headers={"Authorization": f"Bearer {app.state.worker_relay.relay_token}"},
                json={"model": "any", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert relay.status_code == 503
            assert relay.json()["error"]["type"] == "configuration_error"

    await guard_http.aclose()


async def test_server_generic_external_openai_endpoint_without_llama_slots(
    tmp_path: Path, monkeypatch
) -> None:
    import json
    import httpx
    from backend.local_gpu import LlamaWorkerRelay
    from backend.models import Slot0SessionTitleSchema
    from backend.presentation.llama_slot0 import LlamaSlot0Client
    from backend.provider_quota import ProviderQuotaService

    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        """
[llm]
enabled = true
base_url = "https://remote-gpu.tail.ts.net/v1"
api_key = "sk-remote-external"
model = "my-vllm-model"
slot_isolation = false
slot0_enabled = true
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_path))
    cfg = Settings(_env_file=None, home_dir=tmp_path / "state")
    assert cfg.llm_configured is True
    assert cfg.llama_server_url == "https://remote-gpu.tail.ts.net/v1"
    assert cfg.llama_api_key == "sk-remote-external"
    assert cfg.llama_slot_isolation is False

    seen: list[tuple[str, str, dict | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("Authorization", "")
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((str(request.url), auth, body))
        if request.url.path.endswith("/health"):
            return httpx.Response(404)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "my-vllm-model"}]})
        if request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"title": "Remote Title"}'}}]},
            )
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        # 1. Presentation client sends Bearer key and omits llama.cpp-specific id_slot/cache_prompt
        slot0 = LlamaSlot0Client(cfg, http_client=mock_http)
        res = await slot0.complete_structured(Slot0SessionTitleSchema, "Refactor auth")
        assert res is not None and res.title == "Remote Title"
        url, auth, payload = seen[-1]
        assert url == "https://remote-gpu.tail.ts.net/v1/chat/completions"
        assert auth == "Bearer sk-remote-external"
        assert payload is not None
        assert "id_slot" not in payload
        assert "cache_prompt" not in payload

        # 2. Relay preserves payload without stamping id_slot when slot_isolation=False
        relay = LlamaWorkerRelay(
            upstream_base_url=cfg.llama_server_url,
            upstream_api_key=cfg.llama_api_key,
            slot_isolation=cfg.llama_slot_isolation,
            http_client=mock_http,
        )
        rewritten = relay.rewrite_payload({"model": "my-vllm-model", "reasoning_effort": "medium"})
        assert "id_slot" not in rewritten
        assert rewritten["reasoning_effort"] == "medium"

        # 3. Quota probe falls back cleanly to standard OpenAI /v1/models when /health is 404
        quotas = ProviderQuotaService(cfg, http_client=mock_http)
        online, _, _ = await quotas._probe_llama_http()
        assert online is True
    finally:
        await mock_http.aclose()


def test_central_toml_local_model_profile_switching(tmp_path: Path, monkeypatch) -> None:
    """Changing only `[llm].model` swaps GGUF, drafter, mmproj, sampling flags, and server Settings."""
    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        """
[llm]
enabled = true
base_url = "http://127.0.0.1:8090/v1"
model = "Muse-Glimmer-1.5-30B-Uncensored"
context_limit = 524288
slot_isolation = true

[llm.local]
bin = ".state/bin/llama/llama-server"
host = "127.0.0.1"
port = 8090
parallel = 2
kv_unified = true
cont_batching = true
flash_attn = "on"
ngl = 99
cache_type_k = "q8_0"
cache_type_v = "q8_0"

[llm.models."Muse-Glimmer-1.5-30B-Uncensored"]
gguf = ".state/models/muse/model-Q6_K_P.gguf"
mmproj = ".state/models/muse/mmproj-f16.gguf"
model_draft = ".state/models/muse/dflash-Q8_0.gguf"
spec_type = "draft-dflash"
spec_draft_n_max = 15
ngl_draft = 99
context_limit = 1048576
temp = 0.7
top_p = 0.95
top_k = 64
min_p = 0.0
repeat_penalty = 1.0
extra_args = ["--jinja", "--image-max-tokens", "4096"]

[llm.models."Qwen4-35B-A3B"]
gguf = ".state/models/qwen4/qwen4-Q4_K_M.gguf"
context_limit = 1048576
slot0_reasoning_effort = "low"
worker_reasoning_effort = "high"
""",
        encoding="utf-8",
    )

    raw = load_central_config(toml_path)
    muse = resolve_llama_launch_spec(raw, repo_root=tmp_path)
    assert muse["alias"] == "Muse-Glimmer-1.5-30B-Uncensored"
    assert muse["context_limit"] == 1048576
    assert "--model-draft" in muse["argv"]
    assert "--spec-type" in muse["argv"] and "draft-dflash" in muse["argv"]
    assert "--mmproj" in muse["argv"]
    assert "--jinja" in muse["argv"]
    assert "--top-k" in muse["argv"] and "64" in muse["argv"]

    # Switch profile without editing anything except [llm].model (or profile_override)
    qwen = resolve_llama_launch_spec(raw, repo_root=tmp_path, profile_override="Qwen4-35B-A3B")
    assert qwen["alias"] == "Qwen4-35B-A3B"
    assert "--model-draft" not in qwen["argv"]
    assert "--mmproj" not in qwen["argv"]
    assert qwen["gguf"].endswith("qwen4-Q4_K_M.gguf")

    # Verify Settings() & resolve_server_env() pick up active profile overrides
    srv_env = resolve_server_env(raw)
    assert srv_env["AGENT_TUNNEL_LLAMA_MODEL_NAME"] == "Muse-Glimmer-1.5-30B-Uncensored"
    assert srv_env["AGENT_TUNNEL_LLAMA_CONTEXT_LIMIT"] == "1048576"

    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_path))
    s1 = Settings(_env_file=None)
    assert s1.llama_model_name == "Muse-Glimmer-1.5-30B-Uncensored"
    assert s1.llama_context_limit == 1048576

    # Flip 1 line in agent-tunnel.toml -> Settings() reflects Qwen4-35B-A3B profile overrides
    toml_path.write_text(
        toml_path.read_text(encoding="utf-8").replace(
            'model = "Muse-Glimmer-1.5-30B-Uncensored"',
            'model = "Qwen4-35B-A3B"',
        ),
        encoding="utf-8",
    )
    s2 = Settings(_env_file=None)
    assert s2.llama_model_name == "Qwen4-35B-A3B"
    assert s2.llama_worker_reasoning_effort == "high"


def test_local_model_profile_validation_and_edge_cases(tmp_path: Path) -> None:
    """Verify unknown profiles fail fast, extra_args strings are shell-split, and launcher handles errors."""
    import subprocess
    import sys
    import pytest

    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        """
[llm] # inline comment
enabled = true
base_url = "http://127.0.0.1:8090/v1"
model = "custom-alias"

[llm.local]
flash_attn = false
kv_unified = "false"
extra_args = "--jinja --threads 8"

[llm.models."real-profile"]
alias = "custom-alias"
gguf = "models/real.gguf"
cache_type_k = ""
cache_type_v = ""
extra_args = ["--ctx-checkpoints", "4"]
""",
        encoding="utf-8",
    )

    raw = load_central_config(toml_path)
    # Alias lookup resolves real-profile cleanly, string extra_args is NOT char-split, bools parsed safely
    spec = resolve_llama_launch_spec(raw, repo_root=tmp_path)
    assert spec["model"] == "real-profile"
    assert spec["alias"] == "custom-alias"
    assert "--jinja" in spec["argv"] and "--threads" in spec["argv"] and "8" in spec["argv"]
    assert "j" not in spec["argv"]
    assert "--flash-attn" in spec["argv"] and "off" in spec["argv"]
    assert "--kv-unified" not in spec["argv"]
    assert "--cache-type-k" not in spec["argv"]

    # Unknown profile override must raise ValueError (never silently launch wrong model)
    with pytest.raises(ValueError, match="Unknown LLM profile"):
        resolve_llama_launch_spec(raw, repo_root=tmp_path, profile_override="nonexistent")

    # Unknown [llm].model when profiles exist must also raise ValueError
    raw_bad = load_central_config(toml_path)
    raw_bad["llm"]["model"] = "typo-model"
    with pytest.raises(ValueError, match="does not match"):
        resolve_llama_launch_spec(raw_bad, repo_root=tmp_path)

    # Launcher CLI dry-run & missing-config failure handling
    launcher = Path(__file__).resolve().parent.parent.parent / "scripts" / "llama-server-launch.py"
    ok = subprocess.run(
        [sys.executable, str(launcher), "--config", str(toml_path), "--dry-run"],
        capture_output=True,
        text=True,
    )
    assert ok.returncode == 0
    assert "--alias custom-alias" in ok.stdout

    missing = subprocess.run(
        [sys.executable, str(launcher), "--config", str(tmp_path / "does-not-exist.toml"), "--dry-run"],
        capture_output=True,
        text=True,
    )
    assert missing.returncode != 0
    assert "config file not found" in missing.stderr.lower()


async def test_strata_backend_profile_and_server_integration(tmp_path: Path, monkeypatch) -> None:
    """Verify backend='strata' profile resolution, DeepSeek identity, Slot0 reasoning_effort, and Strata quota card."""
    import json
    import httpx
    from backend.models import Slot0SessionTitleSchema
    from backend.presentation.llama_slot0 import LlamaSlot0Client
    from backend.provider_quota import ProviderQuotaService

    strata_cfg = tmp_path / "strata-dsv41.json"
    strata_cfg.write_text(
        json.dumps(
            {
                "model_name": "deepseek-v4.1-flash-gsq-rco-iq2_xxs",
                "dsv41_dspark": str(tmp_path / "dspark.gguf"),
                "dsv41_mmproj": str(tmp_path / "mmproj.gguf"),
                "args": ["--model", str(tmp_path / "shard1.gguf"), "--max-context", "1048576"],
            }
        ),
        encoding="utf-8",
    )
    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        f"""
[llm]
enabled = true
base_url = "http://127.0.0.1:8090/v1"
model = "DeepSeek-V4.1-Flash-1214"
context_limit = 1048576
slot_isolation = false
slot0_enabled = true
slot0_reasoning_effort = "low"
worker_reasoning_effort = "high"

[llm.models."DeepSeek-V4.1-Flash-1214"]
backend = "strata"
bin = "/usr/local/bin/strata"
strata_config = "{strata_cfg}"
host = "127.0.0.1"
port = 8090
slot_isolation = false
""",
        encoding="utf-8",
    )

    raw = load_central_config(toml_path)
    spec = resolve_llama_launch_spec(raw, repo_root=tmp_path)
    assert spec["backend"] == "strata"
    assert spec["strata_config"] == str(strata_cfg)
    assert spec["gguf"] == str(tmp_path / "shard1.gguf")
    assert spec["model_draft"] == str(tmp_path / "dspark.gguf")
    assert spec["mmproj"] == str(tmp_path / "mmproj.gguf")
    assert spec["ld_library_path"] == ""
    assert spec["argv"][:4] == ["/usr/local/bin/strata", "serve", "--profile", str(strata_cfg)]
    assert "--port" in spec["argv"] and "8090" in spec["argv"]

    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_path))
    cfg = Settings(_env_file=None, home_dir=tmp_path / "state")
    assert cfg.llm_backend == "strata"
    assert cfg.llama_slot_isolation is False
    assert cfg.local_agent_id == "deepseek"
    assert cfg.local_agent_label == "DeepSeek"
    assert cfg.local_llm_vision is True
    assert cfg.power_strata_unload_on_sleep is True
    assert cfg.power_strata_reload_on_wake is False

    # Explicit vision = false in agent-tunnel.toml overrides strata_config mmproj auto-detection
    toml_no_vis = tmp_path / "agent-tunnel-no-vis.toml"
    toml_no_vis.write_text(
        toml_path.read_text(encoding="utf-8") + "vision = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_no_vis))
    cfg_no_vis = Settings(_env_file=None, home_dir=tmp_path / "state")
    assert cfg_no_vis.local_llm_vision is False
    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_path))

    seen_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/health"):
            return httpx.Response(200, json={"status": "ok", "service": "strata", "max_context": 1048576})
        if request.url.path.endswith("/props"):
            return httpx.Response(
                200,
                json={
                    "model_alias": "DeepSeek-V4.1-Flash-1214",
                    "total_slots": 1,
                    "default_generation_settings": {"n_ctx": 1048576},
                },
            )
        if request.url.path.endswith("/slots"):
            return httpx.Response(200, json=[{"id": 0, "n_ctx": 1048576, "is_processing": False}])
        if request.url.path.endswith("/chat/completions"):
            seen_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"title": "Strata Title"}'}}]})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        slot0 = LlamaSlot0Client(cfg, http_client=mock_http)
        res = await slot0.complete_structured(Slot0SessionTitleSchema, "Test prompt")
        assert res is not None and res.title == "Strata Title"
        assert "id_slot" not in seen_payloads[-1]
        assert "cache_prompt" not in seen_payloads[-1]
        assert seen_payloads[-1]["reasoning_effort"] == "low"

        quotas = ProviderQuotaService(cfg, http_client=mock_http)
        card = await quotas._probe_local_gpu()
        assert card.status == "ok"
        assert card.context_limit == 1048576
        assert card.total_slots == 1
        assert card.groups[0].name == "DeepSeek-V4.1-Flash-1214"
    finally:
        await mock_http.aclose()


def test_central_toml_server_state_dir_and_env_precedence(tmp_path: Path, monkeypatch) -> None:
    """`[server].state_dir` configures centralized mutable state, with AGENT_TUNNEL_HOME env taking precedence."""
    from config.loader import load_central_config, resolve_llama_launch_spec, resolve_state_dir

    xdg_state = tmp_path / "xdg-state"
    (xdg_state / "bin" / "llama").mkdir(parents=True)
    llama_bin = xdg_state / "bin" / "llama" / "llama-server"
    llama_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    dsh_bin = xdg_state / "bin" / "dsh"
    dsh_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    toml_path = tmp_path / "agent-tunnel.toml"
    toml_path.write_text(
        f"""
[server]
state_dir = "{xdg_state}"

[llm]
enabled = true
base_url = "http://127.0.0.1:8090/v1"
model = "Qwen4-35B-A3B"

[llm.local]
bin = ".state/bin/llama/llama-server"

[llm.models."Qwen4-35B-A3B"]
gguf = "/data/models/qwen4.gguf"
""",
        encoding="utf-8",
    )

    monkeypatch.delenv("AGENT_TUNNEL_HOME", raising=False)
    monkeypatch.delenv("AGENT_TUNNEL_HOME_DIR", raising=False)
    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", str(toml_path))

    raw = load_central_config(toml_path)
    assert resolve_state_dir(raw, repo_root=tmp_path) == xdg_state.resolve()

    spec = resolve_llama_launch_spec(raw, repo_root=tmp_path)
    assert spec["bin"] == str(llama_bin.resolve())
    assert spec["gguf"] == "/data/models/qwen4.gguf"

    cfg = Settings(_env_file=None)
    assert cfg.home_dir == xdg_state.resolve()
    assert cfg.db_path == xdg_state.resolve() / "agent_tunnel.db"
    assert cfg.dsh_bin == str(dsh_bin.resolve())

    # AGENT_TUNNEL_HOME env var overrides [server].state_dir
    env_override = tmp_path / "env-override-state"
    monkeypatch.setenv("AGENT_TUNNEL_HOME", str(env_override))
    assert resolve_state_dir(raw, repo_root=tmp_path) == env_override.resolve()
    cfg_env = Settings(_env_file=None)
    assert cfg_env.home_dir == env_override.resolve()
    assert cfg_env.db_path == env_override.resolve() / "agent_tunnel.db"


def test_migrate_state_script_rewrites_db_and_toml(tmp_path: Path) -> None:
    """`scripts/migrate-state.py --no-service` copies state, rewrites DB paths, and updates TOML."""
    import importlib.util
    import sqlite3

    repo_root = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("migrate_state", repo_root / "scripts" / "migrate-state.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    src = tmp_path / "repo" / ".state"
    dst = tmp_path / "xdg-state"
    (src / "bin").mkdir(parents=True)
    (src / "dsh").mkdir(parents=True)
    (src / "models").mkdir(parents=True)
    (src / "models" / "huge.gguf").write_text("weights", encoding="utf-8")
    (src / "bin" / "dsh").write_text("#!/bin/sh\n", encoding="utf-8")
    (src / "dsh" / "patch-s1-deepseek.yml").write_text(
        f'outputDirectory: "{src}/dsh/home/office-kit/outputs"\n', encoding="utf-8"
    )

    db = src / "agent_tunnel.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, worktree_path TEXT)")
    conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, worktree_path TEXT)")
    conn.execute("CREATE TABLE media_assets (id TEXT PRIMARY KEY, local_path TEXT)")
    conn.execute("INSERT INTO sessions VALUES ('s1', ?)", (f"{src}/scratch/s1",))
    conn.execute("INSERT INTO agents VALUES ('a1', ?)", (f"{src}/scratch/s1",))
    conn.execute("INSERT INTO media_assets VALUES ('m1', ?)", (f"{src}/files/s1/out/a.png",))
    conn.commit()
    conn.close()

    toml_path = tmp_path / "repo" / "agent-tunnel.toml"
    toml_path.write_text(
        f"""
[server]
bind_host = "127.0.0.1"
dsh_bin = "{src}/bin/dsh"
""",
        encoding="utf-8",
    )

    rc = mod.main([str(dst), "--source", str(src), "--config", str(toml_path), "--no-service"])
    assert rc == 0
    assert (dst / "bin" / "dsh").is_file()
    assert not (dst / "models" / "huge.gguf").exists()  # models excluded by default

    conn2 = sqlite3.connect(str(dst / "agent_tunnel.db"))
    assert conn2.execute("SELECT worktree_path FROM sessions WHERE id='s1'").fetchone()[0] == f"{dst}/scratch/s1"
    assert conn2.execute("SELECT worktree_path FROM agents WHERE id='a1'").fetchone()[0] == f"{dst}/scratch/s1"
    assert conn2.execute("SELECT local_path FROM media_assets WHERE id='m1'").fetchone()[0] == f"{dst}/files/s1/out/a.png"
    conn2.close()

    assert f"{dst}/dsh/home/office-kit/outputs" in (dst / "dsh" / "patch-s1-deepseek.yml").read_text(encoding="utf-8")
    updated_toml = toml_path.read_text(encoding="utf-8")
    assert f'state_dir = "{dst}"' in updated_toml
    assert f'dsh_bin = "{dst}/bin/dsh"' in updated_toml





