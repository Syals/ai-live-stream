"""流媒体播放自动化 Worker 的本机 JSON Lines 接口。

C++ 宿主通过 stdin 发送一行一条 JSON 命令，Worker 只通过 stdout 输出 JSON
结果或事件。浏览器与 Playwright 只能由这个进程的主线程访问；stdin 读取线程
只负责把命令放入队列，避免 Windows pipe 无法 select 时阻塞播放监控。

站点差异（入口 URL、详情页判据、登录标记、播放入口、是否自动点播放）集中在
``providers.py``；本文件只处理会话、监控与协议。``provider`` 支持 ``aws``
（Prime Video）、``hbo``（HBO Max）与 ``netflix``（Netflix），默认 ``aws``
以保持既有调用方兼容。

第一版不调用 LLM。播放器异常会持久化事实并发出 ``playback_interrupted``；C++ 通过
``monitor/stop`` / 下一次 ``monitor/start`` 明确管理监控生命周期与同剧集恢复。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import queue
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, TextIO
from uuid import uuid4

from playback_recovery import (
    MAX_NETWORK_FAILURES,
    RecoveryStore,
    default_debug_log_path,
    safe_url,
)
from playback_recovery import (
    utc_now as recovery_utc_now,
)
from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from providers import (
    CONTROLS_FADE_TIMEOUT_SECONDS,
    DEFAULT_PROVIDER,
    PROVIDER_CHOICES,
    Provider,
    get_provider,
    host_belongs_to,
    provider_public_fields,
)
from pv_browser import BROWSER_CHOICES, launch, viewing_profile, widevine_report
from pv_page import click_trigger, find_play_trigger
from pv_seek import AT_START_SECONDS
from win_fullscreen import (
    DISPLAY_TARGETS,
    chrome_windows,
    focus_unique_chrome_window,
    measure_browser_fullscreen,
    position_unique_chrome_window,
    send_f11,
)
from win_fullscreen import (
    snapshot as window_snapshot,
)

PROTOCOL_VERSION = "prime-video-worker/v1"
LAUNCH_MODES = ("app", "web")
DEFAULT_SAMPLE_INTERVAL_SECONDS = 5.0
MIN_SAMPLE_INTERVAL_SECONDS = 2.0
MAX_SAMPLE_INTERVAL_SECONDS = 60.0
STALL_SAMPLE_LIMIT = 3
# 回到开头后先把播放钉在暂停态再读落点：这 5 秒给异步 seek 落地/页面重载留余量。
# 暂停态位置冻结，等多久都不会把落点读漂。
SEEK_SETTLE_MS = 5_000
RECOVERY_RETRY_DELAYS_SECONDS = (5, 10, 20)
WINDOW_METRICS_JS = """() => ({innerHeight: window.innerHeight, documentFullscreen: Boolean(document.fullscreenElement)})"""
# 监控中发现全屏掉了以后，每个 tick 最多补按几次 F11。超出就不再尝试：人工主动退出
# 全屏时，无限抢回来会把用户的窗口变成 Agent 的。上限只用来兜住真掉一次的情况。
FULLSCREEN_RESTORE_MAX_ATTEMPTS = 3


def browser_fullscreen_state(page: Page) -> dict[str, Any]:
    """只读判定页面所在浏览器窗口是否处于 F11 全屏（不夺前台、不发按键）。

    窗口身份不唯一（标题变了、或有同名窗口）时返回 ``known=False``：读不到不等于
    「全屏掉了」，不能据此按 F11（参见 F-probe-silent）。
    """
    try:
        expected_title = page.title()
    except PlaywrightError:
        return {"known": False, "reason": "page_unavailable"}
    candidates = chrome_windows(expected_title)
    if len(candidates) != 1:
        return {"known": False, "reason": "window_identity",
                "candidates": [item.to_dict() for item in candidates]}
    try:
        return {"known": True, **measure_browser_fullscreen(candidates[0].hwnd)}
    except (OSError, RuntimeError) as exc:
        return {"known": False, "reason": exc.__class__.__name__}


def ensure_browser_fullscreen(page: Page) -> dict[str, Any]:
    """把浏览器钉在 F11 全屏；**已经在全屏时零动作**（F11 是 toggle，再按一次会退出）。

    验收沿用实测判据：client-area 高度增幅 >=60 且无 document.fullscreenElement
    （F11 是浏览器 UI 全屏，非 DOM 全屏）。窗口身份不唯一、无法置前台或验证异常
    都返回 ``entered=False`` 带原因，不抛异常，由调用方决定怎么处理。
    """
    state = browser_fullscreen_state(page)
    if state.get("fullscreen"):
        return {"entered": True, "already": True, "geometry": state}
    expected_title = page.title()
    page.bring_to_front()
    before = page.evaluate(WINDOW_METRICS_JS)
    candidates = chrome_windows(expected_title)
    target = focus_unique_chrome_window(expected_title)
    if target is None:
        return {"entered": False, "reason": state.get("reason") or "window_identity",
                "candidates": [item.to_dict() for item in candidates], "geometry": state}
    try:
        send_f11(target.hwnd)
        page.wait_for_timeout(1_500)
        after = page.evaluate(WINDOW_METRICS_JS)
        window = window_snapshot(target.hwnd)
        geometry = measure_browser_fullscreen(target.hwnd)
    except (OSError, PlaywrightError, RuntimeError) as exc:
        return {"entered": False, "reason": exc.__class__.__name__}
    entered = bool(window.foreground and after["innerHeight"] - before["innerHeight"] >= 60
                   and not after["documentFullscreen"])
    return {"entered": entered, "already": False, "before": before, "after": after,
            "window": window.to_dict(), "geometry": geometry}


def ensure_browser_windowed(page: Page) -> dict[str, Any]:
    """把浏览器退回窗口态；**已经不在全屏时零动作**（F11 是 toggle）。

    验收是 `ensure_browser_fullscreen` 的反向：innerHeight 回落 >=60、窗口仍在前台，
    且只读几何判据不再报全屏。
    """
    state = browser_fullscreen_state(page)
    if state.get("known") and not state.get("fullscreen"):
        return {"windowed": True, "already": True, "geometry": state}
    expected_title = page.title()
    page.bring_to_front()
    before = page.evaluate(WINDOW_METRICS_JS)
    candidates = chrome_windows(expected_title)
    target = focus_unique_chrome_window(expected_title)
    if target is None:
        return {"windowed": False, "reason": state.get("reason") or "window_identity",
                "candidates": [item.to_dict() for item in candidates], "geometry": state}
    try:
        send_f11(target.hwnd)
        page.wait_for_timeout(1_500)
        after = page.evaluate(WINDOW_METRICS_JS)
        window = window_snapshot(target.hwnd)
        geometry = measure_browser_fullscreen(target.hwnd)
    except (OSError, PlaywrightError, RuntimeError) as exc:
        return {"windowed": False, "reason": exc.__class__.__name__}
    windowed = bool(window.foreground and before["innerHeight"] - after["innerHeight"] >= 60
                    and not geometry["fullscreen"])
    return {"windowed": windowed, "already": False, "before": before, "after": after,
            "window": window.to_dict(), "geometry": geometry}
MessageListener = Callable[[dict[str, Any]], None]


@dataclass
class CommandEnvelope:
    """HTTP 适配器的命令信封：命令本体 + 容量 1 的回执队列。"""

    command: dict[str, Any]
    reply: queue.Queue[dict[str, Any]]


class WorkerState(str, Enum):
    IDLE = "idle"
    BROWSER_OPEN = "browser_open"
    STARTING = "starting"
    MONITORING = "monitoring"
    INTERRUPTED_WAITING = "interrupted_waiting"
    ENDED = "ended"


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


def utc_now() -> str:
    """返回当前 UTC 时间的 ISO 8601 字符串，用于协议消息的时间戳。"""
    return datetime.now(timezone.utc).isoformat()


class PlaybackWorker:
    """拥有唯一 Playwright context 的常驻浏览器自动化 Worker。"""

    # 会话级全屏状态：类属性兼容测试里绕过 __init__ 的 __new__ 构造。
    fullscreen_requested: bool = False
    fullscreen: dict[str, Any] | None = None
    fullscreen_restore_attempts: int = 0
    # 上一条非阻断性页面文案（只在文案变化时发 content_notice，避免每拍刷事件）
    last_content_notice: str | None = None

    def __init__(
        self,
        stdout: TextIO | None,
        stderr: TextIO,
        on_event: MessageListener | None = None,
    ) -> None:
        """初始化协议通道与全部会话/监控状态；stdout 为 None 时不输出协议消息
        （HTTP 模式复用），on_event 为可选的旁路事件观察者（HTTP 服务用）。"""
        self.stdout = stdout
        self.stderr = stderr
        self.on_event = on_event
        self.commands: queue.Queue[CommandEnvelope | dict[str, Any] | None] = queue.Queue()
        self.runtime_ready = threading.Event()
        self.startup_error: str | None = None
        self.cancel_requested = threading.Event()
        self.running = True
        self.playwright: Playwright | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.browser: str | None = None
        self.launch_mode: str | None = None
        self.display_target: str | None = None
        self.window_placement: dict[str, Any] | None = None
        # 会话级全屏意图：开着它 monitor/start 不传 fullscreen 时继承，恢复链路也不会丢
        self.fullscreen_requested = False
        self.fullscreen: dict[str, Any] | None = None
        self.fullscreen_restore_attempts = 0
        self.provider: Provider = get_provider(DEFAULT_PROVIDER)
        self.session_id: str | None = None
        self.state = WorkerState.IDLE
        self.monitoring = False
        self.sample_interval_seconds = DEFAULT_SAMPLE_INTERVAL_SECONDS
        self.next_sample_at: float | None = None
        self.target_url: str | None = None
        self.last_position: float | None = None
        # 停滞判据的时间基准（与 provider.stall_window_seconds 配合）
        self.last_advance_at: float | None = None
        self.stall_samples = 0
        self.last_observed_status: str | None = None
        self.recovery_history: list[dict[str, Any]] = []
        self.detail_url: str | None = None
        self.network_failures: list[dict[str, Any]] = []
        self._network_observer_page: Page | None = None
        self.recovery_store = RecoveryStore()
        self.recovery_owner = "host"
        self.debug_enabled = False
        self.debug_log_path = default_debug_log_path()

    def emit(self, payload: dict[str, Any]) -> None:
        """stdout 是机器协议通道，任何日志都必须走 stderr。"""
        message = {
            "protocol": PROTOCOL_VERSION,
            "at": utc_now(),
            **payload,
        }
        if self.stdout is not None:
            self.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.stdout.flush()
        if payload.get("type") == "event" and self.on_event is not None:
            try:
                self.on_event(message)
            except Exception as exc:  # noqa: BLE001 - observer failure must not stop browser control.
                self.log(f"event observer failed: {exc.__class__.__name__}")

    def log(self, message: str) -> None:
        """向 stderr 写一行带前缀的日志并立即 flush。"""
        self.stderr.write(f"[playback_worker] {message}\n")
        self.stderr.flush()

    @staticmethod
    def _debug_value(value: Any, key: str = "") -> Any:
        """递归脱敏调试数据：dict/list 展开遍历，src 或以 url 结尾的字符串值
        经 safe_url 去 query/fragment，其余原样保留。"""
        if isinstance(value, dict):
            return {str(item_key): PlaybackWorker._debug_value(item_value, str(item_key))
                    for item_key, item_value in value.items()}
        if isinstance(value, list):
            return [PlaybackWorker._debug_value(item, key) for item in value]
        if isinstance(value, str) and (key == "src" or key.endswith("url")):
            return safe_url(value)
        return value

    def debug(self, event: str, **data: Any) -> None:
        """未开调试时零开销直接返回；开启则把事件追加写入调试日志（JSONL），
        写失败只记 stderr，不影响自动化。"""
        if not getattr(self, "debug_enabled", False):
            return
        try:
            path = self.debug_log_path
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {"at": utc_now(), "event": event, "data": self._debug_value(data)}
            with path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        except OSError as exc:
            self.log(f"debug log write failed: {exc.__class__.__name__}")

    def get_debug_settings(self) -> dict[str, Any]:
        """返回调试开关状态与日志路径，供 /v1/debug GET 查看。"""
        return {"enabled": self.debug_enabled, "log_path": str(self.debug_log_path)}

    def set_debug(self, params: dict[str, Any]) -> dict[str, Any]:
        """开启/关闭调试日志；enabled 非布尔时抛 invalid_debug_enabled，
        成功后返回与 get_debug_settings 相同的结构。"""
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise CommandError("invalid_debug_enabled", "enabled must be a boolean.")
        self.debug_enabled = enabled
        self.debug("debug_mode_changed", enabled=enabled)
        return self.get_debug_settings()

    @contextlib.contextmanager
    def automation_log_to_stderr(self) -> Any:
        """现有 CLI 辅助函数会 print；Worker 不能污染 stdout 协议。"""
        with contextlib.redirect_stdout(self.stderr):
            yield

    def _result_payload(
        self,
        request_id: Any,
        *,
        ok: bool,
        data: dict[str, Any] | None = None,
        error: CommandError | None = None,
    ) -> dict[str, Any]:
        """构造 result 协议消息：成功带 data，失败必带 CommandError（否则抛
        RuntimeError 防御性地暴露编程错误）。"""
        payload: dict[str, Any] = {"type": "result", "request_id": request_id, "ok": ok}
        if ok:
            payload["data"] = data or {}
        else:
            if error is None:
                raise RuntimeError("error result requires CommandError")
            payload["error"] = {
                "code": error.code,
                "message": str(error),
                "details": error.details,
            }
        return payload

    def result(
        self,
        request_id: Any,
        *,
        ok: bool,
        data: dict[str, Any] | None = None,
        error: CommandError | None = None,
    ) -> None:
        """构造并立即 emit 一条 result 消息（保留的通用发结果接口）。"""
        self.emit(self._result_payload(request_id, ok=ok, data=data, error=error))

    def event(self, event: str, **data: Any) -> None:
        """发出一条带当前 session_id 的事件消息（type=event，会触发 on_event）。"""
        self.emit({"type": "event", "event": event, "session_id": self.session_id, **data})

    def start_runtime(self) -> None:
        """启动 Playwright 驱动进程；只能由核心线程在监听命令之前调用一次。"""
        self.playwright = sync_playwright().start()
        self.log("Playwright runtime started")

    def _pages(self) -> list[Page]:
        """列出当前 context 中未关闭的页面；无 context 时返回空列表。"""
        if self.context is None:
            return []
        return [page for page in self.context.pages if not page.is_closed()]

    def _page_list(self) -> list[dict[str, str]]:
        """返回各页面的 (url, title) 摘要；导航中读不到 title 时记 <navigating>。"""
        pages: list[dict[str, str]] = []
        for page in self._pages():
            try:
                pages.append({"url": page.url, "title": page.title()})
            except PlaywrightError:
                pages.append({"url": page.url, "title": "<navigating>"})
        return pages

    def _browser_data(self) -> dict[str, Any]:
        """汇总当前会话快照：session/状态/provider/窗口/页面列表/观看 profile，
        作为多数命令返回值与 browser_opened 事件的公共部分。"""
        return {
            "session_id": self.session_id,
            "state": self.state.value,
            "provider": self.provider.id,
            "browser": self.browser,
            "launch_mode": self.launch_mode,
            "display_target": self.display_target,
            "browser_open": self.context is not None,
            "monitoring": self.monitoring,
            "pages": self._page_list(),
            "window_placement": self.window_placement,
            "fullscreen_requested": self.fullscreen_requested,
            "fullscreen": self.fullscreen,
            "viewing_profile": viewing_profile(self.context) if self.context else None,
        }

    def _selected_detail_page(self) -> Page:
        """选出唯一的 provider 页面；无 provider 页或多个 provider 页均抛 CommandError
        （provider.selection_error / ambiguous_selection），强制调用方保持单标签。

        URL 判据是**主机级模糊匹配**（``host_belongs_to``），只要页面属于该 provider
        的域名就算找到：详情页路径形态很多（新剧集页/深链/带 query），严格路径前缀会把
        已选定的页面误判成「没有页面」。真正「是否已选定一集」由后续步骤判定
        （``manual_selection_required`` / ``play_trigger_not_found``）。
        """
        provider = self.provider
        candidates = [page for page in self._pages() if host_belongs_to(provider, page.url)]
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise CommandError(
                provider.selection_error,
                f"No {provider.label} page is open. Select one episode before starting monitoring.",
                {"pages": self._page_list(), "provider": provider.id,
                 "home_url": provider.home_url},
            )
        raise CommandError(
            "ambiguous_selection",
            "More than one target page is open. Keep exactly one selected episode tab.",
            {"pages": [{"url": page.url} for page in candidates]},
        )

    def _require_context(self) -> BrowserContext:
        """返回当前 BrowserContext；未开浏览器时抛 browser_not_open。"""
        if self.context is None:
            raise CommandError("browser_not_open", "Open the browser before sending this command.")
        return self.context

    def _close_browser(self, *, reason: str, emit_event: bool) -> None:
        """彻底重置会话状态并关闭 context（异常只记日志），可选发 browser_closed。

        同步设置 cancel_requested，令仍在进行中的启动流程尽快取消。
        """
        self.monitoring = False
        self.next_sample_at = None
        self.cancel_requested.set()
        context = self.context
        session_id = self.session_id
        had_browser = context is not None
        self.context = None
        self.page = None
        self.browser = None
        self.launch_mode = None
        self.display_target = None
        self.window_placement = None
        self.fullscreen_requested = False
        self.fullscreen = None
        self.fullscreen_restore_attempts = 0
        self.last_content_notice = None
        self.provider = get_provider(DEFAULT_PROVIDER)
        self.target_url = None
        self.detail_url = None
        self.network_failures = []
        self._network_observer_page = None
        self.last_position = None
        self.stall_samples = 0
        self.last_observed_status = None
        self.recovery_history = []
        self.state = WorkerState.IDLE
        if context is not None:
            try:
                context.close()
            except PlaywrightError as exc:
                self.log(f"context.close failed: {exc.__class__.__name__}")
        if emit_event and had_browser:
            self.emit(
                {
                    "type": "event",
                    "event": "browser_closed",
                    "session_id": session_id,
                    "reason": reason,
                }
            )

    def open_browser(self, params: dict[str, Any]) -> dict[str, Any]:
        """打开唯一的浏览器会话：校验 provider/display_target/launch_mode/browser
        组合，定位窗口到指定显示器，等待页面 ready 后进入 BROWSER_OPEN 态。

        任一步骤失败都会关闭已启动的 context 并抛带错误码的 CommandError；
        成功时发 browser_opened 事件并返回会话快照。
        """
        if self.context is not None:
            raise CommandError(
                "session_already_open",
                "A browser session is already open. Close it before opening another one.",
                self._browser_data(),
            )
        try:
            provider = get_provider(params.get("provider"))
        except KeyError:
            raise CommandError(
                "invalid_provider",
                "provider must be one of the configured playback sites.",
                {"choices": list(PROVIDER_CHOICES)},
            ) from None
        display_target = params.get("display_target", "primary")
        if display_target not in DISPLAY_TARGETS:
            raise CommandError(
                "invalid_display_target",
                "display_target must select either the primary or secondary display.",
                {"choices": list(DISPLAY_TARGETS)},
            )
        fullscreen = params.get("fullscreen", False)
        if not isinstance(fullscreen, bool):
            raise CommandError("invalid_fullscreen", "fullscreen must be a boolean.")
        fullscreen_result: dict[str, Any] | None = None
        # 默认窗口模式按 provider 取：aws 保持历史的 app，hbo 只有 web。
        # 否则 hbo 调用方不传 launch_mode 会拿到一个「app 不被支持」的误导性错误。
        requested_mode = params.get("launch_mode")
        launch_mode = provider.launch_modes[0] if requested_mode is None else requested_mode
        if launch_mode not in LAUNCH_MODES:
            raise CommandError(
                "invalid_launch_mode",
                "launch_mode must select either the app or web window mode.",
                {"choices": list(LAUNCH_MODES)},
            )
        if launch_mode not in provider.launch_modes:
            raise CommandError(
                "invalid_launch_mode_for_provider",
                f"{provider.id} does not support the {launch_mode} window mode.",
                {"provider": provider.id, "launch_modes": list(provider.launch_modes)},
            )
        requested_browser = params.get("browser")
        if launch_mode == "app":
            if requested_browser not in (None, "edge"):
                raise CommandError(
                    "invalid_browser_for_launch_mode",
                    "app launch_mode always uses Edge and does not accept another browser.",
                    {"launch_mode": launch_mode, "browser": "edge"},
                )
            browser = "edge"
        else:
            # 默认跟 provider 的首选浏览器走：Disney+ 实测 Edge 上「切片请求成功但画面不播」
            # （readyState 长期 0/1、内容时间冻结），所以它把 chrome 排在第一位；
            # aws/hbo/netflix 的首位仍是 edge，行为与改造前完全一致。
            browser = requested_browser or provider.browsers[0]
            if browser not in BROWSER_CHOICES:
                raise CommandError(
                    "invalid_browser",
                    "browser must be one of the configured browser choices",
                    {"choices": list(BROWSER_CHOICES)},
                )
            if browser not in provider.browsers:
                raise CommandError(
                    "invalid_browser_for_provider",
                    f"{provider.id} does not support the {browser} browser profile.",
                    {"provider": provider.id, "browsers": list(provider.browsers)},
                )
        entry_url = self._entry_url(provider, params.get("url"))
        if self.playwright is None:
            raise CommandError("worker_not_ready", "Playwright runtime has not started.")
        context = launch(
            self.playwright,
            browser=browser,
            # F11 是浏览器 UI；web 与 app 都必须使用真实 client-area，
            # 否则固定 Playwright viewport 会让 HBO 的全屏高度验收失真。
            native_window=True,
            app_url=entry_url if launch_mode == "app" else None,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(entry_url, wait_until="domcontentloaded", timeout=60_000)
            placement = position_unique_chrome_window(page.title(), display_target)
            if not placement.get("ok"):
                raise CommandError(
                    "display_target_failed",
                    f"Could not verify the browser window on the {display_target} display.",
                    placement,
                )
            if fullscreen:
                # 窗口刚落位就紧跟 F11：人工选片阶段也应在全屏窗口里进行，而这个会话级
                # 意图会被 monitor/start 继承，调用方不需要再传一次。
                fullscreen_result = ensure_browser_fullscreen(page)
                if not fullscreen_result["entered"]:
                    raise CommandError(
                        "fullscreen_failed",
                        "Could not enter browser F11 fullscreen.",
                        fullscreen_result,
                    )
            self._wait_page_ready(page, provider)
        except Exception:
            context.close()
            raise

        self.context = context
        self.page = page
        self.browser = browser
        self.launch_mode = launch_mode
        self.display_target = display_target
        self.window_placement = placement
        self.fullscreen_requested = fullscreen
        self.fullscreen = fullscreen_result
        self.fullscreen_restore_attempts = 0
        self.provider = provider
        self.session_id = f"{provider.id}-{uuid4()}"
        self.state = WorkerState.BROWSER_OPEN
        self.cancel_requested.clear()
        data = self._browser_data()
        self.event("browser_opened", **data)
        return data

    def _wait_page_ready(self, page: Page, provider: Provider) -> None:
        """入口是详情页时，轮询 provider 的 ready 判据，直到满足或超预算。

        不能只靠 ``domcontentloaded``：HBO 是纯 SPA，实测 dcl 仅 0.07-2.15s，
        而可操作的控件要到 14.14-17.6s 才出现（两次相差 3.5s）。按 dcl 判断会让
        后续步骤对着空白壳读播放器，把「页还没加载完」误报成「没有播放入口」。
        轮询而非固定 sleep：14-17.6s 的抖动使任何定值都会偶发失败。

        **入口是首页时不等待**：ready 判据（正片播放器 / ``play_button``）按定义
        只存在于详情页，对 ``primevideo.com`` 或 ``play.hbomax.com/home`` 永远不成立。
        在那里轮询只会白等满超时（实测：旧调用方开窗从十几秒退到 55.8s 并打出
        ``page not ready`` —— 这是真的回归）。首页后的人工导航/选剧由后续步骤处理。
        """
        if not provider.is_target_url(page.url):
            return
        deadline = time.monotonic() + provider.page_ready_timeout
        while True:
            if provider.page_ready(page):
                return
            if time.monotonic() >= deadline:
                # 不算失败：页面可能本来就慢。后续步骤各自有明确错误码
                # （play_trigger_not_found / manual_selection_required）。
                print(f"[WARN] page not ready within {provider.page_ready_timeout}s; "
                      f"continuing so later steps can report the real reason")
                return
            page.wait_for_timeout(500)

    def _entry_url(self, provider: Provider, requested: Any) -> str:
        """校验调用方传入的 URL，返回开窗入口 URL。

        省略 → ``provider.home_url``；非字符串/非 http(s) → ``invalid_url``；
        域名不属于该 provider → ``url_not_for_provider``（不再退回入口页——
        退回会把调用方传错的 URL 静默换成首页）。
        """
        if requested is None:
            return provider.home_url
        if not isinstance(requested, str) or not requested.startswith(("http://", "https://")):
            raise CommandError(
                "invalid_url",
                "url must be an absolute http(s) URL.",
                {"provider": provider.id, "home_url": provider.home_url},
            )
        if not host_belongs_to(provider, requested):
            raise CommandError(
                "url_not_for_provider",
                f"url host does not belong to provider {provider.id}.",
                {"provider": provider.id, "url": requested, "home_url": provider.home_url},
            )
        return requested

    def _wait_for_advance(self, page: Page, attempts: int = 20,
                          minimum_duration: float | None = None) -> dict[str, Any]:
        """等待正片推进，并把 Prime 播放器切换期的空探针视为暂态。"""
        provider = self.provider
        previous: float | None = None
        latest: dict[str, Any] | None = None
        unreadable_samples = 0
        observed_pages: list[str] = []
        best_position: float | None = None
        for attempt in range(attempts):
            if self.cancel_requested.is_set():
                raise OperationCancelled()
            context_pages = self.context.pages if self.context is not None else []
            candidates = [page, *[candidate for candidate in context_pages if candidate is not page]]
            for candidate in candidates:
                if candidate.is_closed():
                    continue
                state = provider.read_state(candidate)
                if state is None:
                    unreadable_samples += 1
                    observed_url = safe_url(candidate.url)
                    if observed_url is not None:
                        observed_pages.append(observed_url)
                    self.debug("startup_probe_unreadable", attempt=attempt + 1,
                               url=candidate.url, page_count=len(candidates))
                    continue
                self.page = candidate
                page = candidate
                feature = provider.feature_state(state)
                # 位置必须用 provider.time_of：Disney+ 的 feature["t"] 是恒为 20 的
                # currentTime（实测），用它判「是否推进」永远不成立（monitor/start 报 422）。
                # time_of 对 aws/hbo/netflix 与 feature["t"] 等价（aws 读 featurePlayer.time）。
                position = provider.time_of(state)
                self.debug("startup_probe", attempt=attempt + 1, url=candidate.url,
                           feature=feature, videos=state.get("videos", []))
                duration = provider.duration_of(feature) if feature is not None else None
                matches_duration = minimum_duration is None or (
                    duration is not None and duration >= minimum_duration
                )
                # `ready>=2` 只能是 Prime/HBO/Netflix 的判据：Disney+ 的 MSE 播放器实测
                # readyState 常常就是 0/1（片源在播期间全采样 {0,1}）。
                ready_enough = (feature or {}).get("ready", 0) >= 2 \
                    or not provider.monotonic_position
                if feature and matches_duration and ready_enough and position is not None \
                        and position > 0:
                    latest = state
                    if provider.monotonic_position:
                        if previous is not None and position > previous:
                            return state
                        previous = position
                    else:
                        # 非单调站点：内容时间门控刷新（实测空档 3s/4s/12s）且会小幅倒退，
                        # 所以按「比见过的最好位置多走 progress_min_seconds」判推进；
                        # 首次采样只建立基线（否则会把基线本身当成推进）。
                        if best_position is None:
                            best_position = position
                        elif position >= best_position + provider.progress_min_seconds:
                            return state
                        elif position > best_position:
                            best_position = position
                break
            page.wait_for_timeout(3_000)
        raise CommandError(
            "playback_did_not_advance",
            "The selected feature player did not advance after the play action.",
            {"last_snapshot": latest, "unreadable_samples": unreadable_samples,
             "observed_pages": list(dict.fromkeys(observed_pages))},
        )

    def _decide_play_action(self, page: Page, initial: dict[str, Any]) -> dict[str, Any]:
        """选择本轮起播动作并执行前置页面动作；失败抛 CommandError 并复位状态。

        三条互斥路径：正片在但暂停 → 机械解锁（先读后按，禁盲 toggle）；人工站点
        （auto_play=False）只确认推进，不碰页面；auto 站点在详情页找播放入口。
        正片不存在时绝不走机械解锁——那一下会落到详情页的 hero 预告上。
        """
        provider = self.provider
        feature = provider.feature_state(initial)
        if feature is not None and feature.get("paused"):
            # 宿主 pause（录制分段边界）留下的暂停态：机械性解除暂停（先读后按，
            # 禁盲 toggle）。这不是「续播位置」语义：from_start 随后会把位置砸回 0；
            # start_mode=resume 时它恰好就是站点原生续播。
            control = self._set_playback_state(page, True)
            if not control["ok"]:
                self.state = WorkerState.BROWSER_OPEN
                raise CommandError(
                    "resume_paused_failed",
                    "The feature player stayed paused after the resume attempt.",
                    {"provider": provider.id, "feature_player": feature},
                )
            return {"action": "resume_paused_playback", "control": control}
        if not provider.auto_play:
            # 该站点当前走人工点播放（HBO）：不碰页面，只确认正片真在推进。
            # 注意不能说「没有播放入口」——HBO 详情页有稳定的 [data-testid=play_button]，
            # 实测点击可启动正片；这里只是因为 auto_play 未启用而交给人工。
            if feature and not feature.get("paused") and (feature.get("t") or 0) > 0:
                return {"action": "confirm_human_playback"}
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError(
                provider.no_trigger_error,
                f"{provider.label} is waiting for a human to start playback: "
                f"press play in the browser, then start the monitor again.",
                {"provider": provider.id, "status": initial.get("status"),
                 "feature_player": feature},
            )
        if feature and not feature.get("paused") and (feature.get("t") or 0) > 0:
            # 正片已经在推进时不能再次点详情页的 Reanudar：该点击会触发一次新导航，
            # 使本轮的推进确认读到短暂的空探针。
            return {"action": "already_playing"}
        with self.automation_log_to_stderr():
            provider.dismiss_consent(page)
            trigger, label = find_play_trigger(page)
        if trigger is None:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError(
                provider.no_trigger_error,
                "No playable top-level entry was found on the selected detail page.",
                {"visible_labels": initial.get("buttons", [])},
            )
        with self.automation_log_to_stderr():
            return {"action": "click_play_trigger", "label": label,
                    "input": click_trigger(page, trigger)}

    def start_playback_monitor(self, params: dict[str, Any]) -> dict[str, Any]:
        """启动一轮播放监控生命周期：校验参数与状态机约束，可选恢复上次中断
        目标（recovery_target 命中时导航到 detail_url），点播放/确认人工播放，
        可选 seek 回开头，可选进全屏，最后进入 MONITORING 并发 monitor_started。

        生命周期约束：Agent 拥有恢复时宿主不得 start（除非带 _agent_recovery）；
        interrupted_waiting 态必须先 stop_monitor；校验失败抛 CommandError 且
        状态回退到 BROWSER_OPEN。恢复成功时 mark_recovery_succeeded 收敛审计态。
        """
        context = self._require_context()
        active_recovery = self.recovery_store.load().get("last_interruption") or {}
        if (getattr(self, "recovery_owner", "host") == "agent"
                and active_recovery.get("agent_managed")
                and active_recovery.get("session_id") == self.session_id
                and active_recovery.get("recovery_status") in ("pending", "attempting")
                and not params.get("_agent_recovery")):
            raise CommandError("agent_owns_recovery", "Python Agent owns this interrupted session.")
        if self.monitoring:
            raise CommandError("monitor_already_running", "Playback monitoring is already running.")
        if self.state is WorkerState.INTERRUPTED_WAITING:
            raise CommandError(
                "monitor_stop_required",
                "Call stop_monitor after playback_interrupted before starting the next monitoring lifecycle.",
            )
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        # 默认 resume：从头开始只由显式 start_mode=from_start 触发。
        start_mode = params.get("start_mode", "resume")
        if start_mode not in ("resume", "from_start"):
            raise CommandError(
                "invalid_start_mode", "start_mode must be resume or from_start."
            )
        # fullscreen 省略 = 继承会话意图（POST /v1/sessions 传过 true，或上一轮 monitor/start
        # 传过）。恢复链路（recovery_agent 只传 start_mode）因此不会把全屏弄丢。
        fullscreen_param = params.get("fullscreen")
        if fullscreen_param is None:
            fullscreen = self.fullscreen_requested
        elif not isinstance(fullscreen_param, bool):
            raise CommandError("invalid_fullscreen", "fullscreen must be a boolean.")
        else:
            fullscreen = fullscreen_param
        interval = params.get("sample_interval_seconds", DEFAULT_SAMPLE_INTERVAL_SECONDS)
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise CommandError("invalid_interval", "sample_interval_seconds must be a number.")
        try:
            interval = float(interval)
        except (TypeError, ValueError) as exc:
            raise CommandError("invalid_interval", "sample_interval_seconds must be a number.") from exc
        if not MIN_SAMPLE_INTERVAL_SECONDS <= interval <= MAX_SAMPLE_INTERVAL_SECONDS:
            raise CommandError(
                "invalid_interval",
                f"sample_interval_seconds must be within {MIN_SAMPLE_INTERVAL_SECONDS}-{MAX_SAMPLE_INTERVAL_SECONDS}.",
            )
        # 定档会话意图必须排在全部参数校验之后：请求被拒时不得留下副作用。
        self.fullscreen_requested = fullscreen
        # fullscreen=false 只清除全屏记录，不会主动发 F11 把已经全屏的窗口退回去：
        # 本服务只负责“要全屏时保证全屏”，退出全屏归宿主/人工。
        if not fullscreen:
            self.fullscreen = None
            self.fullscreen_restore_attempts = 0

        saved_target = self.recovery_store.recovery_target(
            provider=self.provider.id,
            viewing_profile=viewing_profile(context),
        )
        self.debug("monitor_start_requested", state=self.state.value, start_mode=start_mode,
                   saved_target=saved_target)
        if saved_target is not None:
            page = self.page if self.page is not None and not self.page.is_closed() \
                else (context.pages[0] if context.pages else context.new_page())
            page.goto(saved_target["detail_url"], wait_until="domcontentloaded", timeout=60_000)
            self._wait_page_ready(page, self.provider)
            self.recovery_store.mark_recovery_started(
                provider=self.provider.id, viewing_profile=viewing_profile(context)
            )
        else:
            page = self._selected_detail_page()
        placement = position_unique_chrome_window(page.title(), self.display_target or "primary")
        if not placement.get("ok"):
            raise CommandError(
                "display_target_failed",
                f"Could not verify the browser window on the {self.display_target} display.",
                placement,
            )
        self.window_placement = placement
        if fullscreen:
            # 窗口刚被挪动就紧跟 F11：position_window_on_monitor 会 SetWindowPos 到工作区，
            # 而原先 F11 排在起播确认与 seek 之后，中间几十秒都是非全屏状态。
            self._ensure_fullscreen(page)
        self.page = page
        self._attach_network_observers(page)
        selected_detail_url = safe_url(page.url)
        self.state = WorkerState.STARTING
        self.cancel_requested.clear()
        provider = self.provider
        initial = provider.read_state(page)
        if initial is None:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError("page_navigating", "The selected page is still navigating. Try again shortly.")
        if provider.is_signed_out(initial):
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError(
                "signed_out",
                f"The browser profile is not signed in to {provider.label}.",
                {"provider": provider.id},
            )

        action = self._decide_play_action(page, initial)

        try:
            started = self._wait_for_advance(page)
            if start_mode == "from_start":
                with self.automation_log_to_stderr():
                    seek_result = provider.seek_to_start(page, started)
                settle = self._settle_after_seek(page, seek_result)
                self.last_position = settle["after_seek_position"]
                self.last_advance_at = time.monotonic()
                self.stall_samples = 0
                expected_duration = provider.duration_of(provider.feature_state(started) or {})
                # Disney+ 是 MSE 流，duration 永远为 None；拿不到时长就不拿它当门槛
                # （否则 matches_duration 恒为假，seek 完成后又报 playback_did_not_advance）
                minimum_duration = expected_duration * 0.5 if expected_duration else None
                started = self._wait_for_advance(page, minimum_duration=minimum_duration)
                action = {**action, "start_mode": start_mode,
                          "seek_to_start": {"mechanism": seek_result.get("mechanism"),
                                            "paused_before_wait": settle["paused_before_wait"],
                                            "controls_hidden": settle["controls_hidden"],
                                            "controls_fade_seconds": settle["controls_fade_seconds"],
                                            "pause_mechanism": settle["pause_mechanism"],
                                            "resumed": settle["resumed"],
                                            "resume_mechanism": settle["resume_mechanism"],
                                            "resume_fallback_reason": settle["resume_fallback_reason"]}}
            else:
                action = {**action, "start_mode": start_mode}
            if fullscreen:
                fullscreen_result = self._ensure_fullscreen(page)
                if not fullscreen_result.get("already"):
                    # 真按了一次 F11 才重新确认推进；已在全屏时零动作也零等待
                    started = self._wait_for_advance(page, attempts=3)
                action = {**action, "fullscreen": fullscreen_result}
        except OperationCancelled:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError("start_cancelled", "Playback start was cancelled by stop_monitor.") from None
        except CommandError:
            self.state = WorkerState.BROWSER_OPEN
            raise

        feature = provider.feature_state(started)
        if feature is None:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError("feature_player_missing", "Feature player disappeared after playback started.")
        self.sample_interval_seconds = interval
        self.detail_url = selected_detail_url
        self.target_url = started.get("url")
        self.last_position = provider.time_of(started)
        self.last_advance_at = time.monotonic()
        self.stall_samples = 0
        self.last_observed_status = "playing"
        self.recovery_history = [{"at": utc_now(), "result": "started", **action}]
        self.network_failures = []
        self.monitoring = True
        if saved_target is not None:
            self.recovery_store.mark_recovery_succeeded(
                provider=provider.id, viewing_profile=viewing_profile(context)
            )
        self.state = WorkerState.MONITORING
        self.next_sample_at = time.monotonic() + interval
        self.debug("monitor_started", detail_url=self.detail_url, target_url=self.target_url,
                   start_mode=start_mode, sample_interval_seconds=interval, snapshot=started)
        metadata = {
            "provider": provider.id,
            "detail_url": self.target_url,
            "title": started.get("title"),
            "feature_player": feature,
            "viewing_profile": viewing_profile(context),
            "widevine": widevine_report(page),
            "play_action": action,
            "start_mode": start_mode,
        }
        self.event("monitor_started", metadata=metadata)
        return {**self._browser_data(), "metadata": metadata}

    def _settle_after_seek(self, page: Page, seek_result: dict[str, Any]) -> dict[str, Any]:
        """回到开头后的收敛序列：暂停 → 读落点 → 等进度栏消退 → 恢复播放。

        顺序不可换：暂停态位置冻结，落点读数才等于真实落点；而指针不动时站点才会自动
        收起进度栏（任何真实位移都会把隐藏计时重置）。

        暂停与恢复都先试站点自己的媒体接口（零输入事件）：走原生按键的话，这里的
        「等消退」必然被下一次唤出抹掉（实测过）。
        """
        pause_state = self._set_playback_state(page, False)
        paused_before_wait = pause_state["ok"]
        page.wait_for_timeout(SEEK_SETTLE_MS)
        seeked_at = time.monotonic()
        after_seek = self.provider.read_state(page)
        after_seek_position = self.provider.time_of(after_seek)
        # 落点阀值必须把「已经播了多久」算进去：固定 5 秒后再要求 <= 2.0 秒，
        # 只在 seek 之后就停住的站点成立。Disney+ 实测 seek 在 0.2 秒内生效且
        # 立刻继续播，5 秒后读到 5.26 秒 → 被误判为「没回到开头」（机制明明报了 ok）；
        # ensure_paused 未生效时（读不到正片/按键落空）播放仍在推进，同样要算进去。
        elapsed_since_seek = time.monotonic() - seeked_at
        landed_at_start = not self.provider.snapshot_unreadable(after_seek) \
            and after_seek_position is not None \
            and after_seek_position <= AT_START_SECONDS + elapsed_since_seek
        if not seek_result.get("ok") or not landed_at_start:
            raise CommandError(
                "start_from_beginning_failed",
                "The feature player did not reach the beginning after starting playback.",
                {"seek_result": seek_result, "after_seek": after_seek,
                 "after_seek_position": after_seek_position,
                 "landed_at_start": landed_at_start,
                 "elapsed_since_seek": round(elapsed_since_seek, 2)},
            )
        # 等进度栏自然消退：纯 DOM 轮询（零鼠标输入）。超时只警告——控件没消退
        # 不该把「已回到开头」变成失败，本轮已经用暂停态的落点读过判据了。
        # 耗时写进元数据：它既是「消退了多久」的证据，也是校准预算的唯一依据。
        fade_started_at = time.monotonic()
        controls_hidden = self.provider.wait_controls_hidden(page)
        controls_fade_seconds = round(time.monotonic() - fade_started_at, 2)
        if not controls_hidden:
            self.log(f"playback controls did not fade within "
                     f"{CONTROLS_FADE_TIMEOUT_SECONDS}s; resuming playback anyway")
        resume_state = self._set_playback_state(page, True)
        return {"after_seek": after_seek, "after_seek_position": after_seek_position,
                "paused_before_wait": paused_before_wait,
                "pause_mechanism": pause_state["mechanism"],
                "controls_hidden": controls_hidden,
                "controls_fade_seconds": controls_fade_seconds,
                "resumed": resume_state["ok"],
                "resume_mechanism": resume_state["mechanism"],
                "resume_fallback_reason": resume_state.get("quiet_reason")}

    def _set_playback_state(self, page: Page, want_playing: bool) -> dict[str, Any]:
        """切换播放/暂停：先试站点自己的媒体接口（零输入事件），失败才退回原生按键。

        退回必须保留：``play()`` 可能被 autoplay 策略 reject，站点控制器也可能不跟随元素
        状态（都未取证）。但原生按键一定会唤出进度条，所以退回时必须把静默失败的原因
        带进证据，调用方才能分清“静默成功”与“静默不可用”。
        """
        quiet = self.provider.set_playing_quiet(page, want_playing)
        if quiet.get("ok"):
            return quiet
        with self.automation_log_to_stderr():
            if want_playing:
                ok = self.provider.ensure_playing(page)
            else:
                ok = self.provider.ensure_paused(page)
        return {"ok": ok, "mechanism": "native_key", "quiet_reason": quiet.get("reason"),
                "quiet": quiet}

    def _ensure_fullscreen(self, page: Page) -> dict[str, Any]:
        """确保浏览器级全屏并把结果记进会话状态；失败转 fullscreen_failed 交调用方。"""
        result = ensure_browser_fullscreen(page)
        if not result["entered"]:
            raise CommandError("fullscreen_failed", "Could not enter browser F11 fullscreen.", result)
        self.fullscreen = result
        self.fullscreen_restore_attempts = 0
        return result

    def _maintain_fullscreen(self, page: Page) -> None:
        """监控期间维持全屏：掉了就有限次补按 F11，**不升级成播放中断**。

        全屏是观感/录制质量，不是播放故障；``_escalate`` 会真关掉监控并把生命周期交给
        恢复流程，代价远大于补一下按键。补按次数耗尽后不再按键（否则人工退出全屏会被
        无休止地抢回来），只发一次 fullscreen_unrecoverable 把事实交给调用方。
        """
        state = browser_fullscreen_state(page)
        if state.get("fullscreen"):
            self.fullscreen_restore_attempts = 0
            return
        if not state.get("known"):
            return
        if self.fullscreen_restore_attempts >= FULLSCREEN_RESTORE_MAX_ATTEMPTS:
            return
        self.fullscreen_restore_attempts += 1
        try:
            result = ensure_browser_fullscreen(page)
        except (PlaywrightError, OSError, RuntimeError) as exc:
            result = {"entered": False, "reason": exc.__class__.__name__}
        self.fullscreen = result
        self.event("fullscreen_restore", ok=bool(result.get("entered")),
                   attempt=self.fullscreen_restore_attempts, geometry=state, result=result)
        if (not result.get("entered")
                and self.fullscreen_restore_attempts >= FULLSCREEN_RESTORE_MAX_ATTEMPTS):
            self.event("fullscreen_unrecoverable",
                       attempts=self.fullscreen_restore_attempts, last=result)

    def _attach_network_observers(self, page: Page) -> None:
        """记录真实 HTTP 失败；仅媒体相关失败可直接判为播放网络中断。"""
        if self._network_observer_page is page:
            return
        self._network_observer_page = page
        page.on("response", self._observe_response)
        page.on("requestfailed", self._observe_request_failed)

    def _append_network_failure(self, *, source: str, url: str, resource_type: str,
                                status: int | None = None, failure: str | None = None) -> None:
        """追加一条脱敏网络失败记录（去 query），按媒体类型标记 media_related，
        并截断到 MAX_NETWORK_FAILURES 条。"""
        media_like = resource_type == "media" or url.lower().split("?", 1)[0].endswith(
            (".m3u8", ".mpd", ".m4s", ".ts", ".ism")
        )
        item = {
            "at": recovery_utc_now(), "source": source, "url": safe_url(url),
            "resource_type": resource_type, "status": status, "failure": failure,
            "media_related": media_like,
        }
        self.network_failures = [*self.network_failures, item][-MAX_NETWORK_FAILURES:]
        self.debug("network_failure", failure=item)

    def _observe_response(self, response: Any) -> None:
        """response 监听器：仅在监控中记录 HTTP >=400 的失败响应。"""
        if not self.monitoring or response.status < 400:
            return
        request = response.request
        self._append_network_failure(
            source="http_response", url=response.url, resource_type=request.resource_type,
            status=response.status,
        )

    def _observe_request_failed(self, request: Any) -> None:
        """requestfailed 监听器：仅在监控中记录请求失败及其原因字符串。"""
        if not self.monitoring:
            return
        self._append_network_failure(
            source="request_failed", url=request.url, resource_type=request.resource_type,
            failure=str(request.failure or "unknown"),
        )

    def _monitor_record(self, snapshot: dict[str, Any] | None, status: str) -> None:
        """把当前观测（位置/暂停/ready/网络/媒体错误/停滞计数/网络失败）
        脱敏后写入 RecoveryStore 的 active_monitor，供崩溃后审计。"""
        feature = self.provider.feature_state(snapshot)
        self.recovery_store.record_monitor({
            "session_id": self.session_id, "provider": self.provider.id,
            "viewing_profile": viewing_profile(self.context) if self.context else None,
            "detail_url": self.detail_url, "playback_url": safe_url(self.page.url) if self.page else None,
            "started_at": self.recovery_history[0]["at"] if self.recovery_history else None,
            "last_observation": {
                "at": recovery_utc_now(), "status": status,
                "current_time": self.provider.time_of(snapshot),
                "paused": feature.get("paused") if feature else None,
                "ready_state": feature.get("ready") if feature else None,
                "network_state": feature.get("network") if feature else None,
                "media_error": self.provider.player_error(snapshot),
                "player_message": self.provider.content_error(snapshot),
                "stall_samples": self.stall_samples,
                "network_failures": self.network_failures,
            },
        })

    def _has_media_network_failure(self) -> bool:
        """判断已记录的网络失败中是否存在媒体相关（媒体分片/清单）项。"""
        return any(item.get("media_related") for item in self.network_failures)

    @staticmethod
    def recovery_retry_policy() -> dict[str, Any]:
        """宿主模式的重试策略：无限重试，初始延迟 5/10/20 秒封顶；
        随 playback_interrupted 事件的 retry_policy 字段下发给 C++。"""
        return {
            "owner": "host",
            "mode": "infinite",
            "initial_delays_seconds": list(RECOVERY_RETRY_DELAYS_SECONDS),
            "max_delay_seconds": RECOVERY_RETRY_DELAYS_SECONDS[-1],
        }

    def _escalate(self, classification: str, snapshot: dict[str, Any] | None) -> None:
        """升级为播放中断：停止监控、进入 interrupted_waiting，生成 incident
        （含证据与按 owner 区分的重试策略）持久化后发 playback_interrupted。

        agent_managed 时策略为 bounded 3 次（Agent 自主重试），否则宿主无限重试；
        resume_target 携带 detail_url/playback_url/position_seconds 供恢复使用。
        """
        self.monitoring = False
        self.next_sample_at = None
        self.state = WorkerState.INTERRUPTED_WAITING
        feature = self.provider.feature_state(snapshot)
        agent_managed = getattr(self, "recovery_owner", "host") == "agent"
        retry_policy = ({"owner": "agent", "mode": "bounded", "max_attempts": 3}
                        if agent_managed else self.recovery_retry_policy())
        interruption = {
            "incident_id": str(uuid4()), "session_id": self.session_id, "agent_managed": agent_managed,
            "at": recovery_utc_now(), "provider": self.provider.id,
            "viewing_profile": viewing_profile(self.context) if self.context else None,
            "detail_url": self.detail_url, "playback_url": safe_url(self.page.url) if self.page else None,
            "position_seconds": self.provider.time_of(snapshot), "classification": classification,
            "recovery_status": "pending", "retry_policy": retry_policy,
            "evidence": {
                "paused": feature.get("paused") if feature else None,
                "ready_state": feature.get("ready") if feature else None,
                "network_state": feature.get("network") if feature else None,
                "media_error": self.provider.player_error(snapshot),
                "player_message": self.provider.content_error(snapshot),
                "stall_samples": self.stall_samples,
                "network_failures": self.network_failures,
            },
        }
        self.recovery_store.record_interruption(interruption)
        self.debug("playback_interrupted", classification=classification, interruption=interruption)
        self.event(
            "playback_interrupted", classification=classification,
            incident_id=interruption["incident_id"], provider=self.provider.id,
            viewing_profile=interruption["viewing_profile"],
            resume_target={key: interruption[key] for key in ("detail_url", "playback_url", "position_seconds")},
            evidence=interruption["evidence"], attempt_history=self.recovery_history,
            retry_policy=interruption["retry_policy"],
            required_lifecycle=("agent_owned" if agent_managed else
                                "call monitor/stop, wait using retry_policy, then call monitor/start to resume this target"),
        )

    def _emit_observation(self, event_name: str, snapshot: dict[str, Any] | None,
                          status: str) -> None:
        """一次采样的三件套：写调试日志、持久化监控记录、发心跳/终态事件。"""
        self.debug("monitor_observation", event_name=event_name, status=status,
                   state=self.state.value, snapshot=snapshot, stall_samples=self.stall_samples,
                   network_failures=self.network_failures)
        self._monitor_record(snapshot, status)
        self.event(
            event_name,
            state=self.state.value,
            status=status,
            snapshot=snapshot,
            target_url=self.target_url,
            stall_samples=self.stall_samples,
        )

    def monitor_tick(self) -> None:
        """监控采样的单次 tick：检查页面存活/导航、网络失败、播放器错误、
        暂停、播完，以及停滞判定（时间窗 + 连续样本双条件）。

        判定异常时经 _escalate 中断监控并 return（不再排下一次采样）；
        正常时把 next_sample_at 推进一个采样间隔。
        """
        if not self.monitoring:
            return
        page = self.page
        provider = self.provider
        if page is None or page.is_closed() or self.context is None:
            self._close_browser(reason="browser_window_closed", emit_event=True)
            return
        # 模糊匹配：只要还在 provider 域名内就算同一页面。严格路径前缀会把
        # 站内导航（播放页 → 详情页）或未知路径形态误报成 page_navigated，
        # 一进监控就 _escalate 把 monitoring 关掉。
        if not host_belongs_to(provider, page.url):
            self._escalate("page_navigated", {"url": page.url, "target_url": self.target_url})
            return

        snapshot = provider.read_state(page)
        content_error: str | None = None
        if self._has_media_network_failure():
            self._emit_observation("playback_heartbeat", snapshot, "network_http_error")
            self._escalate("network_http_error", snapshot)
            return
        if provider.snapshot_unreadable(snapshot):
            self.stall_samples += 1
            self._emit_observation("playback_heartbeat", None, "page_navigating")
        else:
            feature = provider.feature_state(snapshot)
            content_error = provider.content_error(snapshot)
            if content_error and self._content_error_blocks_playback(snapshot, feature):
                self._emit_observation("playback_heartbeat", snapshot, "player_message")
                self._escalate("content_or_player_error", snapshot)
                return
            if provider.player_error(snapshot):
                self._emit_observation("playback_heartbeat", snapshot, "media_error")
                self._escalate("media_error", snapshot)
                return
            if feature is None:
                self.stall_samples += 1
                self._emit_observation("playback_heartbeat", snapshot, "feature_player_missing")
            elif feature.get("ended") is True:
                self.monitoring = False
                self.next_sample_at = None
                self.state = WorkerState.ENDED
                self._emit_observation("playback_ended", snapshot, "ended")
                return
            elif feature.get("size") == "0x0":
                # 用户主动暂停时正片仍是可见的；0x0 表示正片 DOM 已被 Prime 收起，
                # 页面只剩 hero 预告，不能将这种播放器消失伪装成正常暂停。
                self.stall_samples += 1
                self._emit_observation("playback_heartbeat", snapshot, "feature_player_missing")
            elif feature.get("paused"):
                # 暂停是合法状态，不能当停滞：否则用户暂停超过 stall_window 就会误发
                # playback_interrupted（Chrome 上 paused 是可靠的，实测干净地在 true/false 间切）。
                self.stall_samples = 0
                self.last_advance_at = time.monotonic()
                self._emit_observation("playback_heartbeat", snapshot, "paused")
                if self.last_observed_status != "paused":
                    self.event("playback_paused", snapshot=snapshot)
                self.last_observed_status = "paused"
            else:
                position = provider.time_of(snapshot)
                duration = provider.duration_of(feature)
                now = time.monotonic()
                if (
                    position is not None
                    and duration is not None
                    and duration > 0
                    and position >= duration - 1
                ):
                    self.monitoring = False
                    self.next_sample_at = None
                    self.state = WorkerState.ENDED
                    self._emit_observation("playback_ended", snapshot, "ended")
                    return
                if provider.monotonic_position:
                    advanced = position is not None and (
                        self.last_position is None
                        or position > self.last_position + 0.1
                    )
                else:
                    # 内容时间门控刷新且会小幅倒退，所以要求比见过的最好位置多走一段
                    advanced = position is not None and (
                        self.last_position is None
                        or position >= self.last_position + provider.progress_min_seconds
                    )
                # 读数空档内绝不累计停滞：Disney+ 实测有空档 12s，而 STALL_SAMPLE_LIMIT
                # 在 2s 间隔下只容忍 6s，不靠窗口兜住就会把“读数没刷新”当成停播。
                within_window = self.last_advance_at is None or (
                    now - self.last_advance_at < provider.stall_window_seconds
                )
                if advanced and position is not None:
                    self.last_position = position
                    self.last_advance_at = now
                    self.stall_samples = 0
                    self.last_observed_status = "playing"
                    self._emit_observation("playback_heartbeat", snapshot, "playing")
                elif position is not None and (
                    self.last_position is None or position > self.last_position
                ):
                    # 在走但不够一个判定步长：更新记录值，仍算在播
                    self.last_position = position
                    self.last_observed_status = "playing"
                    self._emit_observation("playback_heartbeat", snapshot, "playing")
                elif within_window:
                    self.last_observed_status = "playing"
                    self._emit_observation("playback_heartbeat", snapshot, "playing")
                else:
                    self.stall_samples += 1
                    self.last_observed_status = "stalled"
                    self._emit_observation("playback_heartbeat", snapshot, "not_advancing")

        # 时间窗（而非采样次数）：provider 的位置读数刷新粒度不同，Disney+ 实测有空档 12s
        stalled_for = None
        if self.last_advance_at is not None:
            stalled_for = time.monotonic() - self.last_advance_at
        if self.stall_samples >= STALL_SAMPLE_LIMIT or (
            self.last_observed_status == "stalled"
            and stalled_for is not None
            and stalled_for >= provider.stall_window_seconds
        ):
            self._escalate("playback_stalled", snapshot)
            return
        if self.fullscreen_requested:
            self._maintain_fullscreen(page)
        if content_error:
            self._record_content_notice(snapshot, content_error)
        self.next_sample_at = time.monotonic() + self.sample_interval_seconds

    def _content_error_blocks_playback(self, snapshot: dict[str, Any] | None,
                                       feature: dict[str, Any] | None) -> bool:
        """页面文案命中「不可用」类判据时，播放侧是否真的不能播。

        光有文案不够：`media_probe` 与 `pv_page` 的 errorText 正则把
        `no disponible|not available|try again|problem|unavailable` 一网打尽，而 Prime
        拖动回开头后弹的「Subtítulos no disponibles」止于字幕，正片照常推进
        （`tools/probe_toast_window.py` 采样 20 次 content_error 全程为 None，
        是否命中取决于时序）。
        真不可播的签名是播放器不见了 / 媒体错误 / 正片被收起 / 单调站点 readyState 起不来；
        位置不动的兜底仍由停滞时间窗负责，不在这里另造一套。
        """
        if feature is None or self.provider.player_error(snapshot):
            return True
        if feature.get("size") == "0x0":
            return True
        # Disney+ 在播时 readyState 实测只有 {0,1}，这条判据只对单调站点生效
        return self.provider.monotonic_position and (feature.get("ready") or 0) < 2

    def _record_content_notice(self, snapshot: dict[str, Any] | None, message: str) -> None:
        """非阻断性页面提示：只说一次，不停监控也不升级。

        文案本来就在 heartbeat 的 snapshot 里（`player_message`/`contentError`），这里只负责
        「不影响播放但宿主应该知道」的信号；按变化发事件是为了避免每拍刷。"""
        if message != self.last_content_notice:
            feature = self.provider.feature_state(snapshot)
            self.event("content_notice", message=message,
                       paused=None if feature is None else feature.get("paused"),
                       position_seconds=self.provider.time_of(snapshot))
        self.last_content_notice = message

    def get_browser_state(self, params: dict[str, Any]) -> dict[str, Any]:
        """返回当前会话快照；session_id 不匹配或未开浏览器时抛 CommandError。"""
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        return self._browser_data()

    def get_playback_state(self, params: dict[str, Any]) -> dict[str, Any]:
        """返回会话快照 + 目标 URL + 当前页面播放器快照 + Widevine 报告；
        页面不可用时抛 page_not_available。"""
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        snapshot = self.provider.read_state(page)
        return {
            **self._browser_data(),
            "target_url": self.target_url,
            "snapshot": snapshot,
            "widevine": widevine_report(page),
        }

    def seek_to_start(self, params: dict[str, Any]) -> dict[str, Any]:
        """把正片回到开头。两站机制不同，均封在 provider.seek_to_start。

        **必须重置 ``last_position``/``stall_samples``/``last_advance_at``**：监控判推进靠
        ``position > last_position + 0.1``，而 seek 后位置从（比如）600 秒跌到 0，
        若不重置基线会把“成功回到开头”当成停滞，连打 STALL_SAMPLE_LIMIT 次后
        ``_escalate`` 停掉监控。停滞时间窗同理：不等基线一起重置，消退等待那几秒会被
        算成「很久没推进」。

        ``wait_controls``（默认 true）：seek 本身必然唤出进度条（拖动与点按钮都是真实
        输入），不等就是一直挂在画面上。传 false 可立即返回（宿主自己掌控时延）。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        wait_controls = params.get("wait_controls", True)
        if not isinstance(wait_controls, bool):
            raise CommandError("invalid_wait_controls", "wait_controls must be a boolean.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        provider = self.provider
        if not provider.seek:
            raise CommandError(
                "seek_not_supported",
                f"{provider.label} does not support seeking back to the start.",
                {"provider": provider.id},
            )

        before = provider.read_state(page)
        before_t = provider.time_of(before)
        before_duration = None
        feature = provider.feature_state(before)
        if feature is not None:
            before_duration = provider.duration_of(feature)

        with self.automation_log_to_stderr():
            result = provider.seek_to_start(page, before)

        # seek 会让播放器短暂重载；等它就绪，否则紧接着的采样会读到
        # readyState=0 的占位元数据（实测 HBO 会先出现 dur=360000 的占位值）。
        page.wait_for_timeout(1_500)
        after = provider.read_state(page)
        after_t = provider.time_of(after)
        if provider.snapshot_unreadable(after):
            # 读不到不代表失败（页面正在重载），但必须显式说明，不能默认成功。
            landed: bool | None = None
        else:
            landed = after_t is not None and after_t <= AT_START_SECONDS

        if landed:
            self.last_position = after_t
            self.stall_samples = 0
            self.last_advance_at = time.monotonic()
        controls_hidden: bool | None = None
        controls_fade_seconds: float | None = None
        if landed and wait_controls:
            # 纯 DOM 轮询（零输入），典型 3.4s、上限 CONTROLS_FADE_TIMEOUT_SECONDS；
            # 没等到只记录不报错：控件没消退不该把「已回到开头」变成失败。
            fade_started_at = time.monotonic()
            controls_hidden = provider.wait_controls_hidden(page)
            controls_fade_seconds = round(time.monotonic() - fade_started_at, 2)
        self.event("seek_to_start", before_t=before_t, after_t=after_t,
                   landed_at_start=landed, mechanism=result.get("mechanism"),
                   controls_hidden=controls_hidden)
        action_ok = bool(result.get("ok"))
        return {
            **self._browser_data(),
            "mechanism": result.get("mechanism"),
            # 只有「确实读到落在开头」才报成功。读不到位置（landed=None）时 ok=False，
            # 由 landed_at_start=None 与 landed_at_start=False 区分「未知」与「确定没到」。
            # 详见 failures.md 的 F-probe-silent：空/缺省结果不得直接当事实。
            "ok": bool(action_ok and landed),
            "landed_at_start": landed,
            "before_t": before_t,
            "after_t": after_t,
            "duration": before_duration,
            # null = 没等（wait_controls=false 或没落在开头），不是「已消退」
            "controls_hidden": controls_hidden,
            "controls_fade_seconds": controls_fade_seconds,
            "detail": result,
        }

    def set_fullscreen(self, params: dict[str, Any]) -> dict[str, Any]:
        """显式切换浏览器级全屏（幂等）：true 保证进入，false 保证退出。

        `monitor/start` 的 `fullscreen=false` 只清除意图、**不会**退全屏（不能让一次普通
        start 把用户的窗口状态改掉），所以收窗必须由这条显式命令发起。会话意图随之定档：
        退全屏后 `monitor_tick` 不再补按 F11。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        wanted = params.get("fullscreen")
        if not isinstance(wanted, bool):
            raise CommandError("invalid_fullscreen", "fullscreen must be a boolean.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        with self.automation_log_to_stderr():
            result = (ensure_browser_fullscreen(page) if wanted
                      else ensure_browser_windowed(page))
        achieved = bool(result.get("entered") if wanted else result.get("windowed"))
        if not achieved:
            raise CommandError(
                "fullscreen_failed" if wanted else "unfullscreen_failed",
                "Could not enter browser F11 fullscreen." if wanted
                else "Could not leave browser F11 fullscreen.",
                result,
            )
        self.fullscreen_requested = wanted
        self.fullscreen_restore_attempts = 0
        self.fullscreen = result if wanted else None
        self.event("fullscreen_changed", fullscreen=wanted, already=bool(result.get("already")),
                   geometry=result.get("geometry"))
        return {**self._browser_data(), "fullscreen": result}

    def pause_playback(self, params: dict[str, Any]) -> dict[str, Any]:
        """暂停正片并结束本轮监控生命周期（宿主录制任务的收口动作）。

        语义边界：先读 ``paused`` 再决定按 Space（复用 ``provider.ensure_paused``，
        禁盲 toggle）；只有确认读到 ``paused=True`` 才算成功并停监控——读不到正片
        不按键直接报错，按了读不回成功也报错且监控原地不动，宿主可继续查状态。
        返回的位置是暂停态读数（冻结值），可作录制分段边界对账。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        provider = self.provider
        before = provider.read_state(page)
        before_feature = provider.feature_state(before) if before is not None else None
        if before_feature is None:
            raise CommandError(
                "feature_player_missing",
                f"No feature player to pause on the {provider.label} page.",
                {"provider": provider.id, "status": (before or {}).get("status")},
            )
        before_paused = bool(before_feature.get("paused"))
        pause_state = self._set_playback_state(page, False)
        after_paused = pause_state["ok"]
        if not after_paused:
            raise CommandError(
                "pause_not_confirmed",
                "The feature player did not confirm paused after the pause action.",
                {"before_paused": before_paused, "after_paused": after_paused,
                 "mechanism": pause_state["mechanism"]},
            )
        paused_state = provider.read_state(page)
        position_seconds = provider.time_of(paused_state)
        monitor_stopped = self.monitoring or self.state in {
            WorkerState.STARTING,
            WorkerState.INTERRUPTED_WAITING,
        }
        if monitor_stopped:
            self.stop_monitor({"keep_browser_open": True})
        self.event("playback_paused_by_host", before_paused=before_paused,
                   position_seconds=position_seconds, monitor_stopped=monitor_stopped)
        return {
            **self._browser_data(),
            "before_paused": before_paused,
            "after_paused": True,
            "position_seconds": position_seconds,
            "monitor_stopped": monitor_stopped,
        }

    def stop_monitor(self, params: dict[str, Any]) -> dict[str, Any]:
        """停止监控生命周期：置 cancel_requested 并回 BROWSER_OPEN 态，已结束则保留 ENDED；
        keep_browser_open=False 时连浏览器一并关闭。返回是否此前确在监控中。"""
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        keep_browser_open = params.get("keep_browser_open", True)
        if not isinstance(keep_browser_open, bool):
            raise CommandError("invalid_keep_browser_open", "keep_browser_open must be a boolean.")
        was_monitoring = self.monitoring or self.state in {
            WorkerState.STARTING,
            WorkerState.INTERRUPTED_WAITING,
        }
        self.cancel_requested.set()
        self.monitoring = False
        self.next_sample_at = None
        self.stall_samples = 0
        if self.state is not WorkerState.ENDED:
            self.state = WorkerState.BROWSER_OPEN
        self.debug("monitor_stopped", was_monitoring=was_monitoring,
                   keep_browser_open=keep_browser_open)
        self.event("monitor_stopped", was_monitoring=was_monitoring, keep_browser_open=keep_browser_open)
        if not keep_browser_open:
            self._close_browser(reason="stop_monitor_requested_close", emit_event=True)
        return {**self._browser_data(), "was_monitoring": was_monitoring,
                "keep_browser_open": keep_browser_open}

    def close_browser(self, params: dict[str, Any]) -> dict[str, Any]:
        """校验 session_id 后关闭浏览器会话并发出 browser_closed 事件。"""
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        session_id = self.session_id
        self._close_browser(reason="close_browser_requested", emit_event=True)
        return {"session_id": session_id, "state": self.state.value, "browser_open": False}

    def health(self) -> dict[str, Any]:
        """返回健康检查信息：协议版本、状态机、Playwright 就绪情况、
        各 provider 公开字段、可选浏览器与窗口模式。"""
        return {
            "protocol": PROTOCOL_VERSION,
            "state": self.state.value,
            "playwright_ready": self.playwright is not None,
            "provider": self.provider.id,
            "providers": provider_public_fields(),
            "browser_choices": list(BROWSER_CHOICES),
            "launch_modes": list(LAUNCH_MODES),
        }

    def process_command(self, command: dict[str, Any]) -> dict[str, Any]:
        """在唯一 Playwright 线程执行一条 transport-neutral 命令。"""
        request_id = command.get("request_id")
        try:
            method = command.get("method")
            params = command.get("params", {})
            if not isinstance(method, str):
                raise CommandError("invalid_command", "method must be a string.")
            if not isinstance(params, dict):
                raise CommandError("invalid_command", "params must be an object.")
            methods = {
                "health": self.health,
                "get_debug_settings": self.get_debug_settings,
                "set_debug": lambda: self.set_debug(params),
                "open_browser": lambda: self.open_browser(params),
                "get_browser_state": lambda: self.get_browser_state(params),
                "start_playback_monitor": lambda: self.start_playback_monitor(params),
                "get_playback_state": lambda: self.get_playback_state(params),
                "seek_to_start": lambda: self.seek_to_start(params),
                "set_fullscreen": lambda: self.set_fullscreen(params),
                "pause_playback": lambda: self.pause_playback(params),
                "stop_monitor": lambda: self.stop_monitor(params),
                "close_browser": lambda: self.close_browser(params),
                "shutdown": self._shutdown_command,
            }
            handler = methods.get(method)
            if handler is None:
                raise CommandError("unknown_method", f"Unknown method: {method}")
            return self._result_payload(request_id, ok=True, data=handler())
        except CommandError as exc:
            return self._result_payload(request_id, ok=False, error=exc)
        except PlaywrightError as exc:
            self.log(traceback.format_exc())
            return self._result_payload(
                request_id,
                ok=False,
                error=CommandError("playwright_error", exc.__class__.__name__),
            )
        except Exception as exc:  # noqa: BLE001 - every transport needs a JSON error at this process boundary.
            self.log(traceback.format_exc())
            return self._result_payload(
                request_id,
                ok=False,
                error=CommandError("worker_error", exc.__class__.__name__),
            )

    def dispatch(self, command: dict[str, Any]) -> None:
        """JSON Lines adapter: process then publish its response on stdout.

        stdin 适配器：处理命令并把结果以一行 JSON 写到 stdout 协议通道。
        """
        self.emit(self.process_command(command))

    def submit(self, command: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        """HTTP adapter: queue work and wait without touching Playwright from its request thread.

        HTTP 适配器：runtime 未就绪直接返回 worker_not_ready；stop_monitor 预先
        置取消标记以便打断进行中的启动；命令入队后在回执队列上限时等待，超时
        返回 operation_timeout。请求线程全程不触碰 Playwright。
        """
        if not self.runtime_ready.is_set():
            return self._result_payload(
                command.get("request_id"),
                ok=False,
                error=CommandError("worker_not_ready", "Playwright runtime has not started."),
            )
        if command.get("method") in ("stop_monitor", "pause_playback"):
            self.cancel_requested.set()
        reply: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self.commands.put(CommandEnvelope(command=command, reply=reply))
        try:
            return reply.get(timeout=timeout_seconds)
        except queue.Empty:
            return self._result_payload(
                command.get("request_id"),
                ok=False,
                error=CommandError("operation_timeout", "The automation command did not finish before its timeout."),
            )

    def _shutdown_command(self) -> dict[str, Any]:
        """shutdown 命令实现：置 running=False 令主循环退出，并关闭浏览器。"""
        session_id = self.session_id
        self.running = False
        self._close_browser(reason="shutdown_requested", emit_event=True)
        return {"session_id": session_id, "state": self.state.value}

    def _reader(self) -> None:
        """stdin 读取线程：逐行解析 JSON 命令入队（非法行发 _invalid_json 占位），
        stop_monitor 预先置取消标记；stdin 关闭时投递 None 哨兵触发停机。"""
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                self.commands.put({"_invalid_json": True})
                continue
            if isinstance(command, dict) and command.get("method") in ("stop_monitor", "pause_playback"):
                self.cancel_requested.set()
            self.commands.put(command if isinstance(command, dict) else {"_invalid_json": True})
        self.commands.put(None)

    def run(self, *, read_stdin: bool = True) -> int:
        """核心线程主循环：启动 Playwright（失败序列化 startup_error 后返回 1），
        可选启动 stdin 读取线程，然后按「下一次采样时间 vs 队列超时」驱动——
        队列为空且到点时执行 monitor_tick，否则处理命令/信封/协议错误。
        退出时保证关闭浏览器、停止 Playwright 并清理就绪事件。
        """
        try:
            self.start_runtime()
            self.runtime_ready.set()
        except Exception as exc:  # noqa: BLE001 - startup failures must be serialized for the C++ host.
            self.startup_error = exc.__class__.__name__
            self.runtime_ready.set()
            self.log(traceback.format_exc())
            self.emit(
                {
                    "type": "event",
                    "event": "worker_start_failed",
                    "error": {"code": "startup_error", "message": exc.__class__.__name__},
                }
            )
            return 1

        if read_stdin:
            reader = threading.Thread(target=self._reader, name="json-lines-reader", daemon=True)
            reader.start()
        try:
            while self.running:
                timeout: float | None = None
                if self.monitoring and self.next_sample_at is not None:
                    timeout = max(0.0, self.next_sample_at - time.monotonic())
                try:
                    command = self.commands.get(timeout=timeout)
                except queue.Empty:
                    self.monitor_tick()
                    continue
                if command is None:
                    self.log("stdin closed; shutting down")
                    self.running = False
                    continue
                if isinstance(command, CommandEnvelope):
                    command.reply.put(self.process_command(command.command))
                    continue
                if command.get("_invalid_json"):
                    self.emit(
                        {
                            "type": "event",
                            "event": "protocol_error",
                            "error": {"code": "invalid_json", "message": "Each command must be one JSON object."},
                        }
                    )
                    continue
                self.dispatch(command)
        finally:
            self._close_browser(reason="worker_exit", emit_event=False)
            if self.playwright is not None:
                self.playwright.stop()
                self.playwright = None
            self.runtime_ready.clear()
            self.log("Worker stopped")
        return 0


def parse_args() -> argparse.Namespace:
    """解析命令行；强制要求 --stdio，保持 JSON Lines 运行方式的显式性。"""
    parser = argparse.ArgumentParser(description="Prime Video JSON Lines automation worker")
    parser.add_argument("--stdio", action="store_true", required=True,
                        help="Use stdin/stdout for the JSON Lines protocol.")
    return parser.parse_args()


def main() -> int:
    """命令行入口：以真实 stdout/stderr 运行 Worker 主循环。"""
    parse_args()
    return PlaybackWorker(sys.stdout, sys.stderr).run()


if __name__ == "__main__":
    raise SystemExit(main())
