"""Activity-aware PowerManager for Sleep-on-Idle, RTC/Pi wakeup sync, and RAM-tmpfs warm VRAM."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from backend.config import Settings
from backend.linux_supervisor import SleepInhibitor, make_subprocess_preexec, terminate_process_group
from backend.models import PowerStatusSnapshot, VramPreserveStatus
from backend.store import EventStore

logger = logging.getLogger(__name__)

_GIB = 1024.0 ** 3
_META_KEEP_AWAKE_UNTIL = "power.keep_awake_until"
_PREPARE_DEDUP_SEC = 15.0
_RESUME_DEDUP_SEC = 30.0


def derive_wake_schedule_url(wake_service_url: str | None, override: str | None = None) -> str | None:
    """Derive the Pi companion `/schedule` sync URL under the mounted `/wake` Tailscale Serve path."""
    if override and override.strip():
        return override.strip()
    if not wake_service_url or not wake_service_url.strip():
        return None
    raw = wake_service_url.strip().rstrip("/")
    if raw.endswith("/schedule"):
        return raw
    return raw + "/schedule"


def derive_gateway_internal_url(
    gateway_base_url: str | None, wake_service_url: str | None, subpath: str
) -> str | None:
    """Derive a gateway internal-worker URL from gateway base or legacy wake URL."""
    base: str | None = None
    if gateway_base_url and str(gateway_base_url).strip():
        base = str(gateway_base_url).strip().rstrip("/")
    elif wake_service_url and str(wake_service_url).strip():
        raw = str(wake_service_url).strip().rstrip("/")
        if raw.endswith("/wake/schedule"):
            base = raw[: -len("/wake/schedule")].rstrip("/")
        elif raw.endswith("/wake"):
            base = raw[: -len("/wake")].rstrip("/")
        else:
            base = raw
    if not base:
        return None
    return f"{base}/internal/worker/{str(subpath).lstrip('/')}"


def read_mem_available_gib(meminfo_path: Path = Path("/proc/meminfo")) -> float | None:
    """Parse MemAvailable from Linux /proc/meminfo in GiB."""
    try:
        text = meminfo_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    m = re.search(r"^MemAvailable:\s+(\d+)\s+kB", text, re.MULTILINE)
    if not m:
        return None
    return round((int(m.group(1)) * 1024.0) / _GIB, 2)


def read_nvidia_preserve_params(
    params_path: Path = Path("/proc/driver/nvidia/params"),
) -> tuple[bool, str | None]:
    """Read live PreserveVideoMemoryAllocations and TemporaryFilePath from NVIDIA kernel driver."""
    try:
        text = params_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False, None
    preserve = False
    temp_path: str | None = None
    for line in text.splitlines():
        if line.startswith("PreserveVideoMemoryAllocations:"):
            val = line.split(":", 1)[1].strip()
            preserve = val == "1"
        elif line.startswith("TemporaryFilePath:"):
            val = line.split(":", 1)[1].strip().strip('"').strip("'")
            temp_path = val or None
    return preserve, temp_path


def inspect_tmpfs_mount(
    mount_path: Path,
    mounts_path: Path = Path("/proc/mounts"),
) -> tuple[bool, float | None]:
    """Check whether mount_path is mounted as tmpfs and return (is_tmpfs, total_size_gib)."""
    target = str(mount_path)
    is_tmpfs = False
    try:
        for line in mounts_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[1] == target and parts[2] == "tmpfs":
                is_tmpfs = True
                break
    except OSError:
        return False, None
    if not is_tmpfs:
        return False, None
    try:
        st = os.statvfs(target)
        size_gib = round((st.f_frsize * st.f_blocks) / _GIB, 2)
        return True, size_gib
    except OSError:
        return True, None


async def probe_total_vram_used_gib() -> float | None:
    """Query total GPU VRAM allocated across all NVIDIA GPUs via nvidia-smi."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            nvidia_smi,
            "--query-gpu=memory.used",
            "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=3.0)
        if proc.returncode != 0:
            return None
        total_mib = 0.0
        for line in out.decode("utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line:
                total_mib += float(line)
        return round(total_mib / 1024.0, 2)
    except Exception:
        return None


def write_rtc_wakealarm(wake_epoch: int | None, path: Path = Path("/sys/class/rtc/rtc0/wakealarm")) -> bool:
    """Program Linux hardware RTC wakealarm (clears previous alarm first per kernel ABI)."""
    try:
        path.write_text("0\n", encoding="utf-8")
        if wake_epoch is not None and wake_epoch > 0:
            path.write_text(f"{int(wake_epoch)}\n", encoding="utf-8")
        return True
    except OSError as exc:
        logger.warning("Could not write RTC wakealarm at %s: %s", path, exc)
        return False


class PowerManager:
    """Coordinates idle sleep eligibility, pre-sleep RTC/Pi sync, warm VRAM guardrails, and resume grace."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: EventStore,
        sleep_inhibitor: SleepInhibitor,
        on_resume: Callable[[], Awaitable[None]] | None = None,
        on_before_sleep: Callable[[int | None], Awaitable[bool | None]] | None = None,
        http_client: httpx.AsyncClient | None = None,
        now_fn: Callable[[], float] | None = None,
        mono_fn: Callable[[], float] | None = None,
        local_activity_checker: Callable[[], Awaitable[list[str]]] | None = None,
        suspend_runner: Callable[[], Awaitable[bool]] | None = None,
        vram_probe: Callable[[], Awaitable[VramPreserveStatus]] | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.sleep_inhibitor = sleep_inhibitor
        self.on_resume = on_resume
        self.on_before_sleep = on_before_sleep
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(timeout=3.0)
        self._now = now_fn or time.time
        self._mono = mono_fn or time.monotonic
        self._local_activity_checker = local_activity_checker or self._default_check_local_activity
        self._suspend_runner = suspend_runner or self._default_trigger_suspend
        self._vram_probe = vram_probe or self._default_probe_vram_preserve

        now = self._now()
        mono = self._mono()
        self._last_activity_at: float = now
        self._last_activity_reason: str = "startup"
        self._last_wake_at: float | None = None
        self._keep_awake_until: float | None = None
        self._local_desktop_was_unlocked: bool = False
        self._local_locked_at: float | None = None
        self._suspend_in_progress: bool = False
        self._last_suspend_attempt_at: float = 0.0

        self._policy_epoch: int = 0
        self._lifecycle_lock = asyncio.Lock()
        self._last_prepare_cache: tuple[float, float, dict[str, Any]] | None = None
        self._last_resume_wall: float | None = None
        self._last_resume_mono: float | None = None
        self._monitor_last_wall: float = now
        self._monitor_last_mono: float = mono

        self._monitor_task: asyncio.Task[None] | None = None
        self._dbus_task: asyncio.Task[None] | None = None
        self._strata_reload_task: asyncio.Task[None] | None = None
        self._dbus_proc: asyncio.subprocess.Process | None = None
        self._last_vram_cache: tuple[float, VramPreserveStatus] | None = None
        self._shutting_down = False

    def record_user_activity(self, reason: str = "user_action") -> None:
        """Reset remote inactivity timer on real user mutations (never on passive polls/heartbeats)."""
        self._last_activity_at = self._now()
        self._last_activity_reason = reason
        self._policy_epoch += 1

    def set_keep_awake(
        self, duration_sec: int | None, *, extend: bool = False
    ) -> float | None:
        """Hold or extend a manual Keep-Awake override (capped at 24h); pass 0 or None to clear."""
        self._policy_epoch += 1
        if not duration_sec or duration_sec <= 0:
            self._keep_awake_until = None
            return None
        now = self._now()
        max_until = now + 86400.0
        base = max(now, self._keep_awake_until or 0.0) if extend else now
        self._keep_awake_until = min(base + int(duration_sec), max_until)
        self.record_user_activity("keep_awake")
        return self._keep_awake_until

    async def set_keep_awake_async(
        self, duration_sec: int | None, *, extend: bool = False
    ) -> float | None:
        """Update Keep-Awake, persist to SQLite across restarts, and immediately acquire OS lock if active."""
        until = self.set_keep_awake(duration_sec, extend=extend)
        try:
            await self.store.set_meta(_META_KEEP_AWAKE_UNTIL, until)
        except Exception:
            logger.warning("Could not persist Keep-Awake state to SQLite", exc_info=True)
        if until is not None:
            await self.sleep_inhibitor.acquire("__power_policy__")
        return until

    async def load_persisted_state(self) -> None:
        """Restore any unexpired Keep-Awake hold persisted in SQLite before a server restart."""
        try:
            saved = await self.store.get_meta(_META_KEEP_AWAKE_UNTIL)
        except Exception:
            logger.warning("Could not read persisted Keep-Awake state from SQLite", exc_info=True)
            return
        if saved is None:
            return
        try:
            until = float(saved)
        except (TypeError, ValueError):
            await self.store.set_meta(_META_KEEP_AWAKE_UNTIL, None)
            return
        now = self._now()
        if math.isfinite(until) and until > now:
            self._keep_awake_until = until
            self._policy_epoch += 1
            await self.sleep_inhibitor.acquire("__power_policy__")
            logger.info(
                "Restored persisted Keep-Awake hold (%.1f min remaining)",
                (until - now) / 60.0,
            )
        else:
            await self.store.set_meta(_META_KEEP_AWAKE_UNTIL, None)

    def start(self) -> None:
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(self._monitor_loop())
        if self._dbus_task is None or self._dbus_task.done():
            self._dbus_task = asyncio.create_task(self._dbus_prepare_for_sleep_loop())

    async def shutdown(self) -> None:
        self._shutting_down = True
        for task in (self._monitor_task, self._dbus_task, self._strata_reload_task):
            if task and not task.done():
                task.cancel()
        if self._dbus_proc is not None:
            proc = self._dbus_proc
            self._dbus_proc = None
            await terminate_process_group(proc, grace_seconds=1.0)
        tasks = [t for t in (self._monitor_task, self._dbus_task, self._strata_reload_task) if t is not None]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.sleep_inhibitor.release("__power_policy__")
        if self._owns_http:
            await self._http.aclose()

    # -----------------------------------------------------------------------
    # Strata Lifecycle Helpers (Pre-Sleep Unload / Optional Wake Reload)
    # -----------------------------------------------------------------------

    def _strata_root_url(self) -> str | None:
        raw = (self.settings.llama_server_url or "").strip().rstrip("/")
        if not raw:
            return None
        if raw.endswith("/v1"):
            raw = raw[:-3].rstrip("/")
        return raw

    def _is_strata_backend(self) -> bool:
        return (
            bool(self.settings.llm_configured)
            and (self.settings.llm_backend or "").strip().lower() == "strata"
        )

    def _should_unload_strata_on_sleep(self) -> bool:
        return self._is_strata_backend() and bool(self.settings.power_strata_unload_on_sleep)

    def _strata_headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.settings.llama_api_key:
            headers["Authorization"] = f"Bearer {self.settings.llama_api_key}"
        return headers

    async def _probe_strata_loaded(self) -> bool | None:
        root = self._strata_root_url()
        if not root:
            return None
        try:
            res = await self._http.get(
                f"{root}/health",
                headers=self._strata_headers(json_body=False) or None,
                timeout=2.0,
            )
            if res.status_code != 200:
                return None
            body = res.json()
            if isinstance(body, dict) and isinstance(body.get("loaded"), bool):
                return body["loaded"]
        except Exception:
            return None
        return None

    async def unload_strata_for_sleep(self) -> dict[str, Any]:
        """Ask Strata to cleanly unload its GPU VRAM + host RAM expert store before S3 suspend."""
        if not self._should_unload_strata_on_sleep():
            return {"applicable": False, "unloaded": None, "status": None}
        root = self._strata_root_url()
        if not root:
            return {"applicable": False, "unloaded": None, "status": None}

        if self._strata_reload_task and not self._strata_reload_task.done():
            self._strata_reload_task.cancel()

        wait_sec = max(1, int(round(float(self.settings.power_strata_unload_wait_sec))))
        url = f"{root}/unload?wait={wait_sec}"
        try:
            res = await self._http.post(
                url,
                json={},
                headers=self._strata_headers(json_body=True),
                timeout=max(5.0, float(wait_sec) + 10.0),
            )
            body = res.json() if res.content else {}
            status = str(body.get("status") or "").strip() if isinstance(body, dict) else ""
            if res.status_code == 200 and status in ("unloaded", "not loaded"):
                self._last_vram_cache = None
                logger.info("Strata pre-sleep unload succeeded (status=%s)", status)
                return {"applicable": True, "unloaded": True, "status": status}
            if res.status_code == 409 or status == "busy":
                logger.warning("Strata pre-sleep unload returned busy (HTTP %s)", res.status_code)
                return {"applicable": True, "unloaded": False, "status": "busy"}
            logger.warning(
                "Strata pre-sleep unload returned unexpected response (HTTP %s, status=%s)",
                res.status_code,
                status or "unknown",
            )
            return {
                "applicable": True,
                "unloaded": False,
                "status": status or f"http_{res.status_code}",
            }
        except httpx.ConnectError:
            logger.debug("Strata pre-sleep unload skipped: endpoint %s unreachable (offline)", root)
            return {"applicable": True, "unloaded": None, "status": "offline"}
        except Exception as exc:
            logger.warning("Strata pre-sleep unload failed: %s", exc)
            return {"applicable": True, "unloaded": False, "status": "error"}

    def _schedule_strata_reload(self) -> None:
        if not self._is_strata_backend() or not self.settings.power_strata_reload_on_wake:
            return
        if self._strata_reload_task and not self._strata_reload_task.done():
            return
        self._strata_reload_task = asyncio.create_task(self._run_strata_reload())

    async def _run_strata_reload(self) -> None:
        root = self._strata_root_url()
        if not root:
            return
        try:
            logger.info("Triggering eager background Strata POST /load after system resume")
            res = await self._http.post(
                f"{root}/load",
                json={},
                headers=self._strata_headers(json_body=True),
                timeout=180.0,
            )
            self._last_vram_cache = None
            if res.status_code == 200:
                logger.info("Strata post-resume reload completed (HTTP 200)")
            else:
                logger.warning("Strata post-resume reload returned HTTP %s", res.status_code)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("Strata post-resume reload failed: %s", exc)

    # -----------------------------------------------------------------------
    # Status & Eligibility Evaluation
    # -----------------------------------------------------------------------

    async def get_status(self, *, include_local_check: bool = True) -> PowerStatusSnapshot:
        now = self._now()
        blockers: list[str] = []

        # 1. Active / queued agents
        agents = await self.store.list_agents()
        active_agents = [a for a in agents if a.state in ("RUNNING", "QUEUED")]
        if active_agents:
            blockers.append(f"active_agents:{len(active_agents)}")

        # 2. Fresh approval gates (within approval grace window so overnight gates don't block forever)
        pending_gates = await self.store.list_pending_gates()
        fresh_gates = [
            g
            for g in pending_gates
            if (now - float(g.created_at)) < float(self.settings.power_approval_grace_sec)
        ]
        if fresh_gates:
            blockers.append(f"pending_approval:{len(fresh_gates)}")

        # 3. Manual Keep-Awake override
        if self._keep_awake_until is not None:
            if now < self._keep_awake_until:
                blockers.append("keep_awake")
            else:
                self._keep_awake_until = None
                try:
                    await self.store.set_meta(_META_KEEP_AWAKE_UNTIL, None)
                except Exception:
                    pass

        # 4. Post-wake grace window
        if self._last_wake_at is not None and (now - self._last_wake_at) < float(
            self.settings.power_wake_grace_sec
        ):
            blockers.append("wake_grace")

        # 5. Earliest pending scheduled wakeup
        schedules = await self.store.list_scheduled_events(only_pending=True)
        next_wake_at: float | None = min((s.run_at for s in schedules), default=None)
        if next_wake_at is not None and (next_wake_at - now) < float(
            self.settings.power_min_sleep_window_sec
        ):
            blockers.append("upcoming_schedule")

        # 6. Local desktop activity / external OS sleep block locks + post-lock grace window
        if include_local_check and self.settings.power_check_local_activity:
            local_blockers = await self._local_activity_checker()
            blockers.extend(local_blockers)
            if "local_desktop_unlocked" in local_blockers:
                self._local_desktop_was_unlocked = True
                self._local_locked_at = None
            elif self._local_desktop_was_unlocked:
                self._local_desktop_was_unlocked = False
                self._local_locked_at = now

        if self._local_locked_at is not None:
            lock_grace_sec = max(0, int(self.settings.power_lock_grace_sec))
            if lock_grace_sec > 0 and (now - self._local_locked_at) < float(lock_grace_sec):
                blockers.append("lock_grace")
            else:
                self._local_locked_at = None

        idle_seconds = max(0, int(now - self._last_activity_at))
        remaining_idle = max(0, int(self.settings.power_idle_timeout_sec) - idle_seconds)
        if remaining_idle > 0:
            blockers.append("idle_grace")

        vram_status = await self._get_cached_vram_status()
        if vram_status.ram_safe_for_warm_suspend is False:
            blockers.append("ram_headroom_low")

        can_sleep_now = (
            self.settings.power_auto_sleep_enabled
            and not blockers
            and not self._suspend_in_progress
        )

        # Compute countdown if only waiting on soft timers (idle/wake/keep_awake/lock_grace)
        hard_blockers = [
            b
            for b in blockers
            if b not in ("idle_grace", "wake_grace", "keep_awake", "lock_grace")
        ]
        seconds_until_sleep: int | None = None
        if self.settings.power_auto_sleep_enabled and not hard_blockers:
            waits = [remaining_idle]
            if self._last_wake_at is not None:
                waits.append(max(0, int(self.settings.power_wake_grace_sec - (now - self._last_wake_at))))
            if self._keep_awake_until is not None:
                waits.append(max(0, int(self._keep_awake_until - now)))
            if self._local_locked_at is not None and self.settings.power_lock_grace_sec > 0:
                waits.append(max(0, int(self.settings.power_lock_grace_sec - (now - self._local_locked_at))))
            seconds_until_sleep = max(waits)

        return PowerStatusSnapshot(
            auto_sleep_enabled=self.settings.power_auto_sleep_enabled,
            sleep_inhibited=self.sleep_inhibitor.is_inhibited,
            can_auto_sleep_now=can_sleep_now,
            idle_timeout_sec=self.settings.power_idle_timeout_sec,
            idle_seconds=idle_seconds,
            seconds_until_sleep=seconds_until_sleep,
            keep_awake_until=self._keep_awake_until,
            last_activity_at=self._last_activity_at,
            last_activity_reason=self._last_activity_reason,
            last_wake_at=self._last_wake_at,
            next_scheduled_wake_at=next_wake_at,
            blockers=blockers,
            wake_service_url=self.settings.wake_service_url,
            # Never serialize shared gateway/wake secrets in public power/fleet status payloads.
            wake_service_token=None,
            vram_preserve=vram_status,
        )

    # -----------------------------------------------------------------------
    # Pre-Sleep, Manual Sleep, and Post-Resume Hooks
    # -----------------------------------------------------------------------

    async def prepare_for_sleep(self) -> dict[str, Any]:
        """Run atomic pre-sleep housekeeping (deduplicated across monitor + D-Bus PrepareForSleep)."""
        async with self._lifecycle_lock:
            now = self._now()
            mono = self._mono()
            if self._last_prepare_cache is not None:
                prev_wall, prev_mono, prev_res = self._last_prepare_cache
                if (
                    0.0 <= (now - prev_wall) < _PREPARE_DEDUP_SEC
                    and 0.0 <= (mono - prev_mono) < _PREPARE_DEDUP_SEC
                ):
                    logger.debug(
                        "Skipping duplicate prepare_for_sleep within %.1fs dedup window",
                        _PREPARE_DEDUP_SEC,
                    )
                    return dict(prev_res)

            self._policy_epoch += 1
            schedules = await self.store.list_scheduled_events(only_pending=True)
            next_due = min((s.run_at for s in schedules), default=None)
            wake_epoch: int | None = None
            if next_due is not None:
                wake_epoch = max(int(now) + 15, int(next_due - self.settings.power_rtc_lead_sec))

            rtc_ok = write_rtc_wakealarm(wake_epoch, path=self.settings.power_rtc_wakealarm_path)

            # Send a single non-redundant pre-sleep signal to the Edge Gateway / Pi:
            # 1. Prefer live outbound WSS tunnel (`worker_sleeping` carries `next_wake_at`),
            # 2. Else HTTP POST `/internal/worker/sleeping` when Gateway is configured,
            # 3. Else legacy standalone Pi `/wake/schedule` webhook.
            tunnel_notified = False
            if self.on_before_sleep is not None:
                try:
                    tunnel_notified = bool(await self.on_before_sleep(wake_epoch))
                except Exception:
                    logger.debug("PowerManager on_before_sleep callback failed", exc_info=True)

            gateway_notified = tunnel_notified
            pi_synced = tunnel_notified
            if not tunnel_notified:
                if self.settings.gateway_base_url and self.settings.gateway_base_url.strip():
                    gateway_notified = await self._post_gateway_internal(
                        "sleeping", {"next_wake_at": wake_epoch}
                    )
                    pi_synced = gateway_notified
                else:
                    pi_synced = await self._sync_schedule_to_pi(wake_epoch)
            strata_res = await self.unload_strata_for_sleep()
            vram = await self._get_cached_vram_status(force=True)
            logger.info(
                "Pre-sleep prepared: next_due=%s wake_epoch=%s rtc_ok=%s pi_synced=%s gateway_notified=%s tmpfs_mounted=%s strata_unload=%s",
                next_due,
                wake_epoch,
                rtc_ok,
                pi_synced,
                gateway_notified,
                vram.tmpfs_mounted,
                strata_res["status"],
            )
            result = {
                "next_due_at": next_due,
                "wake_epoch": wake_epoch,
                "rtc_armed": rtc_ok,
                "pi_synced": pi_synced,
                "gateway_notified": bool(gateway_notified),
                "strata_unloaded": strata_res["unloaded"],
                "strata_unload_status": strata_res["status"],
                "vram_preserve": vram.model_dump(),
            }
            self._last_prepare_cache = (now, mono, result)
            return dict(result)

    async def handle_resume(self) -> None:
        """Acquire post-wake protection grace window and wake the scheduled-events loop (deduplicated)."""
        async with self._lifecycle_lock:
            now_wall = self._now()
            now_mono = self._mono()
            if (
                self._last_resume_wall is not None
                and self._last_resume_mono is not None
                and 0.0 <= (now_wall - self._last_resume_wall) < _RESUME_DEDUP_SEC
                and 0.0 <= (now_mono - self._last_resume_mono) < _RESUME_DEDUP_SEC
            ):
                logger.debug(
                    "Ignoring duplicate system resume within %.1fs dedup window",
                    _RESUME_DEDUP_SEC,
                )
                return

            self._last_resume_wall = now_wall
            self._last_resume_mono = now_mono
            self._monitor_last_wall = now_wall
            self._monitor_last_mono = now_mono
            self._last_prepare_cache = None
            self._last_wake_at = now_wall
            self._local_locked_at = None
            self._suspend_in_progress = False
            self._last_vram_cache = None
            self.record_user_activity("system_resume")
            await self.sleep_inhibitor.acquire("__power_policy__")
            logger.info(
                "System resume detected; holding wake grace lock for %ds",
                self.settings.power_wake_grace_sec,
            )
            try:
                await self.notify_gateway_hello("resume")
            except Exception:
                logger.debug("Gateway hello on resume failed", exc_info=True)
            if self.on_resume is not None:
                try:
                    await self.on_resume()
                except Exception:
                    logger.exception("Error in PowerManager on_resume callback")
            if self._is_strata_backend() and self.settings.power_strata_reload_on_wake:
                self._schedule_strata_reload()

    async def notify_gateway_hello(self, reason: str = "resume") -> bool:
        """Notify the 24/7 gateway that this worker is awake (best-effort, never raises)."""
        return await self._post_gateway_internal(
            "hello", {"reason": reason, "latest_seq": self.store.latest_seq}
        )

    async def _post_gateway_internal(self, subpath: str, payload: dict[str, Any]) -> bool:
        """POST to the gateway internal worker endpoint; False on error or when unconfigured."""
        gateway_base = self.settings.gateway_base_url
        if not gateway_base or not gateway_base.strip():
            return False
        url = derive_gateway_internal_url(gateway_base, self.settings.wake_service_url, subpath)
        if not url:
            return False
        headers = {"Content-Type": "application/json"}
        token = self.settings.gateway_token or self.settings.wake_service_token
        if token:
            headers["X-Gateway-Token"] = token
            headers["X-Wake-Token"] = token
        try:
            res = await self._http.post(url, json=payload, headers=headers, timeout=2.0)
            return res.status_code < 400
        except httpx.HTTPError as exc:
            logger.debug("Gateway internal post %s skipped (%s): %s", url, subpath, exc)
            return False

    async def request_sleep_now(self, *, force: bool = False) -> dict[str, Any]:
        """Manually sleep the desktop (used by POST /api/v1/power/sleep)."""
        agents = await self.store.list_agents()
        active_agents = [a for a in agents if a.state in ("RUNNING", "QUEUED")]
        if active_agents and not force:
            raise RuntimeError(
                f"Cannot sleep while {len(active_agents)} agent(s) are active (pass force=true to override)"
            )
        prep = await self.prepare_for_sleep()
        if (
            not force
            and self._should_unload_strata_on_sleep()
            and prep.get("strata_unloaded") is False
        ):
            raise RuntimeError(
                f"Strata could not unload before sleep (status={prep.get('strata_unload_status')}); "
                "pass force=true to override"
            )

        async def _delayed_suspend() -> None:
            self._suspend_in_progress = True
            try:
                # Give FastAPI ~0.8s to flush the 200 OK JSON response to the phone
                await asyncio.sleep(0.8)
                await self.sleep_inhibitor.shutdown()
                ok = await self._suspend_runner()
                if not ok:
                    self._suspend_in_progress = False
            except Exception:
                self._suspend_in_progress = False
                logger.exception("Failed executing delayed manual suspend")

        asyncio.create_task(_delayed_suspend())
        return {"ok": True, "sleeping_in_sec": 1, **prep}

    # -----------------------------------------------------------------------
    # Background Loops & Host Probes
    # -----------------------------------------------------------------------

    async def _monitor_loop(self) -> None:
        self._monitor_last_wall = self._now()
        self._monitor_last_mono = self._mono()
        try:
            while not self._shutting_down:
                await asyncio.sleep(max(1.0, float(self.settings.power_poll_interval_sec)))
                try:
                    now_wall = self._now()
                    now_mono = self._mono()
                    # Wall-clock vs monotonic jump detector (>20s skew indicates S3 suspend/resume)
                    wall_delta = now_wall - self._monitor_last_wall
                    mono_delta = now_mono - self._monitor_last_mono
                    self._monitor_last_wall, self._monitor_last_mono = now_wall, now_mono
                    if wall_delta - mono_delta > 20.0:
                        await self.handle_resume()
                        continue

                    epoch_before = self._policy_epoch
                    snap = await self.get_status(include_local_check=True)

                    # Re-check clock skew in case the kernel froze mid-get_status()
                    after_wall = self._now()
                    after_mono = self._mono()
                    if (after_wall - self._monitor_last_wall) - (after_mono - self._monitor_last_mono) > 20.0:
                        self._monitor_last_wall, self._monitor_last_mono = after_wall, after_mono
                        await self.handle_resume()
                        continue

                    # Discard stale snapshot if resume / keep-awake / user activity mutated state mid-poll
                    if self._policy_epoch != epoch_before:
                        continue

                    # Sync SleepInhibitor with remote-policy blockers (so KDE PowerDevil also respects our grace)
                    policy_needs_lock = any(
                        b in snap.blockers
                        for b in ("idle_grace", "wake_grace", "keep_awake", "lock_grace", "upcoming_schedule")
                    ) or any(b.startswith(("active_agents:", "pending_approval:")) for b in snap.blockers)

                    if policy_needs_lock:
                        await self.sleep_inhibitor.acquire("__power_policy__")
                    else:
                        # Serialize release with lifecycle lock + re-check epoch so an overlapping
                        # D-Bus PrepareForSleep(false) resume lock can never be clobbered.
                        async with self._lifecycle_lock:
                            if self._policy_epoch != epoch_before:
                                continue
                            await self.sleep_inhibitor.release("__power_policy__")

                    if snap.can_auto_sleep_now:
                        if self._policy_epoch != epoch_before:
                            continue
                        # Cooldown between suspend attempts if logind rejects (e.g., polkit not configured)
                        if (now_wall - self._last_suspend_attempt_at) < 120.0:
                            continue
                        self._last_suspend_attempt_at = now_wall
                        self._suspend_in_progress = True
                        try:
                            prep = await self.prepare_for_sleep()
                            prep_vram = prep.get("vram_preserve") if isinstance(prep, dict) else None
                            if (
                                self._should_unload_strata_on_sleep()
                                and prep.get("strata_unloaded") is False
                            ):
                                logger.warning(
                                    "Aborting auto-sleep: Strata pre-sleep unload failed/busy (status=%s)",
                                    prep.get("strata_unload_status"),
                                )
                                self._suspend_in_progress = False
                                continue
                            if (
                                isinstance(prep_vram, dict)
                                and prep_vram.get("ram_safe_for_warm_suspend") is False
                            ):
                                logger.warning(
                                    "Aborting auto-sleep: insufficient RAM headroom after pre-sleep prep"
                                )
                                self._suspend_in_progress = False
                                continue
                            await self.sleep_inhibitor.shutdown()
                            ok = await self._suspend_runner()
                            if not ok:
                                self._suspend_in_progress = False
                        except Exception:
                            self._suspend_in_progress = False
                            logger.exception("Auto-sleep attempt failed")
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("PowerManager monitor iteration failed; continuing")
        except asyncio.CancelledError:
            return

    async def _dbus_prepare_for_sleep_loop(self) -> None:
        """Subscribe to systemd-logind PrepareForSleep(bool) via gdbus monitor with auto-reconnect."""
        gdbus = shutil.which("gdbus")
        if not gdbus:
            return
        while not self._shutting_down:
            proc: asyncio.subprocess.Process | None = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    gdbus,
                    "monitor",
                    "--system",
                    "--dest",
                    "org.freedesktop.login1",
                    "--object-path",
                    "/org/freedesktop/login1",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    preexec_fn=make_subprocess_preexec(),
                )
                self._dbus_proc = proc
                assert proc.stdout is not None
                while not self._shutting_down:
                    raw_line = await proc.stdout.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="ignore")
                    if "PrepareForSleep" not in line:
                        continue
                    if "(true,)" in line:
                        await self.prepare_for_sleep()
                    elif "(false,)" in line:
                        await self.handle_resume()
            except asyncio.CancelledError:
                return
            except Exception:
                logger.warning("gdbus PrepareForSleep monitor exited unexpectedly", exc_info=True)
            finally:
                if proc is not None:
                    if self._dbus_proc is proc:
                        self._dbus_proc = None
                    try:
                        await terminate_process_group(proc, grace_seconds=1.0)
                    except Exception:
                        pass
            if not self._shutting_down:
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    return

    async def _sync_schedule_to_pi(self, wake_epoch: int | None) -> bool:
        sync_url = derive_wake_schedule_url(
            self.settings.wake_service_url, self.settings.wake_service_sync_url
        )
        if not sync_url:
            return False
        headers = {"Content-Type": "application/json"}
        if self.settings.wake_service_token:
            headers["X-Wake-Token"] = self.settings.wake_service_token
        try:
            res = await self._http.post(
                sync_url,
                json={"next_wake_at": wake_epoch},
                headers=headers,
                timeout=2.5,
            )
            return res.status_code < 400
        except Exception as exc:
            logger.debug("Pi schedule sync skipped (%s): %s", sync_url, exc)
            return False

    async def _get_cached_vram_status(self, *, force: bool = False) -> VramPreserveStatus:
        now = self._now()
        if not force and self._last_vram_cache and (now - self._last_vram_cache[0]) < 30.0:
            return self._last_vram_cache[1]
        status = await self._vram_probe()
        self._last_vram_cache = (now, status)
        return status

    async def _default_probe_vram_preserve(self) -> VramPreserveStatus:
        preserve, temp_path = read_nvidia_preserve_params()
        tmpfs_path = self.settings.power_vram_tmpfs_path
        tmpfs_mounted, tmpfs_size_gib = inspect_tmpfs_mount(tmpfs_path)
        vram_used_gib = await probe_total_vram_used_gib()
        mem_avail_gib = read_mem_available_gib()

        strata_backend = self._is_strata_backend()
        strata_unload = self._should_unload_strata_on_sleep()
        strata_loaded = await self._probe_strata_loaded() if strata_backend else None

        ram_safe: bool | None = None
        using_tmpfs = bool(temp_path and Path(temp_path) == tmpfs_path and tmpfs_mounted)
        if using_tmpfs and vram_used_gib is not None and mem_avail_gib is not None:
            if strata_unload and strata_loaded is True:
                # Strata releases both GPU VRAM (~45 GiB) and host RAM expert store (~66–74 GiB)
                # via POST /unload before nvidia-suspend.service snapshots remaining desktop VRAM.
                ram_safe = tmpfs_size_gib is None or tmpfs_size_gib >= 2.0
            else:
                headroom = float(self.settings.power_vram_ram_headroom_gib)
                fits_ram = mem_avail_gib >= (vram_used_gib + headroom)
                fits_tmpfs = tmpfs_size_gib is None or tmpfs_size_gib >= (vram_used_gib + 2.0)
                ram_safe = fits_ram and fits_tmpfs

        return VramPreserveStatus(
            configured_temp_path=temp_path,
            preserve_allocations=preserve,
            tmpfs_path=str(tmpfs_path),
            tmpfs_mounted=tmpfs_mounted,
            tmpfs_size_gib=tmpfs_size_gib,
            vram_used_gib=vram_used_gib,
            mem_available_gib=mem_avail_gib,
            ram_safe_for_warm_suspend=ram_safe,
            strata_unload_on_sleep=strata_unload,
            strata_loaded=strata_loaded,
        )

    async def _default_check_local_activity(self) -> list[str]:
        """Protect physically-present local desktop users & external OS inhibitors from auto-sleep."""
        blockers: list[str] = []

        # 1. Check graphical screen lock on KDE/Freedesktop (if unlocked, user is at the desktop!)
        gdbus = shutil.which("gdbus")
        if gdbus and (os.environ.get("DBUS_SESSION_BUS_ADDRESS") or os.environ.get("XDG_RUNTIME_DIR")):
            try:
                proc = await asyncio.create_subprocess_exec(
                    gdbus,
                    "call",
                    "--session",
                    "--dest",
                    "org.freedesktop.ScreenSaver",
                    "--object-path",
                    "/ScreenSaver",
                    "--method",
                    "org.freedesktop.ScreenSaver.GetActive",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
                if proc.returncode == 0:
                    text = out.decode("utf-8", errors="ignore").strip().lower()
                    if "false" in text:
                        blockers.append("local_desktop_unlocked")
            except Exception:
                pass

        # 2. Check external systemd-inhibit sleep block locks (media playback, games, upgrades)
        inhibit_bin = shutil.which("systemd-inhibit")
        if inhibit_bin:
            try:
                proc = await asyncio.create_subprocess_exec(
                    inhibit_bin,
                    "--list",
                    "--no-legend",
                    "--no-pager",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
                if proc.returncode == 0:
                    for line in out.decode("utf-8", errors="ignore").splitlines():
                        cols = line.split()
                        if len(cols) < 6:
                            continue
                        who = cols[0]
                        mode = cols[-1]
                        if who == "agent-tunnel" or mode != "block":
                            continue
                        if any("sleep" in c.split(":") for c in cols[4:-1]):
                            blockers.append(f"os_inhibit:{who}")
            except Exception:
                pass

        return blockers

    async def _default_trigger_suspend(self) -> bool:
        """Request S3 suspend via systemd-logind D-Bus (authorized by Polkit rule)."""
        busctl = shutil.which("busctl")
        if busctl:
            try:
                proc = await asyncio.create_subprocess_exec(
                    busctl,
                    "call",
                    "org.freedesktop.login1",
                    "/org/freedesktop/login1",
                    "org.freedesktop.login1.Manager",
                    "Suspend",
                    "b",
                    "false",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, err = await asyncio.wait_for(proc.communicate(), timeout=10.0)
                if proc.returncode == 0:
                    return True
                logger.warning(
                    "logind Suspend returned %s: %s",
                    proc.returncode,
                    err.decode("utf-8", errors="ignore").strip(),
                )
            except Exception as exc:
                logger.warning("busctl Suspend failed: %s", exc)
        systemctl = shutil.which("systemctl")
        if systemctl:
            try:
                proc = await asyncio.create_subprocess_exec(
                    systemctl,
                    "suspend",
                    "--no-ask-password",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, err = await asyncio.wait_for(proc.communicate(), timeout=10.0)
                if proc.returncode == 0:
                    return True
                logger.warning(
                    "systemctl suspend returned %s: %s",
                    proc.returncode,
                    err.decode("utf-8", errors="ignore").strip(),
                )
            except Exception as exc:
                logger.warning("systemctl suspend failed: %s", exc)
        return False
