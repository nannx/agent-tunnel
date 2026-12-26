"""Tests verifying centralized `agent-tunnel.toml` wiring across server, hook, and client."""

from __future__ import annotations

from pathlib import Path

from backend.config import Settings
from config.loader import (
    load_central_config,
    resolve_client_config,
    resolve_hook_env,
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
