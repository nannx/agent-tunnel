"""Unit and integration tests for provider token/quota probing and GET /api/v1/quotas."""

from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import stat
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import Settings
from backend.local_gpu import LocalGpuScheduler
from backend.main import create_app
from backend.provider_quota import (
    ProviderQuotaService,
    parse_agy_usage_payload,
    parse_codex_quota_payloads,
    parse_local_gpu_quota_payloads,
)


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def test_parse_agy_usage_payload_extracts_groups_models_and_exhausted_status():
    raw = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "description": "Models within this group: Gemini Neon, Gemini Carbon, Orchestrator (Neon)",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "name": "Weekly Limit Remaining",
                                "description": "Fully refreshes in 19 hours, 29 minutes.",
                                "window": "weekly",
                                "remaining_fraction": 0.000975,
                                "reset_time": "2026-12-20T03:24:38Z",
                            },
                            {
                                "id": "gemini-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 0.54906,
                                "reset_time": "2026-12-19T08:40:56Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "description": "Models within this group: Claude Opus 5.5, Claude Sonnet 5.5",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "name": "Weekly Limit Remaining",
                                "window": "weekly",
                                "remaining_fraction": 1.0,
                            },
                            {
                                "id": "3p-5h",
                                "name": "Five Hour Limit Remaining",
                                "window": "5h",
                                "remaining_fraction": 1.0,
                            },
                        ],
                    },
                ]
            },
        },
    }

    card = parse_agy_usage_payload(raw, now=1700000000.0)
    assert card.provider == "agy"
    assert card.display_name == "Antigravity"
    assert card.status == "low"  # Gemini weekly is 0.1%, while Claude/GPT pool is still 100%
    assert len(card.groups) == 2

    # When every model pool is depleted, overall card status is exhausted
    exhausted_only = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {"groups": [raw["command"]["data"]["groups"][0]]},
        },
    }
    assert parse_agy_usage_payload(exhausted_only, now=1700000000.0).status == "exhausted"

    gemini = card.groups[0]
    assert gemini.name == "Gemini Models"
    assert gemini.models == ["Gemini Neon", "Gemini Carbon", "Orchestrator (Neon)"]
    assert gemini.buckets[0].label == "Weekly"
    assert gemini.buckets[0].remaining_percent == 0.1
    assert gemini.buckets[0].used_percent == 99.9
    assert gemini.buckets[0].reset_at is not None
    assert gemini.buckets[1].label == "5-Hour"
    assert gemini.buckets[1].remaining_percent == 54.9

    third_party = card.groups[1]
    assert third_party.models == ["Claude Opus 5.5", "Claude Sonnet 5.5"]
    assert third_party.buckets[0].remaining_percent == 100.0


def test_parse_codex_quota_payloads_windows_usage_and_reset_credits():
    account_res = {
        "account": {"type": "chatgpt", "email": "dev@example.com", "planType": "go"},
        "requiresOpenaiAuth": True,
    }
    rate_limits_res = {
        "ordinaryUsageAllowed": True,
        "rateLimits": {
            "limitId": "codex",
            "primary": {"usedPercent": 15, "windowDurationMins": 43200, "resetsAt": 1799817818},
            "secondary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": 1797700000},
            "credits": {"hasCredits": False, "unlimited": False, "balance": None},
            "planType": "go",
        },
        "rateLimitsByLimitId": {
            "codex": {
                "limitId": "codex",
                "primary": {"usedPercent": 15, "windowDurationMins": 43200, "resetsAt": 1799817818},
                "secondary": {"usedPercent": 60, "windowDurationMins": 300, "resetsAt": 1797700000},
                "credits": {"hasCredits": False, "unlimited": False, "balance": None},
                "planType": "go",
            }
        },
        "rateLimitResetCredits": {"availableCount": 1, "credits": []},
    }
    usage_res = {
        "summary": {"lifetimeTokens": 948540912, "peakDailyTokens": 91916029},
        "dailyUsageBuckets": [
            {"startDate": "2026-12-10", "tokens": 500000},
            {"startDate": "2026-12-16", "tokens": 100000},
            {"startDate": "2026-12-19", "tokens": 25000},
        ],
    }

    card = parse_codex_quota_payloads(
        account_res=account_res,
        rate_limits_res=rate_limits_res,
        usage_res=usage_res,
        now=1700000000.0,
        today=date(2026, 12, 19),
    )
    assert card.provider == "codex"
    assert card.status == "ok"
    assert card.plan == "ChatGPT Go"
    assert card.reset_credits_available == 1
    assert len(card.groups) == 1
    buckets = card.groups[0].buckets
    assert len(buckets) == 2
    assert buckets[0].label == "30-Day"
    assert buckets[0].remaining_percent == 85.0
    assert buckets[1].label == "5-Hour"
    assert buckets[1].remaining_percent == 40.0
    assert card.token_usage is not None
    assert card.token_usage.lifetime_tokens == 948540912
    assert card.token_usage.today_tokens == 25000
    assert card.token_usage.last_7d_tokens == 125000


def test_parse_codex_unauthenticated_and_api_key():
    unauth = parse_codex_quota_payloads(
        account_res={"account": None, "requiresOpenaiAuth": True},
        rate_limits_res=None,
        usage_res=None,
    )
    assert unauth.status == "unauthenticated"

    api_key = parse_codex_quota_payloads(
        account_res={"account": {"type": "apiKey"}, "requiresOpenaiAuth": False},
        rate_limits_res=None,
        usage_res=None,
    )
    assert api_key.status == "ok"
    assert api_key.plan == "API Key"


def test_parse_local_gpu_quota_online_and_offline():
    online_card = parse_local_gpu_quota_payloads(
        configured_model="Qwen4-35B-A3B",
        configured_context_limit=1048576,
        llama_online=True,
        props={
            "model_alias": "Qwen4-35B-A3B",
            "total_slots": 2,
            "default_generation_settings": {"n_ctx": 1048576},
        },
        slots=[{"id": 0, "is_processing": False}, {"id": 1, "is_processing": True}],
        opencode_stats={
            "sessions": 9,
            "tokens": {"input": 22000, "output": 1500, "reasoning": 0, "cache": {"read": 48500}},
        },
    )
    assert online_card.status == "ok"
    assert online_card.unlimited is True
    assert online_card.active_slots == 1
    assert online_card.total_slots == 2
    assert online_card.groups[0].buckets[0].unlimited is True
    assert online_card.token_usage is not None
    assert online_card.token_usage.lifetime_tokens == 72000

    offline_card = parse_local_gpu_quota_payloads(
        configured_model="Qwen4-35B-A3B",
        configured_context_limit=1048576,
        llama_online=False,
        props=None,
        slots=None,
        opencode_stats=None,
    )
    assert offline_card.status == "offline"
    assert offline_card.error is not None


@pytest.mark.asyncio
async def test_provider_quota_service_probes_caches_and_refreshes(tmp_path: Path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    counter_file = tmp_path / "agy_calls.txt"

    fake_agy = _write_exec(
        bin_dir / "fake_agy",
        f"""
import json, pathlib, sys
p = pathlib.Path({str(counter_file)!r})
n = int(p.read_text()) + 1 if p.exists() else 1
p.write_text(str(n))
frac = max(0.1, 1.0 - 0.2 * n)
print(json.dumps({{
    "status": "SUCCESS",
    "command": {{
        "name": "usage",
        "data": {{
            "groups": [{{
                "name": "Gemini Models",
                "description": "Models within this group: Gemini Neon",
                "buckets": [{{
                    "id": "gemini-5h",
                    "name": "Five Hour Limit Remaining",
                    "window": "5h",
                    "remaining_fraction": frac,
                    "reset_time": "2026-12-19T12:00:00Z"
                }}]
            }}]
        }}
    }}
}}))
""",
    )

    fake_codex = _write_exec(
        bin_dir / "fake_codex",
        """
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        out = {"id": rid, "result": {"userAgent": "fake"}}
    elif method == "account/read":
        out = {"id": rid, "result": {"account": {"type": "chatgpt", "planType": "plus"}, "requiresOpenaiAuth": True}}
    elif method == "account/rateLimits/read":
        # Emit an unsolicited notification before the response to verify loop resilience
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "method": "account/updated", "params": {}}) + "\\n")
        sys.stdout.flush()
        out = {"id": rid, "result": {
            "ordinaryUsageAllowed": True,
            "rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 22, "windowDurationMins": 10080, "resetsAt": 1799817818},
                "planType": "plus"
            },
            "rateLimitResetCredits": {"availableCount": 2}
        }}
    elif method == "account/usage/read":
        out = {"id": rid, "result": {"summary": {"lifetimeTokens": 1234567}, "dailyUsageBuckets": []}}
    else:
        out = {"id": rid, "result": {}}
    sys.stdout.write(json.dumps(out) + "\\n")
    sys.stdout.flush()
""",
    )

    fake_opencode = _write_exec(
        bin_dir / "fake_opencode",
        """
import json
print(json.dumps({"sessions": 3, "tokens": {"input": 5000, "output": 1000, "reasoning": 0, "cache": {"read": 4000}}}))
""",
    )

    data_dir = tmp_path / "state"
    (data_dir / "opencode" / "data").mkdir(parents=True)

    def llama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/props":
            return httpx.Response(
                200,
                json={
                    "model_alias": "Qwen4-35B-A3B",
                    "total_slots": 2,
                    "default_generation_settings": {"n_ctx": 1048576},
                },
            )
        if request.url.path == "/slots":
            return httpx.Response(200, json=[{"id": 0, "is_processing": False}, {"id": 1, "is_processing": False}])
        return httpx.Response(404)

    settings = Settings(
        data_dir=data_dir,
        runtime_dir=tmp_path / "run",
        agy_bin=str(fake_agy),
        codex_bin=str(fake_codex),
        opencode_bin=str(fake_opencode),
        llama_server_url="http://127.0.0.1:8090/v1",
        quota_cache_ttl_sec=60.0,
        quota_probe_timeout_sec=8.0,
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(llama_handler))
    svc = ProviderQuotaService(settings, gpu_scheduler=LocalGpuScheduler(), http_client=http_client)
    try:
        snap1 = await svc.get_snapshot(force_refresh=False)
        assert snap1.cached is False
        assert [p.provider for p in snap1.providers] == ["agy", "codex", "opencode"]
        assert snap1.providers[0].groups[0].buckets[0].remaining_percent == 80.0
        assert snap1.providers[1].groups[0].buckets[0].remaining_percent == 78.0
        assert snap1.providers[1].plan == "ChatGPT Plus"
        assert snap1.providers[1].reset_credits_available == 2
        assert snap1.providers[2].unlimited is True
        assert snap1.providers[2].token_usage is not None
        assert snap1.providers[2].token_usage.lifetime_tokens == 10000

        # Cached call should not re-invoke fake_agy
        snap2 = await svc.get_snapshot(force_refresh=False)
        assert snap2.cached is True
        assert snap2.providers[0].groups[0].buckets[0].remaining_percent == 80.0
        assert int(counter_file.read_text()) == 1

        # Forced refresh re-invokes fake_agy
        snap3 = await svc.get_snapshot(force_refresh=True)
        assert snap3.cached is False
        assert snap3.providers[0].groups[0].buckets[0].remaining_percent == 60.0
        assert int(counter_file.read_text()) == 2
    finally:
        await svc.close()
        await http_client.aclose()


def test_quotas_api_endpoint_auth_and_response(tmp_path: Path):
    def llama_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    settings = Settings(
        data_dir=tmp_path / "data",
        runtime_dir=tmp_path / "run",
        require_tailscale_header=True,
        allowed_tailscale_logins=["alice@example.com"],
        dev_local_bypass=False,
        agy_bin=str(tmp_path / "missing_agy"),
        codex_bin=str(tmp_path / "missing_codex"),
        opencode_bin=str(tmp_path / "missing_opencode"),
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_slot0_enabled=False,
    )
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(llama_handler))
    quota_svc = ProviderQuotaService(settings, http_client=http_client)
    app = create_app(settings, quota_service=quota_svc)

    with TestClient(app) as client:
        # Must reject unauthenticated requests
        unauth = client.get("/api/v1/quotas")
        assert unauth.status_code == 401

        res = client.get("/api/v1/quotas", headers={"Tailscale-User-Login": "alice@example.com"})
        assert res.status_code == 200
        body = res.json()
        assert body["cached"] is False
        assert len(body["providers"]) == 3
        by_prov = {p["provider"]: p for p in body["providers"]}
        assert by_prov["agy"]["status"] == "unavailable"
        assert by_prov["codex"]["status"] == "unavailable"
        assert by_prov["opencode"]["status"] == "offline"

        cached_res = client.get("/api/v1/quotas", headers={"Tailscale-User-Login": "alice@example.com"})
        assert cached_res.status_code == 200
        assert cached_res.json()["cached"] is True

        refreshed = client.get(
            "/api/v1/quotas?refresh=true", headers={"Tailscale-User-Login": "alice@example.com"}
        )
        assert refreshed.status_code == 200
        assert refreshed.json()["cached"] is False
