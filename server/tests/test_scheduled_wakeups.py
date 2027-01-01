"""Tests for persistent master-agent scheduled wakeup timers (MCP, REST, restart recovery, and cleanup)."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.config import Settings
from backend.drivers.base import AgentDriver, DriverEvent
from backend.main import create_app
from backend.models import AgentRecord, SessionRecord


class RecordingFakeDriver(AgentDriver):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.turns: list[str] = []

    @property
    def pid(self) -> int | None:
        return None

    async def start(self) -> None:
        await self.on_event(
            DriverEvent("state_change", self.session_id, self.agent_id, {"state": "IDLE"})
        )

    async def send_turn(self, text: str) -> None:
        self.turns.append(text)
        await self.on_event(
            DriverEvent("message", self.session_id, self.agent_id, {"text": f"Ack by @{self.agent_id}"})
        )
        await self.on_event(
            DriverEvent("turn_complete", self.session_id, self.agent_id, {"status": "ok"})
        )

    async def steer_turn(self, text: str, hard_interrupt: bool = False) -> None:
        await self.send_turn(text)

    async def interrupt_turn(self) -> None:
        pass

    async def resolve_gate(self, rpc_req_id: str, decision: str, feedback: str | None = None) -> None:
        pass

    async def stop(self) -> None:
        pass


def _mcp_call(client: TestClient, sid: str, tok: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    res = client.post(
        f"/mcp/sessions/{sid}",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert res.status_code == 200, res.text
    return res.json()["result"]


def test_mcp_schedule_wakeup_master_only_and_fires_once(tmp_path: Path):
    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    app = create_app(settings)
    hub = app.state.hub
    drivers: dict[str, RecordingFakeDriver] = {}
    fired_hooks: list[str] = []

    async def capture_fired(_session, schedule):
        fired_hooks.append(schedule.id)

    hub.on_schedule_fired = capture_fired

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = RecordingFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=hub._handle_driver_event,
        )
        drivers[agent.id] = drv
        return drv

    hub._driver_factory = factory

    with TestClient(app) as client:
        # Hybrid session: @agy (architect/master) + @qwen4 (local_worker)
        res = client.post(
            "/api/v1/sessions",
            json={
                "title": "NVDA Watch",
                "mode": "scratch",
                "preset": "agy_qwen4",
                "prompt": "Track NVDA earnings catalysts",
            },
        )
        assert res.status_code == 200
        sid = res.json()["session"]["id"]
        tok = app.state.store.get_cached_mcp_token(sid)
        assert tok

        # Master agent received scheduling instruction in initial prompt
        assert "board_schedule_wakeup" in drivers["agy"].turns[0]

        # Non-master worker/subagent MUST be rejected when trying to schedule
        denied = _mcp_call(
            client,
            sid,
            tok,
            "board_schedule_wakeup",
            {"caller": "qwen4", "prompt": "Unauthorized", "delay_seconds": 60},
        )
        assert denied["isError"] is True
        assert "master agent (@agy)" in denied["content"][0]["text"]

        # Master agent schedules a 1-second wakeup
        ok_res = _mcp_call(
            client,
            sid,
            tok,
            "board_schedule_wakeup",
            {
                "caller": "agy",
                "label": "NVDA morning check",
                "prompt": "Recheck NVDA news and price action",
                "delay_seconds": 1,
            },
        )
        assert ok_res["isError"] is False, ok_res
        payload = json.loads(ok_res["content"][0]["text"])
        sched = payload["schedule"]
        assert sched["target_agent_id"] == "agy"
        assert sched["status"] == "PENDING"
        assert "run_at_local" in sched and payload["timezone"]

        # Visible in board_list_schedules & /api/v1/fleet
        listed = json.loads(
            _mcp_call(client, sid, tok, "board_list_schedules", {})["content"][0]["text"]
        )
        assert any(s["id"] == sched["id"] for s in listed["schedules"])
        fleet = client.get("/api/v1/fleet").json()
        assert any(s["id"] == sched["id"] for s in fleet["pending_schedules"])

        # Subagent cannot cancel master's schedule either
        deny_cancel = _mcp_call(
            client, sid, tok, "board_cancel_schedule", {"caller": "qwen4", "schedule_id": sched["id"]}
        )
        assert deny_cancel["isError"] is True

        # Wait for the event-driven scheduler loop to fire automatically
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if len(drivers["agy"].turns) >= 2:
                break
            time.sleep(0.1)

        assert len(drivers["agy"].turns) == 2
        wakeup_turn = drivers["agy"].turns[1]
        assert "NVDA morning check" in wakeup_turn
        assert "Recheck NVDA news and price action" in wakeup_turn
        # @qwen4 should NOT have been woken up by the master schedule (only its initial turn)
        assert len(drivers["qwen4"].turns) == 1

        # Give it a beat and confirm no duplicate firing
        time.sleep(0.4)
        assert len(drivers["agy"].turns) == 2
        assert fired_hooks == [sched["id"]]

        # Schedule is now FIRED with run_count=1 and chat_entry has is_scheduled=True
        hist = json.loads(
            _mcp_call(client, sid, tok, "board_list_schedules", {"include_inactive": True})[
                "content"
            ][0]["text"]
        )
        done_sched = next(s for s in hist["schedules"] if s["id"] == sched["id"])
        assert done_sched["status"] == "FIRED"
        assert done_sched["run_count"] == 1

        detail = client.get(f"/api/v1/sessions/{sid}").json()
        sched_msgs = [
            e
            for e in detail["chat_entries"]
            if e.get("raw_payload", {}).get("is_scheduled") is True
        ]
        assert len(sched_msgs) == 1
        assert sched_msgs[0]["raw_payload"]["text"] == "Recheck NVDA news and price action"


def test_schedule_survives_daemon_restart_and_auto_revives_master(tmp_path: Path):
    state_dir = tmp_path / "state"

    def make_app():
        settings = Settings(
            home_dir=state_dir,
            require_tailscale_header=False,
            dev_local_bypass=True,
            llama_slot0_enabled=False,
            ntfy_enabled=False,
        )
        app = create_app(settings)
        created_drivers: list[RecordingFakeDriver] = []

        def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
            drv = RecordingFakeDriver(
                session_id=session.id,
                agent_id=agent.id,
                worktree_path=Path(agent.worktree_path),
                mcp_url=mcp_url,
                mcp_token=mcp_token,
                on_event=app.state.hub._handle_driver_event,
            )
            created_drivers.append(drv)
            return drv

        app.state.hub._driver_factory = factory
        return app, created_drivers

    # Boot 1: create session and schedule a wakeup 2 seconds from now using ISO-8601 run_at
    app1, drivers1 = make_app()
    with TestClient(app1) as c1:
        sid = c1.post(
            "/api/v1/sessions",
            json={"title": "Overnight Research", "mode": "scratch", "preset": "manual", "prompt": "Initial thesis"},
        ).json()["session"]["id"]
        assert len(drivers1) == 1
        future_iso = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        sres = c1.post(
            f"/api/v1/sessions/{sid}/schedules",
            json={"label": "Next day", "prompt": "Continue overnight thesis", "run_at": future_iso},
        )
        assert sres.status_code == 200, sres.text

    # Boot 2: fresh app instance with empty _drivers — schedule must persist and auto-revive @agy!
    app2, drivers2 = make_app()
    with TestClient(app2) as c2:
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if drivers2 and drivers2[0].turns:
                break
            time.sleep(0.1)

        assert len(drivers2) == 1
        revived_turn = drivers2[0].turns[0]
        assert "resumed after restart" in revived_turn
        assert "Continue overnight thesis" in revived_turn
        assert "board_schedule_wakeup" in revived_turn

        scheds = c2.get(f"/api/v1/sessions/{sid}/schedules?include_inactive=true").json()["schedules"]
        assert scheds[0]["status"] == "FIRED"


def test_schedule_validation_cancel_run_now_repeat_and_archive_cleanup(tmp_path: Path):
    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    app = create_app(settings)
    drivers: list[RecordingFakeDriver] = []

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = RecordingFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=app.state.hub._handle_driver_event,
        )
        drivers.append(drv)
        return drv

    app.state.hub._driver_factory = factory

    with TestClient(app) as client:
        sid = client.post(
            "/api/v1/sessions",
            json={"title": "Timer Controls", "mode": "scratch", "preset": "manual", "prompt": "Start"},
        ).json()["session"]["id"]
        tok = app.state.store.get_cached_mcp_token(sid)
        assert tok

        # Validation: neither delay_seconds nor run_at -> 400
        assert client.post(f"/api/v1/sessions/{sid}/schedules", json={"prompt": "x"}).status_code == 400
        # Validation: both delay_seconds and run_at -> 400
        fut = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
        assert (
            client.post(
                f"/api/v1/sessions/{sid}/schedules",
                json={"prompt": "x", "delay_seconds": 30, "run_at": fut},
            ).status_code
            == 400
        )
        # Validation: past run_at -> 400
        past = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        assert (
            client.post(f"/api/v1/sessions/{sid}/schedules", json={"prompt": "x", "run_at": past}).status_code
            == 400
        )
        # Validation: MCP rejects repeat_interval_seconds < 60
        short_rep = _mcp_call(
            client,
            sid,
            tok,
            "board_schedule_wakeup",
            {"prompt": "spam", "delay_seconds": 60, "repeat_interval_seconds": 5},
        )
        assert short_rep["isError"] is True

        # Cancel via REST
        s1 = client.post(
            f"/api/v1/sessions/{sid}/schedules",
            json={"prompt": "To cancel", "delay_seconds": 3600},
        ).json()["schedule"]
        del_r = client.delete(f"/api/v1/sessions/{sid}/schedules/{s1['id']}")
        assert del_r.status_code == 200
        assert del_r.json()["schedule"]["status"] == "CANCELLED"

        # Run-now on a recurring schedule (max_runs=2): run 1 keeps PENDING, run 2 marks FIRED
        s2 = client.post(
            f"/api/v1/sessions/{sid}/schedules",
            json={"prompt": "Recurring ping", "delay_seconds": 3600, "repeat_interval_seconds": 120, "max_runs": 2},
        ).json()["schedule"]
        r1 = client.post(f"/api/v1/sessions/{sid}/schedules/{s2['id']}/run-now")
        assert r1.status_code == 200
        assert r1.json()["schedule"]["run_count"] == 1
        assert r1.json()["schedule"]["status"] == "PENDING"
        r2 = client.post(f"/api/v1/sessions/{sid}/schedules/{s2['id']}/run-now")
        assert r2.status_code == 200
        assert r2.json()["schedule"]["run_count"] == 2
        assert r2.json()["schedule"]["status"] == "FIRED"

        # Pending schedule cancelled automatically on archive
        s3 = client.post(
            f"/api/v1/sessions/{sid}/schedules",
            json={"prompt": "After archive", "delay_seconds": 3600},
        ).json()["schedule"]
        assert client.post(f"/api/v1/sessions/{sid}/archive").status_code == 200
        pending = client.get(f"/api/v1/sessions/{sid}/schedules").json()["schedules"]
        assert pending == []
        hist = client.get(f"/api/v1/sessions/{sid}/schedules?include_inactive=true").json()["schedules"]
        assert next(s for s in hist if s["id"] == s3["id"])["status"] == "CANCELLED"


def test_cron_expr_dst_safe_and_zero_drift():
    from zoneinfo import ZoneInfo
    import pytest
    from backend.scheduler import next_cron_run, parse_cron_expr

    la = ZoneInfo("America/Los_Angeles")

    # 1. Daily 08:00 across US Spring-Forward DST (2027-03-14 02:00 -> 03:00 PDT)
    before_spring = datetime(2027, 3, 13, 8, 5, 0, tzinfo=la)  # Woke 5 min late on Mar 13
    next_spring_ts = next_cron_run("0 8 * * *", after_ts=before_spring.timestamp(), tz=la)
    next_spring_dt = datetime.fromtimestamp(next_spring_ts, tz=la)
    assert (next_spring_dt.year, next_spring_dt.month, next_spring_dt.day, next_spring_dt.hour, next_spring_dt.minute) == (
        2027, 3, 14, 8, 0
    )
    # 23h - 5m = 22h55m real elapsed seconds (stayed pinned at 08:00 PDT, zero drift!)
    assert int(next_spring_ts - before_spring.timestamp()) == (23 * 3600 - 5 * 60)

    # 2. Daily 08:00 across US Fall-Back DST (2027-11-07 02:00 -> 01:00 PST)
    before_fall = datetime(2027, 11, 6, 8, 0, 0, tzinfo=la)
    next_fall_ts = next_cron_run("0 8 * * *", after_ts=before_fall.timestamp(), tz=la)
    next_fall_dt = datetime.fromtimestamp(next_fall_ts, tz=la)
    assert (next_fall_dt.year, next_fall_dt.month, next_fall_dt.day, next_fall_dt.hour, next_fall_dt.minute) == (
        2027, 11, 7, 8, 0
    )
    assert int(next_fall_ts - before_fall.timestamp()) == 25 * 3600

    # 3. Weekdays (Mon-Fri) skips Saturday & Sunday
    fri_after_8 = datetime(2027, 1, 1, 8, 1, 0, tzinfo=la)  # Friday Jan 1, 2027
    next_wd_ts = next_cron_run("0 8 * * 1-5", after_ts=fri_after_8.timestamp(), tz=la)
    next_wd_dt = datetime.fromtimestamp(next_wd_ts, tz=la)
    assert (next_wd_dt.year, next_wd_dt.month, next_wd_dt.day, next_wd_dt.hour, next_wd_dt.minute) == (
        2027, 1, 4, 8, 0  # Monday Jan 4, 2027
    )

    # 4. Alias & step parsing
    assert parse_cron_expr("@weekdays")[0] == "0 8 * * 1-5"
    step_base = datetime(2027, 1, 1, 8, 14, 30, tzinfo=la)
    step_dt = datetime.fromtimestamp(next_cron_run("*/15 * * * *", after_ts=step_base.timestamp(), tz=la), tz=la)
    assert (step_dt.hour, step_dt.minute) == (8, 15)

    # 5. Invalid expressions rejected
    for bad in ("", "0 8 *", "60 8 * * *", "0 25 * * *", "0 8 31 2 *"):
        with pytest.raises(ValueError):
            next_cron_run(bad, after_ts=fri_after_8.timestamp(), tz=la)


def test_cron_schedule_via_rest_and_mcp(tmp_path: Path):
    settings = Settings(
        home_dir=tmp_path / "state",
        require_tailscale_header=False,
        dev_local_bypass=True,
        llama_slot0_enabled=False,
        ntfy_enabled=False,
    )
    app = create_app(settings)
    drivers: list[RecordingFakeDriver] = []

    def factory(session: SessionRecord, agent: AgentRecord, mcp_url: str, mcp_token: str):
        drv = RecordingFakeDriver(
            session_id=session.id,
            agent_id=agent.id,
            worktree_path=Path(agent.worktree_path),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            on_event=app.state.hub._handle_driver_event,
        )
        drivers.append(drv)
        return drv

    app.state.hub._driver_factory = factory

    with TestClient(app) as client:
        sid = client.post(
            "/api/v1/sessions",
            json={"title": "Daily Cron", "mode": "scratch", "preset": "manual", "prompt": "Start"},
        ).json()["session"]["id"]
        tok = app.state.store.get_cached_mcp_token(sid)
        assert tok

        # Invalid combinations rejected
        assert (
            client.post(
                f"/api/v1/sessions/{sid}/schedules",
                json={"prompt": "x", "cron_expr": "0 8 * * *", "delay_seconds": 60},
            ).status_code
            == 400
        )
        assert (
            client.post(
                f"/api/v1/sessions/{sid}/schedules",
                json={"prompt": "x", "cron_expr": "0 8 * * *", "repeat_interval_seconds": 86400},
            ).status_code
            == 400
        )
        assert (
            client.post(
                f"/api/v1/sessions/{sid}/schedules",
                json={"prompt": "x", "cron_expr": "not a cron"},
            ).status_code
            == 400
        )

        # Valid REST cron schedule with max_runs=2
        res = client.post(
            f"/api/v1/sessions/{sid}/schedules",
            json={
                "label": "Morning 8am",
                "prompt": "Run morning digest",
                "cron_expr": "0 8 * * *",
                "max_runs": 2,
            },
        )
        assert res.status_code == 200, res.text
        sched = res.json()["schedule"]
        assert sched["cron_expr"] == "0 8 * * *"
        assert sched["status"] == "PENDING"
        first_run_at = sched["run_at"]

        # Run-now advances run_count=1 and moves run_at strictly forward to next 8am slot
        r1 = client.post(f"/api/v1/sessions/{sid}/schedules/{sched['id']}/run-now")
        assert r1.status_code == 200
        s_after_1 = r1.json()["schedule"]
        assert s_after_1["run_count"] == 1
        assert s_after_1["status"] == "PENDING"
        assert s_after_1["run_at"] > first_run_at

        # Second run hits max_runs=2 -> FIRED
        r2 = client.post(f"/api/v1/sessions/{sid}/schedules/{sched['id']}/run-now")
        assert r2.status_code == 200
        assert r2.json()["schedule"]["status"] == "FIRED"

        # Valid MCP cron schedule
        mcp_res = _mcp_call(
            client,
            sid,
            tok,
            "board_schedule_wakeup",
            {
                "caller": "agy",
                "label": "Weekday standup",
                "prompt": "Summarize PRs",
                "cron_expr": "0 8 * * 1-5",
            },
        )
        assert mcp_res["isError"] is False, mcp_res
        mcp_sched = json.loads(mcp_res["content"][0]["text"])["schedule"]
        assert mcp_sched["cron_expr"] == "0 8 * * 1-5"
        assert mcp_sched["status"] == "PENDING"
