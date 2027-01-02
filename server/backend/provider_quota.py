"""Live token & quota probing across configured model providers (Antigravity, Codex, Local GPU)."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import time
from typing import Any

import httpx

from backend.config import Settings
from backend.drivers.base import SUBPROCESS_STREAM_LIMIT, read_jsonl_line
from backend.linux_supervisor import make_subprocess_preexec, terminate_process_group
from backend.local_gpu import LocalGpuScheduler
from backend.models import (
    ProviderQuotaBucket,
    ProviderQuotaCard,
    ProviderQuotaGroup,
    ProviderQuotaStatus,
    ProviderQuotasSnapshot,
    ProviderTokenUsage,
)

logger = logging.getLogger(__name__)


_PLAN_LABELS: dict[str, str] = {
    "free": "ChatGPT Free",
    "go": "ChatGPT Go",
    "plus": "ChatGPT Plus",
    "pro": "ChatGPT Pro",
    "prolite": "ChatGPT Pro Lite",
    "promax": "ChatGPT Pro Max",
    "team": "ChatGPT Team",
    "business": "ChatGPT Business",
    "enterprise": "ChatGPT Enterprise",
    "edu": "ChatGPT Edu",
    "edu_plus": "ChatGPT Edu Plus",
    "edu_pro": "ChatGPT Edu Pro",
    "apikey": "API Key",
}


def _resolve_executable(bin_spec: str) -> str | None:
    if not bin_spec:
        return None
    p = Path(bin_spec).expanduser()
    if p.is_file() and os.access(p, os.X_OK):
        return str(p)
    found = shutil.which(bin_spec)
    return found


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    if val.endswith(("Z", "z")):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _unix_to_iso_utc(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OSError, OverflowError):
        return None


def _format_window_mins(mins: int | None) -> str:
    if not mins or mins <= 0:
        return "Window"
    if mins >= 40000:
        return "30-Day"
    if mins == 10080:
        return "Weekly"
    if mins % 1440 == 0:
        days = mins // 1440
        return "Daily" if days == 1 else f"{days}-Day"
    if mins % 60 == 0:
        hours = mins // 60
        return f"{hours}-Hour"
    return f"{mins}m"


def _format_agy_bucket_label(window: str | None, name: str | None) -> str:
    w = (window or "").strip().lower()
    if w == "weekly":
        return "Weekly"
    if w == "5h":
        return "5-Hour"
    if w == "daily":
        return "Daily"
    if w == "monthly":
        return "Monthly"
    raw = (name or "").strip()
    for suffix in (" Limit Remaining", " Remaining", " Limit"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)].strip()
    return raw or (window or "Quota")


def _format_plan_name(plan_type: str | None) -> str | None:
    if not plan_type:
        return None
    key = plan_type.strip().lower()
    if not key or key == "unknown":
        return None
    if key in _PLAN_LABELS:
        return _PLAN_LABELS[key]
    return key.replace("_", " ").title()


def _format_ctx_short(n_ctx: int | None) -> str:
    if not n_ctx or n_ctx <= 0:
        return ""
    if n_ctx >= 1_000_000:
        val = n_ctx / 1_048_576 if n_ctx % 1_048_576 == 0 else n_ctx / 1_000_000
        return f"{val:g}M ctx"
    if n_ctx >= 1000:
        return f"{round(n_ctx / 1024)}K ctx"
    return f"{n_ctx} ctx"


def _derive_quota_status(
    groups: list[ProviderQuotaGroup], *, ordinary_usage_allowed: bool | None = None
) -> ProviderQuotaStatus:
    if ordinary_usage_allowed is False:
        return "exhausted"
    group_mins: list[float] = []
    for g in groups:
        vals = [b.remaining_percent for b in g.buckets if not b.unlimited and b.remaining_percent is not None]
        if vals:
            group_mins.append(min(vals))
    if not group_mins:
        return "ok"
    if all(m <= 1.0 for m in group_mins):
        return "exhausted"
    if min(group_mins) < 20.0:
        return "low"
    return "ok"


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    text = raw_text.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            parsed = json.loads(s)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def parse_agy_usage_payload(payload: dict[str, Any], *, now: float | None = None) -> ProviderQuotaCard:
    """Parse `agy usage --json` response into a canonical ProviderQuotaCard."""
    fetched_at = time.time() if now is None else now
    cmd = payload.get("command") if isinstance(payload.get("command"), dict) else {}
    data = cmd.get("data") if isinstance(cmd.get("data"), dict) else payload
    raw_groups = data.get("groups") if isinstance(data.get("groups"), list) else []

    groups: list[ProviderQuotaGroup] = []
    for idx, grp in enumerate(raw_groups):
        if not isinstance(grp, dict):
            continue
        g_name = str(grp.get("name") or f"Group {idx + 1}").strip()
        desc = str(grp.get("description") or "").strip()
        models: list[str] = []
        if ":" in desc and desc.lower().startswith("models"):
            models = [m.strip() for m in desc.split(":", 1)[1].split(",") if m.strip()]
        buckets: list[ProviderQuotaBucket] = []
        for b_idx, raw_b in enumerate(grp.get("buckets") or []):
            if not isinstance(raw_b, dict):
                continue
            rem_frac = raw_b.get("remaining_fraction")
            rem_pct: float | None = None
            used_pct: float | None = None
            if rem_frac is not None:
                try:
                    clamped = max(0.0, min(1.0, float(rem_frac)))
                    rem_pct = round(clamped * 100.0, 1)
                    used_pct = round(100.0 - rem_pct, 1)
                except (TypeError, ValueError):
                    rem_pct = None
            reset_time = str(raw_b.get("reset_time") or "").strip() or None
            reset_at = _parse_iso_ts(reset_time)
            window = str(raw_b.get("window") or "").strip() or None
            buckets.append(
                ProviderQuotaBucket(
                    id=str(raw_b.get("id") or f"agy_{idx}_{b_idx}"),
                    label=_format_agy_bucket_label(window, raw_b.get("name")),
                    window=window,
                    remaining_percent=rem_pct,
                    used_percent=used_pct,
                    unlimited=False,
                    reset_at=reset_at,
                    reset_time=reset_time,
                    description=str(raw_b.get("description") or "").strip() or None,
                )
            )
        groups.append(
            ProviderQuotaGroup(
                id=f"agy_group_{idx}",
                name=g_name,
                models=models,
                buckets=buckets,
            )
        )

    status = _derive_quota_status(groups)
    all_models_count = sum(len(g.models) for g in groups)
    subtitle = (
        f"{len(groups)} model pool{'s' if len(groups) != 1 else ''}"
        + (f" · {all_models_count} models" if all_models_count else "")
        if groups
        else "Antigravity account quota"
    )
    return ProviderQuotaCard(
        provider="agy",
        display_name="Antigravity",
        status=status,
        unlimited=False,
        subtitle=subtitle,
        groups=groups,
        fetched_at=fetched_at,
    )


def parse_codex_quota_payloads(
    *,
    account_res: dict[str, Any] | None,
    rate_limits_res: dict[str, Any] | None,
    usage_res: dict[str, Any] | None,
    now: float | None = None,
    today: date | None = None,
) -> ProviderQuotaCard:
    """Parse Codex app-server `account/read`, `account/rateLimits/read`, and `account/usage/read`."""
    fetched_at = time.time() if now is None else now
    ref_today = date.today() if today is None else today

    account_obj = (account_res or {}).get("account") if isinstance(account_res, dict) else None
    requires_auth = bool((account_res or {}).get("requiresOpenaiAuth")) if isinstance(account_res, dict) else False
    account_type = str(account_obj.get("type") or "").strip() if isinstance(account_obj, dict) else ""
    plan_raw = account_obj.get("planType") if isinstance(account_obj, dict) else None

    token_usage: ProviderTokenUsage | None = None
    if isinstance(usage_res, dict):
        summary = usage_res.get("summary") if isinstance(usage_res.get("summary"), dict) else {}
        daily_raw = usage_res.get("dailyUsageBuckets") if isinstance(usage_res.get("dailyUsageBuckets"), list) else []
        today_str = ref_today.isoformat()
        cutoff_7d = (ref_today - timedelta(days=6)).isoformat()
        today_tokens = 0
        last_7d_tokens = 0
        for row in daily_raw:
            if not isinstance(row, dict):
                continue
            d_str = str(row.get("startDate") or "")
            toks = int(row.get("tokens") or 0)
            if d_str == today_str:
                today_tokens += toks
            if d_str >= cutoff_7d:
                last_7d_tokens += toks
        token_usage = ProviderTokenUsage(
            lifetime_tokens=summary.get("lifetimeTokens"),
            peak_daily_tokens=summary.get("peakDailyTokens"),
            today_tokens=today_tokens if daily_raw else None,
            last_7d_tokens=last_7d_tokens if daily_raw else None,
        )

    if account_res is not None and account_obj is None and requires_auth and rate_limits_res is None:
        return ProviderQuotaCard(
            provider="codex",
            display_name="Codex",
            status="unauthenticated",
            error="Not signed in — run `codex login` on host",
            token_usage=token_usage,
            fetched_at=fetched_at,
        )

    if account_type == "apiKey" and not rate_limits_res:
        return ProviderQuotaCard(
            provider="codex",
            display_name="Codex",
            status="ok",
            plan="API Key",
            subtitle="Usage-based OpenAI API billing",
            token_usage=token_usage,
            fetched_at=fetched_at,
        )

    rl = rate_limits_res if isinstance(rate_limits_res, dict) else {}
    ordinary_allowed = rl.get("ordinaryUsageAllowed")
    reset_credits_obj = rl.get("rateLimitResetCredits") if isinstance(rl.get("rateLimitResetCredits"), dict) else {}
    reset_credits_avail = (
        int(reset_credits_obj["availableCount"])
        if isinstance(reset_credits_obj.get("availableCount"), int)
        else None
    )

    by_limit = rl.get("rateLimitsByLimitId")
    snapshots: list[tuple[str, dict[str, Any]]] = []
    if isinstance(by_limit, dict) and by_limit:
        for lid, snap in by_limit.items():
            if isinstance(snap, dict):
                snapshots.append((str(lid), snap))
    elif isinstance(rl.get("rateLimits"), dict):
        snap = rl["rateLimits"]
        snapshots.append((str(snap.get("limitId") or "codex"), snap))

    groups: list[ProviderQuotaGroup] = []
    any_unlimited = False
    credits_note: str | None = None

    for idx, (lid, snap) in enumerate(snapshots):
        if not plan_raw and snap.get("planType"):
            plan_raw = snap.get("planType")
        g_name = str(
            snap.get("limitName")
            or snap.get("normalModelSlug")
            or ("Codex" if lid.lower() == "codex" else lid)
        ).strip()

        buckets: list[ProviderQuotaBucket] = []
        for slot_key, fallback_label in (("primary", "Primary"), ("secondary", "Secondary")):
            win = snap.get(slot_key)
            if not isinstance(win, dict):
                continue
            used_raw = win.get("usedPercent")
            rem_pct: float | None = None
            used_pct: float | None = None
            if used_raw is not None:
                try:
                    u = max(0.0, min(100.0, float(used_raw)))
                    used_pct = round(u, 1)
                    rem_pct = round(100.0 - u, 1)
                except (TypeError, ValueError):
                    pass
            dur_mins = win.get("windowDurationMins")
            dur_int = int(dur_mins) if isinstance(dur_mins, (int, float)) else None
            label = _format_window_mins(dur_int) if dur_int else fallback_label
            resets_at_raw = win.get("resetsAt")
            reset_at = float(resets_at_raw) if isinstance(resets_at_raw, (int, float)) else None
            buckets.append(
                ProviderQuotaBucket(
                    id=f"codex_{lid}_{slot_key}",
                    label=label,
                    window=f"{dur_int}m" if dur_int else slot_key,
                    remaining_percent=rem_pct,
                    used_percent=used_pct,
                    unlimited=False,
                    reset_at=reset_at,
                    reset_time=_unix_to_iso_utc(reset_at),
                )
            )

        indiv = snap.get("individualLimit")
        if isinstance(indiv, dict) and str(indiv.get("limit") or "").lower() != "unlimited":
            rem_raw = indiv.get("remainingPercent")
            rem_pct = round(max(0.0, min(100.0, float(rem_raw))), 1) if rem_raw is not None else None
            reset_at = float(indiv["resetsAt"]) if isinstance(indiv.get("resetsAt"), (int, float)) else None
            unit = str(indiv.get("unit") or "credit")
            buckets.append(
                ProviderQuotaBucket(
                    id=f"codex_{lid}_spend",
                    label="Spend Limit",
                    window="spend",
                    remaining_percent=rem_pct,
                    used_percent=round(100.0 - rem_pct, 1) if rem_pct is not None else None,
                    reset_at=reset_at,
                    reset_time=_unix_to_iso_utc(reset_at),
                    used_amount=str(indiv.get("used") or ""),
                    limit_amount=str(indiv.get("limit") or ""),
                    unit=unit,
                )
            )

        credits = snap.get("credits")
        if isinstance(credits, dict):
            if credits.get("unlimited"):
                any_unlimited = True
            elif credits.get("hasCredits") and credits.get("balance"):
                credits_note = f"Credits: {credits['balance']}"

        if buckets:
            groups.append(
                ProviderQuotaGroup(
                    id=f"codex_group_{idx}_{lid}",
                    name=g_name,
                    models=[str(snap["normalModelSlug"])] if snap.get("normalModelSlug") else [],
                    buckets=buckets,
                )
            )

    plan_label = _format_plan_name(plan_raw) or (_format_plan_name(account_type) if account_type == "apiKey" else None)
    status = _derive_quota_status(groups, ordinary_usage_allowed=ordinary_allowed)
    subtitle_parts: list[str] = []
    if credits_note:
        subtitle_parts.append(credits_note)
    if reset_credits_avail:
        subtitle_parts.append(f"{reset_credits_avail} free reset{'s' if reset_credits_avail != 1 else ''}")
    subtitle = " · ".join(subtitle_parts) if subtitle_parts else None

    return ProviderQuotaCard(
        provider="codex",
        display_name="Codex",
        status=status,
        unlimited=any_unlimited,
        plan=plan_label,
        subtitle=subtitle,
        ordinary_usage_allowed=ordinary_allowed if isinstance(ordinary_allowed, bool) else None,
        reset_credits_available=reset_credits_avail,
        groups=groups,
        token_usage=token_usage,
        fetched_at=fetched_at,
    )


def parse_local_gpu_quota_payloads(
    *,
    configured_model: str,
    configured_context_limit: int,
    llama_online: bool,
    props: dict[str, Any] | None,
    slots: list[dict[str, Any]] | None,
    opencode_stats: dict[str, Any] | None,
    gpu_snapshot: dict[str, Any] | None = None,
    backend: str = "llama",
    provider: str = "opencode",
    now: float | None = None,
) -> ProviderQuotaCard:
    """Build Local GPU (`strata` / `llama.cpp` + `dsh` / `opencode`) provider card."""
    fetched_at = time.time() if now is None else now
    props_dict = props if isinstance(props, dict) else {}
    slots_list = slots if isinstance(slots, list) else []
    is_strata = (backend or "").strip().lower() == "strata"
    card_provider = (provider or "opencode").strip().lower() or "opencode"
    backend_label = "Strata" if is_strata else "llama.cpp"
    offline_error = "Local strata server offline" if is_strata else "Local llama-server offline"

    model_name = str(props_dict.get("model_alias") or configured_model or "Local LLM").strip()
    gen_settings = props_dict.get("default_generation_settings")
    n_ctx = (
        int(gen_settings["n_ctx"])
        if isinstance(gen_settings, dict) and isinstance(gen_settings.get("n_ctx"), int)
        else configured_context_limit
    )
    total_slots = (
        int(props_dict["total_slots"])
        if isinstance(props_dict.get("total_slots"), int)
        else (len(slots_list) if slots_list else None)
    )
    llama_busy = sum(1 for s in slots_list if isinstance(s, dict) and s.get("is_processing"))
    sched_active = len((gpu_snapshot or {}).get("active") or [])
    sched_queued = len((gpu_snapshot or {}).get("queued") or [])
    active_slots = max(llama_busy, sched_active)

    token_usage: ProviderTokenUsage | None = None
    if isinstance(opencode_stats, dict):
        toks = opencode_stats.get("tokens") if isinstance(opencode_stats.get("tokens"), dict) else {}
        cache = toks.get("cache") if isinstance(toks.get("cache"), dict) else {}
        inp = int(toks.get("input") or 0)
        out = int(toks.get("output") or 0)
        reasoning = int(toks.get("reasoning") or 0)
        cache_read = int(cache.get("read") or 0)
        total = inp + out + reasoning + cache_read
        token_usage = ProviderTokenUsage(
            lifetime_tokens=total,
            input_tokens=inp,
            output_tokens=out,
            cache_read_tokens=cache_read,
            sessions=int(opencode_stats["sessions"]) if isinstance(opencode_stats.get("sessions"), int) else None,
        )

    ctx_short = _format_ctx_short(n_ctx)
    if not llama_online:
        return ProviderQuotaCard(
            provider=card_provider,
            display_name="Local GPU",
            status="offline",
            unlimited=True,
            plan=backend_label,
            subtitle=f"{model_name}" + (f" · {ctx_short}" if ctx_short else ""),
            context_limit=n_ctx,
            active_slots=0,
            total_slots=total_slots,
            token_usage=token_usage,
            error=offline_error,
            fetched_at=fetched_at,
        )

    slot_desc_parts: list[str] = []
    if ctx_short:
        slot_desc_parts.append(ctx_short)

    strata_status = props_dict.get("strata_status") if isinstance(props_dict.get("strata_status"), dict) else {}
    vision_obj = strata_status.get("vision") if isinstance(strata_status.get("vision"), dict) else {}
    modalities_obj = props_dict.get("modalities") if isinstance(props_dict.get("modalities"), dict) else {}
    vision_ready = bool(
        (vision_obj.get("enabled") and vision_obj.get("available"))
        or modalities_obj.get("vision")
    )
    if vision_ready:
        slot_desc_parts.append("Vision")

    is_strata_standby = is_strata and props_dict.get("strata_loaded") is False
    timings = strata_status.get("last_timings") if isinstance(strata_status.get("last_timings"), dict) else {}
    decode_tps = timings.get("predicted_per_second")
    if not is_strata_standby and isinstance(decode_tps, (int, float)) and decode_tps > 0:
        slot_desc_parts.append(f"{float(decode_tps):.1f} tok/s")

    if is_strata_standby:
        slot_desc_parts.append("Standby (auto-loads on use)")
    elif total_slots:
        slot_word = "slot" if total_slots == 1 else "slots"
        if active_slots > 0:
            q_note = f" (+{sched_queued} queued)" if sched_queued else ""
            slot_desc_parts.append(f"{active_slots}/{total_slots} {slot_word} busy{q_note}")
        else:
            slot_desc_parts.append(f"{total_slots} {slot_word} idle")

    bucket = ProviderQuotaBucket(
        id="local_gpu_unlimited",
        label="Local Token Quota",
        window="unlimited",
        remaining_percent=100.0,
        used_percent=0.0,
        unlimited=True,
        description=(
            "Standby · auto-loads on next local turn"
            if is_strata_standby
            else (" · ".join(slot_desc_parts) or "Local GPU ready")
        ),
    )
    group = ProviderQuotaGroup(
        id="local_gpu_model",
        name=model_name,
        models=[model_name],
        buckets=[bucket],
    )
    return ProviderQuotaCard(
        provider=card_provider,
        display_name="Local GPU",
        status="ok",
        unlimited=True,
        plan="Standby" if is_strata_standby else "Unlimited",
        subtitle=" · ".join(slot_desc_parts) or f"Local {backend_label}",
        context_limit=n_ctx,
        active_slots=active_slots,
        total_slots=total_slots,
        groups=[group],
        token_usage=token_usage,
        fetched_at=fetched_at,
    )


class ProviderQuotaService:
    """TTL-cached parallel probe service for Antigravity, Codex, and Local GPU token quotas."""

    def __init__(
        self,
        settings: Settings,
        *,
        gpu_scheduler: LocalGpuScheduler | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.gpu_scheduler = gpu_scheduler
        self._external_client = http_client is not None
        self._http_client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=2.5, read=4.0, write=2.5, pool=2.5),
            trust_env=False,
        )
        self._cache: ProviderQuotasSnapshot | None = None
        self._cache_expires_at: float = 0.0
        self._refresh_lock = asyncio.Lock()
        self._dsh_file_cache: dict[str, tuple[int, int, dict[str, int]]] = {}

    async def close(self) -> None:
        if not self._external_client:
            await self._http_client.aclose()

    async def get_snapshot(self, *, force_refresh: bool = False) -> ProviderQuotasSnapshot:
        now = time.time()
        if not force_refresh and self._cache is not None and now < self._cache_expires_at:
            return self._cache.model_copy(update={"cached": True})

        async with self._refresh_lock:
            now = time.time()
            if not force_refresh and self._cache is not None and now < self._cache_expires_at:
                return self._cache.model_copy(update={"cached": True})

            agy_card, codex_card, local_card = await asyncio.gather(
                self._probe_agy(),
                self._probe_codex(),
                self._probe_local_gpu(),
            )
            fetched_at = time.time()
            snap = ProviderQuotasSnapshot(
                fetched_at=fetched_at,
                cache_ttl_sec=self.settings.quota_cache_ttl_sec,
                cached=False,
                providers=[agy_card, codex_card, local_card],
            )
            self._cache = snap
            self._cache_expires_at = fetched_at + max(5.0, float(self.settings.quota_cache_ttl_sec))
            return snap

    # -----------------------------------------------------------------------
    # Antigravity Probe (`agy usage --json`)
    # -----------------------------------------------------------------------

    async def _probe_agy(self) -> ProviderQuotaCard:
        exe = _resolve_executable(self.settings.agy_bin)
        if not exe:
            return ProviderQuotaCard(
                provider="agy",
                display_name="Antigravity",
                status="unavailable",
                error=f"`{self.settings.agy_bin}` CLI not found",
            )

        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "usage",
                "--json",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                preexec_fn=make_subprocess_preexec(),
            )
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(), timeout=self.settings.quota_probe_timeout_sec
            )
            stdout_text = stdout_b.decode("utf-8", errors="replace").strip()
            stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
            combined = f"{stdout_text}\n{stderr_text}".lower()

            if proc.returncode != 0:
                if "sign in" in combined or "login" in combined or "unauthenticated" in combined:
                    return ProviderQuotaCard(
                        provider="agy",
                        display_name="Antigravity",
                        status="unauthenticated",
                        error="Not signed in — run `agy login` on host",
                    )
                err_msg = (stderr_text or stdout_text or f"exit code {proc.returncode}").splitlines()[0][:140]
                return ProviderQuotaCard(
                    provider="agy",
                    display_name="Antigravity",
                    status="error",
                    error=err_msg,
                )

            payload = _extract_json_object(stdout_text)
            if not payload:
                return ProviderQuotaCard(
                    provider="agy",
                    display_name="Antigravity",
                    status="error",
                    error="Unreadable `agy usage --json` output",
                )
            return parse_agy_usage_payload(payload)
        except asyncio.TimeoutError:
            if proc is not None:
                await terminate_process_group(proc, grace_seconds=1.0)
            return ProviderQuotaCard(
                provider="agy",
                display_name="Antigravity",
                status="error",
                error="Timed out querying `agy usage`",
            )
        except Exception as exc:
            logger.debug("Antigravity quota probe failed: %s", exc, exc_info=True)
            return ProviderQuotaCard(
                provider="agy",
                display_name="Antigravity",
                status="error",
                error=str(exc)[:140],
            )

    # -----------------------------------------------------------------------
    # Codex Probe (`codex app-server --stdio` JSON-RPC)
    # -----------------------------------------------------------------------

    async def _probe_codex(self) -> ProviderQuotaCard:
        exe = _resolve_executable(self.settings.codex_bin)
        if not exe:
            return ProviderQuotaCard(
                provider="codex",
                display_name="Codex",
                status="unavailable",
                error=f"`{self.settings.codex_bin}` CLI not found",
            )

        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "app-server",
                "--stdio",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=SUBPROCESS_STREAM_LIMIT,
                preexec_fn=make_subprocess_preexec(),
            )
            assert proc.stdin and proc.stdout

            async def rpc_call(req_id: int, method: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
                msg = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}) + "\n"
                proc.stdin.write(msg.encode("utf-8"))
                await proc.stdin.drain()
                while True:
                    raw = await read_jsonl_line(proc.stdout)
                    if not raw:
                        return None, "codex app-server closed stdout"
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if parsed.get("id") == req_id:
                        if parsed.get("error"):
                            err_obj = parsed["error"]
                            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
                            return None, str(err_msg or "RPC error")
                        res = parsed.get("result")
                        return (res if isinstance(res, dict) else {}), None

            async def run_sequence() -> ProviderQuotaCard:
                _, init_err = await rpc_call(
                    1, "initialize", {"clientInfo": {"name": "agent-tunnel", "version": "0.1.0"}}
                )
                if init_err:
                    return ProviderQuotaCard(
                        provider="codex",
                        display_name="Codex",
                        status="error",
                        error=init_err[:140],
                    )
                account_res, _ = await rpc_call(2, "account/read", {})
                rate_res, rate_err = await rpc_call(
                    3, "account/rateLimits/read", {"excludeResetCreditDetails": False}
                )
                usage_res, _ = await rpc_call(4, "account/usage/read", {})

                if rate_res is None and account_res is None:
                    err_low = (rate_err or "").lower()
                    if "auth" in err_low or "login" in err_low or "unauthorized" in err_low:
                        return ProviderQuotaCard(
                            provider="codex",
                            display_name="Codex",
                            status="unauthenticated",
                            error="Not signed in — run `codex login` on host",
                        )
                    return ProviderQuotaCard(
                        provider="codex",
                        display_name="Codex",
                        status="error",
                        error=(rate_err or "Failed to read Codex rate limits")[:140],
                    )

                card = parse_codex_quota_payloads(
                    account_res=account_res,
                    rate_limits_res=rate_res,
                    usage_res=usage_res,
                )
                if rate_res is None and rate_err and card.status == "ok" and not card.groups and card.plan != "API Key":
                    card = card.model_copy(update={"status": "error", "error": rate_err[:140]})
                return card

            return await asyncio.wait_for(run_sequence(), timeout=self.settings.quota_probe_timeout_sec)
        except asyncio.TimeoutError:
            return ProviderQuotaCard(
                provider="codex",
                display_name="Codex",
                status="error",
                error="Timed out querying Codex quota",
            )
        except Exception as exc:
            logger.debug("Codex quota probe failed: %s", exc, exc_info=True)
            return ProviderQuotaCard(
                provider="codex",
                display_name="Codex",
                status="error",
                error=str(exc)[:140],
            )
        finally:
            if proc is not None:
                if proc.stdin:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                await terminate_process_group(proc, grace_seconds=1.0)

    # -----------------------------------------------------------------------
    # Local GPU / OpenCode Probe (`llama-server` HTTP + `opencode stats`)
    # -----------------------------------------------------------------------

    def _llama_root_url(self) -> str:
        return self.settings.llm_root_url or ""

    async def _probe_llama_http(self) -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]] | None]:
        if not self.settings.llm_configured:
            return False, None, None
        base = self._llama_root_url()
        v1_url = (self.settings.llama_server_url or "").strip().rstrip("/")
        headers = self.settings.llm_auth_headers() or None
        online = False
        health_service: str | None = None
        health_loaded: bool | None = None
        try:
            health_resp = await self._http_client.get(f"{base}/health", headers=headers)
            if health_resp.status_code == 200:
                online = True
                try:
                    h_body = health_resp.json()
                    if isinstance(h_body, dict):
                        if isinstance(h_body.get("service"), str):
                            health_service = h_body["service"].strip().lower() or None
                        if isinstance(h_body.get("loaded"), bool):
                            health_loaded = h_body["loaded"]
                except Exception:
                    pass
        except httpx.HTTPError:
            online = False

        if not online:
            # Generic OpenAI-compatible fallback (vLLM, Ollama, LiteLLM, remote inference proxy)
            try:
                models_resp = await self._http_client.get(f"{v1_url}/models", headers=headers)
                if models_resp.status_code == 200:
                    online = True
            except httpx.HTTPError:
                return False, None, None

        if not online:
            return False, None, None

        props: dict[str, Any] | None = None
        slots: list[dict[str, Any]] | None = None
        strata_status: dict[str, Any] | None = None
        try:
            props_resp, slots_resp, status_resp = await asyncio.gather(
                self._http_client.get(f"{base}/props", headers=headers),
                self._http_client.get(f"{base}/slots", headers=headers),
                self._http_client.get(f"{base}/v1/status", headers=headers),
                return_exceptions=True,
            )
            if isinstance(props_resp, httpx.Response) and props_resp.status_code == 200:
                parsed = props_resp.json()
                if isinstance(parsed, dict):
                    props = parsed
            if isinstance(slots_resp, httpx.Response) and slots_resp.status_code == 200:
                parsed_slots = slots_resp.json()
                if isinstance(parsed_slots, list):
                    slots = parsed_slots
            if isinstance(status_resp, httpx.Response) and status_resp.status_code == 200:
                parsed_status = status_resp.json()
                if isinstance(parsed_status, dict):
                    strata_status = parsed_status
        except Exception:
            pass
        if health_service or health_loaded is not None or strata_status is not None:
            props = dict(props or {})
            if health_service:
                props.setdefault("service", health_service)
            if health_loaded is not None:
                props["strata_loaded"] = health_loaded
            if strata_status is not None:
                props["strata_status"] = strata_status
                if isinstance(strata_status.get("loaded"), bool):
                    props.setdefault("strata_loaded", strata_status["loaded"])
        return True, props, slots

    async def _probe_opencode_stats(self) -> dict[str, Any] | None:
        exe = _resolve_executable(self.settings.opencode_bin)
        if not exe:
            return None
        opencode_root = self.settings.effective_data_dir / "opencode"
        if not (opencode_root / "data").exists():
            return None

        env = os.environ.copy()
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            env.pop(k, None)
        env["NO_PROXY"] = "127.0.0.1,localhost"
        env["XDG_CONFIG_HOME"] = str(opencode_root / "config")
        env["XDG_DATA_HOME"] = str(opencode_root / "data")
        env["XDG_CACHE_HOME"] = str(opencode_root / "cache")
        env["XDG_STATE_HOME"] = str(opencode_root / "state")

        proc: asyncio.subprocess.Process | None = None
        try:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "stats",
                "--json",
                "--models",
                "--cost",
                "--standalone",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                preexec_fn=make_subprocess_preexec(),
            )
            stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            if proc.returncode != 0:
                return None
            return _extract_json_object(stdout_b.decode("utf-8", errors="replace"))
        except asyncio.TimeoutError:
            if proc is not None:
                await terminate_process_group(proc, grace_seconds=1.0)
            return None
        except Exception:
            return None

    @staticmethod
    def _decompress_dsh_session_text(path: Path) -> str | None:
        try:
            raw = path.read_bytes()
        except OSError:
            return None
        if path.suffix != ".zstd":
            return raw.decode("utf-8", errors="replace")
        try:
            from compression import zstd as _stdlib_zstd  # type: ignore[import-not-found]

            return _stdlib_zstd.decompress(raw).decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            import zstandard as _zstd  # type: ignore[import-not-found]

            return _zstd.ZstdDecompressor().decompress(raw).decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            import subprocess

            proc = subprocess.run(
                ["zstd", "-dc", str(path)],
                capture_output=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout.decode("utf-8", errors="replace")
        except Exception:
            pass
        return None

    def _scan_dsh_stats_sync(self) -> dict[str, Any] | None:
        sessions_root = self.settings.effective_data_dir / "dsh" / "home" / "sessions"
        if not sessions_root.is_dir():
            return None

        session_files: list[Path] = []
        for pattern in ("*/*/session*.jsonl.zstd", "*/*/session*.jsonl"):
            session_files.extend(sessions_root.glob(pattern))
        if not session_files:
            return None

        total_input = 0
        total_output = 0
        total_cache_read = 0
        counted_sessions = 0
        seen_keys: set[str] = set()

        for path in session_files:
            try:
                st = path.stat()
            except OSError:
                continue
            key = str(path)
            seen_keys.add(key)
            cached = self._dsh_file_cache.get(key)
            if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                file_stats = cached[2]
            else:
                text = self._decompress_dsh_session_text(path)
                if text is None:
                    continue
                f_in = 0
                f_out = 0
                f_cache = 0
                f_msgs = 0
                for line in text.splitlines():
                    if '"assistant/message"' not in line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(obj, dict) or obj.get("type") != "assistant/message":
                        continue
                    data = obj.get("data")
                    if not isinstance(data, dict):
                        continue
                    f_msgs += 1
                    usage = data.get("usage")
                    if isinstance(usage, dict):
                        f_in += int(usage.get("inputTokens") or 0)
                        f_out += int(usage.get("outputTokens") or 0)
                        f_cache += int(usage.get("cacheReadTokens") or 0)
                file_stats = {
                    "input": f_in,
                    "output": f_out,
                    "cache_read": f_cache,
                    "msgs": f_msgs,
                }
                self._dsh_file_cache[key] = (st.st_mtime_ns, st.st_size, file_stats)

            if file_stats["msgs"] > 0:
                counted_sessions += 1
                total_input += file_stats["input"]
                total_output += file_stats["output"]
                total_cache_read += file_stats["cache_read"]

        for stale in list(self._dsh_file_cache.keys()):
            if stale not in seen_keys:
                self._dsh_file_cache.pop(stale, None)

        return {
            "sessions": counted_sessions,
            "tokens": {
                "input": total_input,
                "output": total_output,
                "reasoning": 0,
                "cache": {"read": total_cache_read},
            },
        }

    async def _probe_dsh_stats(self) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._scan_dsh_stats_sync)

    async def _probe_local_gpu(self) -> ProviderQuotaCard:
        local_provider = self.settings.effective_local_provider
        if not self.settings.llm_configured:
            return ProviderQuotaCard(
                provider=local_provider,
                display_name="External LLM",
                status="unavailable",
                unlimited=True,
                plan="OpenAI-compatible",
                subtitle="Not configured",
                error="Set [llm].base_url in agent-tunnel.toml to attach an external LLM",
            )
        stats_coro = (
            self._probe_dsh_stats()
            if local_provider == "dsh"
            else self._probe_opencode_stats()
        )
        (online, props, slots), local_stats = await asyncio.gather(
            self._probe_llama_http(),
            stats_coro,
        )
        gpu_snap = self.gpu_scheduler.snapshot() if self.gpu_scheduler is not None else None
        detected_backend = (
            str(props.get("service") or "").strip().lower()
            if isinstance(props, dict) and props.get("service")
            else self.settings.llm_backend
        )
        return parse_local_gpu_quota_payloads(
            configured_model=self.settings.llama_model_name,
            configured_context_limit=self.settings.llama_context_limit,
            llama_online=online,
            props=props,
            slots=slots,
            opencode_stats=local_stats,
            gpu_snapshot=gpu_snap,
            backend=detected_backend or "llama",
            provider=local_provider,
        )
