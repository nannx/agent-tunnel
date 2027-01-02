"""Git-versioned per-session Visualize HTML folder (.state/visualizations/<session_id>/) & hybrid maintainer.

Each session owns an isolated Git repository containing `index.html` plus any supporting assets
(`.css`, `.js`, `.svg`, `.json`, `.csv`, etc.). Revisions are real Git commits (`v1`, `v2`, `v3`...)
authored either directly by working agents (`board_update_visualize` MCP) or iteratively evolved by
local Qwen 4 Slot 0 (`tools=[]`), with zero pollution of the user's code repositories or PRs.
"""

from __future__ import annotations

import asyncio
import html as html_lib
import logging
import mimetypes
import re
import shutil
from pathlib import Path
from typing import Any

from backend.config import Settings, is_slot0_author
from backend.models import AgentRecord, SessionRecord, VisualizationRecord
from backend.presentation.llama_slot0 import LlamaSlot0Client
from backend.store import EventStore

logger = logging.getLogger(__name__)

VISUALIZE_CSP = (
    "default-src 'self' 'unsafe-inline' data: blob:; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "frame-ancestors 'self'"
)

BRIDGE_JS = r"""
(function () {
  if (window.__agentTunnelBridgeInstalled) return;
  window.__agentTunnelBridgeInstalled = true;

  function applyTheme(theme) {
    if (theme !== 'light' && theme !== 'dark') return;
    document.documentElement.setAttribute('data-theme', theme);
    var fallbackId = 'agent-tunnel-light-fallback';
    var existing = document.getElementById(fallbackId);
    if (theme === 'dark') {
      if (existing) existing.remove();
      return;
    }
    // Check if document natively defines a [data-theme="light"] stylesheet rule
    var hasNativeLight = false;
    try {
      for (var i = 0; i < document.styleSheets.length; i++) {
        var rules = document.styleSheets[i].cssRules || [];
        for (var j = 0; j < rules.length; j++) {
          if (rules[j].selectorText && rules[j].selectorText.indexOf('data-theme="light"') !== -1) {
            hasNativeLight = true;
            break;
          }
        }
        if (hasNativeLight) break;
      }
    } catch (_) {}
    if (!hasNativeLight && !existing) {
      var st = document.createElement('style');
      st.id = fallbackId;
      st.textContent =
        'html[data-theme="light"] { filter: invert(0.92) hue-rotate(180deg); background: #f8fafc !important; }\n' +
        'html[data-theme="light"] img, html[data-theme="light"] video, html[data-theme="light"] canvas { filter: invert(1) hue-rotate(180deg); }\n';
      (document.head || document.documentElement).appendChild(st);
    }
  }

  try {
    var params = new URLSearchParams(window.location.search);
    var initTheme = params.get('theme');
    if (initTheme) applyTheme(initTheme);
  } catch (_) {}

  window.agentTunnel = {
    sendToChat: function (prompt, target) {
      if (!prompt || !String(prompt).trim()) return;
      try {
        window.parent.postMessage(
          {
            type: 'agent-tunnel:chat-prompt',
            prompt: String(prompt).trim(),
            target: target ? String(target).trim() : null,
          },
          window.location.origin
        );
      } catch (_) {}
    },
    setTheme: applyTheme,
  };

  window.addEventListener('message', function (ev) {
    if (ev.origin !== window.location.origin) return;
    var data = ev.data;
    if (!data || typeof data !== 'object') return;
    if (data.type === 'agent-tunnel:set-theme') {
      applyTheme(data.theme);
    }
  });

  document.addEventListener('click', function (ev) {
    var el = ev.target && ev.target.closest ? ev.target.closest('[data-chat-prompt]') : null;
    if (!el) return;
    ev.preventDefault();
    var prompt = el.getAttribute('data-chat-prompt');
    var target = el.getAttribute('data-chat-target');
    if (prompt) {
      window.agentTunnel.sendToChat(prompt, target);
    }
  });
})();
""".strip() + "\n"

THEME_CSS = r"""
:root, :root[data-theme="dark"] {
  color-scheme: dark;
  --bg: #0b1120;
  --surface: #111a2e;
  --surface-2: #0f172a;
  --border: #1e293b;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --accent: #6366f1;
  --accent-soft: rgba(99, 102, 241, 0.16);
  --ok: #34d399;
  --ok-soft: rgba(16, 185, 129, 0.15);
  --warn: #fbbf24;
  --warn-soft: rgba(245, 158, 11, 0.15);
  --danger: #fb7185;
  --danger-soft: rgba(251, 113, 133, 0.15);
  --code-bg: #020617;
}
:root[data-theme="light"] {
  color-scheme: light;
  --bg: #f8fafc;
  --surface: #ffffff;
  --surface-2: #f1f5f9;
  --border: #e2e8f0;
  --text: #0f172a;
  --muted: #475569;
  --accent: #4f46e5;
  --accent-soft: rgba(79, 70, 229, 0.10);
  --ok: #059669;
  --ok-soft: rgba(5, 150, 105, 0.10);
  --warn: #d97706;
  --warn-soft: rgba(217, 119, 6, 0.12);
  --danger: #e11d48;
  --danger-soft: rgba(225, 29, 72, 0.10);
  --code-bg: #f1f5f9;
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
  line-height: 1.55;
  -webkit-font-smoothing: antialiased;
}
.viz-doc {
  max-width: 960px;
  margin: 0 auto;
  padding: 20px 18px 48px;
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.viz-doc > *, .split > *, .card, .hero, .kpi, .callout { min-width: 0; }
.hero {
  background: linear-gradient(135deg, var(--surface) 0%, var(--surface-2) 100%);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 18px 20px;
}
.hero h1 {
  margin: 6px 0 8px;
  font-size: 1.3rem;
  line-height: 1.3;
  letter-spacing: -0.01em;
}
.hero p { margin: 0; color: var(--muted); font-size: 0.92rem; }
.card {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 16px 18px;
}
.card h2, .card h3 {
  margin: 0 0 10px;
  font-size: 1rem;
  font-weight: 650;
}
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(145px, 1fr));
  gap: 10px;
}
.kpi {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 12px 14px;
}
.kpi .label { display: block; font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }
.kpi .value { display: block; font-size: 1.15rem; font-weight: 700; margin-top: 4px; overflow-wrap: anywhere; }
.badge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 0.72rem;
  font-weight: 600;
  background: var(--accent-soft);
  color: var(--accent);
  border: 1px solid transparent;
}
.badge-ok { background: var(--ok-soft); color: var(--ok); }
.badge-warn { background: var(--warn-soft); color: var(--warn); }
.badge-danger { background: var(--danger-soft); color: var(--danger); }
.pill-row { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.callout {
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-left: 3px solid var(--accent);
  border-radius: 10px;
  padding: 12px 14px;
  font-size: 0.9rem;
}
.callout p { margin: 0; }
.card ul, .card ol { margin: 6px 0 0; padding-left: 18px; }
.card li { margin: 4px 0; font-size: 0.9rem; }
.muted { color: var(--muted); font-size: 0.88rem; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.83rem; }
.table-wrap {
  width: 100%;
  max-width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  border: 1px solid var(--border);
  border-radius: 10px;
}
table {
  width: 100%;
  min-width: 100%;
  border-collapse: collapse;
  font-size: 0.86rem;
}
th, td {
  text-align: left;
  padding: 9px 12px;
  border-bottom: 1px solid var(--border);
}
th { background: var(--surface-2); color: var(--muted); font-weight: 600; font-size: 0.76rem; text-transform: uppercase; }
tr:last-child td { border-bottom: none; }
pre, code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
pre {
  max-width: 100%;
  background: var(--code-bg);
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  font-size: 0.8rem;
}
ul.checklist { list-style: none; padding: 0; margin: 0; display: flex; flex-direction: column; gap: 8px; }
ul.checklist li { display: flex; gap: 8px; align-items: flex-start; font-size: 0.9rem; }
.split { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 14px; }
.action-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }
.action-btn {
  appearance: none;
  cursor: pointer;
  padding: 9px 14px;
  border-radius: 10px;
  border: 1px solid var(--accent);
  background: var(--accent-soft);
  color: var(--text);
  font-size: 0.84rem;
  font-weight: 600;
  transition: transform 0.08s ease, background 0.15s ease;
}
.action-btn:hover { background: var(--accent); color: #ffffff; }
.action-btn:active { transform: scale(0.98); }
svg { max-width: 100%; height: auto; display: block; }
@media (max-width: 560px) {
  .viz-doc { padding: 14px 12px 44px; gap: 12px; }
  .hero { padding: 14px 15px; border-radius: 14px; }
  .hero h1 { font-size: 1.15rem; }
  .card { padding: 13px 14px; border-radius: 12px; }
  .kpi-grid { grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); }
  .split { grid-template-columns: 1fr; }
}
""".strip() + "\n"

VISUALIZE_THEME_GUIDE: dict[str, Any] = {
    "recommended_wrapper": '<article class="viz-doc">...</article>',
    "stylesheet": "./theme.css",
    "classes": [
        ".hero",
        ".kpi-grid",
        ".kpi (.label, .value)",
        ".card",
        ".callout",
        ".split",
        ".table-wrap",
        ".checklist",
        ".pill-row",
        ".badge",
        ".badge-ok",
        ".badge-warn",
        ".badge-danger",
        ".action-row",
        ".action-btn",
        ".mono",
        ".muted",
    ],
    "theme_tokens": [
        "--bg",
        "--surface",
        "--surface-2",
        "--border",
        "--text",
        "--muted",
        "--accent",
        "--accent-soft",
        "--ok",
        "--warn",
        "--danger",
    ],
    "light_theme_selector": ':root[data-theme="light"]',
    "action_button_example": '<button class="action-btn" data-chat-prompt="Your concrete follow-up">Short label</button>',
}

_SAFE_REL_PATH_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/\-]{0,160}$")


def _validate_rel_asset_path(rel_path: str) -> Path:
    norm = rel_path.strip().lstrip("/")
    if not norm or ".." in Path(norm).parts or ".git" in Path(norm).parts:
        raise ValueError(f"Unsafe visualization asset path: {rel_path!r}")
    if not _SAFE_REL_PATH_RE.match(norm):
        raise ValueError(f"Invalid characters in visualization asset path: {rel_path!r}")
    return Path(norm)


def _strip_dangerous_fragments(raw_html: str) -> str:
    # Keep scripts/SVG intact (CSP protects network exfiltration), just strip base tags that hijack relative URLs
    return re.sub(r"(?is)<base\b[^>]*>", "", raw_html)


def _ensure_full_document(title: str, raw_html: str) -> str:
    cleaned = _strip_dangerous_fragments(raw_html).strip()
    lower = cleaned.lower()
    if "<html" in lower or "<!doctype html" in lower:
        # Full standalone HTML authored by agent — preserve its styling & scripts, inject bridge helper cleanly
        if "agent-tunnel-bridge.js" not in cleaned:
            bridge_tag = '<script src="./agent-tunnel-bridge.js"></script>'
            if "</body>" in lower:
                idx = lower.rfind("</body>")
                cleaned = cleaned[:idx] + "\n" + bridge_tag + "\n" + cleaned[idx:]
            else:
                cleaned = cleaned + "\n" + bridge_tag
        return cleaned

    # Semantic fragment -> wrap in responsive themed shell with bridge + CSS
    escaped_title = html_lib.escape(title)
    inner = cleaned if "<article" in lower else f'<article class="viz-doc">\n{cleaned}\n</article>'
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en" data-theme="dark">\n'
        "<head>\n"
        '  <meta charset="utf-8" />\n'
        '  <meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"  <title>{escaped_title}</title>\n"
        '  <link rel="stylesheet" href="./theme.css" />\n'
        "</head>\n"
        "<body>\n"
        f"{inner}\n"
        '<script src="./agent-tunnel-bridge.js"></script>\n'
        "</body>\n"
        "</html>\n"
    )


class VisualizeEngine:
    """Manages per-session Git-versioned visualization folders and hybrid Agent + Slot 0 maintenance."""

    def __init__(
        self,
        settings: Settings,
        store: EventStore,
        slot0: LlamaSlot0Client,
    ) -> None:
        self.settings = settings
        self.store = store
        self.slot0 = slot0
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self._agent_authored_turn_flag: dict[str, float] = {}

    def _lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def repo_dir(self, session_id: str) -> Path:
        return self.settings.visualizations_dir / session_id

    def mark_agent_authored(self, session_id: str) -> None:
        import time

        self._agent_authored_turn_flag[session_id] = time.time()

    def recently_authored_by_agent(self, session_id: str, within_seconds: float = 20.0) -> bool:
        import time

        ts = self._agent_authored_turn_flag.get(session_id)
        return ts is not None and (time.time() - ts) < within_seconds

    async def shutdown(self) -> None:
        for t in list(self._bg_tasks):
            t.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()

    async def _run_git(self, cwd: Path, *args: str) -> tuple[int, bytes, bytes]:
        proc = await asyncio.create_subprocess_exec(
            self.settings.git_bin,
            *args,
            cwd=str(cwd),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        return proc.returncode or 0, out, err

    async def ensure_repo(self, session_id: str) -> Path:
        rdir = self.repo_dir(session_id)
        rdir.mkdir(parents=True, exist_ok=True)
        if not (rdir / ".git").exists():
            rc, _, _ = await self._run_git(rdir, "init", "-b", "main")
            if rc != 0:
                await self._run_git(rdir, "init")
            await self._run_git(rdir, "config", "user.name", "agent-tunnel")
            await self._run_git(rdir, "config", "user.email", "agent-tunnel@localhost")
        # Always keep helper assets present & up to date
        (rdir / "agent-tunnel-bridge.js").write_text(BRIDGE_JS, encoding="utf-8")
        (rdir / "theme.css").write_text(THEME_CSS, encoding="utf-8")
        return rdir

    def _list_repo_files(self, rdir: Path) -> list[str]:
        files: list[str] = []
        if not rdir.is_dir():
            return files
        for p in sorted(rdir.rglob("*")):
            if p.is_file() and ".git" not in p.parts:
                files.append(p.relative_to(rdir).as_posix())
        return files

    async def commit_revision(
        self,
        session_id: str,
        *,
        title: str,
        mode: str = "progress",
        author: str = "snapshot",
        summary: str = "",
        html: str,
        assets: dict[str, str] | None = None,
        expected_max_version: int | None = None,
    ) -> VisualizationRecord:
        """Write index.html + optional extra assets into session's Git repo, commit, and persist metadata."""
        async with self._lock_for(session_id):
            if expected_max_version is not None:
                latest_in_lock = await self.store.get_visualization(session_id)
                if latest_in_lock and latest_in_lock.version > expected_max_version:
                    return latest_in_lock
            rdir = await self.ensure_repo(session_id)
            validated_assets: list[tuple[Path, str]] = []
            if assets:
                for rel_name, content in assets.items():
                    rel = _validate_rel_asset_path(rel_name)
                    if rel.as_posix() in ("agent-tunnel-bridge.js",):
                        continue
                    dest = (rdir / rel).resolve()
                    if not str(dest).startswith(str(rdir.resolve())):
                        raise ValueError(f"Asset path escapes visualization directory: {rel_name}")
                    validated_assets.append((dest, str(content)))

            full_doc = _ensure_full_document(title, html)
            (rdir / "index.html").write_text(full_doc, encoding="utf-8")

            for dest, content in validated_assets:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

            await self._run_git(rdir, "add", "-A")
            msg = f"[{author}] {summary or title}"[:180]
            await self._run_git(rdir, "commit", "--allow-empty", "-m", msg)
            _, sha_out, _ = await self._run_git(rdir, "rev-parse", "--short=12", "HEAD")
            commit_sha = sha_out.decode("utf-8", errors="replace").strip() or None
            files = self._list_repo_files(rdir)

            return await self.store.save_visualization(
                session_id,
                title=title,
                mode="report" if mode == "report" else "progress",
                author=author,
                summary=summary or f"Updated by {author}",
                commit_sha=commit_sha,
                files=files,
                html=full_doc,
            )

    async def read_asset(
        self, session_id: str, rel_path: str = "index.html", version: int | None = None
    ) -> tuple[bytes, str] | None:
        rel = _validate_rel_asset_path(rel_path or "index.html")
        rdir = self.repo_dir(session_id)
        mime, _ = mimetypes.guess_type(rel.name)
        media_type = mime or ("text/html; charset=utf-8" if rel.suffix == ".html" else "application/octet-stream")
        if media_type == "text/html":
            media_type = "text/html; charset=utf-8"

        # Always serve the latest platform bridge & theme helper so existing sessions inherit CSS/theme fixes immediately
        if rel.as_posix() == "agent-tunnel-bridge.js":
            return BRIDGE_JS.encode("utf-8"), "application/javascript; charset=utf-8"
        if rel.as_posix() == "theme.css" and version is None:
            return THEME_CSS.encode("utf-8"), "text/css; charset=utf-8"

        if version is not None:
            rec = await self.store.get_visualization(session_id, version=version)
            if not rec:
                return None
            if rec.commit_sha and (rdir / ".git").exists():
                rc, out, _ = await self._run_git(rdir, "show", f"{rec.commit_sha}:{rel.as_posix()}")
                if rc == 0:
                    return out, media_type
            if rel.as_posix() == "index.html" and rec.html:
                return rec.html.encode("utf-8"), media_type
            # Fallback to current helper assets (theme.css / bridge.js)
            fallback = rdir / rel
            if fallback.is_file():
                return fallback.read_bytes(), media_type
            return None

        # Latest revision from working tree (auto-create deterministic snapshot if missing for legacy sessions)
        if not (rdir / "index.html").is_file():
            rec = await self.store.get_visualization(session_id)
            if rec and rec.html and rel.as_posix() == "index.html":
                return rec.html.encode("utf-8"), media_type
            session = await self.store.get_session(session_id)
            if session and rel.as_posix() == "index.html":
                await self.build_deterministic_snapshot(session)
        target = (rdir / rel).resolve()
        if not str(target).startswith(str(rdir.resolve())) or not target.is_file():
            return None
        return target.read_bytes(), media_type

    async def delete_session_repo(self, session_id: str) -> None:
        rdir = self.repo_dir(session_id)
        if rdir.exists():
            shutil.rmtree(rdir, ignore_errors=True)
        self._session_locks.pop(session_id, None)
        self._agent_authored_turn_flag.pop(session_id, None)

    # -----------------------------------------------------------------------
    # Initial & Iterative Maintenance (0ms Deterministic + Async Qwen 4 Slot 0)
    # -----------------------------------------------------------------------

    async def emit_initial_visualization(
        self, session: SessionRecord, prompt: str, agents: list[AgentRecord]
    ) -> VisualizationRecord:
        agent_badges = " ".join(
            f'<span class="badge">@{html_lib.escape(a.id)} · {html_lib.escape(a.provider)}</span>'
            for a in agents
        )
        body = f"""
<article class="viz-doc">
  <section class="hero">
    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
      <span class="badge">Living Visualize State</span>
      {agent_badges}
    </div>
    <h1>{html_lib.escape(session.title)}</h1>
    <p>{html_lib.escape(prompt[:1000])}</p>
  </section>

  <section class="kpi-grid">
    <div class="kpi"><div class="label">Status</div><div class="value">Working…</div></div>
    <div class="kpi"><div class="label">Agents</div><div class="value">{len(agents)}</div></div>
    <div class="kpi"><div class="label">Mode</div><div class="value">{html_lib.escape(session.mode)}</div></div>
  </section>

  <section class="card">
    <h2>Live Progress</h2>
    <p class="muted">
      Agents are working on your request. This page automatically evolves into a structured
      progress dashboard or detailed research report as milestones complete.
    </p>
    <div class="action-row">
      <button class="action-btn" data-chat-prompt="Give me a concise status update and outline your next 3 concrete steps.">Ask for status update</button>
      <button class="action-btn" data-chat-prompt="Update the Visualize page with a structured progress report, key findings, and open decisions.">Request visual report</button>
    </div>
  </section>
</article>
"""
        return await self.commit_revision(
            session.id,
            title=session.title,
            mode="progress",
            author="snapshot",
            summary="Initial session brief",
            html=body,
        )

    async def build_deterministic_snapshot(
        self,
        session: SessionRecord,
        *,
        diff_files: list[dict[str, Any]] | None = None,
        expected_max_version: int | None = None,
    ) -> VisualizationRecord:
        agents = await self.store.list_agents(session.id)
        board = await self.store.list_blackboard_items(session.id, limit=20)
        events = await self.store.get_recent_chat_entries(session.id, limit=120)

        goal = session.title
        recent_messages: list[tuple[str, str]] = []
        tool_steps: list[str] = []
        for ev in events:
            if ev.kind == "chat_entry" and ev.raw_payload:
                et = ev.raw_payload.get("entry_type")
                if et == "user_prompt" and ev.raw_payload.get("is_initial"):
                    goal = str(ev.raw_payload.get("text") or goal)
                elif et == "agent_message":
                    recent_messages.append(
                        (str(ev.agent_id or "agent"), str(ev.raw_payload.get("text") or ""))
                    )
                elif et == "tool_step":
                    tool_steps.append(
                        f"@{ev.agent_id}: {ev.raw_payload.get('label') or ev.raw_payload.get('name')}"
                    )

        agent_rows = "".join(
            f"<tr><td class='mono'>@{html_lib.escape(a.id)}</td>"
            f"<td>{html_lib.escape(a.provider)} ({html_lib.escape(a.role)})</td>"
            f"<td><span class='badge {'badge-ok' if a.state == 'IDLE' else 'badge-warn'}'>{html_lib.escape(a.state)}</span></td>"
            f"<td>{a.tool_count}</td>"
            f"<td class='muted'>{html_lib.escape(a.current_activity or 'Ready')}</td></tr>"
            for a in agents
        )

        findings_html = ""
        for sender, text in recent_messages[-4:]:
            findings_html += (
                f"<div class='card'><h3>Latest from @{html_lib.escape(sender)}</h3>"
                f"<div style='white-space:pre-wrap;font-size:0.9rem;'>{html_lib.escape(text[:2500])}</div></div>"
            )
        if not findings_html:
            findings_html = "<div class='card'><p class='muted'>Waiting for first agent response…</p></div>"

        files_html = ""
        if diff_files:
            rows = "".join(
                f"<tr><td class='mono'>{html_lib.escape(str(f.get('path','')))}</td>"
                f"<td>+{int(f.get('insertions',0))} / -{int(f.get('deletions',0))}</td></tr>"
                for f in diff_files[:20]
            )
            files_html = (
                "<section class='card'><h2>Modified Files</h2>"
                f"<div class='table-wrap'><table><thead><tr><th>File</th><th>Changes</th></tr></thead><tbody>{rows}</tbody></table></div></section>"
            )

        board_html = ""
        if board:
            items = "".join(
                f"<li><span class='badge'>{html_lib.escape(b.sender)}</span> "
                f"<span>{html_lib.escape(b.summary[:300])}</span></li>"
                for b in board[-8:]
            )
            board_html = f"<section class='card'><h2>Shared Decisions & Notes</h2><ul class='checklist'>{items}</ul></section>"

        body = f"""
<article class="viz-doc">
  <section class="hero">
    <span class="badge">Progress Snapshot</span>
    <h1>{html_lib.escape(session.title)}</h1>
    <p>{html_lib.escape(goal[:1000])}</p>
  </section>

  <section class="kpi-grid">
    <div class="kpi"><div class="label">Agents</div><div class="value">{len(agents)}</div></div>
    <div class="kpi"><div class="label">Responses</div><div class="value">{len(recent_messages)}</div></div>
    <div class="kpi"><div class="label">Tool Steps</div><div class="value">{sum(a.tool_count for a in agents)}</div></div>
    <div class="kpi"><div class="label">Files Changed</div><div class="value">{len(diff_files or [])}</div></div>
  </section>

  <section class="card">
    <h2>Active Agents</h2>
    <div class="table-wrap">
      <table>
        <thead><tr><th>Agent</th><th>Provider</th><th>State</th><th>Tools</th><th>Activity</th></tr></thead>
        <tbody>{agent_rows}</tbody>
      </table>
    </div>
  </section>

  {findings_html}
  {files_html}
  {board_html}

  <section class="card">
    <h2>Quick Actions</h2>
    <div class="action-row">
      <button class="action-btn" data-chat-prompt="Summarize progress so far, highlight any blockers, and propose the next milestone.">Summarize & next steps</button>
      <button class="action-btn" data-chat-prompt="Update the Visualize HTML with a polished, detailed visual report including tables or diagrams.">Build rich visual report</button>
    </div>
  </section>
</article>
"""
        return await self.commit_revision(
            session.id,
            title=session.title,
            mode="progress",
            author="snapshot",
            summary="Structured progress snapshot",
            html=body,
            expected_max_version=expected_max_version,
        )

    def schedule_evolution(
        self,
        session: SessionRecord,
        *,
        diff_files: list[dict[str, Any]] | None = None,
        force: bool = False,
    ) -> None:
        """Spawn background hybrid Visualize update (never clobbers custom agent reports automatically)."""
        if not force and self.recently_authored_by_agent(session.id):
            return
        task = asyncio.create_task(
            self.evolve_visualization(session, diff_files=diff_files, force=force)
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def evolve_visualization(
        self,
        session: SessionRecord,
        *,
        diff_files: list[dict[str, Any]] | None = None,
        force: bool = False,
    ) -> VisualizationRecord | None:
        """Iteratively evolve Visualize HTML via Qwen 4 Slot 0 without clobbering rich agent reports."""
        if await self.store.get_session(session.id) is None:
            return None

        prev_rec = await self.store.get_visualization(session.id)
        # Preserve rich custom HTML authored directly by a working agent during automatic post-turn runs;
        # the working agent maintains it via `board_update_visualize` or user can click ↻ Refresh (force=True).
        if not force and prev_rec and prev_rec.author != "snapshot" and not is_slot0_author(prev_rec.author):
            return prev_rec

        started_version = prev_rec.version if prev_rec else 0

        res = None
        if force or self.settings.effective_slot0_visualize_enabled:
            agents = await self.store.list_agents(session.id)
            board = await self.store.list_blackboard_items(session.id, limit=15)
            events = await self.store.get_recent_chat_entries(session.id, limit=120)

            goal = session.title
            transcript: list[dict[str, Any]] = []
            for ev in events:
                if ev.kind == "chat_entry" and ev.raw_payload:
                    et = ev.raw_payload.get("entry_type")
                    if et == "user_prompt":
                        text = str(ev.raw_payload.get("text") or "")
                        if ev.raw_payload.get("is_initial"):
                            goal = text
                        transcript.append({"role": "user", "target": ev.raw_payload.get("target"), "text": text[:1200]})
                    elif et == "agent_message":
                        transcript.append(
                            {"role": "assistant", "agent": ev.agent_id, "text": str(ev.raw_payload.get("text") or "")[:2000]}
                        )
                    elif et == "diff":
                        transcript.append(
                            {"role": "diff", "agent": ev.agent_id, "files": [f.get("path") for f in (ev.raw_payload.get("files") or [])[:15]]}
                        )

            agents_summary = [
                {
                    "id": a.id,
                    "provider": a.provider,
                    "role": a.role,
                    "state": a.state,
                    "tools": a.tool_count,
                    "activity": a.current_activity,
                }
                for a in agents
            ]

            # Extract inner <article> of previous HTML if present so Slot 0 evolves cleanly without repeating boilerplate
            prev_body: str | None = None
            if prev_rec and prev_rec.html and prev_rec.author != "snapshot":
                m = re.search(r"(?is)<body[^>]*>(.*)</body>", prev_rec.html)
                prev_body = m.group(1).strip() if m else prev_rec.html

            res = await self.slot0.synthesize_visualize_html(
                session_title=session.title,
                session_goal=goal,
                previous_html=prev_body,
                agents_summary=agents_summary,
                chat_transcript=transcript,
                board_notes=[f"{b.sender}: {b.summary}" for b in board],
                diff_files=diff_files or [],
            )

        # Re-check session existence & latest version after async Slot 0 await
        # (prevents FK errors if the session was deleted mid-request or stale tasks clobbering newer updates)
        if await self.store.get_session(session.id) is None:
            return None
        latest_now = await self.store.get_visualization(session.id)
        if not force and latest_now and latest_now.version > started_version:
            return latest_now

        if res and res.body_html.strip():
            return await self.commit_revision(
                session.id,
                title=res.title,
                mode=res.mode,
                author=self.settings.local_agent_slot0_author,
                summary=res.change_summary,
                html=res.body_html,
                expected_max_version=None if force else started_version,
            )

        # Never clobber an existing rich agent-authored or Slot-0 visualization with a plain snapshot fallback
        if latest_now and latest_now.author != "snapshot":
            return latest_now
        return await self.build_deterministic_snapshot(
            session,
            diff_files=diff_files,
            expected_max_version=None if force else started_version,
        )
