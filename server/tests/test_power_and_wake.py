"""Tests for Sleep-on-Idle PowerManager, RAM-tmpfs VRAM guardrails, and Pi /wake webhook."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from backend.config import Settings
from backend.linux_supervisor import SleepInhibitor
from backend.main import create_app
from backend.models import (
    AgentRecord,
    ApprovalGateRecord,
    ScheduledEventRecord,
    SessionRecord,
    VramPreserveStatus,
)
from backend.power_manager import (
    PowerManager,
    derive_wake_schedule_url,
    inspect_tmpfs_mount,
    read_mem_available_gib,
    read_nvidia_preserve_params,
    write_rtc_wakealarm,
)
from backend.store import EventStore


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.t = start

    def now(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def test_derive_wake_schedule_url() -> None:
    assert (
        derive_wake_schedule_url("https://raspberrypi.tail.ts.net/wake")
        == "https://raspberrypi.tail.ts.net/wake/schedule"
    )
    assert (
        derive_wake_schedule_url("https://raspberrypi.tail.ts.net/wake/")
        == "https://raspberrypi.tail.ts.net/wake/schedule"
    )
    assert (
        derive_wake_schedule_url("https://raspberrypi.tail.ts.net:8787")
        == "https://raspberrypi.tail.ts.net:8787/schedule"
    )
    assert (
        derive_wake_schedule_url(
            "https://raspberrypi.tail.ts.net/wake",
            override="https://custom.ts.net/custom-sched",
        )
        == "https://custom.ts.net/custom-sched"
    )
    assert derive_wake_schedule_url(None) is None


def test_proc_parsers_and_rtc_wakealarm(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       98566144 kB\nMemAvailable:   79691776 kB\n", encoding="utf-8")
    assert read_mem_available_gib(meminfo) == 76.0

    nv_params = tmp_path / "nvidia_params"
    nv_params.write_text(
        'PreserveVideoMemoryAllocations: 1\nTemporaryFilePath: "/run/nvidia-vram"\n',
        encoding="utf-8",
    )
    preserve, temp_path = read_nvidia_preserve_params(nv_params)
    assert preserve is True
    assert temp_path == "/run/nvidia-vram"

    mounts = tmp_path / "mounts"
    mounts.write_text(f"tmpfs {tmp_path} tmpfs rw,noatime 0 0\n", encoding="utf-8")
    mounted, size_gib = inspect_tmpfs_mount(tmp_path, mounts_path=mounts)
    assert mounted is True
    assert size_gib is not None and size_gib > 0

    rtc = tmp_path / "wakealarm"
    rtc.write_text("", encoding="utf-8")
    assert write_rtc_wakealarm(1_800_005_000, path=rtc) is True
    assert rtc.read_text(encoding="utf-8").strip() == "1800005000"
    assert write_rtc_wakealarm(None, path=rtc) is True
    assert rtc.read_text(encoding="utf-8").strip() == "0"


@pytest.mark.asyncio
async def test_power_manager_idle_blockers_and_presleep_sync(tmp_path: Path) -> None:
    clock = FakeClock()
    rtc_path = tmp_path / "rtc_wakealarm"
    rtc_path.write_text("", encoding="utf-8")

    synced_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        synced_payloads.append(
            {
                "url": str(request.url),
                "token": request.headers.get("X-Wake-Token"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json={"ok": True})

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    cfg = Settings(
        home_dir=tmp_path / "state",
        power_auto_sleep_enabled=True,
        power_idle_timeout_sec=600,
        power_wake_grace_sec=120,
        power_approval_grace_sec=300,
        power_min_sleep_window_sec=180,
        power_rtc_lead_sec=45,
        power_rtc_wakealarm_path=rtc_path,
        power_check_local_activity=False,
        wake_service_url="https://raspberrypi.tail.ts.net/wake",
        wake_service_token="secret-wake-tok",
    )
    cfg.ensure_dirs()
    store = EventStore(cfg.db_path)
    await store.open()

    resumed_calls: list[bool] = []
    vram_state = VramPreserveStatus(
        configured_temp_path="/run/nvidia-vram",
        preserve_allocations=True,
        tmpfs_path="/run/nvidia-vram",
        tmpfs_mounted=True,
        tmpfs_size_gib=56.0,
        vram_used_gib=44.4,
        mem_available_gib=76.0,
        ram_safe_for_warm_suspend=True,
    )

    async def _on_resume() -> None:
        resumed_calls.append(True)

    async def _probe_vram() -> VramPreserveStatus:
        return vram_state

    pm = PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=SleepInhibitor(),
        on_resume=_on_resume,
        http_client=mock_http,
        now_fn=clock.now,
        vram_probe=_probe_vram,
    )

    try:
        # Initially blocked by idle_grace (just started)
        snap = await pm.get_status()
        assert snap.can_auto_sleep_now is False
        assert "idle_grace" in snap.blockers
        assert snap.seconds_until_sleep == 600

        # Advance past idle timeout -> eligible to sleep
        clock.advance(605)
        snap = await pm.get_status()
        assert snap.can_auto_sleep_now is True
        assert snap.blockers == []
        assert snap.seconds_until_sleep == 0

        # Create a session + pending gate -> blocks during approval grace, unblocks after grace
        sess = SessionRecord(id="sess_p1", title="Power Test", mode="scratch", worktree_path=str(tmp_path))
        await store.create_session(sess)
        agent = AgentRecord(
            id="agy",
            session_id="sess_p1",
            provider="agy",
            role="master",
            worktree_path=str(tmp_path),
            state="WAITING_APPROVAL",
        )
        await store.upsert_agent(agent)
        gate = ApprovalGateRecord(
            id="gate_p1",
            session_id="sess_p1",
            agent_id="agy",
            rpc_req_id="rpc_1",
            kind="command",
            target={"command": "echo hi"},
            created_at=clock.now(),
        )
        await store.create_gate(gate)

        snap = await pm.get_status()
        assert snap.can_auto_sleep_now is False
        assert "pending_approval:1" in snap.blockers

        # Past approval grace (300s) -> overnight unapproved gate no longer keeps GPUs awake forever
        clock.advance(310)
        snap = await pm.get_status()
        assert snap.can_auto_sleep_now is True

        # Add a scheduled wakeup 1 hour in the future -> pre-sleep arms RTC + syncs Pi
        future_due = clock.now() + 3600
        sched = ScheduledEventRecord(
            id="sched_p1",
            session_id="sess_p1",
            target_agent_id="agy",
            prompt="Check morning markets",
            run_at=future_due,
        )
        await store.create_scheduled_event(sched)

        prep = await pm.prepare_for_sleep()
        expected_wake = int(future_due - 45)
        assert prep["rtc_armed"] is True
        assert prep["pi_synced"] is True
        assert prep["wake_epoch"] == expected_wake
        assert int(rtc_path.read_text(encoding="utf-8").strip()) == expected_wake
        assert len(synced_payloads) == 1
        assert synced_payloads[0]["url"] == "https://raspberrypi.tail.ts.net/wake/schedule"
        assert synced_payloads[0]["token"] == "secret-wake-tok"
        assert synced_payloads[0]["body"] == {"next_wake_at": expected_wake}

        # Resume triggers wake_grace protection and on_resume callback
        await pm.handle_resume()
        assert resumed_calls == [True]
        snap = await pm.get_status()
        assert "wake_grace" in snap.blockers
        assert snap.can_auto_sleep_now is False

        # Keep-awake override blocks sleep until cleared
        pm.set_keep_awake(1800)
        snap = await pm.get_status()
        assert "keep_awake" in snap.blockers
        pm.set_keep_awake(0)
        clock.advance(700)
        snap = await pm.get_status()
        assert snap.can_auto_sleep_now is True

        # RAM headroom safety guardrail blocks auto-sleep if MemAvailable is too low
        vram_state.ram_safe_for_warm_suspend = False
        pm._last_vram_cache = None
        snap = await pm.get_status()
        assert "ram_headroom_low" in snap.blockers
        assert snap.can_auto_sleep_now is False
    finally:
        await pm.shutdown()
        await mock_http.aclose()
        await store.close()


@pytest.mark.asyncio
async def test_power_rest_endpoints_and_passive_poll_isolation(tmp_path: Path) -> None:
    clock = FakeClock()
    suspend_calls: list[bool] = []

    cfg = Settings(
        home_dir=tmp_path / "state",
        dev_local_bypass=True,
        require_tailscale_header=False,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
        power_auto_sleep_enabled=True,
        power_idle_timeout_sec=300,
        power_check_local_activity=False,
        wake_service_url="https://raspberrypi.tail.ts.net/wake",
    )
    app = create_app(cfg)

    async def _fake_suspend() -> bool:
        suspend_calls.append(True)
        return True

    async def _fake_vram() -> VramPreserveStatus:
        return VramPreserveStatus(tmpfs_mounted=True, ram_safe_for_warm_suspend=True)

    pm: PowerManager = app.state.power_manager
    pm._now = clock.now
    pm._last_activity_at = clock.now()
    pm._suspend_runner = _fake_suspend
    pm._vram_probe = _fake_vram

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            clock.advance(200)
            # Passive polls must NOT reset idle_seconds
            r1 = await client.get("/api/v1/health")
            assert r1.status_code == 200
            r2 = await client.get("/api/v1/fleet")
            assert r2.status_code == 200
            fleet = r2.json()
            assert fleet["power"]["idle_seconds"] == 200
            assert fleet["power"]["wake_service_url"] == "https://raspberrypi.tail.ts.net/wake"

            r3 = await client.get("/api/v1/power/status")
            assert r3.status_code == 200
            assert r3.json()["idle_seconds"] == 200

            # Keep awake sets override and resets idle_seconds
            r4 = await client.post("/api/v1/power/keep-awake", json={"duration_sec": 3600})
            assert r4.status_code == 200
            assert "keep_awake" in r4.json()["blockers"]
            assert r4.json()["idle_seconds"] == 0
            first_until = r4.json()["keep_awake_until"]
            assert first_until is not None

            # Additive +1hr clicks extend keep_awake_until cumulatively (capped at 24h)
            r4b = await client.post(
                "/api/v1/power/keep-awake", json={"duration_sec": 3600, "extend": True}
            )
            assert r4b.status_code == 200
            assert r4b.json()["keep_awake_until"] == pytest.approx(first_until + 3600, abs=1.0)

            r4c = await client.post(
                "/api/v1/power/keep-awake", json={"duration_sec": 86400, "extend": True}
            )
            assert r4c.status_code == 200
            assert r4c.json()["keep_awake_until"] <= clock.now() + 86400.0 + 0.01

            # Clear keep awake
            r5 = await client.post("/api/v1/power/keep-awake", json={"duration_sec": 0})
            assert r5.status_code == 200
            assert r5.json()["keep_awake_until"] is None

            # Refuse sleep when an agent is actively RUNNING unless force=True
            sess = SessionRecord(id="sess_run", title="Busy", mode="scratch", worktree_path=str(tmp_path))
            await app.state.store.create_session(sess)
            await app.state.store.upsert_agent(
                AgentRecord(
                    id="agy",
                    session_id="sess_run",
                    provider="agy",
                    role="master",
                    worktree_path=str(tmp_path),
                    state="RUNNING",
                )
            )
            r6 = await client.post("/api/v1/power/sleep", json={"force": False})
            assert r6.status_code == 409

            r7 = await client.post("/api/v1/power/sleep", json={"force": True})
            assert r7.status_code == 200
            assert r7.json()["ok"] is True


@pytest.mark.asyncio
async def test_driver_start_failure_cleans_up_and_recovers_on_retry(tmp_path: Path) -> None:
    """A failed driver start (e.g. locked keyring after reboot) must never cache a zombie driver or leak sleep locks."""
    from backend.drivers.base import AgentDriver

    attempts: list[int] = []
    stopped_count = 0
    received_turns: list[str] = []

    class FlakyDriver(AgentDriver):
        @property
        def pid(self) -> int | None:
            return None

        async def start(self) -> None:
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("{'code': -32000, 'message': 'Authentication required'}")
            self.native_thread_id = "sess_recovered"

        async def send_turn(self, text: str) -> None:
            received_turns.append(text)

        async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
            received_turns.append(text)

        async def interrupt_turn(self) -> None:
            return

        async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
            return

        async def stop(self) -> None:
            nonlocal stopped_count
            stopped_count += 1

    cfg = Settings(
        home_dir=tmp_path / "state",
        dev_local_bypass=True,
        require_tailscale_header=False,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
        power_auto_sleep_enabled=False,
    )
    app = create_app(cfg)
    hub = app.state.hub
    hub._driver_factory = lambda session, agent, mcp_url, mcp_token: FlakyDriver(
        session_id=session.id,
        agent_id=agent.id,
        worktree_path=Path(agent.worktree_path),
        mcp_url=mcp_url,
        mcp_token=mcp_token,
        on_event=hub._handle_driver_event,
    )

    async with app.router.lifespan_context(app):
        wt = tmp_path / "wt"
        wt.mkdir()
        sess = SessionRecord(id="sess_flaky", title="Reboot Recovery", mode="scratch", worktree_path=str(wt))
        await app.state.store.create_session(sess)
        await app.state.store.upsert_agent(
            AgentRecord(
                id="agy",
                session_id="sess_flaky",
                provider="agy",
                role="architect",
                worktree_path=str(wt),
                state="IDLE",
            )
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # First steer fails during start() -> clean 503, no cached zombie driver, stop() called, no leaked lock
            r1 = await client.post(
                "/api/v1/sessions/sess_flaky/steer",
                json={"target": "@agy", "text": "hello after reboot"},
            )
            assert r1.status_code == 503
            assert "Authentication required" in r1.json()["detail"]
            assert ("sess_flaky", "agy") not in hub._drivers
            assert stopped_count == 1
            assert "sess_flaky" not in hub.sleep_inhibitor._active_sessions

            # Second steer retries fresh, succeeds, and dispatches
            r2 = await client.post(
                "/api/v1/sessions/sess_flaky/steer",
                json={"target": "@agy", "text": "retry after login"},
            )
            assert r2.status_code == 200
            assert r2.json()["dispatched_to"] == ["agy"]
            assert ("sess_flaky", "agy") in hub._drivers
            assert len(received_turns) == 1
            assert "retry after login" in received_turns[0]


@pytest.mark.asyncio
async def test_power_monitor_loop_survives_transient_error_and_resume_clears_vram_cache(tmp_path: Path) -> None:
    import asyncio

    store = EventStore(tmp_path / "pm_resilience.db")
    await store.open()
    inhibitor = SleepInhibitor()

    check_calls = 0
    second_tick = asyncio.Event()

    async def flaky_local_check() -> list[str]:
        nonlocal check_calls
        check_calls += 1
        if check_calls == 1:
            raise RuntimeError("transient dbus hiccup")
        second_tick.set()
        return []

    vram_calls = 0

    async def counting_vram_probe() -> VramPreserveStatus:
        nonlocal vram_calls
        vram_calls += 1
        return VramPreserveStatus(tmpfs_mounted=True, ram_safe_for_warm_suspend=True)

    cfg = Settings(
        home_dir=tmp_path / "state",
        power_auto_sleep_enabled=False,
        power_poll_interval_sec=1,
        power_check_local_activity=True,
    )
    pm = PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=inhibitor,
        local_activity_checker=flaky_local_check,
        vram_probe=counting_vram_probe,
    )
    try:
        await pm.get_status(include_local_check=False)
        assert vram_calls == 1
        await pm.handle_resume()
        assert pm._last_vram_cache is None
        await pm.get_status(include_local_check=False)
        assert vram_calls == 2

        # Start monitor loop and verify it survives iteration 1's RuntimeError and reaches iteration 2
        pm._monitor_task = asyncio.create_task(pm._monitor_loop())
        await asyncio.wait_for(second_tick.wait(), timeout=4.0)
        assert check_calls >= 2
        assert not pm._monitor_task.done()
    finally:
        await pm.shutdown()
        await store.close()


@pytest.mark.asyncio
async def test_keep_awake_persists_across_restart_and_expires_cleanly(tmp_path: Path) -> None:
    clock = FakeClock()
    cfg = Settings(
        home_dir=tmp_path / "state",
        power_auto_sleep_enabled=True,
        power_idle_timeout_sec=300,
        power_check_local_activity=False,
    )
    cfg.ensure_dirs()
    store = EventStore(cfg.db_path)
    await store.open()

    async def _fake_vram() -> VramPreserveStatus:
        return VramPreserveStatus(tmpfs_mounted=True, ram_safe_for_warm_suspend=True)

    pm1 = PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=SleepInhibitor(),
        now_fn=clock.now,
        vram_probe=_fake_vram,
    )
    try:
        until = await pm1.set_keep_awake_async(7200, extend=True)
        assert until == pytest.approx(clock.now() + 7200.0, abs=1.0)
        assert await store.get_meta("power.keep_awake_until") == pytest.approx(until, abs=1.0)
    finally:
        await pm1.shutdown()

    # Simulated server restart 10 minutes later: new PowerManager loads persisted deadline
    clock.advance(600)
    pm2 = PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=SleepInhibitor(),
        now_fn=clock.now,
        vram_probe=_fake_vram,
    )
    try:
        await pm2.load_persisted_state()
        snap = await pm2.get_status()
        assert snap.keep_awake_until == pytest.approx(until, abs=1.0)
        assert "keep_awake" in snap.blockers
        assert snap.can_auto_sleep_now is False
        assert "__power_policy__" in pm2.sleep_inhibitor.active_sessions

        # Explicit clear removes persisted metadata
        assert await pm2.set_keep_awake_async(0) is None
        assert await store.get_meta("power.keep_awake_until") is None

        # Persisted but expired hold is dropped on startup
        await store.set_meta("power.keep_awake_until", clock.now() - 10.0)
        await pm2.load_persisted_state()
        assert pm2._keep_awake_until is None
        assert await store.get_meta("power.keep_awake_until") is None
    finally:
        await pm2.shutdown()
        await store.close()


@pytest.mark.asyncio
async def test_post_lock_grace_prevents_instant_suspend_on_screen_lock(tmp_path: Path) -> None:
    clock = FakeClock()
    unlocked = True

    async def _local_check() -> list[str]:
        return ["local_desktop_unlocked"] if unlocked else []

    async def _fake_vram() -> VramPreserveStatus:
        return VramPreserveStatus(tmpfs_mounted=True, ram_safe_for_warm_suspend=True)

    cfg = Settings(
        home_dir=tmp_path / "state",
        power_auto_sleep_enabled=True,
        power_idle_timeout_sec=60,
        power_lock_grace_sec=300,
        power_check_local_activity=True,
    )
    cfg.ensure_dirs()
    store = EventStore(cfg.db_path)
    await store.open()

    pm = PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=SleepInhibitor(),
        now_fn=clock.now,
        local_activity_checker=_local_check,
        vram_probe=_fake_vram,
    )
    try:
        # Advance past 60s remote idle while desktop is still unlocked
        clock.advance(120)
        snap = await pm.get_status(include_local_check=True)
        assert snap.blockers == ["local_desktop_unlocked"]
        assert snap.can_auto_sleep_now is False

        # Screen locks -> transitions into 300s lock_grace instead of suspending immediately
        unlocked = False
        snap = await pm.get_status(include_local_check=True)
        assert "lock_grace" in snap.blockers
        assert snap.can_auto_sleep_now is False
        assert snap.seconds_until_sleep == 300

        # Fleet status (include_local_check=False) also observes lock_grace
        fleet_snap = await pm.get_status(include_local_check=False)
        assert "lock_grace" in fleet_snap.blockers

        # Unlocking within grace window resets lock_grace
        clock.advance(60)
        unlocked = True
        snap = await pm.get_status(include_local_check=True)
        assert snap.blockers == ["local_desktop_unlocked"]

        # Lock again and wait full 300s -> eligible to sleep
        unlocked = False
        snap = await pm.get_status(include_local_check=True)
        assert "lock_grace" in snap.blockers
        clock.advance(305)
        snap = await pm.get_status(include_local_check=True)
        assert snap.blockers == []
        assert snap.can_auto_sleep_now is True
    finally:
        await pm.shutdown()
        await store.close()


@pytest.mark.asyncio
async def test_dedup_presleep_resume_and_no_resume_lock_clobber_race(tmp_path: Path) -> None:
    import asyncio

    wall = FakeClock(1_800_000_000.0)
    mono = FakeClock(1_000.0)
    rtc_path = tmp_path / "rtc_wakealarm"
    rtc_path.write_text("", encoding="utf-8")

    before_sleep_calls: list[int | None] = []
    resume_calls: list[bool] = []
    entered_local_check = asyncio.Event()
    release_local_check = asyncio.Event()
    check_count = 0

    async def _on_before_sleep(wake_epoch: int | None) -> bool:
        before_sleep_calls.append(wake_epoch)
        return True

    async def _on_resume() -> None:
        resume_calls.append(True)

    async def _blocking_local_check() -> list[str]:
        nonlocal check_count
        check_count += 1
        if check_count == 1:
            entered_local_check.set()
            await release_local_check.wait()
        return []

    async def _fake_vram() -> VramPreserveStatus:
        return VramPreserveStatus(tmpfs_mounted=True, ram_safe_for_warm_suspend=True)

    cfg = Settings(
        home_dir=tmp_path / "state",
        power_auto_sleep_enabled=False,
        power_idle_timeout_sec=60,
        power_wake_grace_sec=180,
        power_poll_interval_sec=1.0,
        power_rtc_wakealarm_path=rtc_path,
        power_check_local_activity=True,
    )
    cfg.ensure_dirs()
    store = EventStore(cfg.db_path)
    await store.open()

    pm = PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=SleepInhibitor(),
        on_before_sleep=_on_before_sleep,
        on_resume=_on_resume,
        now_fn=wall.now,
        mono_fn=mono.now,
        local_activity_checker=_blocking_local_check,
        vram_probe=_fake_vram,
    )
    try:
        # 1. Duplicate prepare_for_sleep within 15s is deduplicated
        res1 = await pm.prepare_for_sleep()
        wall.advance(0.1)
        mono.advance(0.1)
        res2 = await pm.prepare_for_sleep()
        assert len(before_sleep_calls) == 1
        assert res1 == res2

        # 2. Simulate _monitor_loop stalled mid-get_status (pre-suspend stale snapshot with policy_needs_lock=False)
        wall.advance(120)
        mono.advance(120)
        pm._monitor_task = asyncio.create_task(pm._monitor_loop())
        await asyncio.wait_for(entered_local_check.wait(), timeout=3.0)

        # While _monitor_loop is mid-get_status, D-Bus PrepareForSleep(false) calls handle_resume()
        await pm.handle_resume()
        assert len(resume_calls) == 1
        assert "__power_policy__" in pm.sleep_inhibitor.active_sessions

        # Unblock the stale pre-resume _monitor_loop iteration -> must NOT clobber __power_policy__!
        release_local_check.set()
        await asyncio.sleep(0.15)
        assert "__power_policy__" in pm.sleep_inhibitor.active_sessions

        # 3. Duplicate handle_resume within 30s (e.g., monitor skew after D-Bus) is ignored
        wall.advance(5.0)
        mono.advance(5.0)
        await pm.handle_resume()
        assert len(resume_calls) == 1

        # 4. After handle_resume, a fresh prepare_for_sleep runs again (cache cleared)
        await pm.prepare_for_sleep()
        assert len(before_sleep_calls) == 2
    finally:
        await pm.shutdown()
        await store.close()


@pytest.mark.asyncio
async def test_strata_presleep_unload_ram_headroom_and_lazy_vs_eager_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import backend.power_manager as pm_mod

    clock = FakeClock()
    rtc_path = tmp_path / "rtc_wakealarm"
    rtc_path.write_text("", encoding="utf-8")

    # Simulate a dual-GPU host with Strata loaded: 45.34 GiB VRAM used, only 20 GiB MemAvailable
    strata_state = {"loaded": True, "busy": False}
    strata_calls: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        strata_calls.append(
            (request.method, str(request.url), request.headers.get("Content-Type"))
        )
        if request.url.path == "/health":
            return httpx.Response(
                200,
                json={"status": "ok", "service": "strata", "loaded": strata_state["loaded"]},
            )
        if request.url.path == "/unload":
            assert request.headers.get("Content-Type", "").startswith("application/json")
            if strata_state["busy"]:
                return httpx.Response(409, json={"status": "busy"})
            if not strata_state["loaded"]:
                return httpx.Response(200, json={"status": "not loaded"})
            strata_state["loaded"] = False
            return httpx.Response(200, json={"status": "unloaded"})
        if request.url.path == "/load":
            assert request.headers.get("Content-Type", "").startswith("application/json")
            strata_state["loaded"] = True
            return httpx.Response(200, json={"status": "loaded"})
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(pm_mod, "read_nvidia_preserve_params", lambda: (True, "/run/nvidia-vram"))
    monkeypatch.setattr(pm_mod, "inspect_tmpfs_mount", lambda _p: (True, 56.0))
    monkeypatch.setattr(
        pm_mod,
        "read_mem_available_gib",
        lambda: 20.0 if strata_state["loaded"] else 84.0,
    )

    async def _fake_vram_used() -> float:
        return 45.34 if strata_state["loaded"] else 0.8

    monkeypatch.setattr(pm_mod, "probe_total_vram_used_gib", _fake_vram_used)

    cfg = Settings(
        home_dir=tmp_path / "state",
        llm_backend="strata",
        llama_server_url="http://127.0.0.1:8090/v1",
        power_auto_sleep_enabled=True,
        power_idle_timeout_sec=60,
        power_wake_grace_sec=120,
        power_vram_tmpfs_path=Path("/run/nvidia-vram"),
        power_vram_ram_headroom_gib=8.0,
        power_strata_unload_on_sleep=True,
        power_strata_reload_on_wake=False,
        power_strata_unload_wait_sec=15.0,
        power_rtc_wakealarm_path=rtc_path,
        power_check_local_activity=False,
    )
    cfg.ensure_dirs()
    store = EventStore(cfg.db_path)
    await store.open()

    pm = PowerManager(
        settings=cfg,
        store=store,
        sleep_inhibitor=SleepInhibitor(),
        http_client=mock_http,
        now_fn=clock.now,
    )
    try:
        # 1. With strata_unload_on_sleep=True & Strata loaded, auto-sleep is NOT blocked by ram_headroom_low
        clock.advance(120)
        snap = await pm.get_status()
        assert snap.vram_preserve.strata_unload_on_sleep is True
        assert snap.vram_preserve.strata_loaded is True
        assert snap.vram_preserve.ram_safe_for_warm_suspend is True
        assert "ram_headroom_low" not in snap.blockers
        assert snap.can_auto_sleep_now is True

        # 2. If strata_unload_on_sleep=False, ram_headroom_low blocks auto-sleep as before
        cfg.power_strata_unload_on_sleep = False
        pm._last_vram_cache = None
        snap_disabled = await pm.get_status()
        assert snap_disabled.vram_preserve.ram_safe_for_warm_suspend is False
        assert "ram_headroom_low" in snap_disabled.blockers
        cfg.power_strata_unload_on_sleep = True
        pm._last_vram_cache = None

        # 3. If Strata returns 409 busy during manual request_sleep_now(force=False), sleep is rejected
        strata_state["busy"] = True
        with pytest.raises(RuntimeError, match="Strata could not unload before sleep"):
            await pm.request_sleep_now(force=False)
        assert strata_state["loaded"] is True

        # 4. When idle, prepare_for_sleep unloads Strata and post-unload VRAM/RAM telemetry is clean
        strata_state["busy"] = False
        pm._last_prepare_cache = None
        prep = await pm.prepare_for_sleep()
        assert prep["strata_unloaded"] is True
        assert prep["strata_unload_status"] == "unloaded"
        assert strata_state["loaded"] is False
        assert prep["vram_preserve"]["strata_loaded"] is False
        assert prep["vram_preserve"]["vram_used_gib"] == 0.8
        assert prep["vram_preserve"]["ram_safe_for_warm_suspend"] is True
        assert any(m == "POST" and "/unload?wait=15" in u for m, u, _ in strata_calls)

        # 5. Lazy wake (default): handle_resume does NOT call POST /load
        strata_calls.clear()
        await pm.handle_resume()
        await asyncio.sleep(0.05)
        assert not any(m == "POST" and "/load" in u for m, u, _ in strata_calls)
        assert strata_state["loaded"] is False

        # 6. Eager wake: when power_strata_reload_on_wake=True, handle_resume calls POST /load in bg
        cfg.power_strata_reload_on_wake = True
        pm._last_resume_wall = None
        pm._last_resume_mono = None
        await pm.handle_resume()
        await asyncio.sleep(0.05)
        assert any(m == "POST" and "/load" in u for m, u, _ in strata_calls)
        assert strata_state["loaded"] is True
    finally:
        await pm.shutdown()
        await store.close()


@pytest.mark.asyncio
async def test_slot0_skips_when_strata_in_standby_and_quota_reports_standby(tmp_path: Path) -> None:
    from backend.models import Slot0SessionTitleSchema
    from backend.presentation.llama_slot0 import LlamaSlot0Client
    from backend.provider_quota import parse_local_gpu_quota_payloads

    chat_hits = 0
    strata_loaded = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal chat_hits
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "service": "strata", "loaded": strata_loaded})
        if request.url.path == "/v1/chat/completions":
            chat_hits += 1
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps({"title": "Clean Sleep Setup"})}}]},
            )
        return httpx.Response(404)

    cfg = Settings(
        home_dir=tmp_path / "state",
        llm_backend="strata",
        llama_server_url="http://127.0.0.1:8090/v1",
        llama_model_name="DeepSeek-V4.1-Flash-1214",
        llama_slot0_enabled=True,
        llama_slot_isolation=False,
    )
    client = LlamaSlot0Client(cfg, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        # Standby (loaded=False): Slot 0 skips cleanly without triggering a 70s reload
        res_standby = await client.complete_structured(Slot0SessionTitleSchema, "Fix sleep hook")
        assert res_standby is None
        assert chat_hits == 0

        # Loaded (loaded=True): Slot 0 runs normally
        strata_loaded = True
        client._strata_loaded_cache = None
        res_loaded = await client.complete_structured(Slot0SessionTitleSchema, "Fix sleep hook")
        assert res_loaded is not None
        assert res_loaded.title == "Clean Sleep Setup"
        assert chat_hits == 1
    finally:
        await client.close()

    # Quota card surfaces Standby when Strata is unloaded
    quota = parse_local_gpu_quota_payloads(
        configured_model="DeepSeek-V4.1-Flash-1214",
        configured_context_limit=1048576,
        llama_online=True,
        props={"service": "strata", "strata_loaded": False},
        slots=[],
        opencode_stats=None,
        backend="strata",
    )
    assert quota.status == "ok"
    assert quota.plan == "Standby"
    assert "Standby" in (quota.subtitle or "")
