"""客户端 request_id 与命令执行结果的登记表（本地对账用）。

宿主（MFC）做硬件操作时可能卡顿，让它自己的 HTTP 超时先触发：请求已经到达 Agent、
命令也已经跑完，但那条响应已经没有读者。此时宿主只能凭一个**自己生成的**
``request_id`` 回来问「那条到底成了没有」，再决定重发还是忽略。

这张表就是那个查询点：入队前登记 in-flight，执行完写回结果，保留最近
``max_entries`` 条 / ``ttl_seconds`` 秒。它**不参与命令执行**，也不改变任何播放语义；
宿主不传 ``request_id`` 时整条路径不启用（行为与改造前一致）。

重发的语义（唯一用途是避免第二次执行）：

- 命中已完成 → 回放当初那条结果（调用方据此判断，不要再发一次）；
- 命中仍在执行 → ``command_in_progress``（带 ``retry_after_ms``），不重复执行；
- 同一个 id 换了方法 → ``request_id_reused``，那是调用方的 bug，不能猜；
- 查不到 → ``command_result_unknown``（进程重启或超出保留窗），调用方必须改查
  会话状态，不能盲目重发。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

DEFAULT_MAX_ENTRIES = 64
DEFAULT_TTL_SECONDS = 600.0
MAX_REQUEST_ID_LENGTH = 100
# 还在执行的命令被查询时给的等待建议下限：宿主拿到就能立刻轮询下一轮，
# 不必自己猜轮询间隔。
MIN_RETRY_AFTER_MS = 250

STATE_RUNNING = "running"
STATE_DONE = "done"


def utc_now() -> str:
    """返回当前 UTC 时间的 ISO 8601 字符串（登记表时间戳用）。"""
    return datetime.now(timezone.utc).isoformat()


@dataclass
class CommandEntry:
    """一条按 request_id 登记的命令：执行中只有元数据，执行完还带原始响应。"""

    request_id: str
    method: str
    client: str | None
    started_at_mono: float
    deadline_at_mono: float
    started_at: str
    state: str = STATE_RUNNING
    finished_at: str | None = None
    duration_ms: float | None = None
    response: dict[str, Any] | None = field(default=None, repr=False)

    def as_dict(self, *, now_mono: float) -> dict[str, Any]:
        """把条目压成可直接进 JSON 的形状（不含原始响应体）。"""
        elapsed_ms = round((now_mono - self.started_at_mono) * 1000, 1)
        return {
            "request_id": self.request_id,
            "method": self.method,
            "state": self.state,
            "client": self.client,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": elapsed_ms,
            "duration_ms": self.duration_ms,
            "retry_after_ms": self._retry_after_ms(now_mono),
        }

    def _retry_after_ms(self, now_mono: float) -> int:
        remaining = self.deadline_at_mono - now_mono
        return max(MIN_RETRY_AFTER_MS, int(remaining * 1000))


class CommandRegistry:
    """线程安全的 request_id 登记表；HTTP handler 线程与核心线程都可能碰它。"""

    def __init__(self, *, max_entries: int = DEFAULT_MAX_ENTRIES,
                 ttl_seconds: float = DEFAULT_TTL_SECONDS,
                 clock: Any = time.monotonic) -> None:
        """初始化空表；``clock`` 只给测试注入假时间用。"""
        self.max_entries = max_entries
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, CommandEntry] = OrderedDict()

    def reserve(self, request_id: str, method: str, *, timeout_seconds: float,
                client: str | None = None) -> tuple[str, CommandEntry | None]:
        """登记一条新命令，或返回同 id 的既有条目。

        返回 ``(status, entry)``，status 取值：

        - ``new``：已登记为 in-flight，调用方应当真正执行它；
        - ``done``：该 id 已完成，``entry`` 带原始响应，调用方应回放；
        - ``running``：该 id 仍在执行，调用方不得重复执行；
        - ``method``：该 id 曾用于另一个方法，调用方复用了 id。
        """
        now = self._clock()
        with self._lock:
            self._purge(now)
            entry = self._entries.get(request_id)
            if entry is not None:
                self._entries.move_to_end(request_id)
                if entry.method != method:
                    return "method", entry
                return (STATE_DONE if entry.state == STATE_DONE else "running"), entry
            entry = CommandEntry(
                request_id=request_id,
                method=method,
                client=client,
                started_at_mono=now,
                deadline_at_mono=now + max(0.0, float(timeout_seconds)),
                started_at=utc_now(),
            )
            self._entries[request_id] = entry
            self._entries.move_to_end(request_id)
            self._trim()
            return "new", entry

    def complete(self, request_id: str, response: dict[str, Any]) -> None:
        """把执行结果写回条目；查不到条目（未启用登记）时静默忽略。"""
        now = self._clock()
        with self._lock:
            entry = self._entries.get(request_id)
            if entry is None:
                return
            entry.state = STATE_DONE
            entry.finished_at = utc_now()
            entry.duration_ms = round((now - entry.started_at_mono) * 1000, 1)
            entry.response = response
            self._entries.move_to_end(request_id)

    def fail(self, request_id: str) -> None:
        """执行路径抛异常：删掉条目，让调用方的下一次重发成为新的执行。

        留着 ``running`` 会让宿主永远收到 ``command_in_progress`` ——「不知道」不能
        伪装成「还在跑」。
        """
        with self._lock:
            self._entries.pop(request_id, None)

    def lookup(self, request_id: str) -> tuple[str, CommandEntry | None]:
        """只查询，不登记：``done`` / ``running`` / ``unknown``。"""
        now = self._clock()
        with self._lock:
            self._purge(now)
            entry = self._entries.get(request_id)
            if entry is None:
                return "unknown", None
            self._entries.move_to_end(request_id)
            return (STATE_DONE if entry.state == STATE_DONE else "running"), entry

    def stats(self) -> dict[str, Any]:
        """保留窗的当前占用（进 GET /v1/debug，用于判断“查不到”是过期还是重启）。"""
        with self._lock:
            running = sum(1 for entry in self._entries.values() if entry.state == STATE_RUNNING)
            return {"entries": len(self._entries), "running": running,
                    "max_entries": self.max_entries, "ttl_seconds": self.ttl_seconds}

    def _purge(self, now: float) -> None:
        """丢掉超过 TTL 的条目（调用方持有锁）。"""
        while self._entries:
            request_id, entry = next(iter(self._entries.items()))
            if now - entry.started_at_mono < self.ttl_seconds:
                return
            self._entries.pop(request_id, None)

    def _trim(self) -> None:
        """超出容量时先丢最老的已完成条目；全在执行中则丢最老的（调用方持有锁）。"""
        while len(self._entries) > self.max_entries:
            done_key = next((key for key, item in self._entries.items()
                             if item.state == STATE_DONE), None)
            self._entries.pop(done_key if done_key is not None else next(iter(self._entries)), None)


def valid_request_id(value: Any) -> str | None:
    """校验宿主传入的 request_id：非空字符串、长度受限；非法返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > MAX_REQUEST_ID_LENGTH:
        return None
    return text
