"""Native Linux headless supervisor: systemd sleep inhibition, process groups, and /proc port discovery."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import shutil
import signal
import sys
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

_PR_SET_PDEATHSIG = 1


def make_subprocess_preexec() -> Callable[[], None]:
    """Create a preexec_fn isolating subprocesses in their own PGID with Linux PR_SET_PDEATHSIG."""

    def _preexec() -> None:
        os.setsid()
        if sys.platform.startswith("linux"):
            try:
                libc = ctypes.CDLL("libc.so.6")
                libc.prctl(_PR_SET_PDEATHSIG, signal.SIGTERM)
            except Exception:
                pass

    return _preexec


async def terminate_process_group(
    proc: asyncio.subprocess.Process, grace_seconds: float = 4.0
) -> None:
    """Gracefully terminate a subprocess and all its descendants (dev servers, build tools)."""
    if proc.returncode is not None:
        return
    my_pgid = os.getpgrp()
    try:
        pgid = os.getpgid(proc.pid)
        if pgid != my_pgid:
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        return
    except PermissionError:
        proc.terminate()

    try:
        await asyncio.wait_for(proc.wait(), timeout=grace_seconds)
    except asyncio.TimeoutError:
        try:
            pgid = os.getpgid(proc.pid)
            if pgid != my_pgid:
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        except PermissionError:
            proc.kill()
        await proc.wait()


class SleepInhibitor:
    """Holds a systemd-inhibit sleep/idle lock while active agent sessions > 0."""

    def __init__(self) -> None:
        self._active_sessions: set[str] = set()
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._inhibit_bin: str | None = shutil.which("systemd-inhibit")

    @property
    def is_inhibited(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def active_sessions(self) -> set[str]:
        return set(self._active_sessions)

    async def acquire(self, session_id: str) -> None:
        async with self._lock:
            self._active_sessions.add(session_id)
            if self._proc is not None and self._proc.returncode is None:
                return
            if not self._inhibit_bin:
                logger.debug("systemd-inhibit not found; skipping OS sleep lock")
                return
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    self._inhibit_bin,
                    "--what=sleep:idle",
                    "--who=agent-tunnel",
                    "--why=Active headless coding agent sessions",
                    "--mode=block",
                    "sleep",
                    "infinity",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    preexec_fn=make_subprocess_preexec(),
                )
                logger.info("Acquired systemd-inhibit lock (pid=%s)", self._proc.pid)
            except Exception as exc:
                logger.warning("Could not start systemd-inhibit: %s", exc)
                self._proc = None

    async def release(self, session_id: str) -> None:
        async with self._lock:
            self._active_sessions.discard(session_id)
            if self._active_sessions:
                return
            await self._stop_unlocked()

    async def shutdown(self) -> None:
        async with self._lock:
            self._active_sessions.clear()
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            await terminate_process_group(proc, grace_seconds=1.0)
            logger.info("Released systemd-inhibit sleep lock")


def _collect_descendant_pids(root_pid: int) -> set[int]:
    """Walk /proc on Linux to find root_pid and all recursive child PIDs."""
    pids: set[int] = set()
    queue = [root_pid]
    while queue:
        pid = queue.pop()
        if pid in pids:
            continue
        pids.add(pid)
        task_dir = Path(f"/proc/{pid}/task")
        if not task_dir.is_dir():
            continue
        try:
            for tid_dir in task_dir.iterdir():
                children_file = tid_dir / "children"
                if children_file.is_file():
                    text = children_file.read_text(encoding="utf-8", errors="ignore").strip()
                    for tok in text.split():
                        if tok.isdigit():
                            queue.append(int(tok))
        except OSError:
            continue
    return pids


def _collect_socket_inodes(pids: set[int]) -> set[str]:
    inodes: set[str] = set()
    for pid in pids:
        fd_dir = Path(f"/proc/{pid}/fd")
        if not fd_dir.is_dir():
            continue
        try:
            for entry in fd_dir.iterdir():
                try:
                    target = os.readlink(entry)
                except OSError:
                    continue
                if target.startswith("socket:[") and target.endswith("]"):
                    inodes.add(target[8:-1])
        except OSError:
            continue
    return inodes


def _parse_proc_net_tcp(path: Path, target_inodes: set[str]) -> list[int]:
    """Parse /proc/net/tcp or tcp6 for TCP_LISTEN (state 0A) ports matching socket inodes."""
    if not path.is_file():
        return []
    ports: list[int] = []
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()[1:]
    except OSError:
        return []
    for line in lines:
        parts = line.split()
        if len(parts) < 10:
            continue
        local_addr, state, inode = parts[1], parts[3], parts[9]
        if state != "0A" or inode not in target_inodes:
            continue
        if ":" not in local_addr:
            continue
        _, port_hex = local_addr.rsplit(":", 1)
        try:
            port = int(port_hex, 16)
        except ValueError:
            continue
        if 1024 <= port <= 65535:
            ports.append(port)
    return ports


def detect_listening_ports(root_pids: list[int]) -> list[int]:
    """Detect TCP localhost dev-server ports listening under any of the session's PIDs."""
    if not sys.platform.startswith("linux") or not root_pids:
        return []
    all_pids: set[int] = set()
    for rp in root_pids:
        if rp > 0:
            all_pids |= _collect_descendant_pids(rp)
    if not all_pids:
        return []
    inodes = _collect_socket_inodes(all_pids)
    if not inodes:
        return []
    ports = set(_parse_proc_net_tcp(Path("/proc/net/tcp"), inodes))
    ports |= set(_parse_proc_net_tcp(Path("/proc/net/tcp6"), inodes))
    return sorted(ports)
