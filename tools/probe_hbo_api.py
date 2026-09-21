"""通过 HTTP API 打开指定 provider 的窗口，供人工选剧并观察回调事件。

用于接口适配的端到端验证：不点播放、不操作页面，只把 provider/url 打通并打印
Worker 事件，直到超时或 Ctrl-C 后优雅关闭（DELETE Session + POST shutdown）。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

EVENTS: list[dict] = []


class CallbackHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        try:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            event = json.loads(body)
        except (ValueError, json.JSONDecodeError):
            self.send_response(400)
            self.end_headers()
            return
        EVENTS.append(event)
        summary = event.get("event", "?")
        detail = ""
        if event.get("event") == "browser_opened":
            detail = f" provider={event.get('provider')} pages={[p['url'][:60] for p in event.get('pages', [])]}"
        elif event.get("event") == "playback_heartbeat":
            detail = f" status={event.get('status')} stall={event.get('stall_samples')}"
        elif event.get("event") == "monitor_started":
            detail = f" meta={json.dumps(event.get('metadata', {}), ensure_ascii=False)[:200]}"
        print(f"[EVENT #{event.get('event_id')}] {summary}{detail}", flush=True)
        self.send_response(204)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


def call(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    connection = HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        connection.request(method, path, body=data,
                           headers={"Content-Type": "application/json"} if data else {})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=43180)
    parser.add_argument("--provider", default="hbo")
    parser.add_argument("--url", default=None)
    parser.add_argument("--monitor-seconds", type=int, default=120)
    parser.add_argument("--wait", type=int, default=600, help="等待人工点播放的秒数")
    args = parser.parse_args()

    callback = ThreadingHTTPServer(("127.0.0.1", 0), CallbackHandler)
    callback_port = callback.server_address[1]
    threading.Thread(target=callback.serve_forever, daemon=True).start()
    callback_url = f"http://127.0.0.1:{callback_port}/events"
    print(f"[INFO] callback on {callback_url}")

    body = {"provider": args.provider, "callback_url": callback_url}
    if args.url:
        body["url"] = args.url
    status, opened = call(args.port, "POST", "/v1/sessions", body)
    print(f"[INFO] POST /v1/sessions -> {status} ok={opened.get('ok')}")
    if not opened.get("ok"):
        print(f"[FAIL] {json.dumps(opened.get('error'), ensure_ascii=False)}")
        return 1
    session_id = opened["data"]["session_id"]
    print(f"[INFO] session={session_id} provider={opened['data'].get('provider')} "
          f"launch_mode={opened['data'].get('launch_mode')}")

    print(f"[STEP] press play in the window within {args.wait}s, then monitoring starts")
    started = False
    deadline = time.monotonic() + args.wait
    while time.monotonic() < deadline:
        status, state = call(args.port, "GET", f"/v1/sessions/{session_id}/playback")
        snapshot = state.get("data", {}).get("snapshot") or {}
        feature = snapshot.get("_feature")
        if feature and not feature.get("paused") and (feature.get("t") or 0) > 0:
            print(f"[INFO] human playback detected: {json.dumps(feature, ensure_ascii=False)}")
            started = True
            break
        time.sleep(5)
    if not started:
        print("[FAIL] nothing was playing before the wait expired")
    else:
        status, result = call(args.port, "POST", f"/v1/sessions/{session_id}/monitor/start",
                             {"sample_interval_seconds": 5})
        print(f"[INFO] monitor/start -> {status} ok={result.get('ok')}")
        if not result.get("ok"):
            print(f"[FAIL] {json.dumps(result.get('error'), ensure_ascii=False)}")
        else:
            print(f"[INFO] metadata={json.dumps(result['data'].get('metadata'), ensure_ascii=False)[:400]}")
            time.sleep(args.monitor_seconds)

    status, stopped = call(args.port, "POST", f"/v1/sessions/{session_id}/monitor/stop", {})
    print(f"[INFO] monitor/stop -> {status} ok={stopped.get('ok')}")
    status, closed = call(args.port, "DELETE", f"/v1/sessions/{session_id}")
    print(f"[INFO] DELETE session -> {status} ok={closed.get('ok')}")
    print(f"[INFO] events received: {[e.get('event') for e in EVENTS]}")
    callback.shutdown()
    return 0 if started else 1


if __name__ == "__main__":
    sys.exit(main())
