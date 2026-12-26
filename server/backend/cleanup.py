#!/usr/bin/env python3
"""Stdlib-only cleanup helper for atomic uninstallation (works even without .venv).

Cleanly detaches and prunes every Git worktree recorded in SQLite or nested under
<state_dir>/worktrees so zero dangling `.git/worktrees/*` references remain in
any user repository after uninstall.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path


def _discover_repos_and_worktrees(state_dir: Path) -> tuple[set[Path], list[tuple[Path, Path]]]:
    repos: set[Path] = set()
    worktrees: list[tuple[Path, Path]] = []

    db_path = state_dir / "agent_tunnel.db"
    if db_path.is_file():
        try:
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            try:
                for row in conn.execute(
                    "SELECT repo_path, worktree_path FROM sessions WHERE mode = 'repo' AND repo_path IS NOT NULL"
                ):
                    repo = Path(row["repo_path"])
                    wt = Path(row["worktree_path"])
                    repos.add(repo)
                    worktrees.append((repo, wt))
                for row in conn.execute(
                    """
                    SELECT s.repo_path, a.worktree_path
                    FROM agents a
                    JOIN sessions s ON s.id = a.session_id
                    WHERE s.mode = 'repo' AND s.repo_path IS NOT NULL AND a.worktree_path != s.worktree_path
                    """
                ):
                    repo = Path(row["repo_path"])
                    wt = Path(row["worktree_path"])
                    repos.add(repo)
                    worktrees.append((repo, wt))
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    # Fallback scan of <state_dir>/worktrees/*/*/.git pointer files
    wt_root = state_dir / "worktrees"
    if wt_root.is_dir():
        for git_ptr in wt_root.glob("*/*/.git"):
            if not git_ptr.is_file():
                continue
            try:
                text = git_ptr.read_text(encoding="utf-8", errors="ignore").strip()
                if text.startswith("gitdir:"):
                    gitdir = Path(text.split(":", 1)[1].strip())
                    # Typical layout: <repo>/.git/worktrees/<name>
                    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
                        repo = gitdir.parent.parent.parent
                        repos.add(repo)
                        worktrees.append((repo, git_ptr.parent))
            except OSError:
                continue

    # Deduplicate worktrees while pruning child slices before main
    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[Path, Path]] = []
    for repo, wt in worktrees:
        key = (str(repo), str(wt))
        if key not in seen:
            seen.add(key)
            deduped.append((repo, wt))
    return repos, deduped


def cleanup_state(state_dir: Path) -> dict[str, object]:
    repos, worktrees = _discover_repos_and_worktrees(state_dir)
    removed_worktrees: list[str] = []
    pruned_repos: list[str] = []

    for repo, wt in worktrees:
        if repo.is_dir() and (repo / ".git").exists():
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
                capture_output=True,
                text=True,
            )
            removed_worktrees.append(str(wt))

    for repo in sorted(repos):
        if repo.is_dir() and (repo / ".git").exists():
            subprocess.run(
                ["git", "-C", str(repo), "worktree", "prune"],
                capture_output=True,
                text=True,
            )
            pruned_repos.append(str(repo))

    # Remove any leftover Unix domain sockets in <state_dir>/run
    removed_sockets: list[str] = []
    run_dir = state_dir / "run"
    if run_dir.is_dir():
        for sock in run_dir.glob("*.sock"):
            try:
                sock.unlink()
                removed_sockets.append(str(sock))
            except OSError:
                pass

    return {
        "state_dir": str(state_dir),
        "removed_worktrees": removed_worktrees,
        "pruned_repos": pruned_repos,
        "removed_sockets": removed_sockets,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Cleanly detach git worktrees & sockets for agent-tunnel")
    parser.add_argument("--state-dir", required=True, help="Path to centralized agent-tunnel .state directory")
    args = parser.parse_args()
    summary = cleanup_state(Path(args.state_dir).expanduser().resolve())
    sys.stdout.write(json.dumps(summary, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
