#!/usr/bin/env python3
"""Minimal fake JSON-RPC 2.0 ACP agent fixture for end-to-end tests."""

from __future__ import annotations

import json
import sys


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def main() -> None:
    perm_id = 100
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": 1, "agentInfo": {"name": "fake-acp"}}})
            continue
        if method == "session/new":
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "fake_acp_sess_1"}})
            continue
        if method == "session/prompt":
            blocks = params.get("prompt") or []
            prompt_text = " ".join(str(b.get("text") or "") for b in blocks)
            if "trigger_acp_gate" in prompt_text:
                perm_id += 1
                emit(
                    {
                        "jsonrpc": "2.0",
                        "id": perm_id,
                        "method": "session/request_permission",
                        "params": {
                            "toolCall": {
                                "title": "run_command",
                                "kind": "execute",
                                "rawInput": {"CommandLine": "sudo systemctl restart nginx"},
                            },
                            "options": [
                                {"optionId": "allow_once", "kind": "allow_once"},
                                {"optionId": "reject_once", "kind": "reject_once"},
                            ],
                        },
                    }
                )
                # Read permission response synchronously
                reply = json.loads(sys.stdin.readline())
                outcome = ((reply.get("result") or {}).get("outcome") or {}).get("optionId", "cancelled")
                decision_label = "allow" if outcome == "allow_once" else "deny"
                emit(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": f"ACP gate decision: {decision_label}"},
                            }
                        },
                    }
                )
            else:
                emit(
                    {
                        "jsonrpc": "2.0",
                        "method": "session/update",
                        "params": {
                            "update": {
                                "sessionUpdate": "agent_message_chunk",
                                "content": {"type": "text", "text": f"ACP echo: {prompt_text[:120]}"},
                            }
                        },
                    }
                )
            emit({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})


if __name__ == "__main__":
    main()
