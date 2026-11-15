"""协议错误类型：worker 与站点模块共用的叶子模块。

``CommandError`` 原先定义在 ``playback_worker`` 里，但切集的页面动作搬进站点模块
（``pv_episodes`` / ``netflix_episodes``）后，站点模块既要抛它，又会被 worker 导入，
直接互相 import 会成环。这里只放两个异常类、不依赖任何其它模块，两边都能安全导入。
``playback_worker`` 仍然 re-export 这两个名字，调用方与测试的 import 不必改。
"""

from __future__ import annotations

from typing import Any


class CommandError(Exception):
    """可预期的协议或播放状态错误。"""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        """构造可预期错误：code 进入协议 error.code，message 为人类可读描述，
        details 为可选的结构化上下文（如页面列表、可选值）。"""
        super().__init__(message)
        self.code = code
        self.details = details or {}


class OperationCancelled(Exception):
    """C++ 在播放启动或监控期间请求了 stop_monitor。"""
