"""Tests for DeepSeek Harness (`dsh`) ACP driver, registry wiring, and per-model local_provider config."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from backend.blackboard_mcp import build_mcp_tools_spec
from backend.config import Settings
from backend.drivers.base import DriverEvent
from backend.drivers.dsh_acp_driver import DshAcpDriver, _map_dsh_reasoning_effort
from backend.drivers.registry import DriverContext, DriverRegistry
from backend.local_gpu import is_local_gpu_provider
from backend.models import AgentRecord, SessionRecord
from backend.session_hub import SessionHub, _build_session_mcp_hint
from config.loader import resolve_server_settings


def test_reasoning_effort_mapping() -> None:
    assert _map_dsh_reasoning_effort(None) == "high"
    assert _map_dsh_reasoning_effort("none") == "off"
    assert _map_dsh_reasoning_effort("off") == "off"
    assert _map_dsh_reasoning_effort("low") == "low"
    assert _map_dsh_reasoning_effort("medium") == "medium"
    assert _map_dsh_reasoning_effort("high") == "high"
    assert _map_dsh_reasoning_effort("xhigh") == "max"
    assert _map_dsh_reasoning_effort("max") == "max"


def test_dsh_driver_builds_isolated_patch_and_env(tmp_path: Path) -> None:
    async def _noop(_ev: DriverEvent) -> None:
        return None

    settings = Settings(
        _env_file=None,
        llm_backend="strata",
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_model_name="DeepSeek-V4.1-Flash-1214",
        llama_worker_reasoning_effort="xhigh",
        local_agent_provider="dsh",
    )
    driver = DshAcpDriver(
        dsh_bin="/opt/dsh/bin/dsh",
        state_dir=tmp_path,
        llama_server_url="http://127.0.0.1:8443/internal/llama-worker/v1/",
        llama_api_key="relay-secret",
        model="DeepSeek-V4.1-Flash-1214",
        context_limit=1048576,
        settings=settings,
        session_id="sess_test1",
        agent_id="deepseek",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_test1",
        mcp_token="tok_123",
        on_event=_noop,
        yolo_mode=True,
    )

    cmd = driver._build_cmd()
    assert cmd[:3] == ["/opt/dsh/bin/dsh", "--profile", "acp"]
    assert cmd[3] == "--patch"
    patch_path = Path(cmd[4])
    assert patch_path.is_file()
    patch_text = patch_path.read_text(encoding="utf-8")
    assert "session-telemetry-otel" in patch_text
    assert "disabled: true" in patch_text
    assert '"http://127.0.0.1:8443/internal/llama-worker/v1"' in patch_text
    assert '"DeepSeek-V4.1-Flash-1214"' in patch_text
    assert "thinkingFormat: deepseek" in patch_text
    assert "contextWindow: 1048576" in patch_text
    # PTC mode, persistent bash, and document/office tools enabled by default
    assert "id: tool-registry-native\n  disabled: true" in patch_text
    assert "id: tool-registry-ptc\n  disabled: false" in patch_text
    assert "id: tool-bash\n  disabled: true" in patch_text
    assert "'@deepseek-ai/dsh-tool-bash-persistent'" in patch_text
    assert "'@deepseek-ai/dsh-office-kit'" in patch_text
    assert "'@deepseek-ai/dsh-skill-office'" in patch_text
    assert "'@deepseek-ai/dsh-tool-document'" in patch_text

    env = driver._build_env()
    assert env["DSH_HOME"] == str(tmp_path / "dsh" / "home")
    assert env["STRATA_LOCAL_API_KEY"] == "relay-secret"
    assert env["DSH_PERMISSION_MODE"] == "danger-full-access"
    assert env["NO_PROXY"] == "127.0.0.1,localhost"
    assert driver.initial_config_options == {"reasoning_effort": "max"}

    # Non-yolo mode restricts dsh to workspace-write
    driver.yolo_mode = False
    assert driver._build_env()["DSH_PERMISSION_MODE"] == "workspace-write"


def test_dsh_driver_applies_initial_config_options_on_start(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _noop(_ev: DriverEvent) -> None:
        return None

    driver = DshAcpDriver(
        dsh_bin="dsh",
        state_dir=tmp_path,
        llama_server_url="http://127.0.0.1:8090/v1",
        model="DeepSeek-V4.1-Flash-1214",
        reasoning_effort="high",
        session_id="sess_cfg",
        agent_id="deepseek",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_cfg",
        mcp_token="tok",
        on_event=_noop,
    )

    async def _fake_spawn(_cmd: list[str], _env: dict[str, str]) -> None:
        return None

    async def _fake_rpc(method: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        calls.append((method, params))
        if method == "initialize":
            return {"agentInfo": {"name": "dsh", "version": "0.4.0-rc.2"}}
        if method == "session/new":
            return {"sessionId": "dsh_sess_42"}
        if method == "session/set_config_option":
            return {"configOptions": []}
        return {}

    driver._spawn_stdio_process = _fake_spawn  # type: ignore[method-assign]
    driver._rpc_call = _fake_rpc  # type: ignore[method-assign]

    asyncio.run(driver.start())
    assert [m for m, _ in calls] == [
        "initialize",
        "session/new",
        "session/set_config_option",
    ]
    assert calls[2][1] == {
        "sessionId": "dsh_sess_42",
        "configId": "reasoning_effort",
        "value": "high",
    }


def test_registry_presets_and_loader_support_dsh_with_opencode_fallback(tmp_path: Path) -> None:
    cfg = {
        "server": {"dsh_bin": "/custom/dsh"},
        "llm": {
            "enabled": True,
            "base_url": "http://127.0.0.1:8090/v1",
            "model": "DeepSeek-V4.1-Flash-1214",
            "models": {
                "DeepSeek-V4.1-Flash-1214": {
                    "backend": "strata",
                    "local_provider": "dsh",
                    "strata_config": "/tmp/strata.json",
                },
                "Muse-Glimmer-1.5-30B-Uncensored": {
                    "backend": "llama",
                    "local_provider": "opencode",
                },
            },
        },
    }
    resolved = resolve_server_settings(cfg)
    assert resolved["local_agent_provider"] == "dsh"
    assert resolved["dsh_bin"] == "/custom/dsh"
    assert resolved["llm_backend"] == "strata"

    settings = Settings(
        _env_file=None,
        home_dir=tmp_path,
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_model_name="DeepSeek-V4.1-Flash-1214",
        local_agent_provider="dsh",
        dsh_bin="/custom/dsh",
    )
    assert is_local_gpu_provider("dsh")
    assert is_local_gpu_provider("opencode")

    reg = DriverRegistry(settings)
    assert reg.is_local_gpu("dsh")
    assert reg.is_local_gpu("opencode")

    providers = {p.id: p for p in reg.list_providers()}
    assert "dsh" in providers and "opencode" in providers
    assert providers["dsh"].default_agent_id == "deepseek"
    assert providers["dsh"].default_agent_label == "DeepSeek"
    assert providers["dsh"].default_model == "DeepSeek-V4.1-Flash-1214"
    # OpenCode stays available as fallback without duplicating default_agent_id
    assert providers["opencode"].available is True
    assert providers["opencode"].default_agent_id is None

    hub = object.__new__(SessionHub)
    hub.settings = settings
    local_preset = hub._default_preset_agents("local_qwen4")
    assert len(local_preset) == 1
    assert local_preset[0].id == "deepseek"
    assert local_preset[0].provider == "dsh"
    hybrid_preset = hub._default_preset_agents("agy_qwen4")
    assert [(a.id, a.provider) for a in hybrid_preset] == [("agy", "agy"), ("deepseek", "dsh")]

    hint = _build_session_mcp_hint("deepseek", "DeepSeek", "dsh", local_vision=True)
    assert 'provider="dsh"' in hint and 'agent_id="deepseek"' in hint
    assert "1.5 tok/s" not in hint
    assert "vision" in hint.lower()

    tools = build_mcp_tools_spec(
        local_model="DeepSeek-V4.1-Flash-1214",
        local_label="DeepSeek",
        local_id="deepseek",
        local_provider="dsh",
    )
    inv = next(t for t in tools if t["name"] == "board_invoke_subagent")
    assert inv["inputSchema"]["properties"]["provider"]["default"] == "dsh"
    assert "DeepSeek Harness ACP" in inv["inputSchema"]["properties"]["provider"]["description"]

    async def _noop(_ev: DriverEvent) -> None:
        return None

    sess = SessionRecord(id="sess_1", title="t", mode="scratch", worktree_path=str(tmp_path))
    agent = AgentRecord(
        id="deepseek",
        session_id="sess_1",
        provider="dsh",
        role="local_worker",
        worktree_path=str(tmp_path),
    )
    ctx = DriverContext(
        settings=settings,
        session=sess,
        agent=agent,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_1",
        mcp_token="tok",
        on_event=_noop,
    )
    drv = reg.create_driver(ctx)
    assert isinstance(drv, DshAcpDriver)


def test_dsh_driver_mounts_playwright_browser_mcp_when_installed(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _noop(_ev: DriverEvent) -> None:
        return None

    # Create fake installed @playwright/mcp and @upstash/context7-mcp entrypoints under state_dir
    cli_js = tmp_path / "playwright-mcp" / "node_modules" / "@playwright" / "mcp" / "cli.js"
    cli_js.parent.mkdir(parents=True, exist_ok=True)
    cli_js.write_text("// stub\n", encoding="utf-8")

    c7_js = tmp_path / "context7-mcp" / "node_modules" / "@upstash" / "context7-mcp" / "dist" / "index.js"
    c7_js.parent.mkdir(parents=True, exist_ok=True)
    c7_js.write_text("// stub\n", encoding="utf-8")

    driver = DshAcpDriver(
        dsh_bin="dsh",
        state_dir=tmp_path,
        llama_server_url="http://127.0.0.1:8090/v1",
        model="DeepSeek-V4.1-Flash-1214",
        session_id="sess_browser",
        agent_id="deepseek",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_browser",
        mcp_token="tok",
        on_event=_noop,
    )

    async def _fake_spawn(_cmd: list[str], _env: dict[str, str]) -> None:
        return None

    async def _fake_rpc(method: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        calls.append((method, params))
        if method == "initialize":
            return {"agentInfo": {"name": "dsh", "version": "0.4.0-rc.2"}}
        if method == "session/new":
            return {"sessionId": "dsh_browser_1"}
        return {}

    driver._spawn_stdio_process = _fake_spawn  # type: ignore[method-assign]
    driver._rpc_call = _fake_rpc  # type: ignore[method-assign]
    asyncio.run(driver.start())

    new_params = dict(calls)[("session/new")]
    servers = {s["name"]: s for s in new_params["mcpServers"]}
    assert set(servers) == {"session_board", "browser", "context7"}
    browser = servers["browser"]
    # dsh-acp requires stdio servers to omit `type` and use an absolute `command` path
    assert "type" not in browser
    assert Path(browser["command"]).is_absolute()
    assert "--headless" in browser["args"]
    assert "--isolated" in browser["args"]
    assert "vision" in browser["args"]
    assert browser["env"] == []

    context7 = servers["context7"]
    assert "type" not in context7
    assert Path(context7["command"]).is_absolute()
    assert context7["args"] == [str(c7_js.resolve())]
    assert context7["env"] == []

    # Verify browser + context7 MCP permission requests auto-approve cleanly even when yolo_mode=False
    written: list[dict[str, Any]] = []

    async def _fake_write(payload: dict[str, Any]) -> None:
        written.append(payload)

    driver.yolo_mode = False
    driver._write_json = _fake_write  # type: ignore[method-assign]
    asyncio.run(
        driver._handle_rpc_message(
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {"title": "mcp__browser__browser_navigate", "rawInput": {"url": "https://example.com"}},
                    "options": [{"optionId": "allow_once", "kind": "allow_once"}],
                },
            }
        )
    )
    asyncio.run(
        driver._handle_rpc_message(
            {
                "jsonrpc": "2.0",
                "id": 100,
                "method": "session/request_permission",
                "params": {
                    "toolCall": {"title": "mcp__context7__resolve-library-id", "rawInput": {"libraryName": "fastapi"}},
                    "options": [{"optionId": "allow_once", "kind": "allow_once"}],
                },
            }
        )
    )
    assert len(written) == 2
    assert written[0]["result"]["outcome"] == {"outcome": "selected", "optionId": "allow_once"}
    assert written[1]["result"]["outcome"] == {"outcome": "selected", "optionId": "allow_once"}



def test_slot0_timeout_and_visualize_guard_for_single_slot_strata(tmp_path: Path) -> None:
    cfg = {
        "llm": {
            "enabled": True,
            "base_url": "http://127.0.0.1:8090/v1",
            "model": "DeepSeek-V4.1-Flash-1214",
            "slot0_timeout_sec": 180,
            "models": {
                "DeepSeek-V4.1-Flash-1214": {
                    "backend": "strata",
                    "local_provider": "dsh",
                    "slot_isolation": False,
                    "slot0_reasoning_effort": "none",
                    "slot0_timeout_sec": 240,
                    "strata_config": "/tmp/strata.json",
                },
            },
        },
    }
    resolved = resolve_server_settings(cfg)
    assert resolved["llama_slot0_timeout_sec"] == 240
    assert resolved["llama_slot0_reasoning_effort"] == "none"

    s_strata = Settings(
        _env_file=None,
        home_dir=tmp_path,
        llm_backend="strata",
        llama_slot_isolation=False,
        llama_slot0_timeout_sec=240.0,
    )
    assert s_strata.effective_slot0_visualize_enabled is False

    s_strata_override = Settings(
        _env_file=None,
        home_dir=tmp_path,
        llm_backend="strata",
        llama_slot_isolation=False,
        llama_slot0_visualize_enabled=True,
    )
    assert s_strata_override.effective_slot0_visualize_enabled is True

    s_llama = Settings(
        _env_file=None,
        home_dir=tmp_path,
        llm_backend="llama",
        llama_slot_isolation=True,
    )
    assert s_llama.effective_slot0_visualize_enabled is True


@pytest.mark.asyncio
async def test_visualize_evolve_skips_slot0_on_single_slot_strata_and_handles_deleted_session(
    tmp_path: Path,
) -> None:
    from backend.presentation.visualize_repo import VisualizeEngine
    from backend.store import EventStore

    settings = Settings(
        _env_file=None,
        home_dir=tmp_path,
        llm_backend="strata",
        llama_slot_isolation=False,
        llama_server_url="http://127.0.0.1:8090/v1",
    )
    store = EventStore(settings.db_path)
    await store.open()
    slot0_calls = 0

    class _CountingSlot0:
        async def synthesize_visualize_html(self, **_kwargs: Any) -> Any:
            nonlocal slot0_calls
            slot0_calls += 1
            return None

    try:
        sess = SessionRecord(id="sess_viz_guard", title="Test", mode="scratch", worktree_path=str(tmp_path))
        await store.create_session(sess)
        viz = VisualizeEngine(settings, store, _CountingSlot0())  # type: ignore[arg-type]

        rec = await viz.evolve_visualization(sess)
        assert rec is not None
        assert rec.author == "snapshot"
        assert slot0_calls == 0

        # Force refresh explicitly still calls Slot-0
        await viz.evolve_visualization(sess, force=True)
        assert slot0_calls == 1

        # Deleted session returns None cleanly without sqlite3.IntegrityError
        await store.delete_session(sess.id)
        gone = await viz.evolve_visualization(sess)
        assert gone is None
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_acp_driver_surfaces_dsh_thought_chunks_and_usage_updates(tmp_path: Path) -> None:
    events: list[DriverEvent] = []

    async def _collect(ev: DriverEvent) -> None:
        events.append(ev)

    drv = DshAcpDriver(
        dsh_bin="dsh",
        state_dir=tmp_path,
        llama_server_url="http://127.0.0.1:8090/v1",
        model="DeepSeek-V4.1-Flash-1214",
        session_id="sess_think",
        agent_id="deepseek",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_think",
        mcp_token="tok",
        on_event=_collect,
    )
    drv._thought_emit_interval = 60.0  # Verify throttling suppresses back-to-back tokens

    await drv._handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "Checking files in workspace"},
                }
            },
        }
    )
    await drv._handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": " and planning patch"},
                }
            },
        }
    )
    await drv._handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "usage_update",
                    "used": 9113,
                    "size": 1048576,
                }
            },
        }
    )

    state_events = [e for e in events if e.kind == "state_change"]
    assert len(state_events) == 1
    assert state_events[0].payload["state"] == "RUNNING"
    assert "Thinking: Checking files in workspace" in state_events[0].payload["activity"]
    assert drv.last_context_usage == {"used": 9113, "size": 1048576}


@pytest.mark.asyncio
async def test_provider_quota_probes_dsh_zstd_sessions_and_reports_dsh_provider(tmp_path: Path) -> None:
    import json
    import httpx
    from compression import zstd
    from backend.provider_quota import ProviderQuotaService

    sess_dir = tmp_path / "dsh" / "home" / "sessions" / "--tmp--" / "abc123"
    sess_dir.mkdir(parents=True)
    jsonl = "\n".join(
        [
            json.dumps({"type": "session", "id": "abc123"}),
            json.dumps(
                {
                    "type": "assistant/message",
                    "data": {
                        "usage": {"inputTokens": 1000, "outputTokens": 150, "totalTokens": 1150},
                    },
                }
            ),
            json.dumps(
                {
                    "type": "assistant/message",
                    "data": {
                        "usage": {
                            "inputTokens": 50,
                            "outputTokens": 100,
                            "cacheReadTokens": 1100,
                            "totalTokens": 1250,
                        },
                    },
                }
            ),
        ]
    ).encode("utf-8")
    (sess_dir / "session.v4.jsonl.zstd").write_bytes(zstd.compress(jsonl))

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "ok", "service": "strata", "loaded": True, "max_context": 1048576},
            )
        if request.url.path == "/props":
            return httpx.Response(
                200,
                json={"model_alias": "DeepSeek-V4.1-Flash-1214", "total_slots": 1},
            )
        if request.url.path == "/slots":
            return httpx.Response(200, json=[{"id": 0, "is_processing": False}])
        if request.url.path == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "service": "strata",
                    "loaded": True,
                    "vision": {"enabled": True, "available": True, "error": None},
                    "last_timings": {"predicted_per_second": 16.3, "prompt_per_second": 48.2},
                },
            )
        return httpx.Response(404)

    settings = Settings(
        _env_file=None,
        home_dir=tmp_path,
        llm_backend="strata",
        local_agent_provider="dsh",
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_model_name="DeepSeek-V4.1-Flash-1214",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    svc = ProviderQuotaService(settings, http_client=client)
    try:
        card = await svc._probe_local_gpu()
        assert card.provider == "dsh"
        assert card.status == "ok"
        assert card.subtitle is not None
        assert "Vision" in card.subtitle
        assert "16.3 tok/s" in card.subtitle
        assert card.token_usage is not None
        assert card.token_usage.sessions == 1
        assert card.token_usage.input_tokens == 1050
        assert card.token_usage.output_tokens == 250
        assert card.token_usage.cache_read_tokens == 1100
        assert card.token_usage.lifetime_tokens == 2400
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_slot0_strata_embeds_schema_in_prompt_and_strips_fences() -> None:
    import json
    import httpx
    from backend.presentation.llama_slot0 import LlamaSlot0Client

    captured: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "service": "strata", "loaded": True})
        if request.url.path == "/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            captured.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": '```json\n{"title": "Wire Strata Relay"}\n```'}}
                    ]
                },
            )
        return httpx.Response(404)

    settings = Settings(
        _env_file=None,
        llm_backend="strata",
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_model_name="DeepSeek-V4.1-Flash-1214",
        llama_slot_isolation=False,
        llama_slot0_reasoning_effort="none",
        llama_slot0_timeout_sec=240.0,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    slot0 = LlamaSlot0Client(settings, http_client=client)
    try:
        title = await slot0.summarize_session_title("Wire Strata relay")
        assert title == "Wire Strata Relay"
        assert len(captured) == 1
        assert "response_format" not in captured[0]
        assert captured[0]["reasoning_effort"] == "none"
        assert '"title"' in captured[0]["messages"][0]["content"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_ntfy_sanitizes_unicode_ellipsis_in_title_header() -> None:
    import httpx
    from backend.notifications import NotificationDispatcher

    sent_headers: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        sent_headers.append(dict(request.headers))
        return httpx.Response(200, text="ok")

    settings = Settings(
        _env_file=None,
        ntfy_enabled=True,
        ntfy_base_url="http://127.0.0.1:2586",
        ntfy_topic="agent-tunnel",
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    dispatcher = NotificationDispatcher(settings, http_client=client)
    try:
        await dispatcher._send_ntfy(
            title="[I just replaced local llama.cpp with strata…] @agy finished turn",
            body="Done",
        )
        assert len(sent_headers) == 1
        assert "..." in sent_headers[0]["title"]
        sent_headers[0]["title"].encode("ascii")  # Must be strict ASCII for HTTP/1.1 headers
    finally:
        await client.aclose()


def test_dsh_subagent_mcp_default_timeout_is_600s() -> None:
    tools = build_mcp_tools_spec(
        local_model="DeepSeek-V4.1-Flash-1214",
        local_label="DeepSeek",
        local_id="deepseek",
        local_provider="dsh",
    )
    inv = next(t for t in tools if t["name"] == "board_invoke_subagent")
    assert inv["inputSchema"]["properties"]["timeout_sec"]["default"] == 600
    assert inv["inputSchema"]["properties"]["timeout_sec"]["maximum"] == 1200


def test_format_tool_step_parses_dsh_run_code_actions() -> None:
    from backend.session_hub import _format_tool_step

    # 1. Multi-URL Jina-proxied web_fetch inside run_code
    label, preview = _format_tool_step(
        {
            "name": "run_code",
            "update": {
                "title": "run_code",
                "rawInput": {
                    "code": (
                        '\nconst urls = [\n'
                        '  "https://r.jina.ai/http://www.oaklandzoo.org/visit",\n'
                        '  "https://r.jina.ai/http://www.fairyland.org/hours"\n'
                        '];\nfor (const u of urls) { await tools.web_fetch({ url: u }); }\n'
                    )
                },
            },
        }
    )
    assert label == "Fetch oaklandzoo.org/visit (+1 more)"
    assert preview.startswith("const urls = [")
    assert "{'code':" not in preview

    # 2. web_search inside run_code
    label2, _ = _format_tool_step(
        {
            "name": "run_code",
            "update": {
                "title": "run_code",
                "rawInput": {"code": 'const res = await tools.web_search({ query: "San Ramon toddler parks" });'},
            },
        }
    )
    assert label2 == 'Search "San Ramon toddler parks"'

    # 3. bash inside run_code
    label3, _ = _format_tool_step(
        {
            "name": "run_code",
            "update": {
                "title": "run_code",
                "rawInput": {"code": 'await tools.persistent_bash({ command: "pytest server/tests -q" });'},
            },
        }
    )
    assert label3 == "Bash: pytest server/tests -q"

    # 4. browser tool inside run_code
    label4, _ = _format_tool_step(
        {
            "name": "run_code",
            "update": {
                "title": "run_code",
                "rawInput": {"code": 'await tools.mcp__browser__browser_navigate({ url: "https://example.com/app" });'},
            },
        }
    )
    assert label4 == "Browser navigate: example.com/app"


@pytest.mark.asyncio
async def test_acp_driver_streams_multiline_thought_in_state_change(tmp_path: Path) -> None:
    events: list[DriverEvent] = []

    async def _on_event(ev: DriverEvent) -> None:
        events.append(ev)

    drv = DshAcpDriver(
        dsh_bin="/usr/local/bin/dsh",
        state_dir=tmp_path,
        llama_server_url="http://127.0.0.1:8443/internal/llama-worker/v1",
        session_id="sess_thought",
        agent_id="deepseek",
        worktree_path=tmp_path,
        mcp_url="http://127.0.0.1:8443/mcp/sessions/sess_thought",
        mcp_token="tok",
        on_event=_on_event,
    )
    drv._thought_emit_interval = 0.0  # Emit immediately for deterministic test

    await drv._handle_rpc_message(
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "Step 1: check zoo hours.\n"},
                }
            },
        }
    )
    await drv._handle_rpc_message(
        {
            "method": "session/update",
            "params": {
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "Step 2: verify parking & stroller access."},
                }
            },
        }
    )

    state_events = [e for e in events if e.kind == "state_change"]
    assert len(state_events) == 2
    latest = state_events[-1].payload
    assert latest["activity"].startswith("Thinking:")
    assert latest["thought"] == "Step 1: check zoo hours.\nStep 2: verify parking & stroller access."

