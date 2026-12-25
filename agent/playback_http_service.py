"""仅供本机可行性测试的流媒体播放 HTTP API（Prime Video / HBO Max / Netflix）。

服务固定绑定 127.0.0.1，不提供鉴权、SSE 或远程访问。C++ 通过普通 HTTP 请求
控制一个浏览器 Session；Worker 事件以 HTTP POST 回调给 C++ 的 loopback 接收端。
站点由 `POST /v1/sessions` 的 `provider` 选择（`aws` | `hbo` | `netflix`，默认 `aws`）；
可用取值与各自的窗口模式/浏览器约束见 `GET /v1/health` 的 `providers`。
正式部署前必须补充鉴权、事件重放持久化与运行生命周期管理。
"""

from __future__ import annotations

import argparse
import json
import queue
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from playback_audit import append_callback_record, append_jsonl
from playback_commands import CommandRegistry, valid_request_id
from playback_recovery import default_debug_log_path, default_faults_log_path, safe_url
from playback_worker import LOG_ARCHIVE_EVENTS, PlaybackWorker
from providers import provider_capabilities
from recovery_agent import RecoveryAgent
from recovery_model import ModelClient, ModelConfig, ModelError

API_PROTOCOL_VERSION = "prime-video-api/v1"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 43180
DEFAULT_CALLBACK_URL = "http://127.0.0.1:2233/session/status"
MAX_REQUEST_BYTES = 64 * 1024
MAX_CALLBACK_URL_LENGTH = 2_048
CALLBACK_TIMEOUT_SECONDS = 5
CALLBACK_RETRY_DELAYS = (1.0, 3.0)
CALLBACK_ATTEMPT_AUDIT_EVENTS = ("playback_ended", "monitor_stopped")
CALLBACK_LOG_EVENTS = (*CALLBACK_ATTEMPT_AUDIT_EVENTS, *LOG_ARCHIVE_EVENTS,
                       "next_episode_ready", "fullscreen_unrecoverable")
HOST_OUTCOMES = ("stop", "notice_only", "not_recording", "already_handled", "wrong_session",
                 "duplicate", "held_recovery", "ignored", "accepted", "recording")
# 开窗/关窗的预算被命令入口与 request_id 登记两处共用，必须是同一个值。
OPEN_BROWSER_TIMEOUT_SECONDS = 90.0
CLOSE_BROWSER_TIMEOUT_SECONDS = 15.0
# 看门狗阈值必须大于「单条事件最坏耗时」= 3 次尝试 × 超时 + 两次退避（19s），
# 否则按设计在重试的投递会被记成 callback_delivery_stalled。
CALLBACK_STALL_WARNING_SECONDS = 25.0


def utc_now() -> str:
    """返回当前 UTC 时间的 ISO 8601 字符串，用于 HTTP 响应的时间戳字段。"""
    return datetime.now(timezone.utc).isoformat()


class CallbackConfigurationError(ValueError):
    """Raised when the fixed event endpoint is not a local HTTP URL.

    只在**固定回调地址**自检失败时抛出（映射为 HTTP 400 invalid_callback_url）。
    请求体里的 ``callback_url`` 已被忽略（事件固定推送到 ``DEFAULT_CALLBACK_URL``），
    所以用户输入不可能触发这个错误。
    """


class EventCallbackDispatcher:
    """Posts events off the Automation Core thread, preserving event order per callback.

    事件回调分发器：把事件投递从 Playwright 唯一线程剥离到独立守护线程，
    并按单个回调 URL 保证事件顺序（单线程队列消费），避免网络慢拖垮自动化。
    """

    def __init__(self, stderr: Any) -> None:
        """启动后台投递线程；保留 stderr 参数以兼容现有调用方。"""
        self._fault_log_path = default_faults_log_path()
        self._attempt_log_path = default_debug_log_path()
        self._last_audit_error: str | None = None
        self._attempt_audit_failures = 0
        self._last_attempt_audit_error: str | None = None
        self._last_drop_at = 0.0
        self._in_flight: dict[str, Any] | None = None
        self._callback_url: str | None = None
        self._latest_event_id = 0
        self._lock = threading.Lock()
        self._deliveries: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, name="playback-event-callback", daemon=True
        )
        self._thread.start()
        self._watchdog_stop = threading.Event()
        self._watchdog = threading.Thread(target=self._watch_delivery,
                                          name="playback-callback-watchdog", daemon=True)
        self._watchdog.start()

    def _watch_delivery(self) -> None:
        warned: dict[str, Any] | None = None
        while not self._watchdog_stop.wait(1.0):
            current = self._in_flight
            if current is not None and current is not warned and (
                    time.monotonic() - current["started"] >= CALLBACK_STALL_WARNING_SECONDS):
                self._audit("callback_delivery_stalled", event_id=current["event_id"],
                            callback_event=current["event"],
                            elapsed_seconds=round(time.monotonic() - current["started"], 3),
                            queued=self._deliveries.qsize())
                warned = current

    @staticmethod
    def validate_callback_url(callback_url: Any) -> str:
        """校验回调地址必须是 <=2048 字符、无凭据、端口合法的 http://127.0.0.1 URL。

        非法时抛 CallbackConfigurationError；合法则原样返回该字符串。
        现在唯一的调用者是 ``configure``，而 ``configure`` 只收到 ``DEFAULT_CALLBACK_URL``：
        这是**固定地址的自检**，不是用户输入校验。
        """
        if not isinstance(callback_url, str) or not callback_url or len(callback_url) > MAX_CALLBACK_URL_LENGTH:
            raise CallbackConfigurationError("callback_url must be a non-empty HTTP URL no longer than 2048 characters.")
        parsed = urlsplit(callback_url)
        try:
            port = parsed.port
        except ValueError as exc:
            raise CallbackConfigurationError("callback_url must use a valid TCP port.") from exc
        if (
            parsed.scheme != "http"
            or parsed.hostname != DEFAULT_HOST
            or parsed.username is not None
            or parsed.password is not None
            or port == 0
        ):
            raise CallbackConfigurationError("callback_url must be an unauthenticated http://127.0.0.1 URL.")
        return callback_url

    def configure(self, callback_url: Any) -> str | None:
        """校验并设置当前回调 URL，返回先前值（供失败时回滚）。"""
        validated_url = self.validate_callback_url(callback_url)
        with self._lock:
            previous_url = self._callback_url
            self._callback_url = validated_url
        self._audit("callback_configured", callback_url=safe_url(validated_url))
        return previous_url

    def restore(self, callback_url: str | None) -> None:
        """不加校验地把回调 URL 恢复为给定值（通常为 configure 之前的旧值或 None）。"""
        with self._lock:
            self._callback_url = callback_url
        self._audit("callback_restored", callback_url=safe_url(callback_url))

    def clear(self) -> None:
        """清除回调 URL，之后 publish 的事件不再向 C++ 投递。"""
        self.restore(None)

    def publish(self, event: dict[str, Any]) -> None:
        """给事件补上协议版本与自增 event_id 后入队投递；无回调 URL 时仅丢弃。

        event_id 自增与读取 URL 在同一把锁内完成，保证编号与目标一致且有序。
        """
        with self._lock:
            self._latest_event_id += 1
            callback_url = self._callback_url
            payload = {
                **event,
                "protocol": API_PROTOCOL_VERSION,
                "event_id": self._latest_event_id,
            }
        if callback_url is not None:
            self._deliveries.put((callback_url, payload))
        else:
            self._callback_log(payload, outcome="dropped_no_url")
            now = time.monotonic()
            if now - self._last_drop_at >= 5.0:
                self._last_drop_at = now
                self._audit("callback_dropped_no_url", event_id=payload["event_id"],
                            callback_event=payload.get("event"))

    def _audit(self, event: str, **data: Any) -> None:
        try:
            append_jsonl(self._fault_log_path, {"at": utc_now(), "event": event, **data})
            self._last_audit_error = None
        except OSError as exc:
            self._last_audit_error = type(exc).__name__

    def _callback_log(self, payload: dict[str, Any], **fields: Any) -> None:
        if payload.get("event") not in CALLBACK_LOG_EVENTS:
            return
        session = payload.get("session_id")
        record = {"at": utc_now(), "event_id": payload.get("event_id"),
                  "session_id": session if isinstance(session, str) else None,
                  "callback_event": payload["event"], **fields}
        try:
            append_callback_record(self._attempt_log_path.parent, payload, record)
        except OSError as exc:
            self._attempt_audit_failures += 1
            self._last_attempt_audit_error = type(exc).__name__

    def _audit_attempt(self, payload: dict[str, Any], attempt: int, started_at: str,
                       started: float, *, phase: str, status: int | None = None,
                       error: Exception | None = None, host_outcome: str | None = None) -> None:
        """只记交付事实和白名单业务回执，不读取响应体。"""
        elapsed = round(time.monotonic() - started, 6)
        ended_at = utc_now()
        if error is None:
            result = {"outcome": "delivered" if status is not None and 200 <= status < 300
                      else "http_non_2xx", "http_status": status}
        else:
            result = {"outcome": "timeout" if isinstance(error, TimeoutError) else "exception",
                      "error_type": type(error).__name__}
        self._callback_log(payload, attempt=attempt, phase=phase, started_at=started_at,
                           ended_at=ended_at, elapsed_seconds=elapsed, **result,
                           host_outcome=host_outcome if host_outcome in HOST_OUTCOMES else None)
        if payload.get("event") not in CALLBACK_ATTEMPT_AUDIT_EVENTS:
            return
        session_id = payload.get("session_id")
        data = {"event_id": payload.get("event_id"),
                "session_id": session_id if isinstance(session_id, str) else None,
                "callback_event": payload.get("event"), "attempt": attempt, "phase": phase,
                "started_at": started_at, "ended_at": ended_at,
                "elapsed_seconds": elapsed, **result}
        try:
            append_jsonl(self._attempt_log_path,
                         {"at": ended_at, "event": "callback_delivery_attempt", "data": data})
        except OSError as exc:
            self._attempt_audit_failures += 1
            self._last_attempt_audit_error = type(exc).__name__

    def diagnostics(self) -> dict[str, Any]:
        with self._lock:
            callback_url = self._callback_url
        in_flight = self._in_flight
        return {"callback_url": safe_url(callback_url),
                "thread_alive": self._thread.is_alive(),
                "queued": self._deliveries.qsize(),
                "in_flight": None if in_flight is None else {
                    "event_id": in_flight["event_id"],
                    "event": in_flight["event"],
                    "elapsed_seconds": round(time.monotonic() - in_flight["started"], 3)},
                "last_audit_error": self._last_audit_error,
                "attempt_audit_failures": self._attempt_audit_failures,
                "last_attempt_audit_error": self._last_attempt_audit_error}

    def close(self) -> None:
        """投递哨兵 None 结束消费线程，最多等待 10 秒让它排空队列。"""
        self._deliveries.put(None)
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            self._audit("callback_shutdown_timeout", queued=self._deliveries.qsize())
        self._watchdog_stop.set()
        self._watchdog.join(timeout=2)

    def _run(self) -> None:
        """后台投递线程主循环：逐条取出 (url, payload) 顺序投递，None 表示退出。"""
        while True:
            delivery = self._deliveries.get()
            try:
                if delivery is None:
                    return
                callback_url, payload = delivery
                self._in_flight = {"event_id": payload.get("event_id"),
                                   "event": payload.get("event"),
                                   "started": time.monotonic()}
                try:
                    self._deliver(callback_url, payload)
                except Exception as exc:  # noqa: BLE001 - one bad event must not terminate delivery
                    self._callback_log(payload, outcome="dispatch_error", error_type=type(exc).__name__)
                    self._audit("callback_dispatch_error", callback_url=safe_url(callback_url),
                                event_id=payload.get("event_id"),
                                callback_event=payload.get("event"),
                                error_type=type(exc).__name__)
                finally:
                    self._in_flight = None
            finally:
                self._deliveries.task_done()

    def _deliver(self, callback_url: str, payload: dict[str, Any]) -> None:
        """向 127.0.0.1 POST JSON；失败重试两次，耗尽后写故障日志并放弃。"""
        parsed = urlsplit(callback_url)
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        audit_attempt = payload.get("event") in CALLBACK_LOG_EVENTS
        for attempt in range(len(CALLBACK_RETRY_DELAYS) + 1):
            if audit_attempt:
                started_at = utc_now()
                started = time.monotonic()
            try:
                connection = HTTPConnection(DEFAULT_HOST, parsed.port, timeout=CALLBACK_TIMEOUT_SECONDS)
            except Exception as exc:
                # 构造失败原本不重试，仍由 _run 记录 dispatch_error。
                if audit_attempt:
                    self._audit_attempt(payload, attempt + 1, started_at, started,
                                        phase="connection_create", error=exc)
                raise
            status: int | None = None
            try:
                phase = "request"
                try:
                    connection.request(
                        "POST", path, body=encoded, headers={"Content-Type": "application/json; charset=utf-8"}
                    )
                    phase = "response"
                    response = connection.getresponse()
                    status = response.status
                    # 回调只需要状态码；接收端若不结束响应体，read() 会阻塞整个串行队列。
                    successful = 200 <= status < 300
                except Exception as exc:
                    if audit_attempt:
                        self._audit_attempt(payload, attempt + 1, started_at, started, phase=phase, error=exc)
                    raise
                if audit_attempt:
                    self._audit_attempt(payload, attempt + 1, started_at, started, phase=phase, status=status,
                                        host_outcome=getattr(response, "headers", {}).get("X-Playback-Outcome"))
                if successful:
                    return
                raise RuntimeError(f"unexpected HTTP status {status}")
            except (HTTPException, OSError, RuntimeError) as exc:
                if attempt == len(CALLBACK_RETRY_DELAYS):
                    # 拒绝连接时尚未收到响应，保留旧诊断；禁止将错误响应正文写入日志。
                    if audit_attempt and not (payload.get("event") == "next_episode_ready"
                                              and isinstance(exc, ConnectionRefusedError)):
                        error = (f"unexpected HTTP status {status}"
                                 if isinstance(status, int) and not 200 <= status < 300
                                 else type(exc).__name__)
                    else:
                        error = str(exc)
                    self._audit("callback_delivery_failed", callback_url=safe_url(callback_url),
                                event_id=payload.get("event_id"),
                                callback_event=payload.get("event"),
                                attempts=attempt + 1, error_type=type(exc).__name__,
                                error=error)
                    return
                time.sleep(CALLBACK_RETRY_DELAYS[attempt])
            finally:
                connection.close()


class PlaybackApiApplication:
    """HTTP transport 与唯一 Playwright 线程之间的安全边界。"""

    def __init__(self, stderr: Any, agent_model: ModelClient | None = None,
                 *, agent_allow_from_start: bool = False) -> None:
        """组装回调分发器、Worker 与可选 Agent，并准备核心线程（不启动）。

        agent_model 非 None 时创建 RecoveryAgent 并把 recovery_owner 切为 ``agent``，
        使中断恢复由 Agent 而非 C++ 宿主接管。
        """
        self.core = PlaybackWorker(None, stderr, on_event=self._on_event)
        self.callbacks = EventCallbackDispatcher(stderr)
        self.agent = (RecoveryAgent(agent_model, self._agent_command, self.core.recovery_store,
                                    allow_from_start=agent_allow_from_start,
                                    on_status=self.callbacks.publish)
                      if agent_model is not None else None)
        if self.agent is not None:
            self.core.recovery_owner = "agent"
        self.core_thread = threading.Thread(
            target=self.core.run,
            kwargs={"read_stdin": False},
            name="playback-automation-core",
            daemon=True,
        )
        self.server: ThreadingHTTPServer | None = None
        self._session_lock = threading.Lock()
        # 宿主卡顿后凭自己生成的 request_id 回来对账的登记表（见 playback_commands）。
        self.registry = CommandRegistry()

    def _on_event(self, event: dict[str, Any]) -> None:
        """Worker 事件回调：转发给 HTTP 回调分发器，并喂给 Agent（如启用）。"""
        self.callbacks.publish(event)
        if self.agent is not None:
            self.agent.publish(event)

    def _agent_command(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Agent 专用的命令入口：注入 ``_agent_recovery`` 标记以绕过 host 侧恢复锁。"""
        return self.command(method, {**params, "_agent_recovery": True}, timeout)

    def start_core(self) -> None:
        """启动 Playwright 核心线程并等待就绪（15 秒），失败则抛 RuntimeError。

        Agent 模式下若上次中断由 Agent 管理且未完结，但进程重启导致浏览器已丢，
        则把该 incident 标为 needs_human，再启动 Agent。profile/incident 隔离由
        RecoveryStore 的 provider/viewing_profile 匹配保证，这里只处理进程级遗留。
        """
        self.core_thread.start()
        if not self.core.runtime_ready.wait(timeout=15):
            raise RuntimeError("Playwright runtime did not become ready within 15 seconds")
        if self.core.startup_error:
            raise RuntimeError(f"Playwright startup failed: {self.core.startup_error}")
        if self.agent is not None:
            previous = self.core.recovery_store.load().get("last_interruption") or {}
            if (previous.get("agent_managed") and previous.get("incident_id")
                    and previous.get("agent_status") not in ("recovered", "needs_human")):
                self.core.recovery_store.agent_update(previous["incident_id"], "needs_human",
                                                      {"error": "process_restart_no_browser"})
            self.agent.start()

    def command(self, method: str, params: dict[str, Any], timeout_seconds: float,
                *, client: str | None = None,
                request_id: str | None = None,
                reserved: bool = False) -> dict[str, Any]:
        """向核心线程同步提交一条命令并等待结果，响应附加协议版本字段。

        这是 HTTP handler 线程进入 Playwright 线程的唯一通道（队列 + 回执）。
        ``client`` 是 TCP 来源 ``ip:port``，只进命令审计：宿主每次请求新建连接，
        所以「1.25 秒后的那条 stop 和前面那次 start 是不是同一个客户端」可辨。

        ``request_id`` 由宿主生成时为本地对账起点：已完成的同 id 请求直接回放
        （不再执行），仍在执行的返回 ``command_in_progress``。省略则整条路径不启用，
        行为与改造前一致（``reserved=True`` 表示调用方已自行登记，仅 open/close 使用）。
        """
        if not reserved:
            replay = self.reserve(request_id, method, timeout_seconds, client=client)
            if replay is not None:
                return replay
        return self._execute_and_record(method, params, timeout_seconds,
                                        client=client, request_id=request_id)

    def reserve(self, request_id: str | None, method: str, timeout_seconds: float,
                *, client: str | None = None) -> dict[str, Any] | None:
        """登记一条新命令；返回非 None 时应把它直接当响应（回放或拒绝）。

        这里是「重复执行」与「重发对账」的唯一分流点：`new` 才真正执行，其余
        三种返回都代表“这次不要再去动浏览器”。
        """
        if not request_id:
            return None
        status, entry = self.registry.reserve(request_id, method,
                                             timeout_seconds=timeout_seconds, client=client)
        if status == "new":
            return None
        if status == "done" and entry is not None and entry.response is not None:
            return {**entry.response, "replayed": True}
        if status == "method":
            return self._result_payload(
                request_id, ok=False, code="request_id_reused",
                message="request_id was already used for a different method.",
                details={"request_id": request_id, "requested_method": method,
                         "previous_method": None if entry is None else entry.method})
        return self._result_payload(
            request_id, ok=False, code="command_in_progress",
            message="A command with this request_id is still running.",
            details={"request_id": request_id,
                     **(entry.as_dict(now_mono=time.monotonic()) if entry is not None else {})})

    def query_command(self, request_id: str) -> dict[str, Any]:
        """按 request_id 查询命令结果：宿主卡顿后不需要重发就能知道真相。"""
        status, entry = self.registry.lookup(request_id)
        if status == "unknown":
            return self._result_payload(
                request_id, ok=False, code="command_result_unknown",
                message="No retained result for this request_id; query the session state instead.",
                details={"request_id": request_id, **self.registry.stats()})
        if status == "done" and entry is not None and entry.response is not None:
            return {**entry.response, "replayed": True}
        return self._result_payload(
            request_id, ok=False, code="command_in_progress",
            message="The command with this request_id is still running.",
            details={"request_id": request_id,
                     **(entry.as_dict(now_mono=time.monotonic()) if entry is not None else {})})

    def _execute_and_record(self, method: str, params: dict[str, Any], timeout_seconds: float,
                            *, client: str | None,
                            request_id: str | None) -> dict[str, Any]:
        """真正执行一条命令，并把结果写回登记表。

        **调用方超时（``operation_timeout``）不算完成**：那一刻命令仍在核心线程里跑，
        登记表必须继续报 ``command_in_progress``，真相由核心线程跑完后经
        ``on_result`` 写回（否则重发会看到一条假的“已完成”）。
        """
        worker_request_id = request_id or str(uuid4())

        def record(result: dict[str, Any]) -> None:
            self.registry.complete(request_id, {**result, "protocol": API_PROTOCOL_VERSION})

        try:
            response = self.core.submit(
                {
                    "request_id": worker_request_id,
                    "method": method,
                    "params": params,
                },
                timeout_seconds,
                client=client,
                on_result=record if request_id else None,
            )
        except BaseException:
            # 异常不等于执行失败：条目留着会让宿主永远收到 command_in_progress，
            # 所以这里删掉它，让下一次重发成为新的执行。
            if request_id:
                self.registry.fail(request_id)
            raise
        result = {**response, "protocol": API_PROTOCOL_VERSION}
        if request_id and (response.get("error") or {}).get("code") != "operation_timeout":
            record(response)
        return result

    @staticmethod
    def _result_payload(request_id: Any, *, ok: bool, data: dict[str, Any] | None = None,
                        code: str | None = None, message: str | None = None,
                        details: dict[str, Any] | None = None) -> dict[str, Any]:
        """构造与 Worker 同形状的 result 信封。

        **不写 ``at``**：宿主按「是否有 ``at``」区分业务响应与 HTTP 层错误，多一个时间戳
        会把 ``command_in_progress`` 误判成传输错误。
        """
        payload: dict[str, Any] = {"protocol": API_PROTOCOL_VERSION,
                                   "type": "result", "request_id": request_id, "ok": ok}
        if ok:
            payload["data"] = data or {}
        else:
            payload["error"] = {"code": code, "message": message or code, "details": details or {}}
        return payload

    def open_session(self, params: dict[str, Any], *,
                     client: str | None = None,
                     request_id: str | None = None) -> dict[str, Any]:
        """打开浏览器会话：先配置回调 URL，开窗失败时回滚到旧回调 URL。

        回调 URL 不下发给核心命令；整个流程受会话锁保护，避免并发开/关窗交错。
        ``callback_url`` 参数被忽略（与 openapi 一致）：事件固定推送到
        ``DEFAULT_CALLBACK_URL``，无论请求体传什么。只有该常量本身不合规时
        ``configure`` 才会抛 ``CallbackConfigurationError``（handler 转 400）——
        那是配置错误，不是用户输入。

        ``request_id`` 已在调用方登记过的重发会在碰回调与会话锁之前就回放结果，
        否则一次重发会把回调重新配置一遍。
        """
        replay = self.reserve(request_id, "open_browser", OPEN_BROWSER_TIMEOUT_SECONDS,
                              client=client)
        if replay is not None:
            return replay
        with self._session_lock:
            previous_callback_url = self.callbacks.configure(DEFAULT_CALLBACK_URL)
            response = self.command(
                "open_browser",
                {key: value for key, value in params.items() if key != "callback_url"},
                timeout_seconds=OPEN_BROWSER_TIMEOUT_SECONDS,
                client=client,
                request_id=request_id,
                reserved=True,
            )
            if not response.get("ok"):
                self.callbacks.restore(previous_callback_url)
            return response

    def close_session(self, session_id: str, *, client: str | None = None,
                      request_id: str | None = None) -> dict[str, Any]:
        """关闭会话：先取消该会话的 Agent 恢复任务，关窗成功后清除回调 URL。"""
        replay = self.reserve(request_id, "close_browser", CLOSE_BROWSER_TIMEOUT_SECONDS,
                              client=client)
        if replay is not None:
            return replay
        with self._session_lock:
            if self.agent is not None:
                self.agent.cancel_session(session_id)
            response = self.command("close_browser", {"session_id": session_id},
                                    timeout_seconds=CLOSE_BROWSER_TIMEOUT_SECONDS, client=client,
                                    request_id=request_id, reserved=True)
            if response.get("ok"):
                self.callbacks.clear()
            return response

    def request_shutdown(self) -> None:
        """HTTP handler 发送响应后异步停 server，避免在 handler 内阻塞。"""
        if self.server is None:
            return
        threading.Thread(target=self.server.shutdown, name="http-api-shutdown", daemon=True).start()

    def close(self) -> None:
        """有序关闭：取消 Agent、请求核心停机、join 线程并关闭回调分发器。

        仅在 runtime 已就绪且核心仍在运行时发送 shutdown 命令，避免重复停机。
        """
        if self.agent is not None:
            self.core.request_shutdown_cancellation()
            self.agent.close()
        if self.core.runtime_ready.is_set() and self.core.running:
            self.command("shutdown", {}, timeout_seconds=15)
        self.core_thread.join(timeout=15)
        self.callbacks.close()


class PlaybackApiHandler(BaseHTTPRequestHandler):
    application: PlaybackApiApplication
    server_version = "PlaybackApi/0.1"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        """把 BaseHTTPRequestHandler 的默认访问日志统一重定向到 stderr 并加前缀。"""
        sys.stderr.write(f"[playback_http] {format % args}\n")

    def _client_label(self) -> str | None:
        """TCP 来源 ``ip:port``；读不到时返回 None（不能因此影响请求处理）。"""
        try:
            host, port = self.client_address[:2]
        except (AttributeError, TypeError, ValueError):
            return None
        return f"{host}:{port}"

    def _core_command(self, method: str, params: dict[str, Any], timeout_seconds: float,
                      *, request_id: str | None = None) -> dict[str, Any]:
        """handler 侧的命令入口：带上 TCP 来源，命令审计里才分得清哪一次调用。

        Worker 串行执行命令，HTTP 访问日志又只进 stderr（冻结成 exe 后就是宿主的
        管道），所以「这条 stop 是谁、什么时候入队的」只能靠这一层落盘。

        名字不能叫 ``command``：`BaseHTTPRequestHandler` 把请求方法存在实例属性
        ``self.command``（"GET"/"POST"），同名方法会被遮蔽成字符串。
        """
        return self.application.command(method, params, timeout_seconds,
                                       client=self._client_label(), request_id=request_id)

    def _take_request_id(self, body: dict[str, Any] | None) -> tuple[str | None, bool]:
        """取宿主生成的 request_id（请求体优先，其次 X-Request-Id 头）。

        返回 ``(request_id, valid)``；缺省时 (None, True) 表示走旧行为。从请求体里
        摘掉它是必须的：那是传输层字段，不是命令参数。
        """
        raw = body.pop("request_id", None) if isinstance(body, dict) else None
        if raw is None or raw == "":
            raw = self.headers.get("X-Request-Id")
        if raw is None or raw == "":
            return None, True
        request_id = valid_request_id(raw)
        return request_id, request_id is not None

    def _invalid_request_id(self) -> None:
        """宿主传了非字符串/超长的 request_id：400，且不执行任何命令。"""
        self._send_error(HTTPStatus.BAD_REQUEST, "invalid_request_id",
                         "request_id must be a non-empty string of at most 100 characters.")

    def do_GET(self) -> None:
        """路由 GET：/v1/health、/v1/debug、/v1/commands/{id}、/v1/sessions/{id}[, /playback]。

        各路由按复杂度分配不同的核心超时预算；未匹配路径返回 404。
        ``/v1/commands/{request_id}`` 不排核心队列（只读登记表），所以卡在长
        ``monitor/start`` 里也能立即回答“那次开始成没成”。
        """
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        if segments == ["v1", "capabilities"]:
            self._send_core_response({"type": "result", "request_id": str(uuid4()),
                                      "ok": True, "data": provider_capabilities(),
                                      "protocol": API_PROTOCOL_VERSION})
            return
        if segments == ["v1", "health"]:
            self._send_core_response(self._core_command("health", {}, timeout_seconds=3))
            return
        if segments == ["v1", "debug"]:
            response = self._core_command("get_debug_settings", {}, timeout_seconds=3)
            if response.get("ok"):
                response["data"]["callback"] = self.application.callbacks.diagnostics()
                response["data"]["commands"] = self.application.registry.stats()
            self._send_core_response(response)
            return
        if len(segments) == 3 and segments[:2] == ["v1", "commands"]:
            request_id = valid_request_id(segments[2])
            if request_id is None:
                self._invalid_request_id()
                return
            self._send_core_response(self.application.query_command(request_id))
            return
        if len(segments) == 3 and segments[:2] == ["v1", "sessions"]:
            response = self.application.core.cached_browser_state(str(uuid4()), segments[2])
            self._send_core_response({**response, "protocol": API_PROTOCOL_VERSION})
            return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] and segments[3] == "playback":
            self._send_core_response(
                self._core_command(
                    "get_playback_state", {"session_id": segments[2]}, timeout_seconds=10
                )
            )
            return
        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown API path.")

    def do_POST(self) -> None:
        """路由 POST：/v1/debug、/v1/sessions（开会话）、monitor/start|stop|reset、
        seek-to-start、fullscreen、pause、/v1/shutdown。

        monitor/start 在 Agent 忙碌时返回 409 agent_owns_recovery；Agent 模式下
        monitor/stop、monitor/reset 与 pause 会先取消该会话的 Agent 任务再执行
        （三者都是任务收口动作，宿主有权终止恢复）。
        """
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        body = self._read_json_body()
        if body is None:
            return
        request_id, request_id_valid = self._take_request_id(body)
        if not request_id_valid:
            self._invalid_request_id()
            return
        if segments == ["v1", "debug"]:
            self._send_core_response(self._core_command("set_debug", body, timeout_seconds=3,
                                                      request_id=request_id))
            return
        if segments == ["v1", "sessions"]:
            try:
                self._send_core_response(self.application.open_session(
                    body, client=self._client_label(), request_id=request_id))
            except CallbackConfigurationError as exc:
                self._send_error(HTTPStatus.BAD_REQUEST, "invalid_callback_url", str(exc))
            return
        if len(segments) == 5 and segments[:2] == ["v1", "sessions"]:
            session_id = segments[2]
            if segments[3:] == ["monitor", "start"]:
                if self.application.agent is not None and self.application.agent.busy:
                    self._send_error(HTTPStatus.CONFLICT, "agent_owns_recovery",
                                     "Python Agent owns this interrupted session; wait or stop the monitor explicitly.")
                    return
                self._send_core_response(
                    self._core_command(
                        "start_playback_monitor", {**body, "session_id": session_id},
                        timeout_seconds=180, request_id=request_id
                    )
                )
                return
            if segments[3:] == ["monitor", "stop"]:
                if self.application.agent is not None:
                    self.application.agent.cancel_session(session_id)
                # 预算覆盖「stop 内补做片尾切集」的路径（回季页读清单 + 起播下一集，
                # 实测约 10-15s，最长一次实测 stop 31.3s）；普通 stop 是快路径，不受此预算影响。
                self._send_core_response(
                    self._core_command(
                        "stop_monitor", {**body, "session_id": session_id},
                        timeout_seconds=120, request_id=request_id
                    )
                )
                return
            if segments[3:] == ["monitor", "reset"]:
                # 人工换内容：停监控并清空状态机（不补做切集、不关浏览器）。
                # 恢复 Agent 可能正拿着旧目标导航，要先取消；命令本身是纯内存清空，
                # 20s 预算只覆盖排队与两次恢复目标文件写入。
                if self.application.agent is not None:
                    self.application.agent.cancel_session(session_id)
                self._send_core_response(
                    self._core_command(
                        "reset_monitor", {**body, "session_id": session_id},
                        timeout_seconds=20, request_id=request_id
                    )
                )
                return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] and segments[3] == "pause":
            session_id = segments[2]
            if self.application.agent is not None:
                self.application.agent.cancel_session(session_id)
            self._send_core_response(
                self._core_command(
                    "pause_playback", {**body, "session_id": session_id}, timeout_seconds=20,
                    request_id=request_id
                )
            )
            return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] and segments[3] == "resume":
            session_id = segments[2]
            self._send_core_response(
                self._core_command(
                    "resume_playback", {**body, "session_id": session_id}, timeout_seconds=20,
                    request_id=request_id
                )
            )
            return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] \
                and segments[3] == "seek-to-start":
            # 拖动/重播需要按住鼠标多步移动，超时预算比控制命令宽；默认还要再等
            # 进度栏自然消退（典型 3.4s，上限 10s），而收敛序列含两次消退 + 1.5s 落点
            # 等待，机制本身也可能耗十几秒（Netflix 的异步 seek 最慢）。
            self._send_core_response(
                self._core_command(
                    "seek_to_start", {**body, "session_id": segments[2]}, timeout_seconds=60,
                    request_id=request_id
                )
            )
            return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] \
                and segments[3] == "fullscreen":
            # 幂等的进入/退出浏览器级全屏：F11 只按一次并按几何验收
            self._send_core_response(
                self._core_command(
                    "set_fullscreen", {**body, "session_id": segments[2]}, timeout_seconds=20,
                    request_id=request_id
                )
            )
            return
        if segments == ["v1", "shutdown"]:
            self._send_core_response(self._core_command("shutdown", {}, timeout_seconds=15))
            self.application.request_shutdown()
            return
        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown API path.")

    def do_DELETE(self) -> None:
        """路由 DELETE /v1/sessions/{id}：关闭对应浏览器会话。"""
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        if len(segments) == 3 and segments[:2] == ["v1", "sessions"]:
            request_id, request_id_valid = self._take_request_id(None)
            if not request_id_valid:
                self._invalid_request_id()
                return
            self._send_core_response(self.application.close_session(
                segments[2], client=self._client_label(), request_id=request_id))
            return
        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown API path.")

    def _read_json_body(self) -> dict[str, Any] | None:
        """读取并校验请求体：Content-Length 数字且 <=64KB，body 必须是 JSON object。

        各类校验失败直接写出对应 4xx 错误并返回 None；正常返回解析后的 dict。
        """
        raw_length = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_length)
        except ValueError:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_content_length", "Content-Length must be numeric.")
            return None
        if content_length < 0 or content_length > MAX_REQUEST_BYTES:
            self._send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request_too_large", "JSON body is too large.")
            return None
        try:
            payload = json.loads(self.rfile.read(content_length) or b"{}")
        except json.JSONDecodeError:
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_json", "Request body must be a JSON object.")
            return None
        if not isinstance(payload, dict):
            self._send_error(HTTPStatus.BAD_REQUEST, "invalid_json", "Request body must be a JSON object.")
            return None
        return payload

    def _send_core_response(self, response: dict[str, Any]) -> None:
        """按核心结果的 ok 字段映射 200/422 并原样透传响应体。"""
        self._send_json(HTTPStatus.OK if response.get("ok") else HTTPStatus.UNPROCESSABLE_ENTITY, response)

    def _send_error(self, status: HTTPStatus, code: str, message: str) -> None:
        """构造传输层错误响应（request_id 为 None），结构对齐 Worker 的 result 格式。"""
        self._send_json(
            status,
            {
                "protocol": API_PROTOCOL_VERSION,
                "at": utc_now(),
                "type": "result",
                "request_id": None,
                "ok": False,
                "error": {"code": code, "message": message, "details": {}},
            },
        )

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        """以紧凑 UTF-8 JSON 写出响应，附 Content-Length 与 no-store 缓存头。"""
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)


class LocalOnlyHttpServer(ThreadingHTTPServer):
    """仅绑定本机地址的线程化 HTTP 服务器；允许快速重启时复用端口。"""

    allow_reuse_address = True


def parse_args() -> argparse.Namespace:
    """解析命令行参数；--agent-provider/--agent-model 必须成对出现，
    --agent-allow-from-start 依赖前者，违反时以退出码 2 报错。"""
    parser = argparse.ArgumentParser(description="Local playback HTTP API (Prime Video / HBO Max / Netflix)")
    parser.add_argument("--host", default=DEFAULT_HOST, choices=[DEFAULT_HOST])
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--agent-provider", choices=("openai", "anthropic", "google"))
    parser.add_argument("--agent-model", help="Explicit official API model ID (requires --agent-provider)")
    parser.add_argument("--agent-allow-from-start", action="store_true")
    args = parser.parse_args()
    if bool(args.agent_provider) != bool(args.agent_model):
        parser.error("--agent-provider and --agent-model must be supplied together")
    if args.agent_allow_from_start and not args.agent_provider:
        parser.error("--agent-allow-from-start requires --agent-provider")
    return args


def main() -> int:
    """入口：按环境变量构造可选的模型客户端，启动核心并监听 HTTP。

    Agent 配置非法返回 2；KeyboardInterrupt 视为正常退出；finally 中保证收尾。
    """
    args = parse_args()
    try:
        model = (ModelClient(ModelConfig.from_env(args.agent_provider, args.agent_model))
                 if args.agent_provider else None)
    except ModelError as exc:
        sys.stderr.write(f"[playback_http] agent configuration: {exc}\n")
        return 2
    application = PlaybackApiApplication(sys.stderr, model,
                                         agent_allow_from_start=args.agent_allow_from_start)
    try:
        application.start_core()
        handler = type("BoundPlaybackApiHandler", (PlaybackApiHandler,), {"application": application})
        with LocalOnlyHttpServer((args.host, args.port), handler) as server:
            application.server = server
            sys.stderr.write(f"[playback_http] listening on http://{args.host}:{args.port}\n")
            sys.stderr.flush()
            server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        return 0
    finally:
        application.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
