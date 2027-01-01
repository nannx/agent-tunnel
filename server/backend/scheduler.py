"""Persistent, event-driven scheduled wakeup manager for master agents."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import time
import uuid
from typing import Any, Awaitable, Callable

from backend.models import AgentRecord, BlackboardItem, ScheduledEventRecord, SessionRecord
from backend.store import EventStore

logger = logging.getLogger(__name__)

MAX_PENDING_SCHEDULES_PER_SESSION = 25
_MASTER_ROLES = frozenset({"master", "lead", "architect", "implementer", "worker"})


def local_tz():
    return datetime.now().astimezone().tzinfo or timezone.utc


def format_local_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(local_tz()).isoformat(timespec="seconds")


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
        target_ts = parse_schedule_time(delay_seconds=delay_seconds, run_at=run_at, now=now)
        rec = ScheduledEventRecord(
            id=f"sched_{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            target_agent_id=master.id,
            created_by=(caller or master.id).lstrip("@").strip() or master.id,
            label=str(label or "").strip()[:120],
            prompt=clean_prompt[:8000],
            run_at=target_ts,
            repeat_interval_sec=int(repeat_interval_seconds) if repeat_interval_seconds is not None else None,
            max_runs=int(max_runs) if max_runs is not None else None,
            created_at=now,
            updated_at=now,
        )
        await self.store.create_scheduled_event(rec)
        summary_label = f" ({rec.label})" if rec.label else ""
        repeat_note = f", repeats every {rec.repeat_interval_sec}s" if rec.repeat_interval_sec else ""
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
        if schedule.repeat_interval_sec:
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
