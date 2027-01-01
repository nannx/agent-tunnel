"""Lightweight presentation hydrator: persists raw events + async Slot 0 decision chips & gate risk."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from backend.drivers.base import DriverEvent
from backend.models import AgentRecord, ApprovalGateRecord, SessionRecord
from backend.presentation.llama_slot0 import LlamaSlot0Client
from backend.store import EventStore

logger = logging.getLogger(__name__)

_FENCED_CODE_RE = re.compile(r"```.*?```|```.*$", re.DOTALL)
_URL_RE = re.compile(r"https?://\S+")
_DECISION_KW_RE = re.compile(
    r"\b(?:which|would you|should we|should i|want me to|do you want|shall i|prefer|choose|option|proceed|or)\b",
    re.IGNORECASE,
)


def looks_like_question(text: str) -> bool:
    """Detect whether an agent reply asks the user a decision/follow-up question near the end."""
    tail = text[-1400:] if len(text) > 1400 else text
    cleaned = _URL_RE.sub(" ", _FENCED_CODE_RE.sub(" ", tail)).strip()
    if "?" not in cleaned or len(cleaned) <= 25:
        return False
    return bool(_DECISION_KW_RE.search(cleaned))


class PresentationHydrator:
    """Persists raw driver events and asynchronously enriches decision chips & approval gate risk via Slot 0."""

    def __init__(self, store: EventStore, slot0: LlamaSlot0Client) -> None:
        self.store = store
        self.slot0 = slot0
        self._bg_tasks: set[asyncio.Task[None]] = set()

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def shutdown(self) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)

    async def handle_driver_event(
        self,
        session: SessionRecord,
        agent: AgentRecord,
        event: DriverEvent,
    ) -> None:
        raw_ev = await self.store.append_event(
            session.id,
            "raw_event",
            agent_id=agent.id,
            raw_payload={"kind": event.kind, **event.payload},
        )
        if event.kind == "message":
            text = str(event.payload.get("text") or "").strip()
            if text and looks_like_question(text):
                self._spawn_bg(
                    self._hydrate_decision_chips(session.id, agent.id, text, raw_ev.seq_id)
                )

    def schedule_gate_risk(self, session: SessionRecord, gate: ApprovalGateRecord) -> None:
        """Asynchronously annotate an approval gate's risk level & plain-English explanation via Slot 0."""
        self._spawn_bg(self._hydrate_gate_risk(session.id, gate))

    async def _hydrate_gate_risk(self, session_id: str, gate: ApprovalGateRecord) -> None:
        res = await self.slot0.annotate_gate(gate)
        if not res:
            return
        await self.store.update_gate_risk(gate.id, res.risk_level, res.explanation)
        updated = gate.model_copy(
            update={"risk_level": res.risk_level, "risk_note": res.explanation}
        )
        await self.store.append_event(
            session_id,
            "gate_state",
            agent_id=gate.agent_id,
            raw_payload={"gate": updated.model_dump()},
        )

    async def _hydrate_decision_chips(
        self, session_id: str, agent_id: str, text: str, source_seq: int
    ) -> None:
        res = await self.slot0.extract_decision_chips(agent_id, text)
        if not res or not res.options:
            return
        await self.store.append_event(
            session_id,
            "decision_chips",
            agent_id=agent_id,
            raw_payload={
                "agent_id": agent_id,
                "question_summary": res.question_summary,
                "chips": [o.model_dump() for o in res.options],
                "to_seq": source_seq,
            },
        )
