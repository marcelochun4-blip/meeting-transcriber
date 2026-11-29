"""macOS 알림. macOS 가 아니거나 비활성이면 아무것도 하지 않는다."""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys

log = logging.getLogger("notify")

_enabled = True


def configure(cfg: dict) -> None:
    global _enabled
    _enabled = bool(cfg.get("notify", {}).get("enabled", True))


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def send(title: str, message: str) -> None:
    if not _enabled or sys.platform != "darwin" or not shutil.which("osascript"):
        return
    script = f'display notification "{_esc(message[:200])}" with title "{_esc(title)}"'
    try:
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        log.debug("알림 실패: %s", e)
