#!/usr/bin/env python3
"""Deterministic fake `codex app-server --stdio` subprocess for automated E2E testing."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def send(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main() -> None:
    cwd = Path(os.getcwd())
    pending_gate_cmd: str | None = None

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line)

        # Response from orchestrator to our server->client approval request
        if "id" in msg and "method" not in msg:
            decision = (msg.get("result") or {}).get("decision")
            if msg.get("id") == "gated_cmd_2" and pending_gate_cmd == "git push origin main":
                pending_gate_cmd = None
                send(
                    {
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {
                            "item": {
                                "type": "agentMessage",
                                "text": f"Gate resolved with decision={decision}. Integration tests passed (18/18).",
                            }
                        },
                    }
                )
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})
            continue

        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}

        if method == "initialize":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"serverVersion": "fake-codex-0.1"}})
        elif method == "thread/start":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"thread": {"id": "thr_fake_001"}}})
        elif method == "turn/start":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"turn": {"id": "turn_1"}}})
            text = (params.get("input") or [{}])[0].get("text", "")

            # Write a real file inside the worktree to exercise deterministic git diff extraction
            (cwd / "codex_test.py").write_text("def test_pkce():\n    assert True\n", encoding="utf-8")
            send({"jsonrpc": "2.0", "method": "item/started", "params": {"item": {"type": "fileChange"}}})

            # 1. Safe in-worktree command -> orchestrator MUST auto-approve without mobile gate
            send(
                {
                    "jsonrpc": "2.0",
                    "id": "safe_cmd_1",
                    "method": "item/commandExecution/requestApproval",
                    "params": {"command": ["pytest", "-q"], "cwd": str(cwd)},
                }
            )
            if "trigger_gate" in text:
                pending_gate_cmd = "git push origin main"
                send(
                    {
                        "jsonrpc": "2.0",
                        "id": "gated_cmd_2",
                        "method": "item/commandExecution/requestApproval",
                        "params": {"command": ["git", "push", "origin", "main"], "cwd": str(cwd)},
                    }
                )
            else:
                send(
                    {
                        "jsonrpc": "2.0",
                        "method": "item/completed",
                        "params": {"item": {"type": "agentMessage", "text": f"Codex completed: {text}"}},
                    }
                )
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})
        elif method == "turn/steer":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"steered": True}})
            text = (params.get("input") or [{}])[0].get("text", "")
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {"item": {"type": "agentMessage", "text": f"Codex steered: {text}"}},
                }
            )
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})
        elif method == "turn/interrupt":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"interrupted": True}})
        elif method == "review/start":
            send({"jsonrpc": "2.0", "id": req_id, "result": {"reviewId": "rev_1"}})
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "item/completed",
                    "params": {"item": {"type": "agentMessage", "text": "Review passed: PKCE state nonce verified."}},
                }
            )
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"status": "completed"}})


if __name__ == "__main__":
    main()
