"""审计日志的落盘原语：JSONL 追加、按大小轮转、命令参数脱敏摘要。

四份日志共用这一层（调试 ``playback-debug.log`` / 事件 ``playback-events.log`` /
命令 ``playback-requests.log`` / 故障 ``playback-faults.log``），三条要求都来自实测：

- **追加而不是重写**：进程重启不能让上一次事故的证据消失。
- **按大小轮转并留有限备份**：一次 TargetClosed 自旋实测 5 秒刷出几百行，
  无上限单文件会把真正的现场挤出视野（2026-11-12 那次调试日志就只剩洪水）。
- **写失败绝不影响自动化**：``OSError`` 抛给调用方，由它在 stderr 留一行后继续。

路径显式传入、不留全局单例：测试用临时目录，``__new__`` 构造的 Worker 没有
``__init__``，缺省 ``None`` 时必须静默跳过。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from playback_recovery import safe_url

# 单文件上限与备份数：8MB × 3 份 ≈ 一次故障现场，足够覆盖宿主一次完整重试序列
MAX_FILE_BYTES = 8 * 1024 * 1024
BACKUP_COUNT = 2
MAX_VALUE_CHARS = 200

# 命令参数里允许直接落盘的值（键名本身不敏感，见 summarize_params）
PARAM_KEYS = (
    "session_id",
    "provider",
    "browser",
    "launch_mode",
    "url",
    "start_mode",
    "interval",
    "sample_interval_seconds",
    "fullscreen",
    "keep_browser_open",
    "wait_controls",
    "enabled",
)

_lock = threading.Lock()


def append_jsonl(path: Path | None, payload: dict[str, Any], *,
                 max_bytes: int = MAX_FILE_BYTES, backups: int = BACKUP_COUNT) -> None:
    """向 ``path`` 追加一行 JSON；超过 ``max_bytes`` 先轮转再写。

    写失败抛 ``OSError``：调用方负责降级成 stderr 一行，日志不得打断浏览器控制。
    """
    if path is None:
        return
    # ``default=str``：审计数据里可能出现枚举/时间对象，这层只是取证旁路，
    # 不能因为一个未知类型就把主命令拖成超时（调用方等待回执）。
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        _rotate(path, len(line.encode("utf-8")), max_bytes, backups)
        with path.open("a", encoding="utf-8") as output:
            output.write(line)


def _rotate(path: Path, incoming_bytes: int, max_bytes: int, backups: int) -> None:
    """把写满的日志滚成 ``.1``/``.2``…，最旧的一份丢弃。

    只判断「加上这一行会不会超限」：日志是取证用的旁路，宁可在边界上多滚一次，
    也不为了精确分界在读文件大小上做两次 stat。
    """
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size + incoming_bytes <= max_bytes:
        return
    if backups <= 0:
        path.unlink(missing_ok=True)
        return
    for index in range(backups - 1, 0, -1):
        source = path.with_name(f"{path.name}.{index}")
        if source.exists():
            source.replace(path.with_name(f"{path.name}.{index + 1}"))
    path.replace(path.with_name(f"{path.name}.1"))


def summarize_params(params: Any) -> dict[str, Any]:
    """把命令参数压成可复核的事实：白名单键值 + 全部键名。

    绝不整包落盘：``POST /v1/sessions`` 的 ``callback_url``、以及将来可能出现的
    cookie/token 参数都不该进审计文件。键名不含秘密，所以照录，便于确认「宿主到底
    传了什么参数名」；值只取白名单里的标量，字符串截断到 200 字符。
    """
    if not isinstance(params, dict):
        return {"type": type(params).__name__}
    values: dict[str, Any] = {}
    for key in PARAM_KEYS:
        if key in params:
            values[key] = _short_value(key, params[key])
    return {"values": values, "keys": sorted(str(key) for key in params)}


def _short_value(key: str, value: Any) -> Any:
    """白名单值的展示形式：URL 去 query/fragment，长字符串截断，容器只留形状。"""
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if key.endswith("url"):
            return safe_url(value)
        return value if len(value) <= MAX_VALUE_CHARS else value[:MAX_VALUE_CHARS] + "…"
    if isinstance(value, (list, tuple, dict, set)):
        return {"type": type(value).__name__, "size": len(value)}
    return type(value).__name__
