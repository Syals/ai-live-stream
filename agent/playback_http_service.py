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

from playback_audit import append_jsonl
from playback_recovery import default_faults_log_path, safe_url
from playback_worker import PlaybackWorker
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
        self._last_audit_error: str | None = None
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
                "last_audit_error": self._last_audit_error}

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
        for attempt in range(len(CALLBACK_RETRY_DELAYS) + 1):
            connection = HTTPConnection(DEFAULT_HOST, parsed.port, timeout=CALLBACK_TIMEOUT_SECONDS)
            try:
                connection.request(
                    "POST", path, body=encoded, headers={"Content-Type": "application/json; charset=utf-8"}
                )
                response = connection.getresponse()
                # 回调只需要状态码；接收端若不结束响应体，read() 会阻塞整个串行队列。
                if 200 <= response.status < 300:
                    return
                raise RuntimeError(f"unexpected HTTP status {response.status}")
            except (HTTPException, OSError, RuntimeError) as exc:
                if attempt == len(CALLBACK_RETRY_DELAYS):
                    self._audit("callback_delivery_failed", callback_url=safe_url(callback_url),
                                event_id=payload.get("event_id"),
                                callback_event=payload.get("event"),
                                attempts=attempt + 1, error_type=type(exc).__name__,
                                error=str(exc))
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
                *, client: str | None = None) -> dict[str, Any]:
        """向核心线程同步提交一条命令并等待结果，响应附加协议版本字段。

        这是 HTTP handler 线程进入 Playwright 线程的唯一通道（队列 + 回执）。
        ``client`` 是 TCP 来源 ``ip:port``，只进命令审计：宿主每次请求新建连接，
        所以「1.25 秒后的那条 stop 和前面那次 start 是不是同一个客户端」可辨。
        """
        response = self.core.submit(
            {
                "request_id": str(uuid4()),
                "method": method,
                "params": params,
            },
            timeout_seconds,
            client=client,
        )
        return {**response, "protocol": API_PROTOCOL_VERSION}

    def open_session(self, params: dict[str, Any], *,
                     client: str | None = None) -> dict[str, Any]:
        """打开浏览器会话：先配置回调 URL，开窗失败时回滚到旧回调 URL。

        回调 URL 不下发给核心命令；整个流程受会话锁保护，避免并发开/关窗交错。
        ``callback_url`` 参数被忽略（与 openapi 一致）：事件固定推送到
        ``DEFAULT_CALLBACK_URL``，无论请求体传什么。只有该常量本身不合规时
        ``configure`` 才会抛 ``CallbackConfigurationError``（handler 转 400）——
        那是配置错误，不是用户输入。
        """
        with self._session_lock:
            previous_callback_url = self.callbacks.configure(DEFAULT_CALLBACK_URL)
            response = self.command(
                "open_browser",
                {key: value for key, value in params.items() if key != "callback_url"},
                timeout_seconds=75,
                client=client,
            )
            if not response.get("ok"):
                self.callbacks.restore(previous_callback_url)
            return response

    def close_session(self, session_id: str, *, client: str | None = None) -> dict[str, Any]:
        """关闭会话：先取消该会话的 Agent 恢复任务，关窗成功后清除回调 URL。"""
        with self._session_lock:
            if self.agent is not None:
                self.agent.cancel_session(session_id)
            response = self.command("close_browser", {"session_id": session_id},
                                    timeout_seconds=15, client=client)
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
            self.core.cancel_requested.set()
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

    def _core_command(self, method: str, params: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        """handler 侧的命令入口：带上 TCP 来源，命令审计里才分得清哪一次调用。

        Worker 串行执行命令，HTTP 访问日志又只进 stderr（冻结成 exe 后就是宿主的
        管道），所以「这条 stop 是谁、什么时候入队的」只能靠这一层落盘。

        名字不能叫 ``command``：`BaseHTTPRequestHandler` 把请求方法存在实例属性
        ``self.command``（"GET"/"POST"），同名方法会被遮蔽成字符串。
        """
        return self.application.command(method, params, timeout_seconds,
                                       client=self._client_label())

    def do_GET(self) -> None:
        """路由 GET：/v1/health、/v1/debug、/v1/sessions/{id}、/v1/sessions/{id}/playback。

        各路由按复杂度分配不同的核心超时预算；未匹配路径返回 404。
        """
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        if segments == ["v1", "health"]:
            self._send_core_response(self._core_command("health", {}, timeout_seconds=3))
            return
        if segments == ["v1", "debug"]:
            response = self._core_command("get_debug_settings", {}, timeout_seconds=3)
            if response.get("ok"):
                response["data"]["callback"] = self.application.callbacks.diagnostics()
            self._send_core_response(response)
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
        """路由 POST：/v1/debug、/v1/sessions（开会话）、monitor/start|stop、
        seek-to-start、fullscreen、pause、/v1/shutdown。

        monitor/start 在 Agent 忙碌时返回 409 agent_owns_recovery；Agent 模式下
        monitor/stop 与 pause 会先取消该会话的 Agent 任务再执行（二者都是
        任务收口动作，宿主有权终止恢复）。
        """
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        body = self._read_json_body()
        if body is None:
            return
        if segments == ["v1", "debug"]:
            self._send_core_response(self._core_command("set_debug", body, timeout_seconds=3))
            return
        if segments == ["v1", "sessions"]:
            try:
                self._send_core_response(self.application.open_session(body, client=self._client_label()))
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
                        "start_playback_monitor", {**body, "session_id": session_id}, timeout_seconds=90
                    )
                )
                return
            if segments[3:] == ["monitor", "stop"]:
                if self.application.agent is not None:
                    self.application.agent.cancel_session(session_id)
                # 预算覆盖「stop 内补做片尾切集」的路径（回季页读清单 + 起播下一集，
                # 实测约 10-15s）；普通 stop 是快路径，不受此预算影响。
                self._send_core_response(
                    self._core_command(
                        "stop_monitor", {**body, "session_id": session_id}, timeout_seconds=75
                    )
                )
                return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] and segments[3] == "pause":
            session_id = segments[2]
            if self.application.agent is not None:
                self.application.agent.cancel_session(session_id)
            self._send_core_response(
                self._core_command(
                    "pause_playback", {**body, "session_id": session_id}, timeout_seconds=15
                )
            )
            return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] \
                and segments[3] == "seek-to-start":
            # 拖动/重播需要按住鼠标多步移动，超时预算比控制命令宽；默认还要再等
            # 进度栏自然消退（典型 3.4s，上限 10s），所以比原来的 30s 再留余量
            self._send_core_response(
                self._core_command(
                    "seek_to_start", {**body, "session_id": segments[2]}, timeout_seconds=45
                )
            )
            return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] \
                and segments[3] == "fullscreen":
            # 幂等的进入/退出浏览器级全屏：F11 只按一次并按几何验收
            self._send_core_response(
                self._core_command(
                    "set_fullscreen", {**body, "session_id": segments[2]}, timeout_seconds=20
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
            self._send_core_response(self.application.close_session(
                segments[2], client=self._client_label()))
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
