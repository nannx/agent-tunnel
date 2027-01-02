#!/usr/bin/env python3
"""Safe, atomic state directory migrator for agent-tunnel.

Migrates centralized mutable state from `<repo>/.state` (or another source) to an XDG
path such as `~/.local/state/agent-tunnel`:

  1. Optionally stops `agent-tunnel.service` (default: yes, unless `--prestage-only` or `--no-service`).
  2. Rsyncs state contents (skipping `models/` by default when models live on `/data/...`).
  3. Rewrites stored absolute paths inside `agent_tunnel.db` (`sessions.worktree_path`,
     `agents.worktree_path`, `media_assets.local_path`) and `dsh/patch-*.yml` cleanly
     with a pre-migration `.bak` backup.
  4. Sets `[server].state_dir` in `agent-tunnel.toml` (and updates `[server].dsh_bin` if
     it pointed inside the old state dir) atomically with TOML validation.
  5. Re-renders & re-links systemd units via `./install.sh --skip-deps --skip-client`
     (preserving `--with-local-llm` if `agent-tunnel-llm.service` is linked).
  6. Restarts `agent-tunnel.service`, runs `agent-tunnel doctor`, and optionally archives
     or removes the old source directory (`--archive-old` or `--remove-old`).

Usage:
  agent-tunnel migrate-state ~/.local/state/agent-tunnel
  agent-tunnel migrate-state ~/.local/state/agent-tunnel --prestage-only
  agent-tunnel migrate-state ~/.local/state/agent-tunnel --archive-old
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import tomllib

REPO_ROOT = Path(__file__).resolve().parent.parent


def _log(msg: str) -> None:
    print(f"[migrate-state] {msg}", flush=True)


def _run(cmd: list[str], *, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    _log("$ " + " ".join(cmd))
    return subprocess.run(cmd, check=check, text=True, env=env)


def _toml_set_server_state_dir(
    cfg_path: Path,
    *,
    raw_state_dir: str,
    old_root: Path,
    new_root: Path,
) -> bool:
    """Set `[server].state_dir` (and migrate legacy `[server].dsh_bin` if pointing into old_root)."""
    text = cfg_path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    section_re = re.compile(r"^\s*\[\s*([^\[\]#]+?)\s*\]\s*(?:#.*)?$")
    state_dir_re = re.compile(r"^(\s*state_dir\s*=\s*).*?(\s*(?:#.*)?)$")
    dsh_bin_re = re.compile(r'^(\s*dsh_bin\s*=\s*)"([^"]*)"(\s*(?:#.*)?)$')

    in_server = False
    found_state_dir = False
    server_insert_idx: int | None = None
    out: list[str] = []
    old_prefix = str(old_root)

    for line in lines:
        m_sec = section_re.match(line)
        if m_sec:
            sec_name = m_sec.group(1).strip()
            if in_server and not found_state_dir and server_insert_idx is None:
                server_insert_idx = len(out)
            in_server = sec_name == "server"
            out.append(line)
            if in_server:
                server_insert_idx = len(out)
            continue

        if in_server:
            nl = "\r\n" if line.endswith("\r\n") else "\n"
            stripped = line.rstrip("\r\n")
            m_sd = state_dir_re.match(stripped)
            if m_sd and not found_state_dir:
                out.append(f"{m_sd.group(1)}{json.dumps(raw_state_dir)}{m_sd.group(2)}{nl}")
                found_state_dir = True
                continue
            m_dsh = dsh_bin_re.match(stripped)
            if m_dsh and m_dsh.group(2).startswith(old_prefix + "/"):
                rel = m_dsh.group(2)[len(old_prefix) + 1 :]
                updated_dsh = str(new_root / rel)
                out.append(f"{m_dsh.group(1)}{json.dumps(updated_dsh)}{m_dsh.group(3)}{nl}")
                continue
        out.append(line)

    if not found_state_dir:
        if server_insert_idx is None:
            raise RuntimeError(f"Could not find [server] section in {cfg_path}")
        out.insert(server_insert_idx, f"state_dir = {json.dumps(raw_state_dir)}\n")

    new_text = "".join(out)
    parsed = tomllib.loads(new_text)
    if (parsed.get("server") or {}).get("state_dir") != raw_state_dir:
        raise RuntimeError("Rewritten TOML verification failed for [server].state_dir")

    if new_text == text:
        return False

    orig_mode = cfg_path.stat().st_mode & 0o777
    tmp = cfg_path.with_suffix(".toml.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, orig_mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, orig_mode)
        tmp.replace(cfg_path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return True


def _rewrite_sqlite_paths(db_path: Path, old_root: Path, new_root: Path) -> dict[str, int]:
    """Rewrite stored absolute paths inside SQLite from old_root -> new_root."""
    if not db_path.is_file():
        return {}
    old_s = str(old_root.resolve())
    new_s = str(new_root.resolve())
    if old_s == new_s:
        return {}

    backup = db_path.with_name(f"{db_path.name}.pre-migrate-{int(time.time())}.bak")
    shutil.copy2(db_path, backup)
    _log(f"Backed up SQLite DB to {backup}")

    counts: dict[str, int] = {}
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        existing_tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        targets = [
            ("sessions", "worktree_path"),
            ("agents", "worktree_path"),
            ("media_assets", "local_path"),
        ]
        for table, col in targets:
            if table not in existing_tables:
                continue
            cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                continue
            cur = conn.execute(
                f"UPDATE {table} SET {col} = REPLACE({col}, ?, ?) WHERE {col} LIKE ?",
                (old_s, new_s, f"{old_s}%"),
            )
            counts[f"{table}.{col}"] = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return counts


def _rewrite_dsh_patches(target_root: Path, old_root: Path, new_root: Path) -> int:
    dsh_dir = target_root / "dsh"
    if not dsh_dir.is_dir():
        return 0
    old_s = str(old_root.resolve())
    new_s = str(new_root.resolve())
    updated = 0
    for yml in dsh_dir.glob("patch-*.yml"):
        try:
            content = yml.read_text(encoding="utf-8")
        except OSError:
            continue
        if old_s in content:
            yml.write_text(content.replace(old_s, new_s), encoding="utf-8")
            updated += 1
    return updated


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Migrate agent-tunnel mutable state directory safely")
    parser.add_argument(
        "target",
        nargs="?",
        default="~/.local/state/agent-tunnel",
        help="Destination state directory (default: ~/.local/state/agent-tunnel)",
    )
    parser.add_argument(
        "--source",
        default=str(REPO_ROOT / ".state"),
        help="Source state directory (default: <repo>/.state)",
    )
    parser.add_argument(
        "--config",
        default=str(REPO_ROOT / "agent-tunnel.toml"),
        help="Path to agent-tunnel.toml",
    )
    parser.add_argument(
        "--include-models",
        action="store_true",
        help="Also copy models/ directory (excluded by default since weights belong on /data)",
    )
    parser.add_argument(
        "--prestage-only",
        action="store_true",
        help="Only rsync static tool runtimes (bin, dsh, opencode, playwright-mcp, context7-mcp) without stopping services or switching config",
    )
    parser.add_argument(
        "--no-service",
        action="store_true",
        help="Skip systemctl stop/install/restart (for offline/test runs)",
    )
    parser.add_argument(
        "--archive-old",
        action="store_true",
        help="Rename old <repo>/.state to <repo>/.state.pre-xdg.bak after successful verification",
    )
    parser.add_argument(
        "--remove-old",
        action="store_true",
        help="Remove old <repo>/.state after successful verification (dangerous; prefer --archive-old first)",
    )
    args = parser.parse_args(argv)

    src = Path(args.source).expanduser().resolve()
    dst = Path(args.target).expanduser().resolve()
    cfg_path = Path(args.config).expanduser().resolve()

    if not src.is_dir():
        sys.exit(f"ERROR: Source state directory does not exist: {src}")
    if src == dst:
        sys.exit(f"ERROR: Source and destination are identical: {src}")

    dst.mkdir(parents=True, exist_ok=True)
    rsync_bin = shutil.which("rsync")
    if not rsync_bin:
        sys.exit("ERROR: rsync is required for state migration")

    if args.prestage_only:
        static_dirs = ("bin", "dsh", "opencode", "playwright-mcp", "context7-mcp")
        for sub in static_dirs:
            sub_src = src / sub
            if not sub_src.exists():
                continue
            cmd = [
                "ionice", "-c", "3", "nice", "-n", "19",
                rsync_bin, "-a", "--delete",
                f"{sub_src}/", f"{dst / sub}/",
            ]
            _run(cmd)
        _log(f"Pre-staged static tool directories into {dst}. Run without --prestage-only to cut over.")
        return 0

    # Full cutover
    llm_unit_link = Path.home() / ".config" / "systemd" / "user" / "agent-tunnel-llm.service"
    has_llm_unit = llm_unit_link.is_symlink() or llm_unit_link.exists()

    if not args.no_service:
        _log("Stopping agent-tunnel.service for clean SQLite WAL flush...")
        _run(["systemctl", "--user", "stop", "agent-tunnel.service"], check=False)

    rsync_cmd = [rsync_bin, "-a", "--delete", "--exclude=systemd/", "--exclude=install-manifest.json"]
    if not args.include_models:
        rsync_cmd.append("--exclude=models/")
    rsync_cmd.extend([f"{src}/", f"{dst}/"])
    _run(rsync_cmd)

    counts = _rewrite_sqlite_paths(dst / "agent_tunnel.db", src, dst)
    _log(f"Rewrote SQLite path references: {counts}")

    patched_ymls = _rewrite_dsh_patches(dst, src, dst)
    if patched_ymls:
        _log(f"Updated {patched_ymls} dsh patch file(s) under {dst / 'dsh'}")

    # Store tilde form in agent-tunnel.toml when under $HOME for portability
    home_str = str(Path.home().resolve())
    toml_val = "~" + str(dst)[len(home_str):] if str(dst).startswith(home_str + "/") else str(dst)
    if cfg_path.is_file():
        changed = _toml_set_server_state_dir(cfg_path, raw_state_dir=toml_val, old_root=src, new_root=dst)
        _log(f"{'Updated' if changed else 'Verified'} [server].state_dir = {toml_val!r} in {cfg_path}")

    if not args.no_service:
        install_cmd = [
            str(REPO_ROOT / "install.sh"),
            "--skip-deps",
            "--skip-client",
        ]
        if has_llm_unit:
            install_cmd.append("--with-local-llm")
        env = dict(os.environ)
        env["AGENT_TUNNEL_HOME"] = str(dst)
        _run(install_cmd, env=env)
        _run(["systemctl", "--user", "daemon-reload"])
        _run(["systemctl", "--user", "start", "agent-tunnel.service"])
        time.sleep(2.0)
        _log("Running post-migration health check (agent-tunnel doctor)...")
        _run([str(REPO_ROOT / "scripts" / "agent-tunnel-ctl.sh"), "doctor"], env=env)

    if args.archive_old:
        archive = src.with_name(f"{src.name}.pre-xdg.bak")
        if archive.exists():
            archive = src.with_name(f"{src.name}.pre-xdg-{int(time.time())}.bak")
        src.rename(archive)
        _log(f"Archived old state dir: {src} -> {archive}")
    elif args.remove_old:
        shutil.rmtree(src)
        _log(f"Removed old state dir: {src}")
    else:
        _log(f"Old state dir left intact at {src} as backup. Once satisfied, remove it safely with: rm -rf {src}")

    _log(f"Migration to {dst} complete!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
