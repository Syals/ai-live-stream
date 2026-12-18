"""审计日志的落盘原语：JSONL 追加、按大小轮转、命令参数脱敏摘要、段目录归档。

四份日志共用这一层（调试 ``playback-debug.log`` / 事件 ``playback-events.log`` /
命令 ``playback-requests.log`` / 故障 ``playback-faults.log``），三条要求都来自实测：

- **追加而不是重写**：进程重启不能让上一次事故的证据消失。
- **按大小轮转并留有限备份**：一次 TargetClosed 自旋实测 5 秒刷出几百行，
  无上限单文件会把真正的现场挤出视野（2026-11-12 那次调试日志就只剩洪水）。
- **写失败绝不影响自动化**：``OSError`` 抛给调用方，由它在 stderr 留一行后继续。

**保存单元是目录**（2026-11-23 改造）：``<根目录>/debug-log/current/`` 是正在写的
那一段，宿主停录事件发生时整目录改名成 ``<北京时间戳>_<事件>[_<会话>]`` 并重建空的
``current``。段名固定成 ``current`` 的两条理由：路径字符串永不变化（事件回调分发器
在构造时就快照了路径，不需要跨线程同步可变路径）；截断只需一次目录改名，不涉及
任何文件级搬迁。

路径显式传入、不留全局单例：测试用临时目录，``__new__`` 构造的 Worker 没有
``__init__``，缺省 ``None`` 时必须静默跳过。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from playback_recovery import LOG_CURRENT_DIRNAME, default_log_root, safe_url

# 单文件上限与备份数：8MB × 3 份 ≈ 一次故障现场，足够覆盖宿主一次完整重试序列
MAX_FILE_BYTES = 8 * 1024 * 1024
BACKUP_COUNT = 2
MAX_VALUE_CHARS = 200

# 归档目录名的时间戳固定用北京时间（UTC+8）显式换算，不跟系统时区：部署机可能被
# 改成任何时区，而排查时要对的是宿主日志与聊天记录里的北京时间。
BEIJING_TIMEZONE = timezone(timedelta(hours=8))
ARCHIVE_MANIFEST_NAME = "archive.json"
# 改名被占用（杀软/编辑器/另一个读文件的进程）时的退避：Windows 上目录改名要求
# 里面的文件都没有未共享的句柄，实测这类干扰是秒级消失的。
ARCHIVE_RENAME_RETRY_DELAYS = (0.05, 0.15, 0.35)
# 同名段（同一秒内两次截断）最多往后排这么多号，防止病态输入把这里变成死循环
ARCHIVE_NAME_ATTEMPTS = 100
_INVALID_NAME_CHARS = '<>:"/\\|?*'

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


def append_callback_record(current: Path, payload: dict[str, Any], record: dict[str, Any]) -> None:
    """投递可能晚于下一次切段，只认排队时携带的归档名；不重建已移走的归档。"""
    root = current.parent
    name = payload.get("log_archive_dir")
    with _lock:
        root.mkdir(parents=True, exist_ok=True)
        if _redirected(root):
            raise OSError("redirected log root")
        try:
            if "log_archive_dir" not in payload:
                current.mkdir(exist_ok=True)
                directory = current
            elif isinstance(name, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9-]{8}_[a-zA-Z0-9_-]+", name):
                directory = root / name
            else:
                raise OSError("archive unavailable")
            _append_callback_line(directory / "playback-callback.log", record)
        except OSError:
            _append_callback_line(root / "playback-callback-fallback.log", {**record, "archive_unavailable": True})


def _redirected(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _append_callback_line(path: Path, record: dict[str, Any]) -> None:
    # 不创建归档目录；轮转前检查文件，打开后复核句柄，避免经链接追加到其他文件。
    if _redirected(path.parent):
        raise OSError("redirected log directory")
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info and (_redirected(path) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        raise OSError("unsafe callback log")
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    _rotate(path, len(line), MAX_FILE_BYTES, BACKUP_COUNT)
    with path.open("ab") as output:
        opened = os.fstat(output.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1 or _redirected(path) or _redirected(path.parent):
            raise OSError("unsafe callback handle")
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


def beijing_now() -> datetime:
    """当前北京时间（带时区）。"""
    return datetime.now(BEIJING_TIMEZONE)


def beijing_stamp(moment: datetime | None = None) -> str:
    """北京时间戳，文件名安全：``2026-11-23_14-05-31``。

    无时区的 ``moment`` 按“已经是北京时间”处理（测试里直接给字面值），带时区的
    先换算到 UTC+8——这条转换不能省略，否则部署机换个时区目录名就跟着变。
    """
    if moment is None:
        moment = beijing_now()
    elif moment.tzinfo is None:
        moment = moment.replace(tzinfo=BEIJING_TIMEZONE)
    return moment.astimezone(BEIJING_TIMEZONE).strftime("%Y-%m-%d_%H-%M-%S")


def current_log_directory(log_root: Path | None = None) -> Path:
    """正在写的那一段日志的目录（``<debug-log 根>/current``）。

    ``log_root`` 是**已经含** ``debug-log`` 那一层的目录（即 ``default_log_root()``
    的值），不是 exe/运行目录本身。
    """
    base = Path(log_root) if log_root is not None else default_log_root()
    return base / LOG_CURRENT_DIRNAME


def segment_log_files(directory: Path) -> list[Path]:
    """列出段目录里的日志文件（含 ``.1``/``.2`` 轮转备份）；读不到返回空列表。"""
    try:
        return sorted(path for path in Path(directory).iterdir() if path.is_file())
    except OSError:
        return []


def summarize_archives(log_root: Path | None) -> dict[str, Any]:
    """统计已归档段：数量、占用字节、最新/最旧目录名。

    只统计不清理：归档按用户要求**永不自动删除**，占用情况由 ``/v1/debug`` 报出，
    由人来决定什么时候清。目录名以时间戳开头，名字排序就是时间排序。
    """
    summary: dict[str, Any] = {"count": 0, "bytes": 0, "latest": None, "oldest": None}
    if log_root is None:
        return summary
    try:
        directories = sorted(path for path in Path(log_root).iterdir()
                             if path.is_dir() and path.name != LOG_CURRENT_DIRNAME)
    except OSError:
        return summary
    total = 0
    for directory in directories:
        try:
            total += sum(path.stat().st_size for path in directory.iterdir() if path.is_file())
        except OSError:
            continue
    if directories:
        summary.update(count=len(directories), bytes=total,
                       latest=directories[-1].name, oldest=directories[0].name)
    return summary


def archive_current_segment(root: Path | None, *, suffix: str,
                            manifest: dict[str, Any] | None = None) -> dict[str, Any]:
    """把 ``current`` 段整体归档成 ``<root>/<suffix>`` 并重建空的 ``current``。

    触发点是宿主会停录的那五类事件（调用方决定，见 Worker 的
    ``LOG_ARCHIVE_EVENTS``）。**本函数从不抛出**：它挂在事件上报之前，归档失败
    绝不能让 ``playback_interrupted`` 发不出去。

    ``reason`` 的取值：

    - ``renamed``：正常改目录名（同卷 O(1)，不搬数据）；
    - ``copied``：改名被句柄占用，复制进归档目录后清空原文件；
    - ``copy_only``：复制成功但清不掉原文件——证据重复而不是丢失（调用方如实记录）；
    - ``segment_empty``：段内没有任何内容，不产生空目录；
    - ``os_error``：读写失败，调用方另行留痕。
    """
    result: dict[str, Any] = {"archived": False, "reason": "segment_empty",
                              "directory": None, "files": [], "suffix": suffix}
    current = current_log_directory(root)
    with _lock:
        files = segment_log_files(current)
        sizes: dict[str, int] = {}
        for path in files:
            try:
                sizes[path.name] = path.stat().st_size
            except OSError:
                sizes[path.name] = 0
        result["files"] = list(sizes)
        if not any(sizes.values()):
            return result
        try:
            target = _archive_target(root, suffix)
            if _rename_directory(current, target):
                result["reason"] = "renamed"
            else:
                copied = _copy_segment(current, target)
                result["reason"] = "copied" if copied["cleared"] else "copy_only"
                result["copy_error"] = copied["error"]
            _write_manifest(target, manifest, sizes)
            current.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return {**result, "reason": "os_error", "error": type(exc).__name__}
        result.update(archived=True, directory=str(target))
        return result


def _archive_target(root: Path | None, suffix: str) -> Path:
    """算出归档目录：``<root>/<清洗后的 suffix>``，同名时依次追加 ``-2``/``-3``。"""
    base = Path(root) if root is not None else default_log_root()
    base.mkdir(parents=True, exist_ok=True)
    safe = _safe_segment_name(suffix)
    target = base / safe
    index = 2
    while target.exists():
        if index > ARCHIVE_NAME_ATTEMPTS:
            raise OSError("archive directory name space exhausted")
        target = base / f"{safe}-{index}"
        index += 1
    return target


def _safe_segment_name(name: str) -> str:
    """目录名清洗：Windows 非法字符与控制字符换成 ``_``，长度封顶 120。"""
    cleaned = "".join("_" if ch in _INVALID_NAME_CHARS or ord(ch) < 32 else ch
                      for ch in str(name))
    return cleaned.strip(" .")[:120] or "segment"


def _rename_directory(source: Path, target: Path) -> bool:
    """尝试 ``os.replace`` 整个目录；被占用时退避重试，最终失败返回 False。"""
    for delay in (0.0, *ARCHIVE_RENAME_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            os.replace(source, target)
            return True
        except FileNotFoundError:
            return False
        except OSError:
            continue
    return False


def _copy_segment(source: Path, target: Path) -> dict[str, Any]:
    """改名失败时的兜底：逐个复制到归档目录，**只清空复制成功的那些**。"""
    target.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    error: str | None = None
    for path in segment_log_files(source):
        try:
            shutil.copy2(path, target / path.name)
            copied.append(path)
        except OSError as exc:
            error = type(exc).__name__
    cleared = True
    for path in copied:
        try:
            with path.open("w", encoding="utf-8"):
                pass
        except OSError as exc:
            cleared = False
            error = error or type(exc).__name__
    return {"cleared": cleared, "error": error}


def _write_manifest(target: Path, manifest: dict[str, Any] | None,
                   sizes: dict[str, int]) -> None:
    """在归档目录里留一份 ``archive.json``：为什么截断、什么时候、各文件多大。

    写失败只丢清单，不影响日志本身（已搬进去的内容才是证据）。
    """
    payload = {"schema_version": 1, "archived_at_beijing": beijing_stamp(),
               "archived_at_utc": datetime.now(timezone.utc).isoformat(),
               "files": sizes}
    payload.update(manifest or {})
    try:
        (target / ARCHIVE_MANIFEST_NAME).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n",
            encoding="utf-8")
    except Exception:  # noqa: BLE001 - 清单是快兜信息：任何失败都不能让已完成的归档变成 os_error
        pass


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
