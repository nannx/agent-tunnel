"""Isolate server tests from local workstation agent-tunnel.toml & parent daemon env."""

from __future__ import annotations

import os
import pytest


@pytest.fixture(autouse=True)
def _isolate_test_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_TUNNEL_CONFIG", "none")
    for key in list(os.environ.keys()):
        if key.startswith("AGENT_TUNNEL_") and key != "AGENT_TUNNEL_CONFIG":
            monkeypatch.delenv(key, raising=False)
