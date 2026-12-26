"""First-party JSON-RPC 2.0 ACP driver for `agy acp --stdio` (Antigravity 1.5+)."""

from __future__ import annotations

from typing import Any

from backend.drivers.acp_driver import AcpDriver


class AgyAcpDriver(AcpDriver):
    """Thin Antigravity specialization of the generic `AcpDriver`."""

    def __init__(self, *, agy_bin: str, **kwargs: Any) -> None:
        super().__init__(activity_label="Running Antigravity turn", **kwargs)
        self.agy_bin = agy_bin

    def _build_cmd(self) -> list[str]:
        if self.yolo_mode:
            return [self.agy_bin, "acp", "--stdio", "--dangerously-skip-permissions", *self.extra_args]
        return [self.agy_bin, "acp", "--stdio", "--sandbox", *self.extra_args]

    def _format_start_error(self, exc: Exception) -> Exception | None:
        msg = str(exc)
        if "Authentication required" in msg or "-32000" in msg:
            return RuntimeError(
                "Antigravity (agy) authentication required — desktop keyring may be locked after reboot. "
                "Sign in on the desktop or run `agy login`."
            )
        return None
