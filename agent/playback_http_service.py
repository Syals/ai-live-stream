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

from playback_worker import PlaybackWorker

API_PROTOCOL_VERSION = "prime-video-api/v1"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 43180
MAX_REQUEST_BYTES = 64 * 1024
MAX_CALLBACK_URL_LENGTH = 2_048
CALLBACK_TIMEOUT_SECONDS = 2
CALLBACK_RETRY_DELAYS = (0.25, 0.5)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class CallbackConfigurationError(ValueError):
    """Raised when a C++ callback endpoint is not a local HTTP URL."""


class EventCallbackDispatcher:
    """Posts events off the Automation Core thread, preserving event order per callback."""

    def __init__(self, stderr: Any) -> None:
        self._stderr = stderr
        self._callback_url: str | None = None
        self._latest_event_id = 0
        self._lock = threading.Lock()
        self._deliveries: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()
        self._thread = threading.Thread(
            target=self._run, name="playback-event-callback", daemon=True
        )
        self._thread.start()

    @staticmethod
    def validate_callback_url(callback_url: Any) -> str:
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
        validated_url = self.validate_callback_url(callback_url)
        with self._lock:
            previous_url = self._callback_url
            self._callback_url = validated_url
            return previous_url

    def restore(self, callback_url: str | None) -> None:
        with self._lock:
            self._callback_url = callback_url

    def clear(self) -> None:
        self.restore(None)

    def publish(self, event: dict[str, Any]) -> None:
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

    def close(self) -> None:
        self._deliveries.put(None)
        self._thread.join(timeout=10)

    def _run(self) -> None:
        while True:
            delivery = self._deliveries.get()
            try:
                if delivery is None:
                    return
                callback_url, payload = delivery
                self._deliver(callback_url, payload)
            finally:
                self._deliveries.task_done()

    def _deliver(self, callback_url: str, payload: dict[str, Any]) -> None:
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
                response.read()
                if 200 <= response.status < 300:
                    return
                raise RuntimeError(f"unexpected HTTP status {response.status}")
            except (HTTPException, OSError, RuntimeError) as exc:
                if attempt == len(CALLBACK_RETRY_DELAYS):
                    self._stderr.write(
                        f"[playback_http] callback delivery failed event_id={payload['event_id']}: "
                        f"{exc.__class__.__name__}\n"
                    )
                    self._stderr.flush()
                    return
                time.sleep(CALLBACK_RETRY_DELAYS[attempt])
            finally:
                connection.close()


class PlaybackApiApplication:
    """HTTP transport 与唯一 Playwright 线程之间的安全边界。"""

    def __init__(self, stderr: Any) -> None:
        self.callbacks = EventCallbackDispatcher(stderr)
        self.core = PlaybackWorker(None, stderr, on_event=self.callbacks.publish)
        self.core_thread = threading.Thread(
            target=self.core.run,
            kwargs={"read_stdin": False},
            name="playback-automation-core",
            daemon=True,
        )
        self.server: ThreadingHTTPServer | None = None
        self._session_lock = threading.Lock()

    def start_core(self) -> None:
        self.core_thread.start()
        if not self.core.runtime_ready.wait(timeout=15):
            raise RuntimeError("Playwright runtime did not become ready within 15 seconds")
        if self.core.startup_error:
            raise RuntimeError(f"Playwright startup failed: {self.core.startup_error}")

    def command(self, method: str, params: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        response = self.core.submit(
            {
                "request_id": str(uuid4()),
                "method": method,
                "params": params,
            },
            timeout_seconds,
        )
        return {**response, "protocol": API_PROTOCOL_VERSION}

    def open_session(self, params: dict[str, Any]) -> dict[str, Any]:
        with self._session_lock:
            previous_callback_url = self.callbacks.configure(params.get("callback_url"))
            response = self.command(
                "open_browser",
                {key: value for key, value in params.items() if key != "callback_url"},
                timeout_seconds=75,
            )
            if not response.get("ok"):
                self.callbacks.restore(previous_callback_url)
            return response

    def close_session(self, session_id: str) -> dict[str, Any]:
        with self._session_lock:
            response = self.command("close_browser", {"session_id": session_id}, timeout_seconds=15)
            if response.get("ok"):
                self.callbacks.clear()
            return response

    def request_shutdown(self) -> None:
        """HTTP handler 发送响应后异步停 server，避免在 handler 内阻塞。"""
        if self.server is None:
            return
        threading.Thread(target=self.server.shutdown, name="http-api-shutdown", daemon=True).start()

    def close(self) -> None:
        if self.core.runtime_ready.is_set() and self.core.running:
            self.command("shutdown", {}, timeout_seconds=15)
        self.core_thread.join(timeout=15)
        self.callbacks.close()


class PlaybackApiHandler(BaseHTTPRequestHandler):
    application: PlaybackApiApplication
    server_version = "PlaybackApi/0.1"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        sys.stderr.write(f"[playback_http] {format % args}\n")

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        if segments == ["v1", "health"]:
            self._send_core_response(self.application.command("health", {}, timeout_seconds=3))
            return
        if segments == ["v1", "debug"]:
            self._send_core_response(self.application.command("get_debug_settings", {}, timeout_seconds=3))
            return
        if len(segments) == 3 and segments[:2] == ["v1", "sessions"]:
            self._send_core_response(
                self.application.command(
                    "get_browser_state", {"session_id": segments[2]}, timeout_seconds=5
                )
            )
            return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] and segments[3] == "playback":
            self._send_core_response(
                self.application.command(
                    "get_playback_state", {"session_id": segments[2]}, timeout_seconds=10
                )
            )
            return
        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown API path.")

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        body = self._read_json_body()
        if body is None:
            return
        if segments == ["v1", "debug"]:
            self._send_core_response(self.application.command("set_debug", body, timeout_seconds=3))
            return
        if segments == ["v1", "sessions"]:
            try:
                self._send_core_response(self.application.open_session(body))
            except CallbackConfigurationError as exc:
                self._send_error(HTTPStatus.BAD_REQUEST, "invalid_callback_url", str(exc))
            return
        if len(segments) == 5 and segments[:2] == ["v1", "sessions"]:
            session_id = segments[2]
            if segments[3:] == ["monitor", "start"]:
                self._send_core_response(
                    self.application.command(
                        "start_playback_monitor", {**body, "session_id": session_id}, timeout_seconds=75
                    )
                )
                return
            if segments[3:] == ["monitor", "stop"]:
                self._send_core_response(
                    self.application.command(
                        "stop_monitor", {**body, "session_id": session_id}, timeout_seconds=10
                    )
                )
                return
        if len(segments) == 4 and segments[:2] == ["v1", "sessions"] \
                and segments[3] == "seek-to-start":
            # 拖动/重播需要按住鼠标多步移动，超时预算比控制命令宽
            self._send_core_response(
                self.application.command(
                    "seek_to_start", {**body, "session_id": segments[2]}, timeout_seconds=30
                )
            )
            return
        if segments == ["v1", "shutdown"]:
            self._send_core_response(self.application.command("shutdown", {}, timeout_seconds=15))
            self.application.request_shutdown()
            return
        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown API path.")

    def do_DELETE(self) -> None:
        parsed = urlsplit(self.path)
        segments = [part for part in PurePosixPath(parsed.path).parts if part != "/"]
        if len(segments) == 3 and segments[:2] == ["v1", "sessions"]:
            self._send_core_response(self.application.close_session(segments[2]))
            return
        self._send_error(HTTPStatus.NOT_FOUND, "not_found", "Unknown API path.")

    def _read_json_body(self) -> dict[str, Any] | None:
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
        self._send_json(HTTPStatus.OK if response.get("ok") else HTTPStatus.UNPROCESSABLE_ENTITY, response)

    def _send_error(self, status: HTTPStatus, code: str, message: str) -> None:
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
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)


class LocalOnlyHttpServer(ThreadingHTTPServer):
    allow_reuse_address = True


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Local playback HTTP API (Prime Video / HBO Max / Netflix)")
    parser.add_argument("--host", default=DEFAULT_HOST, choices=[DEFAULT_HOST])
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    application = PlaybackApiApplication(sys.stderr)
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
