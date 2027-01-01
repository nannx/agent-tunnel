"""Persistent, event-driven scheduled wakeup manager for master agents."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import os
from pathlib import Path
import time
import uuid
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.models import AgentRecord, BlackboardItem, ScheduledEventRecord, SessionRecord
from backend.store import EventStore

logger = logging.getLogger(__name__)

MAX_PENDING_SCHEDULES_PER_SESSION = 25
_MASTER_ROLES = frozenset({"master", "lead", "architect", "implementer", "worker"})

_CRON_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
    "@weekdays": "0 8 * * 1-5",
}
_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


def local_tz():
    """Return DST-aware local IANA ZoneInfo when detectable, else system fixed offset."""
    candidates: list[str] = []
    env_tz = (os.environ.get("TZ") or "").strip().lstrip(":")
    if env_tz:
        candidates.append(env_tz)
    try:
        real = os.path.realpath("/etc/localtime")
        marker = "/zoneinfo/"
        if marker in real:
            candidates.append(real.split(marker, 1)[1])
    except OSError:
        pass
    try:
        etc_tz = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if etc_tz:
            candidates.append(etc_tz)
    except OSError:
        pass
    for name in candidates:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return datetime.now().astimezone().tzinfo or timezone.utc


def format_local_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(local_tz()).isoformat(timespec="seconds")


def _parse_cron_field(
    raw: str,
    min_val: int,
    max_val: int,
    *,
    names: dict[str, int] | None = None,
    allow_seven_as_zero: bool = False,
) -> tuple[frozenset[int], bool]:
    token = raw.strip().lower()
    if not token:
        raise ValueError("Empty cron field")
    is_wildcard = token == "*"
    out: set[int] = set()

    def _parse_num(s: str) -> int:
        s = s.strip().lower()
        if names and s in names:
            return names[s]
        val = int(s)
        if allow_seven_as_zero and val == 7:
            return 0
        if val < min_val or val > max_val:
            raise ValueError(f"Cron value {val} out of range [{min_val}, {max_val}]")
        return val

    for part in token.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Invalid empty list item in cron field {raw!r}")
        step = 1
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = int(step_s)
            if step < 1:
                raise ValueError(f"Cron step must be >= 1 in {raw!r}")
        else:
            base = part
        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            lo_s, hi_s = base.split("-", 1)
            start = _parse_num(lo_s)
            end = _parse_num(hi_s)
            # Handle wrap-around Sunday as 7 in e.g. 5-7 or fri-sun
            if allow_seven_as_zero and hi_s.strip().lower() in ("7", "sun") and start > 0:
                out.update(range(start, 7, step))
                if (7 - start) % step == 0:
                    out.add(0)
                continue
            if start > end:
                raise ValueError(f"Cron range start > end in {raw!r}")
        else:
            start = _parse_num(base)
            end = max_val if "/" in part else start
        for v in range(start, end + 1, step):
            out.add(0 if (allow_seven_as_zero and v == 7) else v)

    if not out:
        raise ValueError(f"Cron field {raw!r} matched no values")
    return frozenset(out), is_wildcard


def parse_cron_expr(expr: str) -> tuple[str, frozenset[int], frozenset[int], frozenset[int], bool, frozenset[int], frozenset[int], bool]:
    """Validate and parse a standard 5-field cron expression (min hr dom mon dow)."""
    cleaned = " ".join(str(expr or "").strip().split())
    if not cleaned:
        raise ValueError("`cron_expr` must not be empty")
    normalized = _CRON_ALIASES.get(cleaned.lower(), cleaned)
    parts = normalized.split(" ")
    if len(parts) != 5:
        raise ValueError(
            f"Invalid `cron_expr` ({expr!r}): expected 5 fields 'min hour dom month dow' (e.g. '0 8 * * *')"
        )
    try:
        minutes, _ = _parse_cron_field(parts[0], 0, 59)
        hours, _ = _parse_cron_field(parts[1], 0, 23)
        doms, dom_wild = _parse_cron_field(parts[2], 1, 31)
        months, _ = _parse_cron_field(parts[3], 1, 12, names=_MONTH_NAMES)
        dows, dow_wild = _parse_cron_field(parts[4], 0, 6, names=_DOW_NAMES, allow_seven_as_zero=True)
    except ValueError as exc:
        raise ValueError(f"Invalid `cron_expr` ({expr!r}): {exc}") from exc
    return normalized, minutes, hours, doms, dom_wild, months, dows, dow_wild


def next_cron_run(expr: str, after_ts: float | None = None, tz=None) -> float:
    """Compute the next local wall-clock timestamp matching a 5-field cron expression (DST-safe)."""
    _, minutes, hours, doms, dom_wild, months, dows, dow_wild = parse_cron_expr(expr)
    base_ts = time.time() if after_ts is None else float(after_ts)
    tzinfo = tz or local_tz()
    # Start at the next whole minute strictly after base_ts
    base_dt = datetime.fromtimestamp(base_ts, tz=timezone.utc).astimezone(tzinfo)
    cand = base_dt.replace(second=0, microsecond=0) + timedelta(minutes=1)
    max_year = cand.year + 4

    def _day_matches(dt: datetime) -> bool:
        # Python weekday(): Mon=0..Sun=6 -> Cron DOW: Sun=0, Mon=1..Sat=6
        cron_dow = (dt.weekday() + 1) % 7
        dom_ok = dt.day in doms
        dow_ok = cron_dow in dows
        if dom_wild and dow_wild:
            return True
        if dom_wild:
            return dow_ok
        if dow_wild:
            return dom_ok
        return dom_ok or dow_ok

    while cand.year <= max_year:
        if cand.month not in months:
            if cand.month == 12:
                cand = cand.replace(year=cand.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                cand = cand.replace(month=cand.month + 1, day=1, hour=0, minute=0)
            continue
        if not _day_matches(cand):
            cand = (cand + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cand.hour not in hours:
            next_hrs = [h for h in sorted(hours) if h > cand.hour]
            if next_hrs:
                cand = cand.replace(hour=next_hrs[0], minute=0)
            else:
                cand = (cand + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if cand.minute not in minutes:
            next_mins = [m for m in sorted(minutes) if m > cand.minute]
            if next_mins:
                cand = cand.replace(minute=next_mins[0])
            else:
                cand = (cand + timedelta(hours=1)).replace(minute=0)
            continue
        # Re-anchor to tzinfo cleanly across DST transitions
        resolved = datetime(
            cand.year, cand.month, cand.day, cand.hour, cand.minute, 0, tzinfo=tzinfo
        )
        ts = resolved.timestamp()
        if ts > base_ts:
            return ts
        cand = cand + timedelta(minutes=1)

    raise ValueError(f"No upcoming run found within 4 years for cron_expr {expr!r}")


def parse_schedule_time(
    *, delay_seconds: int | None = None, run_at: str | None = None, now: float | None = None
) -> float:
    base_now = time.time() if now is None else now
    has_delay = delay_seconds is not None
    has_run_at = run_at is not None and str(run_at).strip() != ""
    if has_delay == has_run_at:
        raise ValueError("Specify exactly one of `delay_seconds` or `run_at`")
    if has_delay:
        assert delay_seconds is not None
        sec = int(delay_seconds)
        if sec < 1 or sec > 31_536_000:
            raise ValueError("`delay_seconds` must be between 1 and 31536000 (1 year)")
        return base_now + sec
    raw = str(run_at).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError(
            f"Invalid `run_at` ISO-8601 timestamp ({run_at!r}); use e.g. '2026-12-16T09:00:00-08:00'"
        ) from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=local_tz())
    target_ts = dt.timestamp()
    if target_ts < base_now + 1.0:
        raise ValueError(
            f"`run_at` ({format_local_iso(target_ts)}) must be in the future "
            f"(current local time: {format_local_iso(base_now)})"
        )
    if target_ts > base_now + 31_536_000:
        raise ValueError("`run_at` cannot be more than 1 year in the future")
    return target_ts


def resolve_master_agent(session: SessionRecord, agents: list[AgentRecord]) -> AgentRecord | None:
    if not agents:
        return None
    if session.lead_agent_id:
        lead = next((a for a in agents if a.id == session.lead_agent_id), None)
        if lead:
            return lead
    agy_primary = next((a for a in agents if a.id == "agy" and a.role in _MASTER_ROLES), None)
    if agy_primary:
        return agy_primary
    role_primary = next((a for a in agents if a.role in _MASTER_ROLES), None)
    if role_primary:
        return role_primary
    return agents[0]


def serialize_schedule(rec: ScheduledEventRecord) -> dict[str, Any]:
    return {
        **rec.model_dump(),
        "run_at_local": format_local_iso(rec.run_at),
        "last_fired_at_local": format_local_iso(rec.last_fired_at) if rec.last_fired_at else None,
    }


WakeupDispatchCb = Callable[[SessionRecord, AgentRecord, ScheduledEventRecord, str], Awaitable[None]]


class WakeupScheduler:
    """Manages SQLite-backed scheduled wakeups and dispatches due timers via SessionHub."""

    def __init__(
        self,
        *,
        store: EventStore,
        on_dispatch: WakeupDispatchCb,
        on_schedule_fired: Callable[[SessionRecord, ScheduledEventRecord], Awaitable[None]] | None = None,
        on_before_emit: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.store = store
        self._on_dispatch = on_dispatch
        self.on_schedule_fired = on_schedule_fired
        self._on_before_emit = on_before_emit
        self._task: asyncio.Task[None] | None = None
        self._wakeup = asyncio.Event()
        self._shutting_down = False

    def start(self) -> None:
        self._shutting_down = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        self._shutting_down = True
        self._wakeup.set()
        if self._task and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def notify(self) -> None:
        """Wake the event loop immediately after schedule mutation or S3 resume."""
        self._wakeup.set()

    async def _require_master_or_user(
        self, session: SessionRecord, caller: str | None
    ) -> AgentRecord:
        agents = await self.store.list_agents(session.id)
        master = resolve_master_agent(session, agents)
        if not master:
            raise ValueError(f"Session '{session.id}' has no agents available to wake up")
        clean_caller = (caller or "").lstrip("@").strip()
        if clean_caller and clean_caller not in ("user", "master", "agent", master.id):
            known_ids = {a.id for a in agents}
            if clean_caller in known_ids:
                raise PermissionError(
                    f"Only the session master agent (@{master.id}) can register or cancel scheduled wakeups; "
                    f"return your timing suggestion to @{master.id} instead."
                )
        return master

    async def schedule_wakeup(
        self,
        session_id: str,
        *,
        prompt: str,
        caller: str | None = None,
        delay_seconds: int | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        label: str = "",
        repeat_interval_seconds: int | None = None,
        max_runs: int | None = None,
    ) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        if session.state in ("ARCHIVED", "COMPLETED"):
            raise ValueError(f"Cannot schedule wakeup on {session.state} session '{session_id}'")
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise ValueError("`prompt` must not be empty")
        master = await self._require_master_or_user(session, caller)
        pending = await self.store.list_scheduled_events(session_id, only_pending=True)
        if len(pending) >= MAX_PENDING_SCHEDULES_PER_SESSION:
            raise ValueError(
                f"Maximum {MAX_PENDING_SCHEDULES_PER_SESSION} pending scheduled wakeups per session reached"
            )
        if repeat_interval_seconds is not None and int(repeat_interval_seconds) < 1:
            raise ValueError("`repeat_interval_seconds` must be at least 1")
        if max_runs is not None and int(max_runs) < 1:
            raise ValueError("`max_runs` must be at least 1")

        now = time.time()
        clean_cron = str(cron_expr).strip() if cron_expr is not None and str(cron_expr).strip() else None
        has_delay = delay_seconds is not None
        has_run_at = run_at is not None and str(run_at).strip() != ""
        timing_count = int(clean_cron is not None) + int(has_delay) + int(has_run_at)
        if timing_count != 1:
            raise ValueError("Specify exactly one of `cron_expr`, `delay_seconds`, or `run_at`")

        normalized_cron: str | None = None
        if clean_cron is not None:
            if repeat_interval_seconds is not None:
                raise ValueError("`repeat_interval_seconds` cannot be combined with `cron_expr`")
            normalized_cron = parse_cron_expr(clean_cron)[0]
            target_ts = next_cron_run(normalized_cron, now)
        else:
            target_ts = parse_schedule_time(delay_seconds=delay_seconds, run_at=run_at, now=now)

        rec = ScheduledEventRecord(
            id=f"sched_{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            target_agent_id=master.id,
            created_by=(caller or master.id).lstrip("@").strip() or master.id,
            label=str(label or "").strip()[:120],
            prompt=clean_prompt[:8000],
            run_at=target_ts,
            cron_expr=normalized_cron,
            repeat_interval_sec=int(repeat_interval_seconds) if repeat_interval_seconds is not None else None,
            max_runs=int(max_runs) if max_runs is not None else None,
            created_at=now,
            updated_at=now,
        )
        await self.store.create_scheduled_event(rec)
        summary_label = f" ({rec.label})" if rec.label else ""
        if rec.cron_expr:
            repeat_note = f", cron `{rec.cron_expr}`"
        elif rec.repeat_interval_sec:
            repeat_note = f", repeats every {rec.repeat_interval_sec}s"
        else:
            repeat_note = ""
        item = await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender=rec.created_by,
                item_type="decision",
                summary=(
                    f"⏰ Scheduled wakeup `{rec.id}`{summary_label} for @{master.id} at "
                    f"{format_local_iso(rec.run_at)}{repeat_note}: {rec.prompt[:200]}"
                ),
            )
        )
        await self.store.append_event(
            session_id, "board_event", agent_id=rec.created_by, raw_payload=item.model_dump()
        )
        await self.store.append_event(
            session_id,
            "session_state",
            agent_id=master.id,
            raw_payload={"event": "schedule_created", "schedule": rec.model_dump()},
        )
        self.notify()
        return {
            "ok": True,
            "now_local": format_local_iso(now),
            "timezone": str(local_tz()),
            "schedule": serialize_schedule(rec),
        }

    async def list_schedules(
        self, session_id: str, *, include_inactive: bool = False
    ) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        items = await self.store.list_scheduled_events(
            session_id, only_pending=not include_inactive
        )
        now = time.time()
        return {
            "session_id": session_id,
            "now": now,
            "now_local": format_local_iso(now),
            "timezone": str(local_tz()),
            "schedules": [serialize_schedule(s) for s in items],
        }

    async def cancel_schedule(
        self, session_id: str, schedule_id: str, *, caller: str | None = None
    ) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        await self._require_master_or_user(session, caller)
        cancelled = await self.store.cancel_scheduled_event(schedule_id, session_id=session_id)
        if not cancelled:
            raise KeyError(f"Pending schedule '{schedule_id}' not found in session '{session_id}'")
        item = await self.store.add_blackboard_item(
            BlackboardItem(
                session_id=session_id,
                sender=(caller or "user").lstrip("@").strip() or "user",
                item_type="decision",
                summary=f"Cancelled scheduled wakeup `{schedule_id}`" + (f" ({cancelled.label})" if cancelled.label else ""),
            )
        )
        await self.store.append_event(
            session_id, "board_event", agent_id=item.sender, raw_payload=item.model_dump()
        )
        await self.store.append_event(
            session_id,
            "session_state",
            agent_id=cancelled.target_agent_id,
            raw_payload={"event": "schedule_cancelled", "schedule": cancelled.model_dump()},
        )
        self.notify()
        return {"ok": True, "schedule": serialize_schedule(cancelled)}

    async def run_schedule_now(self, session_id: str, schedule_id: str) -> dict[str, Any]:
        session = await self.store.get_session(session_id)
        if not session:
            raise KeyError(f"Session not found: {session_id}")
        claimed = await self.store.claim_scheduled_event_now(schedule_id, session_id)
        if not claimed:
            raise KeyError(f"Pending schedule '{schedule_id}' not found in session '{session_id}'")
        updated, scheduled_for = claimed
        await self._dispatch(updated, scheduled_for, manual=True)
        self.notify()
        return {"ok": True, "schedule": serialize_schedule(updated)}

    async def _loop(self) -> None:
        """Event-driven persistent wakeup loop (sub-second fire precision, zero idle busy-polling)."""
        try:
            while not self._shutting_down:
                self._wakeup.clear()
                try:
                    await self._fire_due()
                    next_run_at = await self.store.get_next_schedule_run_at()
                except Exception:
                    logger.exception("Scheduled wakeup poll error")
                    next_run_at = None
                timeout = 30.0 if next_run_at is None else max(0.05, min(30.0, next_run_at - time.time()))
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            return

    async def _fire_due(self) -> None:
        due = await self.store.claim_due_scheduled_events()
        for updated, scheduled_for in due:
            try:
                await self._dispatch(updated, scheduled_for, manual=False)
            except Exception as exc:
                logger.exception("Failed dispatching scheduled wakeup %s", updated.id)
                await self.store.mark_schedule_error(
                    updated.id, str(exc), terminal=(updated.status != "PENDING")
                )

    async def _dispatch(
        self, schedule: ScheduledEventRecord, scheduled_for: float, *, manual: bool
    ) -> None:
        session = await self.store.get_session(schedule.session_id)
        if not session or session.state in ("ARCHIVED", "COMPLETED"):
            await self.store.cancel_scheduled_event(schedule.id, session_id=schedule.session_id)
            return
        agents = await self.store.list_agents(session.id)
        target = next((a for a in agents if a.id == schedule.target_agent_id), None)
        if not target:
            target = resolve_master_agent(session, agents)
        if not target:
            await self.store.mark_schedule_error(schedule.id, "No master agent found in session", terminal=True)
            return

        now = time.time()
        overdue_sec = int(max(0, now - scheduled_for))
        title = schedule.label or schedule.id
        if manual:
            timing = "triggered early by user"
        elif overdue_sec >= 60:
            timing = f"scheduled for {format_local_iso(scheduled_for)}, overdue by {overdue_sec}s"
        else:
            timing = f"scheduled for {format_local_iso(scheduled_for)}"
        run_note = ""
        if schedule.cron_expr or schedule.repeat_interval_sec:
            cap = f"/{schedule.max_runs}" if schedule.max_runs else ""
            next_info = (
                f", next at {format_local_iso(schedule.run_at)}" if schedule.status == "PENDING" else ", final run"
            )
            run_note = f" · run {schedule.run_count}{cap}{next_info}"
        wakeup_prompt = f"[Scheduled wakeup fired — {title} · {timing}{run_note}]\n\n{schedule.prompt}"

        if self._on_before_emit is not None:
            try:
                await self._on_before_emit(session.id)
            except Exception:
                logger.exception("on_before_emit hook failed for %s", session.id)

        await self.store.append_event(
            session.id,
            "chat_entry",
            agent_id="scheduler",
            raw_payload={
                "entry_type": "user_prompt",
                "is_initial": False,
                "is_scheduled": True,
                "schedule_id": schedule.id,
                "schedule_label": schedule.label,
                "target": f"@{target.id}",
                "text": schedule.prompt,
                "hard_interrupt": False,
            },
        )
        await self.store.append_event(
            session.id,
            "session_state",
            agent_id=target.id,
            raw_payload={"event": "schedule_fired", "schedule": schedule.model_dump()},
        )

        await self._on_dispatch(session, target, schedule, wakeup_prompt)

        if self.on_schedule_fired is not None:
            try:
                await self.on_schedule_fired(session, schedule)
            except Exception:
                logger.exception("on_schedule_fired hook failed for %s", schedule.id)
