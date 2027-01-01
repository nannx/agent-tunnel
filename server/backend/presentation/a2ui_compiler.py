"""Two-speed strict Google A2UI (v0.9/v1.0) compiler: 0ms deterministic surfaceUpdate -> async Slot 0 dataModelUpdate."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any

from backend.drivers.base import DriverEvent
from backend.models import (
    A2uiEnvelope,
    AgentRecord,
    ApprovalGateRecord,
    BlackboardItem,
    SessionRecord,
)
from backend.presentation.llama_slot0 import LlamaSlot0Client
from backend.store import EventStore
from backend.worktrees import DiffFileInfo

logger = logging.getLogger(__name__)

_H2_SPLIT_RE = re.compile(r"(?m)^##\s+(.+)$")


def surface_id_for(session_id: str) -> str:
    return f"surface_{session_id}"


def parse_wide_markdown_table(text: str) -> tuple[list[str], list[dict[str, str]]] | None:
    """Detect a Markdown table with >3 columns for stacked mobile DataCardStack rendering."""
    lines = [l.strip() for l in text.splitlines() if l.strip().startswith("|") and l.strip().endswith("|")]
    if len(lines) < 3:
        return None
    sep_idx = next(
        (i for i, l in enumerate(lines) if re.fullmatch(r"[\|\s:\-]+", l)),
        None,
    )
    if sep_idx is None or sep_idx == 0 or sep_idx + 1 >= len(lines):
        return None
    headers = [c.strip() for c in lines[sep_idx - 1].strip("|").split("|")]
    if len(headers) <= 3:
        return None
    rows: list[dict[str, str]] = []
    for row_line in lines[sep_idx + 1 :]:
        cells = [c.strip() for c in row_line.strip("|").split("|")]
        if len(cells) == len(headers):
            rows.append(dict(zip(headers, cells)))
    return (headers, rows) if rows else None


def split_h2_sections(markdown_text: str) -> list[dict[str, str]]:
    """Deterministically split a long Markdown document into collapsible H2 sections."""
    matches = list(_H2_SPLIT_RE.finditer(markdown_text))
    if not matches:
        return [{"title": "Full Response", "body": markdown_text.strip()}]
    sections: list[dict[str, str]] = []
    preamble = markdown_text[: matches[0].start()].strip()
    if preamble:
        sections.append({"title": "Overview", "body": preamble})
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(markdown_text)
        sections.append({"title": m.group(1).strip(), "body": markdown_text[start:end].strip()})
    return sections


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


class A2UIPresentationCompiler:
    """Emits strict A2UI v0.9/v1.0 adjacency-list envelopes with 0ms Pass 1 & async Slot 0 Pass 2."""

    def __init__(self, store: EventStore, slot0: LlamaSlot0Client) -> None:
        self.store = store
        self.slot0 = slot0
        self._bg_tasks: set[asyncio.Task[None]] = set()

    @property
    def _legacy_a2ui_hydrators_enabled(self) -> bool:
        return bool(getattr(self.slot0.settings, "llama_slot0_legacy_a2ui_hydrators", False))

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def shutdown(self) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)

    # -----------------------------------------------------------------------
    # Surface Initialization & Session Roll-Up
    # -----------------------------------------------------------------------

    async def emit_session_created(
        self, session: SessionRecord, agents: list[AgentRecord]
    ) -> None:
        sid = surface_id_for(session.id)
        create_msg = A2uiEnvelope(
            createSurface={
                "surfaceId": sid,
                "catalogId": "agent-tunnel/basic/v1",
                "rootId": "root_feed",
            }
        ).to_wire()

        components = [
            {
                "id": "root_feed",
                "component": {
                    "Column": {
                        "children": {"explicitList": ["rollup_card", "ticker_row", "feed_cards"]},
                    }
                },
            },
            {
                "id": "rollup_card",
                "component": {
                    "RollupCard": {
                        "headline": {"path": "/rollup/headline"},
                        "bullets": {"path": "/rollup/bullets"},
                        "blockers": {"path": "/rollup/blockers"},
                        "branch": {"path": "/session/branch"},
                        "hydrated": {"path": "/rollup/hydrated"},
                    }
                },
            },
            {
                "id": "ticker_row",
                "component": {
                    "AgentTickerBar": {
                        "agents": {"path": "/agents"},
                    }
                },
            },
            {
                "id": "feed_cards",
                "component": {
                    "Column": {
                        "children": {"explicitList": []},
                    }
                },
            },
        ]
        update_comp = A2uiEnvelope(
            updateComponents={"surfaceId": sid, "components": components}
        ).to_wire()
        init_data = A2uiEnvelope(
            updateDataModel={
                "surfaceId": sid,
                "path": "/",
                "value": {
                    "session": {
                        "id": session.id,
                        "title": session.title,
                        "mode": session.mode,
                        "branch": session.session_branch or "scratch",
                    },
                    "rollup": {
                        "headline": f"Session started: {session.title}",
                        "bullets": [f"Spawned {len(agents)} agent(s): " + ", ".join(f"@{a.id} ({a.provider})" for a in agents)],
                        "blockers": [],
                        "hydrated": False,
                    },
                    "agents": {
                        a.id: {
                            "id": a.id,
                            "provider": a.provider,
                            "role": a.role,
                            "state": a.state,
                            "activity": a.current_activity or "Ready",
                            "toolCount": a.tool_count,
                        }
                        for a in agents
                    },
                    "cards": {},
                },
            }
        ).to_wire()

        await self.store.append_event(
            session.id,
            "a2ui_update",
            a2ui_messages=[create_msg, update_comp, init_data],
            raw_payload={"event": "session_created", "session": session.model_dump()},
        )

    # -----------------------------------------------------------------------
    # Driver Event Routing (Pass 1 @ 0ms + Async Slot 0 @ ~120ms)
    # -----------------------------------------------------------------------

    async def handle_driver_event(
        self,
        session: SessionRecord,
        agent: AgentRecord,
        event: DriverEvent,
        diffs: list[DiffFileInfo] | None = None,
    ) -> None:
        sid = surface_id_for(session.id)

        # Persist raw lossless event first for Raw Ground Truth Drawer
        raw_ev = await self.store.append_event(
            session.id,
            "raw_event",
            agent_id=agent.id,
            raw_payload={"kind": event.kind, **event.payload},
        )

        # Live Agent Ticker patch (zero noise: patches single data-bound ticker node in place)
        if event.kind in ("state_change", "tool_use", "tool_result"):
            msg = A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/agents/{agent.id}",
                    "value": {
                        "id": agent.id,
                        "provider": agent.provider,
                        "role": agent.role,
                        "state": agent.state,
                        "activity": agent.current_activity or event.kind,
                        "toolCount": agent.tool_count,
                    },
                }
            ).to_wire()
            await self.store.append_event(
                session.id, "a2ui_update", agent_id=agent.id, a2ui_messages=[msg]
            )
            return

        if event.kind == "message":
            text = str(event.payload.get("text") or "").strip()
            if not text:
                return
            await self._compile_message_card(session, agent, text, raw_ev.seq_id)
            return

        if event.kind == "turn_complete":
            # Update ticker to IDLE
            ticker_msg = A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/agents/{agent.id}/state",
                    "value": "IDLE",
                }
            ).to_wire()
            await self.store.append_event(
                session.id, "a2ui_update", agent_id=agent.id, a2ui_messages=[ticker_msg]
            )
            if diffs:
                await self._compile_diff_card(session, agent, diffs, raw_ev.seq_id)
            if self._legacy_a2ui_hydrators_enabled:
                self._spawn_bg(self._hydrate_session_rollup(session))
            return

        if event.kind == "error":
            card_id = f"err_{uuid.uuid4().hex[:8]}"
            err_text = str(event.payload.get("error") or "Unknown agent error")
            await self._append_card_to_feed(
                session.id,
                agent.id,
                card_id,
                {
                    "id": card_id,
                    "component": {
                        "MarkdownCard": {
                            "agentId": {"path": f"/cards/{card_id}/agentId"},
                            "provider": {"path": f"/cards/{card_id}/provider"},
                            "emphasis": "error",
                            "title": {"path": f"/cards/{card_id}/title"},
                            "body": {"path": f"/cards/{card_id}/body"},
                            "rawRange": {"path": f"/cards/{card_id}/rawRange"},
                        }
                    },
                },
                {
                    "agentId": agent.id,
                    "provider": agent.provider,
                    "title": f"Error from @{agent.id}",
                    "body": f"```\n{err_text[:2000]}\n```",
                    "rawRange": {"from_seq": max(1, raw_ev.seq_id - 10), "to_seq": raw_ev.seq_id},
                },
            )

    async def emit_approval_gate(
        self, session: SessionRecord, gate: ApprovalGateRecord
    ) -> None:
        """Pass 1 (0ms): Exact deterministic command/path card. Pass 2 (~120ms): Slot 0 risk note."""
        card_id = f"gatecard_{gate.id}"
        cmd = gate.target.get("command")
        paths = gate.target.get("paths") or []
        summary_target = cmd or ", ".join(paths) or str(gate.target)

        comp = {
            "id": card_id,
            "component": {
                "ApprovalGateCard": {
                    "gateId": gate.id,
                    "agentId": gate.agent_id,
                    "kind": gate.kind,
                    "command": {"path": f"/cards/{card_id}/command"},
                    "cwd": {"path": f"/cards/{card_id}/cwd"},
                    "riskLevel": {"path": f"/cards/{card_id}/riskLevel"},
                    "riskNote": {"path": f"/cards/{card_id}/riskNote"},
                    "status": {"path": f"/cards/{card_id}/status"},
                }
            },
        }
        data = {
            "gateId": gate.id,
            "agentId": gate.agent_id,
            "command": summary_target,
            "cwd": gate.target.get("cwd") or session.worktree_path,
            "riskLevel": gate.risk_level,
            "riskNote": gate.target.get("policy_reason") or f"Evaluating impact with local {self.slot0.settings.local_agent_label}...",
            "status": gate.status,
        }
        await self._append_card_to_feed(session.id, gate.agent_id, card_id, comp, data)
        self._spawn_bg(self._hydrate_gate_risk(session.id, card_id, gate))

    async def emit_gate_resolved(self, gate: ApprovalGateRecord) -> None:
        sid = surface_id_for(gate.session_id)
        card_id = f"gatecard_{gate.id}"
        msg = A2uiEnvelope(
            updateDataModel={
                "surfaceId": sid,
                "path": f"/cards/{card_id}/status",
                "value": gate.status,
            }
        ).to_wire()
        await self.store.append_event(
            gate.session_id, "a2ui_update", agent_id=gate.agent_id, a2ui_messages=[msg]
        )

    async def emit_board_item(self, session_id: str, item: BlackboardItem) -> None:
        card_id = f"board_{item.id or uuid.uuid4().hex[:6]}"
        comp = {
            "id": card_id,
            "component": {
                "BlackboardCard": {
                    "sender": {"path": f"/cards/{card_id}/sender"},
                    "itemType": {"path": f"/cards/{card_id}/itemType"},
                    "summary": {"path": f"/cards/{card_id}/summary"},
                    "artifactPath": {"path": f"/cards/{card_id}/artifactPath"},
                }
            },
        }
        await self._append_card_to_feed(
            session_id,
            item.sender,
            card_id,
            comp,
            {
                "sender": item.sender,
                "itemType": item.item_type,
                "summary": item.summary,
                "artifactPath": item.artifact_path,
            },
        )

    async def emit_live_preview(self, session: SessionRecord, port: int) -> None:
        card_id = f"preview_{port}"
        comp = {
            "id": card_id,
            "component": {
                "LivePreviewCard": {
                    "port": {"path": f"/cards/{card_id}/port"},
                    "previewUrl": {"path": f"/cards/{card_id}/previewUrl"},
                }
            },
        }
        await self._append_card_to_feed(
            session.id,
            None,
            card_id,
            comp,
            {"port": port, "previewUrl": f"/preview/{session.id}/"},
        )

    # -----------------------------------------------------------------------
    # Specialized Card Compilers & Async Slot 0 Hydrators
    # -----------------------------------------------------------------------

    async def _compile_message_card(
        self, session: SessionRecord, agent: AgentRecord, text: str, seq_id: int
    ) -> None:
        card_id = f"msg_{uuid.uuid4().hex[:8]}"
        word_count = len(text.split())
        raw_range = {"from_seq": max(1, seq_id - 5), "to_seq": seq_id}

        # 1. Wide Markdown Table (>3 columns) -> stacked DataCardStack
        table = parse_wide_markdown_table(text)
        if table:
            headers, rows = table
            await self._append_card_to_feed(
                session.id,
                agent.id,
                card_id,
                {
                    "id": card_id,
                    "component": {
                        "DataCardStack": {
                            "agentId": {"path": f"/cards/{card_id}/agentId"},
                            "headers": {"path": f"/cards/{card_id}/headers"},
                            "rows": {"path": f"/cards/{card_id}/rows"},
                            "rawRange": {"path": f"/cards/{card_id}/rawRange"},
                        }
                    },
                },
                {
                    "agentId": agent.id,
                    "headers": headers,
                    "rows": rows,
                    "semantic": {"chips": [], "questionSummary": None, "hydrated": False},
                    "rawRange": raw_range,
                },
            )
            if looks_like_question(text):
                self._spawn_bg(self._hydrate_decision_chips(session.id, card_id, agent.id, text))
            return

        # 2. Long Plan / Design Doc (>150 words) -> TL;DR + Collapsible H2 Accordions
        if word_count > 150:
            sections = split_h2_sections(text)
            await self._append_card_to_feed(
                session.id,
                agent.id,
                card_id,
                {
                    "id": card_id,
                    "component": {
                        "LongDocAccordionCard": {
                            "agentId": {"path": f"/cards/{card_id}/agentId"},
                            "provider": {"path": f"/cards/{card_id}/provider"},
                            "tldr": {"path": f"/cards/{card_id}/semantic/tldr"},
                            "openQuestions": {"path": f"/cards/{card_id}/semantic/openQuestions"},
                            "svgWidget": {"path": f"/cards/{card_id}/semantic/svgWidget"},
                            "chips": {"path": f"/cards/{card_id}/semantic/chips"},
                            "questionSummary": {"path": f"/cards/{card_id}/semantic/questionSummary"},
                            "sections": {"path": f"/cards/{card_id}/sections"},
                            "rawRange": {"path": f"/cards/{card_id}/rawRange"},
                        }
                    },
                },
                {
                    "agentId": agent.id,
                    "provider": agent.provider,
                    "sections": sections,
                    "semantic": {
                        "tldr": [],
                        "openQuestions": [],
                        "svgWidget": None,
                        "chips": [],
                        "questionSummary": None,
                        "hydrated": False,
                    },
                    "rawRange": raw_range,
                },
            )
            if self._legacy_a2ui_hydrators_enabled:
                self._spawn_bg(self._hydrate_long_doc(session.id, card_id, agent.id, text))
            if looks_like_question(text):
                self._spawn_bg(self._hydrate_decision_chips(session.id, card_id, agent.id, text))
            return

        # 3. Short / Standard Message (<150 words) — 0ms native GFM bubble (+ optional chips if question)
        await self._append_card_to_feed(
            session.id,
            agent.id,
            card_id,
            {
                "id": card_id,
                "component": {
                    "MarkdownCard": {
                        "agentId": {"path": f"/cards/{card_id}/agentId"},
                        "provider": {"path": f"/cards/{card_id}/provider"},
                        "body": {"path": f"/cards/{card_id}/body"},
                        "chips": {"path": f"/cards/{card_id}/semantic/chips"},
                        "questionSummary": {"path": f"/cards/{card_id}/semantic/questionSummary"},
                        "rawRange": {"path": f"/cards/{card_id}/rawRange"},
                    }
                },
            },
            {
                "agentId": agent.id,
                "provider": agent.provider,
                "body": text,
                "semantic": {"chips": [], "questionSummary": None, "hydrated": False},
                "rawRange": raw_range,
            },
        )
        if looks_like_question(text):
            self._spawn_bg(self._hydrate_decision_chips(session.id, card_id, agent.id, text))

    async def _compile_diff_card(
        self,
        session: SessionRecord,
        agent: AgentRecord,
        diffs: list[DiffFileInfo],
        seq_id: int,
    ) -> None:
        card_id = f"diff_{uuid.uuid4().hex[:8]}"
        files_payload = [
            {
                "path": d.path,
                "status": d.status,
                "insertions": d.insertions,
                "deletions": d.deletions,
                "hunk": d.hunk,
                "isBoilerplate": d.is_boilerplate,
                "intent": None,
            }
            for d in diffs
        ]
        total_ins = sum(d.insertions for d in diffs)
        total_del = sum(d.deletions for d in diffs)

        await self._append_card_to_feed(
            session.id,
            agent.id,
            card_id,
            {
                "id": card_id,
                "component": {
                    "SemanticDiffAccordion": {
                        "agentId": {"path": f"/cards/{card_id}/agentId"},
                        "summary": {"path": f"/cards/{card_id}/semantic/summary"},
                        "stats": {"path": f"/cards/{card_id}/stats"},
                        "files": {"path": f"/cards/{card_id}/files"},
                        "canMergeSlice": {"path": f"/cards/{card_id}/canMergeSlice"},
                        "rawRange": {"path": f"/cards/{card_id}/rawRange"},
                    }
                },
            },
            {
                "agentId": agent.id,
                "stats": {"files": len(diffs), "insertions": total_ins, "deletions": total_del},
                "files": files_payload,
                "canMergeSlice": agent.worktree_mode == "child_slice",
                "semantic": {"summary": f"{len(diffs)} file(s) changed (+{total_ins}/-{total_del})"},
                "rawRange": {"from_seq": max(1, seq_id - 20), "to_seq": seq_id},
            },
        )
        if self._legacy_a2ui_hydrators_enabled:
            self._spawn_bg(self._hydrate_diff_intents(session, card_id, diffs))

    async def _append_card_to_feed(
        self,
        session_id: str,
        agent_id: str | None,
        card_id: str,
        component_node: dict[str, Any],
        card_data: dict[str, Any],
    ) -> None:
        sid = surface_id_for(session_id)
        # Emit flat adjacency-list component + append hint + data model update
        update_comp = A2uiEnvelope(
            updateComponents={
                "surfaceId": sid,
                "appendTo": "feed_cards",
                "components": [component_node],
            }
        ).to_wire()
        update_data = A2uiEnvelope(
            updateDataModel={
                "surfaceId": sid,
                "path": f"/cards/{card_id}",
                "value": card_data,
            }
        ).to_wire()
        await self.store.append_event(
            session_id,
            "a2ui_update",
            agent_id=agent_id,
            a2ui_messages=[update_comp, update_data],
        )

    # -----------------------------------------------------------------------
    # Async Pass 2 Hydrators (llama-server Slot 0)
    # -----------------------------------------------------------------------

    async def _hydrate_gate_risk(
        self, session_id: str, card_id: str, gate: ApprovalGateRecord
    ) -> None:
        res = await self.slot0.annotate_gate(gate)
        if not res:
            return
        await self.store.update_gate_risk(gate.id, res.risk_level, res.explanation)
        sid = surface_id_for(session_id)
        msgs = [
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/riskLevel",
                    "value": res.risk_level,
                }
            ).to_wire(),
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/riskNote",
                    "value": res.explanation,
                }
            ).to_wire(),
        ]
        await self.store.append_event(
            session_id, "a2ui_update", agent_id=gate.agent_id, a2ui_messages=msgs
        )

    async def _hydrate_decision_chips(
        self, session_id: str, card_id: str, agent_id: str, text: str
    ) -> None:
        res = await self.slot0.extract_decision_chips(agent_id, text)
        if not res:
            return
        sid = surface_id_for(session_id)
        msgs = [
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/questionSummary",
                    "value": res.question_summary,
                }
            ).to_wire(),
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/chips",
                    "value": [o.model_dump() for o in res.options],
                }
            ).to_wire(),
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/hydrated",
                    "value": True,
                }
            ).to_wire(),
        ]
        await self.store.append_event(
            session_id, "a2ui_update", agent_id=agent_id, a2ui_messages=msgs
        )

    async def _hydrate_long_doc(
        self, session_id: str, card_id: str, agent_id: str, text: str
    ) -> None:
        res = await self.slot0.distill_long_doc(agent_id, text)
        if not res:
            return
        sid = surface_id_for(session_id)
        msgs = [
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/tldr",
                    "value": res.tldr_bullets,
                }
            ).to_wire(),
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/openQuestions",
                    "value": res.open_questions,
                }
            ).to_wire(),
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/svgWidget",
                    "value": res.optional_svg_widget,
                }
            ).to_wire(),
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/hydrated",
                    "value": True,
                }
            ).to_wire(),
        ]
        await self.store.append_event(
            session_id, "a2ui_update", agent_id=agent_id, a2ui_messages=msgs
        )

    async def _hydrate_diff_intents(
        self, session: SessionRecord, card_id: str, diffs: list[DiffFileInfo]
    ) -> None:
        brief = [
            {
                "path": d.path,
                "ins": d.insertions,
                "del": d.deletions,
                "preview": d.hunk[:600],
            }
            for d in diffs[:15]
        ]
        res = await self.slot0.annotate_diffs(session.title, brief)
        if not res:
            return
        intent_map = {f.path: (f.importance_rank, f.intent) for f in res.files}
        enriched = [
            {
                "path": d.path,
                "status": d.status,
                "insertions": d.insertions,
                "deletions": d.deletions,
                "hunk": d.hunk,
                "isBoilerplate": d.is_boilerplate,
                "intent": intent_map[d.path][1] if d.path in intent_map else None,
                "_rank": intent_map[d.path][0] if d.path in intent_map else 99,
            }
            for d in diffs
        ]
        enriched.sort(key=lambda x: (x["isBoilerplate"], x["_rank"]))
        for item in enriched:
            item.pop("_rank", None)

        sid = surface_id_for(session.id)
        msgs = [
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/semantic/summary",
                    "value": res.summary,
                }
            ).to_wire(),
            A2uiEnvelope(
                updateDataModel={
                    "surfaceId": sid,
                    "path": f"/cards/{card_id}/files",
                    "value": enriched,
                }
            ).to_wire(),
        ]
        await self.store.append_event(session.id, "a2ui_update", a2ui_messages=msgs)

    async def _hydrate_session_rollup(self, session: SessionRecord) -> None:
        agents = await self.store.list_agents(session.id)
        board = await self.store.list_blackboard_items(session.id, limit=12)
        res = await self.slot0.synthesize_session_rollup(
            session.title,
            [
                {
                    "id": a.id,
                    "provider": a.provider,
                    "state": a.state,
                    "activity": a.current_activity,
                    "tools": a.tool_count,
                }
                for a in agents
            ],
            [f"[{b.sender}] {b.summary}" for b in board],
        )
        if not res:
            return
        sid = surface_id_for(session.id)
        msg = A2uiEnvelope(
            updateDataModel={
                "surfaceId": sid,
                "path": "/rollup",
                "value": {
                    "headline": res.headline,
                    "bullets": res.bullets,
                    "blockers": res.blockers,
                    "hydrated": True,
                },
            }
        ).to_wire()
        await self.store.append_event(session.id, "a2ui_update", a2ui_messages=[msg])
