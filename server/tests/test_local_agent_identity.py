"""Local-GPU agent identity must follow Settings.llama_model_name (single source).

`agent-tunnel llm use <profile>` only changes [llm].model; on server restart
every preset, provider descriptor, MCP hint and Slot-0 author must resync.
"""

from __future__ import annotations

from backend.config import (
    Settings,
    is_slot0_author,
    local_agent_id_for_model,
    local_agent_label_for_model,
)
from backend.drivers.registry import DriverRegistry
from backend.session_hub import SessionHub, _build_session_mcp_hint


def _settings(model: str) -> Settings:
    return Settings(_env_file=None, llama_model_name=model)


def test_id_and_label_follow_model() -> None:
    assert local_agent_id_for_model("DeepSeek-V4.1-Flash-1214") == "deepseek"
    assert local_agent_label_for_model("DeepSeek-V4.1-Flash-1214") == "DeepSeek"
    assert local_agent_id_for_model("Qwen4-35B-A3B") == "qwen4"
    assert local_agent_label_for_model("Qwen4-35B-A3B") == "Qwen 4"
    assert local_agent_id_for_model("Muse-Glimmer-1.5-30B-Uncensored") == "glimmer"
    assert local_agent_label_for_model("Muse-Glimmer-1.5-30B-Uncensored") == "Glimmer"
    assert local_agent_id_for_model("Llama-3.1-70B-Q4") == "llama-3-1-70b-q4"
    assert local_agent_id_for_model("") == "local"
    assert local_agent_label_for_model("") == "Local"


def test_settings_properties() -> None:
    s = _settings("Muse-Glimmer-1.5-30B-Uncensored")
    assert s.local_agent_id == "glimmer"
    assert s.local_agent_label == "Glimmer"
    assert s.local_agent_model == "Muse-Glimmer-1.5-30B-Uncensored"
    assert s.local_agent_slot0_author == "glimmer-slot0"
    assert is_slot0_author(s.local_agent_slot0_author)
    assert is_slot0_author("qwen4-slot0") and not is_slot0_author("agy")


def _bare_hub(model: str) -> SessionHub:
    hub = object.__new__(SessionHub)
    hub.settings = _settings(model)
    return hub


def test_preset_agents_follow_model() -> None:
    hub = _bare_hub("Muse-Glimmer-1.5-30B-Uncensored")
    agents = hub._default_preset_agents("local_qwen4")
    assert [a.id for a in agents] == ["glimmer"]
    assert agents[0].provider == "opencode"
    assert agents[0].model == "Muse-Glimmer-1.5-30B-Uncensored"
    assert [a.id for a in hub._default_preset_agents("agy_qwen4")] == ["agy", "glimmer"]
    assert [a.id for a in _bare_hub("Qwen4-35B-A3B")._default_preset_agents("local_qwen4")] == ["qwen4"]


def test_provider_descriptor_advertises_local_identity() -> None:
    providers = DriverRegistry(_settings("Muse-Glimmer-1.5-30B-Uncensored")).list_providers()
    opencode = next(p for p in providers if p.id == "opencode")
    assert opencode.default_agent_id == "glimmer"
    assert opencode.default_agent_label == "Glimmer"
    assert opencode.default_model == "Muse-Glimmer-1.5-30B-Uncensored"
    agy = next(p for p in providers if p.id == "agy")
    assert agy.default_agent_id is None


def test_mcp_hint_follows_model() -> None:
    hint = _build_session_mcp_hint("glimmer", "Glimmer")
    assert 'agent_id="glimmer"' in hint and "Local Glimmer delegation" in hint
    assert 'agent_id="qwen4"' in _build_session_mcp_hint()  # Qwen4 default rendering


def test_mcp_tools_spec_follows_model() -> None:
    from backend.blackboard_mcp import build_mcp_tools_spec

    glimmer_tools = build_mcp_tools_spec(
        local_model="Muse-Glimmer-1.5-30B-Uncensored",
        local_label="Glimmer",
        local_id="glimmer",
    )
    inv = next(t for t in glimmer_tools if t["name"] == "board_invoke_subagent")
    assert "Muse-Glimmer-1.5-30B-Uncensored" in inv["description"]
    assert "Qwen" not in inv["description"]
    assert "local Glimmer" in inv["inputSchema"]["properties"]["provider"]["description"]
    assert "'glimmer'" in inv["inputSchema"]["properties"]["agent_id"]["description"]

    qwen_tools = build_mcp_tools_spec(
        local_model="Qwen4-35B-A3B",
        local_label="Qwen 4",
        local_id="qwen4",
    )
    inv_q = next(t for t in qwen_tools if t["name"] == "board_invoke_subagent")
    assert "Qwen4-35B-A3B" in inv_q["description"]
    assert "'qwen4'" in inv_q["inputSchema"]["properties"]["agent_id"]["description"]
