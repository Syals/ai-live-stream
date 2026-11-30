"""播放监控的本地审计与异常恢复上下文。

状态写入用户 LocalAppData，而非源码目录或浏览器 profile。文件只保存可复核的
播放器事实与脱敏后的网络 URL，绝不写 cookie、请求 query 或响应正文。
"""

from __future__ import annotations

import json
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

SCHEMA_VERSION = 1
MAX_NETWORK_FAILURES = 20
MAX_INTERRUPTION_HISTORY = 20


def utc_now() -> str:
    """返回当前 UTC 时间的 ISO 8601 字符串，用于审计文件的各个时间戳字段。"""
    return datetime.now(timezone.utc).isoformat()


def default_runtime_directory() -> Path:
    """运行状态根目录：%LOCALAPPDATA%/ai-live-stream（非 Windows 退回 ~/AppData/Local）。"""
    local_app_data = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return local_app_data / "ai-live-stream"


def default_state_path() -> Path:
    """项目外的单用户运行状态位置；可由测试/宿主显式覆盖。"""
    return default_runtime_directory() / "playback-recovery.json"


# 审计日志的落盘布局：``<根目录>/debug-log/current/<四份日志>``。
# 段（一次录制从开始到「宿主停录事件」）是保存单元：``current`` 是正在写的那一段，
# 出事时整目录改名成 ``<北京时间戳>_<事件>[_<会话>]`` 并新建空的 ``current``。
# 目录名带 ``current`` 这一层的关键理由：路径字符串因此**永不变化**，事件回调分发器
# 构造时快照的两个路径、``/v1/debug`` 报出的路径都不需要跨线程同步。
LOG_DIRNAME = "debug-log"
LOG_CURRENT_DIRNAME = "current"


def default_log_root() -> Path:
    """审计日志根目录（``<运行目录>/debug-log``）。

    运行目录的选取规则与改造前完全一致：打包成 exe（PyInstaller 等）时是 exe 同目录，
    便于就地查看；开发态仍写 LOCALAPPDATA，避免把运行时日志塞进源码树。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / LOG_DIRNAME
    return default_runtime_directory() / LOG_DIRNAME


def default_debug_log_path() -> Path:
    """调试日志默认路径：``<运行目录>/debug-log/current/playback-debug.log``。"""
    return default_log_root() / LOG_CURRENT_DIRNAME / "playback-debug.log"


def default_event_log_path() -> Path:
    """事件日志默认路径（与调试日志同目录的 ``playback-events.log``）。

    段截断（``playback_audit.archive_current_segment``）只改目录名，不改文件名，
    所以这里的派生关系在归档前后都成立。

    单独一份的理由：调试日志里的东西是 Agent 视角的采样，而宿主关心的是「我到底
    收到/没收到哪条事件」。合成一份就得拨 debug 开关才能看事件，且 callback 交付
    结果无处落脚；分开后事件流是常开的审计轨迹。
    """
    return default_debug_log_path().with_name("playback-events.log")


def default_requests_log_path() -> Path:
    """命令审计日志默认路径（与调试日志同目录的 ``playback-requests.log``）。

    单独一份的理由来自 2026-11-12 那次事故：`monitor_started` 之后 1.25 秒来了
    `monitor_stopped`，而两份日志都无法回答「这条 stop 是谁、什么时候发的」。
    HTTP 访问日志只进 stderr，冻结成 exe 后就是宿主的管道；命令审计常开落盘，
    记录方法、参数摘要、入队/开始/结束时刻、来源与当时状态。
    """
    return default_debug_log_path().with_name("playback-requests.log")


def default_faults_log_path() -> Path:
    """故障日志默认路径（与调试日志同目录的 ``playback-faults.log``）。

    只写「程序无法自行继续」的时刻：播放中断、人工介入、命令失败/超时、未捕获异常。
    与调试日志分开的理由：调试开关默认是关的，而故障现场必须常开、且不能被
    每秒几十条的采样洪水挤掉。
    """
    return default_debug_log_path().with_name("playback-faults.log")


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
        """指定状态文件路径（默认为项目外运行目录）；RLock 保护读改写序列。"""
        self.path = path or default_state_path()
        self._lock = threading.RLock()

    def load(self) -> dict[str, Any]:
        """读取状态文件；文件缺失/损坏或 schema 版本不符时返回空骨架，
        interruptions 字段缺失时补为空列表。任何失败都不抛异常。"""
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
        """原子写入：先写 .tmp 再 replace，附带 schema 版本与 updated_at 时间戳。"""
        payload = {**state, "schema_version": SCHEMA_VERSION, "updated_at": utc_now()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        temporary.replace(self.path)

    def record_monitor(self, monitor: dict[str, Any]) -> None:
        """在锁内覆盖写入当前活跃监控的最新观测事实（供崩溃后审计/恢复）。"""
        with self._lock:
            state = self.load()
            state["active_monitor"] = monitor
            self.save(state)

    def record_interruption(self, interruption: dict[str, Any]) -> None:
        """记录一次播放中断：清空活跃监控、更新 last_interruption，并把该事件
        追加进历史上限 MAX_INTERRUPTION_HISTORY 条的滚动列表。"""
        with self._lock:
            state = self.load()
            state["active_monitor"] = None
            state["last_interruption"] = interruption
            history = [*state.get("interruptions", []), interruption]
            state["interruptions"] = history[-MAX_INTERRUPTION_HISTORY:]
            self.save(state)

    def agent_update(self, incident_id: str, status: str, detail: dict[str, Any]) -> bool:
        """Update one incident only; never let a stale Agent overwrite a newer interruption.

        仅当 last_interruption 的 incident_id 完全匹配时才更新，防止过期 Agent
        结果覆盖更新一次中断。status 为 recovered/needs_human 时同步收敛
        recovery_status 并记录完结时间；历史列表末尾若为同一 incident 也同步刷新。
        返回是否确实发生了更新（False 表示 incident 已被替换或不存在）。
        """
        with self._lock:
            state = self.load()
            interruption = state.get("last_interruption")
            if not isinstance(interruption, dict) or interruption.get("incident_id") != incident_id:
                return False
            interruption["agent_status"] = status
            interruption["agent_detail"] = detail
            state["last_interruption"] = interruption
            if status in ("needs_human", "recovered"):
                interruption["recovery_status"] = "resumed" if status == "recovered" else "needs_human"
                interruption["recovery_finished_at"] = utc_now()
            history = state.get("interruptions", [])
            if history and history[-1].get("incident_id") == incident_id:
                history[-1] = dict(interruption)
            self.save(state)
            return True

    def recovery_target(self, *, provider: str, viewing_profile: str | None) -> dict[str, Any] | None:
        """返回可恢复的上次中断记录；provider、viewing_profile 任一不匹配、
        状态非 pending/attempting、或缺 detail_url 时返回 None（隔离不同
        站点/profile 的中断，避免把 A 站的恢复目标用于 B 站会话）。"""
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
        """在 provider/profile 匹配的前提下把中断标为 attempting 并记开始时间；
        不匹配或无中断时静默不动。"""
        with self._lock:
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

    def clear_monitor(self) -> None:
        """清除活跃监控快照（人工换内容后，崩溃审计不应再展示上一轮的观测）。"""
        with self._lock:
            state = self.load()
            state["active_monitor"] = None
            self.save(state)

    def dismiss_recovery(self, *, provider: str, viewing_profile: str | None) -> dict[str, Any] | None:
        """放弃本 provider/profile 的待恢复目标（人工换内容）。

        与 ``mark_recovery_succeeded`` 的区别：这里不是“恢复成功”，而是“操作员
        已经改录别的内容”。状态记 ``dismissed``，``recovery_target`` 因此不再返回它，
        下一次 ``monitor/start`` 不会把页面导航回旧内容。历史列表保持不动（那是
        审计流水，不是恢复入口）。返回被放弃的中断副本；没有可放弃的返回 None。
        """
        with self._lock:
            state = self.load()
            interruption = state.get("last_interruption")
            if not isinstance(interruption, dict):
                return None
            if interruption.get("provider") != provider \
                    or interruption.get("viewing_profile") != viewing_profile:
                return None
            if interruption.get("recovery_status", "pending") not in ("pending", "attempting"):
                return None
            dismissed = {**interruption,
                         "recovery_status": "dismissed",
                         "recovery_dismissed_at": utc_now()}
            state["last_interruption"] = dismissed
            self.save(state)
            return dismissed

    def mark_recovery_succeeded(self, *, provider: str, viewing_profile: str | None) -> None:
        """匹配且状态为 attempting、且非 agent_managed 时才标记 resumed；
        Agent 管理的 incident 其终态只能经 agent_update 写入，避免双写竞争。"""
        with self._lock:
            state = self.load()
            interruption = state.get("last_interruption")
            if not isinstance(interruption, dict):
                return
            if interruption.get("provider") != provider or interruption.get("viewing_profile") != viewing_profile:
                return
            if interruption.get("recovery_status") != "attempting" or interruption.get("agent_managed"):
                return
            interruption["recovery_status"] = "resumed"
            interruption["recovery_succeeded_at"] = utc_now()
            state["last_interruption"] = interruption
            self.save(state)
