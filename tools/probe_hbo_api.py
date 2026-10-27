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
        """接收 Worker 回调事件：记录并摘要打印，回 204 表示已收到。"""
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
        """静默默认访问日志，避免淹没事件输出。"""
        pass


def call(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """对本地 Worker HTTP API 发一次 JSON 请求，返回 (状态码, 响应 JSON)。"""
    data = None if body is None else json.dumps(body).encode()
    connection = HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        connection.request(method, path, body=data,
                           headers={"Content-Type": "application/json"} if data else {})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def read_playing(state: dict) -> dict | None:
    """样本是否显示「真的在播」：未暂停且内容时间可读。"""
    feature = (state.get("data", {}).get("snapshot") or {}).get("_feature")
    if not feature or feature.get("paused"):
        return None
    if feature.get("contentT") is None and not (feature.get("t") or 0) > 0:
        return None
    return feature


def main() -> int:
    """开回调服务→建会话→等人工点播放→启动监控→停监控并优雅关闭，最后汇总收到的事件。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=43180)
    parser.add_argument("--provider", default="hbo")
    parser.add_argument("--url", default=None)
    parser.add_argument("--monitor-seconds", type=int, default=120)
    parser.add_argument("--wait", type=int, default=600, help="等待人工点播放的秒数")
    parser.add_argument("--start-mode", choices=("from_start", "resume"), default="from_start",
                        help="monitor/start 的 start_mode；from_start 会先跑 seek_to_start")
    parser.add_argument("--browser", default=None,
                        help="web 窗口的浏览器；省略则跟 provider 的首选（disneyplus=chrome）")
    parser.add_argument("--fullscreen", action="store_true",
                        help="开窗时就进原生 F11，并让 monitor/start 带着 fullscreen=true")
    parser.add_argument("--sample-interval", type=float, default=5.0)
    args = parser.parse_args()

    callback = ThreadingHTTPServer(("127.0.0.1", 0), CallbackHandler)
    callback_port = callback.server_address[1]
    threading.Thread(target=callback.serve_forever, daemon=True).start()
    callback_url = f"http://127.0.0.1:{callback_port}/events"
    print(f"[INFO] callback on {callback_url}")

    body = {"provider": args.provider, "callback_url": callback_url}
    # 开窗就全屏：人工选片阶段也应在全屏窗口里，而且这正是“归位后紧跟 F11”那条路径的取证入口。
    if args.fullscreen:
        body["fullscreen"] = True
    if args.url:
        body["url"] = args.url
    if args.browser:
        body["browser"] = args.browser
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
    # 单个 paused=false 采样不算「在播」：实测 Disney+ 起播阶段会短暂 paused=false 又停回去，
    # 拿单次采样当依据会让 monitor/start 紧接着报 playback_did_not_advance（422）。
    streak: list[dict] = []
    while time.monotonic() < deadline:
        status, state = call(args.port, "GET", f"/v1/sessions/{session_id}/playback")
        feature = read_playing(state)
        if feature is None:
            streak = []
        else:
            streak.append(feature)
            print(f"[INFO] playback sample {len(streak)}: {json.dumps(feature, ensure_ascii=False)[:200]}")
            if len(streak) >= 3:
                started = True
                break
        time.sleep(3)
    if not started:
        print("[FAIL] nothing was playing before the wait expired")
    else:
        status, result = call(args.port, "POST", f"/v1/sessions/{session_id}/monitor/start",
                             {"sample_interval_seconds": args.sample_interval,
                              "start_mode": args.start_mode,
                              "fullscreen": args.fullscreen})
        print(f"[INFO] monitor/start -> {status} ok={result.get('ok')}")
        if not result.get("ok"):
            print(f"[FAIL] {json.dumps(result.get('error'), ensure_ascii=False)}")
        else:
            print(f"[INFO] metadata={json.dumps(result['data'].get('metadata'), ensure_ascii=False)[:400]}")
            # 把完整返回打出来：seek 机制与 F11 几何（innerHeight before/after）都在里面，
            # 不打印就等于「跑了但没取证」。
            print(f"[INFO] monitor/start data={json.dumps(result['data'], ensure_ascii=False)}")
            time.sleep(args.monitor_seconds)

    status, stopped = call(args.port, "POST", f"/v1/sessions/{session_id}/monitor/stop", {})
    print(f"[INFO] monitor/stop -> {status} ok={stopped.get('ok')}")
    status, closed = call(args.port, "DELETE", f"/v1/sessions/{session_id}")
    print(f"[INFO] DELETE session -> {status} ok={closed.get('ok')}")
    print(f"[INFO] events received: {[e.get('event') for e in EVENTS]}")
    interruptions = [e for e in EVENTS if e.get("event") == "playback_interrupted"]
    if interruptions:
        print(f"[INFO] INTERRUPTED: {json.dumps(interruptions[0], ensure_ascii=False)[:400]}")
    paused_events = [e for e in EVENTS if e.get("event") == "playback_paused"]
    if paused_events:
        print(f"[INFO] playback_paused events: {len(paused_events)}")
    heartbeats = [e for e in EVENTS if e.get("event") == "playback_heartbeat"]
    if heartbeats:
        print(f"[INFO] heartbeat statuses: "
              f"{[(e.get('status'), e.get('stall_samples')) for e in heartbeats]}")
    callback.shutdown()
    return 0 if started else 1


if __name__ == "__main__":
    sys.exit(main())
