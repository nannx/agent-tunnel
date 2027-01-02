"""Canonical AgentDriver abstraction and deterministic worktree permission policy."""

from __future__ import annotations

import asyncio
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Awaitable

from backend.models import GateDecision

EventCallback = Callable[["DriverEvent"], Awaitable[None]]

# 64 MiB StreamReader buffer + unbounded chunked line reader so large tool outputs / HTML reports
# NEVER fail with asyncio's default 64 KiB "Separator is found, but chunk is longer than limit".
SUBPROCESS_STREAM_LIMIT = 64 * 1024 * 1024


async def read_jsonl_line(stream: asyncio.StreamReader) -> bytes:
    """Read an arbitrarily long newline-delimited line without raising LimitOverrunError."""
    buf = bytearray()
    while True:
        try:
            chunk = await stream.readuntil(b"\n")
            if buf:
                buf.extend(chunk)
                return bytes(buf)
            return chunk
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                buf.extend(exc.partial)
            return bytes(buf)
        except asyncio.LimitOverrunError as exc:
            chunk = await stream.readexactly(exc.consumed)
            buf.extend(chunk)

# Commands that always require explicit mobile approval even if invoked inside a worktree.
GATED_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bgit\s+push\b"), "External git push"),
    (re.compile(r"\bsudo\b"), "Elevated sudo privilege"),
    (re.compile(r"\bdocker\b|\bpodman\b"), "Container runtime socket access"),
    (re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+(/|~|\.\.)"), "Destructive recursive delete outside worktree"),
    (re.compile(r"\bsystemctl\b|\bshutdown\b|\breboot\b"), "Host system control command"),
    (re.compile(r"\bcurl\b.*\|\s*(sh|bash)\b|\bwget\b.*\|\s*(sh|bash)\b"), "Remote pipe-to-shell execution"),
    (re.compile(r"\bssh\b|\bscp\b|\brsync\b.*:"), "Remote network shell/transfer"),
    (re.compile(r"\bgh\s+(pr\s+merge|release|repo\s+delete)\b"), "External GitHub mutation"),
]

READ_ONLY_TOOLS = {
    "read",
    "search",
    "read_file",
    "view_file",
    "list_dir",
    "find_by_name",
    "grep_search",
    "search_files",
    "glob",
    "ls",
    "board_read_state",
    "board_post_message",
    "board_reserve_paths",
    "board_release_paths",
    "board_publish_artifact",
    "board_publish_media",
    "board_read_visualize",
    "board_list_schedules",
}

EDIT_TOOLS = {
    "edit",
    "write",
    "edit_file",
    "write_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "apply_patch",
}


def is_within_root(target_path: str | Path, root: Path) -> bool:
    """Return True if target_path resolves strictly inside root."""
    try:
        root_real = os.path.realpath(str(root))
        if not os.path.isabs(str(target_path)):
            candidate = os.path.realpath(os.path.join(root_real, str(target_path)))
        else:
            candidate = os.path.realpath(str(target_path))
        return os.path.commonpath([root_real, candidate]) == root_real
    except (ValueError, OSError):
        return False


def evaluate_worktree_policy(
    worktree_root: Path,
    *,
    tool_name: str = "",
    command: str | None = None,
    paths: list[str] | None = None,
    extra_allowed_roots: list[Path] | None = None,
    sandbox_escaped: bool = False,
    yolo_mode: bool = False,
) -> tuple[bool, str]:
    """Evaluate headless auto-approve policy.

    Returns (auto_allow, reason):
    - In yolo_mode, removes the workspace isolation boundary and auto-approves all tool requests.
    - Otherwise auto-approves reads/edits and safe commands strictly inside the session's isolated worktree
      (plus any session-scoped extra_allowed_roots such as its own visualizations/<session_id> dir).
    - Push-gates sandbox escapes, out-of-worktree writes, external pushes, or destructive commands.
    """
    if yolo_mode:
        return True, "YOLO mode enabled — workspace isolation removed"
    if sandbox_escaped:
        return False, "Requested sandbox bypass or elevated host access"

    allowed_roots = [worktree_root, *(extra_allowed_roots or [])]

    def _within_allowed(p: str) -> bool:
        return any(is_within_root(p, r) for r in allowed_roots)

    if paths:
        for p in paths:
            if not _within_allowed(p):
                return False, f"Path outside isolated session worktree: {p}"

    if tool_name in READ_ONLY_TOOLS and not command:
        return True, "Read-only / blackboard tool auto-approved"

    if tool_name in EDIT_TOOLS and not command:
        return True, "In-worktree file edit auto-approved"

    if command:
        for pattern, reason in GATED_COMMAND_PATTERNS:
            if pattern.search(command):
                return False, reason
        # Reject explicit parent-directory escapes or absolute writes outside worktree
        if re.search(r"(^|\s)(\.\./|~/(?!\.cache))", command):
            return False, "Command references path outside isolated session worktree"
        return True, "Sandboxed in-worktree command auto-approved"

    return False, f"Unrecognized gated tool action: {tool_name or 'unknown'}"


@dataclass
class DriverEvent:
    kind: str  # state_change | text_delta | message | tool_use | tool_result | gate_request | user_input_request | turn_complete | error | raw_stderr
    session_id: str
    agent_id: str
    payload: dict[str, Any] = field(default_factory=dict)


class AgentDriver(ABC):
    """Unified async lifecycle contract for agy, codex, and dsh subprocesses."""

    def __init__(
        self,
        *,
        session_id: str,
        agent_id: str,
        worktree_path: Path,
        mcp_url: str,
        mcp_token: str,
        on_event: EventCallback,
        yolo_mode: bool = False,
    ) -> None:
        self.session_id = session_id
        self.agent_id = agent_id
        self.worktree_path = worktree_path
        self.mcp_url = mcp_url
        self.mcp_token = mcp_token
        self.on_event = on_event
        self.yolo_mode = yolo_mode
        self.native_thread_id: str | None = None

    @property
    @abstractmethod
    def pid(self) -> int | None:
        ...

    @abstractmethod
    async def start(self) -> None:
        ...

    @abstractmethod
    async def send_turn(self, text: str, attachments: list[Any] | None = None) -> None:
        ...

    @abstractmethod
    async def steer_turn(
        self, text: str, hard_interrupt: bool = False, attachments: list[Any] | None = None
    ) -> None:
        ...

    @abstractmethod
    async def interrupt_turn(self) -> None:
        ...

    @abstractmethod
    async def resolve_gate(
        self, rpc_req_id: str, decision: GateDecision, feedback: str | None = None
    ) -> None:
        ...

    async def flush_message_buffer(self) -> None:
        """Flush any buffered streaming assistant text as a persisted `message` event."""
        return None

    async def start_review(self, instructions: str) -> None:
        await self.send_turn(f"Please perform a thorough code review:\n{instructions}")

    @abstractmethod
    async def stop(self) -> None:
        ...
