"""Automated tests proving centralized self-containment and atomic install/uninstall behavior."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

from backend.config import PROJECT_ROOT, Settings


def _init_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("print('ok')\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def _isolated_env(tmp_path: Path, state_dir: Path, **extra: str) -> tuple[dict[str, str], Path]:
    """Return an env pointing at an isolated state dir with canary `systemctl`/`tailscale` shims."""
    canary_bin = tmp_path / "canary_bin"
    canary_bin.mkdir(parents=True, exist_ok=True)
    touched_log = tmp_path / "host_touched.log"
    for tool in ("systemctl", "tailscale"):
        shim = canary_bin / tool
        if not shim.exists():
            shim.write_text(
                f"#!/bin/sh\necho '{tool} '\"$*\" >> '{touched_log}'\nexit 99\n",
                encoding="utf-8",
            )
            shim.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{canary_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        "AGENT_TUNNEL_HOME": str(state_dir),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/tmp/fake-host-dbus",
        **extra,
    }
    env.pop("AGENT_TUNNEL_SKIP_SYSTEMCTL", None)
    return env, touched_log


def test_default_settings_centralized_inside_repo_root():
    cfg = Settings()
    assert cfg.home_dir == (PROJECT_ROOT / ".state").resolve()
    assert cfg.effective_data_dir == (PROJECT_ROOT / ".state").resolve()
    assert cfg.effective_runtime_dir == (PROJECT_ROOT / ".state" / "run").resolve()
    # Ensure no stray host directories were created at import time
    assert not Path("/tmp/agent-tunnel-run").exists()


def test_atomic_install_rolls_back_completely_on_midway_failure(tmp_path: Path):
    state_dir = tmp_path / "state"
    systemd_dir = tmp_path / "systemd_user"
    bin_dir = tmp_path / "local_bin"

    env, touched_log = _isolated_env(tmp_path, state_dir, AGENT_TUNNEL_INSTALL_FAIL_AT="after_bin_link")
    proc = subprocess.run(
        [
            str(PROJECT_ROOT / "install.sh"),
            "--skip-deps",
            "--skip-client",
            "--systemd-dir",
            str(systemd_dir),
            "--bin-dir",
            str(bin_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    # Rollback must leave ZERO external symlinks and ZERO state dir leftovers
    assert not (systemd_dir / "agent-tunnel.service").exists()
    assert not (systemd_dir / "agent-tunnel.service").is_symlink()
    assert not (bin_dir / "agent-tunnel").exists()
    assert not (bin_dir / "agent-tunnel").is_symlink()
    assert not state_dir.exists()
    assert not touched_log.exists(), f"Host daemon touched during isolated rollback: {touched_log.read_text()}"


def test_install_worktrees_and_zero_leftover_uninstall(tmp_path: Path):
    state_dir = tmp_path / "state"
    systemd_dir = tmp_path / "systemd_user"
    bin_dir = tmp_path / "local_bin"
    user_repo = tmp_path / "user-repo"
    _init_repo(user_repo)

    env, touched_log = _isolated_env(tmp_path, state_dir)

    # 1. Atomic Install
    inst = subprocess.run(
        [
            str(PROJECT_ROOT / "install.sh"),
            "--skip-deps",
            "--skip-client",
            "--systemd-dir",
            str(systemd_dir),
            "--bin-dir",
            str(bin_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert inst.returncode == 0, inst.stderr + inst.stdout

    manifest_path = state_dir / "install-manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state_dir"] == str(state_dir)
    assert (systemd_dir / "agent-tunnel.service").is_symlink()
    assert (bin_dir / "agent-tunnel").is_symlink()
    assert Path(os.readlink(systemd_dir / "agent-tunnel.service")) == state_dir / "systemd" / "agent-tunnel.service"

    # 2. Simulate active runtime artifacts: a real Git worktree + a Unix socket inside state_dir
    wt_path = state_dir / "worktrees" / "sess_test01" / "main"
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(user_repo), "worktree", "add", "-b", "tunnel/sess_test01", str(wt_path), "main"],
        check=True,
        capture_output=True,
    )
    (state_dir / "run" / "a_deadbeef.sock").write_text("", encoding="utf-8")

    # Confirm user_repo currently tracks this worktree
    wt_list_before = subprocess.run(
        ["git", "-C", str(user_repo), "worktree", "list"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert str(wt_path) in wt_list_before

    # 3. Atomic Zero-Leftover Uninstall
    uninst = subprocess.run(
        [
            str(PROJECT_ROOT / "uninstall.sh"),
            "--systemd-dir",
            str(systemd_dir),
            "--bin-dir",
            str(bin_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert uninst.returncode == 0, uninst.stderr + uninst.stdout

    # Verify ZERO leftovers anywhere
    assert not (systemd_dir / "agent-tunnel.service").exists()
    assert not (systemd_dir / "agent-tunnel.service").is_symlink()
    assert not (bin_dir / "agent-tunnel").exists()
    assert not (bin_dir / "agent-tunnel").is_symlink()
    assert not state_dir.exists()
    assert not touched_log.exists(), f"Host daemon touched during isolated rollback: {touched_log.read_text()}"

    # Verify user_repo has ZERO dangling .git/worktrees references left behind!
    wt_list_after = subprocess.run(
        ["git", "-C", str(user_repo), "worktree", "list"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert str(wt_path) not in wt_list_after
    assert (user_repo / "app.py").is_file()
    assert not touched_log.exists(), f"Host daemon touched during isolated install/uninstall: {touched_log.read_text()}"


def test_uninstall_preserves_unowned_symlinks(tmp_path: Path):
    state_dir = tmp_path / "state"
    systemd_dir = tmp_path / "systemd_user"
    bin_dir = tmp_path / "local_bin"
    bin_dir.mkdir(parents=True, exist_ok=True)

    unrelated_target = tmp_path / "other_tool.sh"
    unrelated_target.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    unrelated_link = bin_dir / "agent-tunnel"
    unrelated_link.symlink_to(unrelated_target)

    # Uninstall should warn and NOT delete a symlink pointing outside agent-tunnel
    env, touched_log = _isolated_env(tmp_path, state_dir)
    proc = subprocess.run(
        [
            str(PROJECT_ROOT / "uninstall.sh"),
            "--systemd-dir",
            str(systemd_dir),
            "--bin-dir",
            str(bin_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    # Audit detects external symlink still present, and crucially the unowned symlink was NOT deleted
    assert unrelated_link.is_symlink()
    assert unrelated_link.resolve() == unrelated_target.resolve()
    assert "points outside" in proc.stderr
    assert not touched_log.exists(), f"Host daemon touched during isolated uninstall: {touched_log.read_text()}"


def test_uninstall_with_mismatched_state_dir_never_touches_live_systemd(tmp_path: Path):
    """Regression test: overriding AGENT_TUNNEL_HOME without --systemd-dir must not stop/unlink a live unit for .state."""
    state_dir = tmp_path / "isolated_state"
    fake_home = tmp_path / "fake_home"
    default_systemd = fake_home / ".config" / "systemd" / "user"
    default_systemd.mkdir(parents=True, exist_ok=True)
    live_unit_target = PROJECT_ROOT / ".state" / "systemd" / "agent-tunnel.service"
    live_link = default_systemd / "agent-tunnel.service"
    live_link.symlink_to(live_unit_target)

    env, touched_log = _isolated_env(
        tmp_path,
        state_dir,
        HOME=str(fake_home),
        XDG_CONFIG_HOME=str(fake_home / ".config"),
    )
    subprocess.run(
        [str(PROJECT_ROOT / "uninstall.sh"), "--bin-dir", str(tmp_path / "bin")],
        env=env,
        capture_output=True,
        text=True,
    )
    assert live_link.is_symlink()
    assert not touched_log.exists(), f"Live systemd stopped for mismatched AGENT_TUNNEL_HOME: {touched_log.read_text()}"


def test_startup_reconciles_interrupted_agents_and_orphaned_gates(tmp_path: Path):
    """On fresh daemon boot, stale RUNNING/QUEUED/WAITING_APPROVAL agents reset to IDLE and PENDING gates cancel."""
    import asyncio
    from backend.models import AgentRecord, ApprovalGateRecord, SessionRecord
    from backend.store import EventStore

    async def check() -> None:
        store = EventStore(tmp_path / "recover.db")
        await store.open()
        try:
            sess = SessionRecord(id="sess_rec", title="Interrupted", mode="scratch", worktree_path=str(tmp_path))
            await store.create_session(sess)
            await store.upsert_agent(
                AgentRecord(
                    id="agy",
                    session_id="sess_rec",
                    provider="agy",
                    role="worker",
                    worktree_path=str(tmp_path),
                    state="RUNNING",
                    current_activity="Running pytest",
                )
            )
            await store.create_gate(
                ApprovalGateRecord(
                    id="gate_rec",
                    session_id="sess_rec",
                    agent_id="agy",
                    rpc_req_id="1",
                    kind="command",
                    target={"command": "pytest"},
                )
            )
            reset_agents, reset_gates = await store.reconcile_interrupted_agents()
            assert reset_agents == 1
            assert reset_gates == 1
            agent = await store.get_agent("sess_rec", "agy")
            assert agent is not None and agent.state == "IDLE"
            assert await store.list_pending_gates("sess_rec") == []
        finally:
            await store.close()

    asyncio.run(check())

