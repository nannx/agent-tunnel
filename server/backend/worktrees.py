"""Hybrid workspace isolation: Linux Git worktrees (with --reflink=auto) and repo-less Scratch dirs."""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from backend.config import Settings
from backend.models import LandMode, SessionRecord

logger = logging.getLogger(__name__)

BOILERPLATE_FILENAMES = {
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "Cargo.lock",
    "poetry.lock",
}


@dataclass
class DiffFileInfo:
    path: str
    status: str  # 'M' | 'A' | 'D' | 'R' | '?'
    insertions: int
    deletions: int
    hunk: str
    is_boilerplate: bool = False


def _slugify(text: str, max_len: int = 28) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].strip("-")) or "task"


async def _run_cmd(
    argv: list[str], cwd: Path | None = None, check: bool = True
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out_b, err_b = await proc.communicate()
    out = out_b.decode("utf-8", errors="replace")
    err = err_b.decode("utf-8", errors="replace")
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(argv)}\n{err or out}")
    return int(proc.returncode or 0), out, err


class WorkspaceManager:
    """Manages Repo Git worktrees (main + child slices) and Scratch session directories."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def provision_scratch(self, session_id: str) -> Path:
        path = self.settings.scratch_dir / session_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    async def provision_repo_session(
        self,
        session_id: str,
        repo_path: Path,
        base_branch: str,
        title: str,
    ) -> tuple[Path, str]:
        """Create isolated Git worktree leaving user's main desktop checkout completely untouched."""
        repo = repo_path.expanduser().resolve()
        if not (repo / ".git").exists():
            raise ValueError(f"Not a Git repository: {repo}")

        # Resolve base ref safely (fall back to HEAD if requested branch name doesn't exist)
        rc, _, _ = await _run_cmd(
            [self.settings.git_bin, "rev-parse", "--verify", base_branch],
            cwd=repo,
            check=False,
        )
        start_ref = base_branch if rc == 0 else "HEAD"

        branch_name = f"tunnel/{session_id}-{_slugify(title)}"
        wt_path = self.settings.worktrees_dir / session_id / "main"
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        await _run_cmd(
            [
                self.settings.git_bin,
                "worktree",
                "add",
                "-b",
                branch_name,
                str(wt_path),
                start_ref,
            ],
            cwd=repo,
        )
        await self._bootstrap_untracked_assets(repo, wt_path)
        return wt_path, branch_name

    async def provision_child_slice(
        self,
        session_id: str,
        agent_id: str,
        repo_path: Path,
        session_branch: str,
    ) -> tuple[Path, str]:
        """Spawn a lightweight child Git worktree off the session branch for multi-writer / bake-off."""
        repo = repo_path.expanduser().resolve()
        slice_branch = f"slice/{session_id}-{agent_id}"
        slice_path = self.settings.worktrees_dir / session_id / agent_id
        slice_path.parent.mkdir(parents=True, exist_ok=True)

        await _run_cmd(
            [
                self.settings.git_bin,
                "worktree",
                "add",
                "-b",
                slice_branch,
                str(slice_path),
                session_branch,
            ],
            cwd=repo,
        )
        await self._bootstrap_untracked_assets(repo, slice_path)
        return slice_path, slice_branch

    async def _bootstrap_untracked_assets(self, src_repo: Path, dst_worktree: Path) -> None:
        """Copy untracked .env* files and reflink-clone heavy dependency folders on Linux."""
        for env_file in src_repo.glob(".env*"):
            if env_file.is_file() and not (dst_worktree / env_file.name).exists():
                try:
                    shutil.copy2(env_file, dst_worktree / env_file.name)
                except OSError as exc:
                    logger.debug("Skipping env copy %s: %s", env_file, exc)

        for dep_name in ("node_modules", ".venv"):
            src_dep = src_repo / dep_name
            dst_dep = dst_worktree / dep_name
            if not src_dep.is_dir() or dst_dep.exists():
                continue
            # Prefer instant zero-copy Linux reflink (--reflink=auto on Btrfs/XFS);
            # fall back to symlink on ext4 to avoid slow multi-GB copies.
            rc, _, _ = await _run_cmd(
                ["cp", "--reflink=always", "-a", str(src_dep), str(dst_dep)],
                check=False,
            )
            if rc != 0:
                if dst_dep.exists():
                    shutil.rmtree(dst_dep, ignore_errors=True)
                try:
                    dst_dep.symlink_to(src_dep)
                except OSError as exc:
                    logger.debug("Skipping dependency share for %s: %s", dep_name, exc)

    async def get_unified_diff(
        self, worktree_path: Path, max_hunk_chars: int = 8000
    ) -> list[DiffFileInfo]:
        """Deterministically extract exact unified git diffs + untracked files (zero LLM involvement)."""
        if not (worktree_path / ".git").exists():
            return []

        _, status_out, _ = await _run_cmd(
            [self.settings.git_bin, "status", "--porcelain"],
            cwd=worktree_path,
            check=False,
        )
        status_map: dict[str, str] = {}
        untracked: list[str] = []
        for line in status_out.splitlines():
            if len(line) < 4:
                continue
            code = line[:2].strip() or "M"
            rel_path = line[3:].strip().strip('"')
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ", 1)[1]
            status_map[rel_path] = code
            if line.startswith("??"):
                untracked.append(rel_path)

        _, numstat_out, _ = await _run_cmd(
            [self.settings.git_bin, "diff", "HEAD", "--numstat"],
            cwd=worktree_path,
            check=False,
        )
        counts: dict[str, tuple[int, int]] = {}
        for line in numstat_out.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                ins = int(parts[0]) if parts[0].isdigit() else 0
                dels = int(parts[1]) if parts[1].isdigit() else 0
                counts[parts[2]] = (ins, dels)

        results: list[DiffFileInfo] = []
        seen: set[str] = set()

        for path, (ins, dels) in counts.items():
            seen.add(path)
            _, hunk, _ = await _run_cmd(
                [self.settings.git_bin, "diff", "HEAD", "--unified=3", "--", path],
                cwd=worktree_path,
                check=False,
            )
            results.append(
                DiffFileInfo(
                    path=path,
                    status=status_map.get(path, "M")[0],
                    insertions=ins,
                    deletions=dels,
                    hunk=hunk[:max_hunk_chars],
                    is_boilerplate=Path(path).name in BOILERPLATE_FILENAMES,
                )
            )

        for rel_path in untracked:
            if rel_path in seen or rel_path == ".agents/hooks.json" or Path(rel_path).name.startswith(".env"):
                continue
            full = worktree_path / rel_path
            if not full.is_file():
                continue
            try:
                content = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = content.splitlines()
            preview_lines = [f"+ {l}" for l in lines[:80]]
            hunk = f"--- /dev/null\n+++ b/{rel_path}\n@@ -0,0 +1,{len(lines)} @@\n" + "\n".join(
                preview_lines
            )
            results.append(
                DiffFileInfo(
                    path=rel_path,
                    status="A",
                    insertions=len(lines),
                    deletions=0,
                    hunk=hunk[:max_hunk_chars],
                    is_boilerplate=Path(rel_path).name in BOILERPLATE_FILENAMES,
                )
            )

        results.sort(key=lambda d: (d.is_boilerplate, -(d.insertions + d.deletions), d.path))
        return results

    async def check_and_merge_slice(
        self,
        repo_path: Path,
        main_worktree: Path,
        slice_worktree: Path,
        slice_branch: str,
        commit_message: str | None = None,
    ) -> dict[str, object]:
        """Auto-commit slice worktree if dirty, check conflicts, merge into session main, and prune."""
        await self._commit_if_dirty(
            slice_worktree, commit_message or f"chore(tunnel): commit slice {slice_branch}"
        )
        rc, out, err = await _run_cmd(
            [self.settings.git_bin, "merge-tree", "--write-tree", "HEAD", slice_branch],
            cwd=main_worktree,
            check=False,
        )
        if rc != 0:
            return {"merged": False, "conflicts": True, "details": (out + "\n" + err).strip()}

        await _run_cmd(
            [
                self.settings.git_bin,
                "merge",
                "--no-ff",
                "-m",
                f"Merge {slice_branch} into session branch",
                slice_branch,
            ],
            cwd=main_worktree,
        )
        await _run_cmd(
            [self.settings.git_bin, "worktree", "remove", "--force", str(slice_worktree)],
            cwd=repo_path,
            check=False,
        )
        await _run_cmd(
            [self.settings.git_bin, "branch", "-D", slice_branch],
            cwd=repo_path,
            check=False,
        )
        return {"merged": True, "conflicts": False, "branch": slice_branch}

    async def land_session(
        self,
        session: SessionRecord,
        mode: LandMode,
        *,
        commit_message: str | None = None,
        pr_title: str | None = None,
        pr_body: str | None = None,
        target_branch: str | None = None,
    ) -> dict[str, object]:
        """Execute one of the 3 mobile completion actions: gh_pr, local_merge, or keep_worktree."""
        if session.mode != "repo" or not session.repo_path or not session.session_branch:
            return {"mode": "scratch", "path": session.worktree_path, "status": "saved"}

        wt = Path(session.worktree_path)
        repo = Path(session.repo_path)
        committed = await self._commit_if_dirty(
            wt, commit_message or f"feat(tunnel): {session.title}"
        )

        if mode == "keep_worktree":
            return {
                "mode": "keep_worktree",
                "branch": session.session_branch,
                "worktree_path": str(wt),
                "committed": committed,
            }

        if mode == "local_merge":
            dest = target_branch or session.base_branch or "main"
            # Check if destination branch is currently checked out in main repo
            _, current_branch, _ = await _run_cmd(
                [self.settings.git_bin, "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=repo,
            )
            if current_branch.strip() == dest:
                _, dirty, _ = await _run_cmd(
                    [self.settings.git_bin, "status", "--porcelain"], cwd=repo
                )
                if dirty.strip():
                    raise RuntimeError(
                        f"Main desktop checkout on '{dest}' has uncommitted changes; "
                        "use keep_worktree or gh_pr instead."
                    )
                await _run_cmd(
                    [self.settings.git_bin, "merge", "--no-ff", session.session_branch],
                    cwd=repo,
                )
            else:
                # Fast-forward branch ref without touching the desktop working directory
                await _run_cmd(
                    [
                        self.settings.git_bin,
                        "fetch",
                        ".",
                        f"{session.session_branch}:{dest}",
                    ],
                    cwd=repo,
                )
            return {
                "mode": "local_merge",
                "merged_into": dest,
                "source_branch": session.session_branch,
                "committed": committed,
            }

        if mode == "gh_pr":
            await _run_cmd(
                [self.settings.git_bin, "push", "-u", "origin", session.session_branch],
                cwd=wt,
            )
            gh_cmd = [
                self.settings.gh_bin,
                "pr",
                "create",
                "--head",
                session.session_branch,
                "--title",
                pr_title or session.title,
                "--body",
                pr_body or f"Created via agent-tunnel session `{session.id}`.",
            ]
            if target_branch or session.base_branch:
                gh_cmd.extend(["--base", target_branch or session.base_branch or "main"])
            _, pr_url, _ = await _run_cmd(gh_cmd, cwd=wt)
            return {
                "mode": "gh_pr",
                "branch": session.session_branch,
                "pr_url": pr_url.strip(),
                "committed": committed,
            }

        raise ValueError(f"Unsupported land mode: {mode}")

    async def cleanup_worktree(self, repo_path: Path, worktree_path: Path) -> None:
        if worktree_path.exists():
            await _run_cmd(
                [self.settings.git_bin, "worktree", "remove", "--force", str(worktree_path)],
                cwd=repo_path,
                check=False,
            )

    async def _commit_if_dirty(self, worktree_path: Path, message: str) -> bool:
        _, status, _ = await _run_cmd(
            [self.settings.git_bin, "status", "--porcelain"], cwd=worktree_path, check=False
        )
        if not status.strip():
            return False
        # Never stage copied .env* secrets or our injected .agents/hooks.json
        await _run_cmd(
            [
                self.settings.git_bin,
                "add",
                "-A",
                "--",
                ".",
                ":(exclude).env",
                ":(exclude).env.*",
                ":(exclude).agents/hooks.json",
            ],
            cwd=worktree_path,
        )
        rc, _, _ = await _run_cmd(
            [self.settings.git_bin, "diff", "--cached", "--quiet"],
            cwd=worktree_path,
            check=False,
        )
        if rc == 0:
            return False
        await _run_cmd(
            [self.settings.git_bin, "commit", "-m", message],
            cwd=worktree_path,
        )
        return True
