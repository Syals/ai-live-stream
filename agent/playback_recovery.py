"""播放监控的本地审计与异常恢复上下文。

状态写入用户 LocalAppData，而非源码目录或浏览器 profile。文件只保存可复核的
播放器事实与脱敏后的网络 URL，绝不写 cookie、请求 query 或响应正文。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

SCHEMA_VERSION = 1
MAX_NETWORK_FAILURES = 20
MAX_INTERRUPTION_HISTORY = 20


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_runtime_directory() -> Path:
    local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return local_app_data / "ai-live-stream"


def default_state_path() -> Path:
    """项目外的单用户运行状态位置；可由测试/宿主显式覆盖。"""
    return default_runtime_directory() / "playback-recovery.json"


def default_debug_log_path() -> Path:
    return default_runtime_directory() / "playback-debug.log"


def safe_url(url: str | None) -> str | None:
    """去掉 query/fragment，避免把 CDN 签名或临时 token 写入审计文件。"""
    if not isinstance(url, str) or not url:
        return None
    parsed = urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


class RecoveryStore:
    """原子保存最新监控事实及有限的中断历史。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_state_path()

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"schema_version": SCHEMA_VERSION, "interruptions": []}
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            return {"schema_version": SCHEMA_VERSION, "interruptions": []}
        if not isinstance(data.get("interruptions"), list):
            data["interruptions"] = []
        return data

    def save(self, state: dict[str, Any]) -> None:
        payload = {**state, "schema_version": SCHEMA_VERSION, "updated_at": utc_now()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def record_monitor(self, monitor: dict[str, Any]) -> None:
        state = self.load()
        state["active_monitor"] = monitor
        self.save(state)

    def record_interruption(self, interruption: dict[str, Any]) -> None:
        state = self.load()
        state["active_monitor"] = None
        state["last_interruption"] = interruption
        history = [*state.get("interruptions", []), interruption]
        state["interruptions"] = history[-MAX_INTERRUPTION_HISTORY:]
        self.save(state)

    def recovery_target(self, *, provider: str, viewing_profile: str | None) -> dict[str, Any] | None:
        interruption = self.load().get("last_interruption")
        if not isinstance(interruption, dict):
            return None
        if interruption.get("provider") != provider:
            return None
        if interruption.get("viewing_profile") != viewing_profile:
            return None
        if interruption.get("recovery_status", "pending") not in ("pending", "attempting"):
            return None
        detail_url = interruption.get("detail_url")
        if not isinstance(detail_url, str) or not detail_url:
            return None
        return interruption

    def mark_recovery_started(self, *, provider: str, viewing_profile: str | None) -> None:
        state = self.load()
        interruption = state.get("last_interruption")
        if not isinstance(interruption, dict):
            return
        if interruption.get("provider") != provider or interruption.get("viewing_profile") != viewing_profile:
            return
        interruption["recovery_attempted_at"] = utc_now()
        interruption["recovery_status"] = "attempting"
        state["last_interruption"] = interruption
        self.save(state)

    def mark_recovery_succeeded(self, *, provider: str, viewing_profile: str | None) -> None:
        state = self.load()
        interruption = state.get("last_interruption")
        if not isinstance(interruption, dict):
            return
        if interruption.get("provider") != provider or interruption.get("viewing_profile") != viewing_profile:
            return
        if interruption.get("recovery_status") != "attempting":
            return
        interruption["recovery_status"] = "resumed"
        interruption["recovery_succeeded_at"] = utc_now()
        state["last_interruption"] = interruption
        self.save(state)
