"""向 MFC 宿主推送一条合成事件，最小化验证「异常事件 → 停录 → Lark 通知」链路。

背景：MFC（``MFCApplication1.exe``）在 ``POST /session/status`` 上接收 Agent 推来的事件，
分类表见 ``PlaybackEventState.h:ClassifyPlaybackEvent``。同一会话因片尾停录后 180 秒内，
需要人工处理的故障仍可触发通知。宿主回执能区分处理分支，但不能证明 Lark 已收到。

本工具只做一件事：把一条形状与 Agent 推送一致的合成事件打到宿主，并解读宿主的回执
（回执本身就是分支证据）：

| 回执 | 含义 |
| --- | --- |
| ``OK`` | 录制中且命中停录分支：已 PostMessage 停录，notify 为真的事件已调 NotifyRecordLark |
| ``OK no-op: not recording`` | 没在录制，Lark 分支根本没进（最常见的原因） |
| ``OK notice`` | ``fullscreen_unrecoverable`` 分支：不论录不录制都回这个，判不了录制门 |
| ``OK notice: recording already stopped`` | 补告警已处理（此前录制已被停过）：通知函数已调，但不保证送达 |
| ``OK no-op: recording`` | ``next_episode_ready`` 且正在录制：什么都没做 |
| ``OK duplicate`` | 该会话的 event_id 已经收过 |
| ``OK no-op: session mismatch`` | 事件不属于当前会话 |
| ``OK no-op: event already handled`` | 已处理该录制的停录或告警，无须重复操作 |

注意两条：

* ``OK`` / ``OK notice: recording already stopped`` 只说明宿主调用了通知函数，不证明 Lark
  真的收到（发送结果不可见）；后者语义是「补告警已处理，不保证送达」。
* 宿主按 ``(session_id, event_id)`` 去重，保留最近 256 条；不同会话可复用编号。
  实机验证须用 ``--session-id`` 指定当前测试录制会话，默认的 ``fake-session`` 不匹配。
``--watch-pid`` 用 netstat 采样宿主进程在推送前后是否真的向外连了 443，
用来区分「WinHTTP 没发出去」和「发出去了但被 hook 拒绝」。

用法::

    # 录制中验证通知（不打断录制）：fullscreen_unrecoverable 只告警不停录
    python tools/push_fake_event.py --event fullscreen_unrecoverable --session-id <session_id>

    # 复现真实故障路径（会停止当前录制）
    python tools/push_fake_event.py --event playback_interrupted --classification playback_stalled --session-id <session_id>
"""

from __future__ import annotations

import argparse
import io
import json
import random
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "http://127.0.0.1:2233/session/status"

# 与宿主 PlaybackEventState.h 的事件分类保持一致。
NOTIFY_EVENTS = {
    "manual_intervention_required",
    "worker_error",
    "browser_closed",
    "next_episode_missing",
    "playback_interrupted",
    "fullscreen_unrecoverable",
    "Session_Error",
}
STOP_EVENTS = {
    "manual_intervention_required",
    "worker_error",
    "browser_closed",
    "next_episode_missing",
    "playback_interrupted",
    "playback_ended",
    "Session_Error",
}


def build_event(event: str, args: argparse.Namespace) -> dict:
    """构造与 Agent 推送体同形状的事件（字段名取 playback_worker 的 event() 输出）。"""
    now = datetime.now(timezone.utc).isoformat()
    body: dict = {
        "protocol": "prime-video-api/v1",
        "event_id": args.event_id,
        "session_id": args.session_id,
        "at": now,
        "event": event,
        "provider": args.provider,
    }
    if event == "playback_interrupted":
        body.update({
            "classification": args.classification,
            "incident_id": f"fake-{args.event_id}",
            "resume_target": {
                "detail_url": args.detail_url,
                "playback_url": args.detail_url,
                "position_seconds": args.position,
            },
            "evidence": {
                "paused": False, "ready_state": None, "network_state": None,
                "media_error": None, "player_message": None,
                "stall_samples": 3, "network_failures": [],
            },
            "attempt_history": [],
            "retry_policy": {"owner": "host", "mode": "infinite", "initial_delays_seconds": [5, 10, 20],
                             "max_delay_seconds": 20},
            "required_lifecycle": "call monitor/stop, wait using retry_policy, then call monitor/start to resume this target",
        })
    elif event == "fullscreen_unrecoverable":
        body.update({"attempts": 3, "last": {"ok": False, "reason": "geometry"}})
    elif event == "next_episode_missing":
        body.update({"reason": args.reason, "episode": {"season": 1, "episode": 2, "detail_id": "fake-detail"}})
    elif event == "manual_intervention_required":
        body.update({"reason": args.reason, "episode": None})
    elif event == "worker_error":
        body.update({"stage": "monitor_tick", "error": {"code": "worker_error"}, "traceback": "fake"})
    elif event == "browser_closed":
        body.update({"reason": "browser_window_closed"})
    elif event == "Session_Error":
        body.update({"reason": "fake_session_error"})
    return body


def interpret(response: str, event: str) -> str:
    """把宿主回执翻译成「这条事件的后续动作有没有发生」。"""
    text = response.strip()
    notifies = event in NOTIFY_EVENTS
    if "duplicate" in text.lower():
        return "event_id 被宿主去重命中：什么都没做。用 --event-id 换一个值重试。"
    if text == "OK no-op: session mismatch":
        return "会话不匹配：请用 --session-id 指定当前测试录制会话。"
    if text == "OK no-op: event already handled":
        return "停录或告警已处理，本次未重复执行。"
    if "no-op: not recording" in text:
        return ("宿主没在录制，通知分支没有进入 —— 这就是「事件到了但群里没消息」的第一候选原因。"
                "先在 MFC 里开始录制，再重跑本命令。")
    if text == "OK notice: recording already stopped":
        return ("补告警已处理：此前录制已被停过，本条按补告警走完了处理流程并调用了 NotifyRecordLark，"
                "但发送结果不可见，不保证 Lark 送达（看群里消息或外连采样）。")
    if "no-op: recording" in text:
        return "宿主正在录制，next_episode_ready 分支什么都不做（不会发 Lark）。"
    if text == "OK notice":
        return ("fullscreen_unrecoverable 分支：这条回执不论录不录制都一样，判不了录制门；"
                "群里有消息就说明通知已发，没消息请先用 playback_interrupted 确认录制门。")
    if text == "OK":
        if notifies:
            return ("录制中且命中停录分支：已请求停录，并已调用 NotifyRecordLark。"
                    "回执只能证明通知函数被调用，不能证明 Lark 收到。")
        return "录制中但该事件按设计不告警（例如 playback_ended 只停录）。换 notify 类事件重试。"
    return "未知回执，核对 MFC 侧 /session/status 的实现。"


class TcpWatcher(threading.Thread):
    """采样宿主进程到 443 的连接：区分「WinHTTP 根本没发」与「发出去了被拒」。

    用 iphlpapi 的 GetExtendedTcpTable 而不是 netstat：netstat 一次约 0.8 秒，
    6 秒只能采到个位数样本，短命的 TLS 连接必然漏掉（实测 7 次采样）。
    """

    def __init__(self, pid: int, seconds: float) -> None:
        super().__init__(daemon=True)
        self.pid = pid
        self.seconds = seconds
        self.seen: dict[str, int] = {}
        self.samples = 0
        self._stop_event = threading.Event()

    def run(self) -> None:
        deadline = time.monotonic() + self.seconds
        while time.monotonic() < deadline and not self._stop_event.is_set():
            self.samples += 1
            for remote in self._remote_443():
                self.seen[remote] = self.seen.get(remote, 0) + 1
            time.sleep(0.02)

    def _remote_443(self) -> list[str]:
        rows = tcp_connections(self.pid)
        return [remote for remote in rows if remote.endswith(":443")]

    def stop(self) -> None:
        # 不能叫/遮蔽 ``_stop``：旧版 threading.Thread 内部同名句柄，会被覆盖后 join/stop 失灵
        self._stop_event.set()


def main() -> int:
    parser = argparse.ArgumentParser(description="向 MFC 宿主推送一条合成播放事件并解读回执")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"宿主事件入口（默认 {DEFAULT_URL}）")
    parser.add_argument("--event", default="playback_interrupted",
                        choices=sorted(NOTIFY_EVENTS | STOP_EVENTS | {
                            "content_notice", "playback_ended", "next_episode_ready",
                            "fullscreen_restore", "player_fullscreen_failed"}),
                        help="要合成的异常事件（默认 playback_interrupted）")
    parser.add_argument("--classification", default="playback_stalled",
                        help="playback_interrupted 的分类（默认 playback_stalled）")
    parser.add_argument("--reason", default="no_next_episode", help="reason 字段（按事件取默认值）")
    parser.add_argument("--position", type=float, default=20.0, help="中断位置秒（默认 20）")
    parser.add_argument("--detail-url", default="https://www.primevideo.com/detail/demo")
    parser.add_argument("--provider", default="aws")
    parser.add_argument("--session-id", default="fake-session",
                        help="事件按 session_id 关联宿主当前会话；测试时请传当前真实会话 ID")
    parser.add_argument("--event-id", type=int, default=0,
                        help="事件号；省略则随机取一个 9 位数（避开宿主 256 条去重窗口）")
    parser.add_argument("--watch-pid", type=int, default=0,
                        help="采样该进程（通常 MFCApplication1.exe）到 443 的连接；0=自动找")
    parser.add_argument("--no-watch", action="store_true", help="不做 TCP 采样")
    parser.add_argument("--watch-seconds", type=float, default=6.0, help="采样时长（默认 6 秒，含发送前 0.5 秒）")
    parser.add_argument("--dry-run", action="store_true", help="只打印事件体，不发送")
    args = parser.parse_args()

    if not args.event_id:
        args.event_id = random.randint(100_000_000, 999_999_999)
    body = build_event(args.event, args)
    payload = json.dumps(body, ensure_ascii=False)

    print(f"POST {args.url}")
    print(payload)
    print(f"预期：notify={'是' if args.event in NOTIFY_EVENTS else '否'}，"
          f"停录={'是' if args.event in STOP_EVENTS else '否'}")
    if args.dry_run:
        return 0

    pid = 0
    if not args.no_watch:
        pid = args.watch_pid or find_mfc_pid()
        if pid:
            print(f"开始采样进程 {pid} 的 443 连接 {args.watch_seconds:.1f}s（含发送前窗口）")
        else:
            print("警告：没找到 MFCApplication1.exe 进程，跳过 TCP 采样（用 --watch-pid 指定）")

    watcher = TcpWatcher(pid, args.watch_seconds) if pid else None
    watch_started = time.monotonic()
    if watcher:
        watcher.start()
        time.sleep(0.5)

    request = urllib.request.Request(
        args.url, data=payload.encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status = response.status
            text = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        status = error.code
        text = error.read().decode("utf-8", "replace")
    except urllib.error.URLError as error:
        if watcher:
            watcher.stop()
        print(f"发送失败：{error.reason}（宿主没在监听？确认 MFCApplication1.exe 在跑、端口 2233 可连）")
        return 1

    print(f"回执：HTTP {status} {text}")
    print("判读：" + interpret(text, args.event))
    notify_attempted = (200 <= status < 300 and args.event in NOTIFY_EVENTS
                        and text.strip() in {"OK", "OK notice: recording already stopped"})

    if watcher:
        # 通知走的是 detached 线程，TLS 握手可能比回执晚几百毫秒：把采样窗口跑满再收
        remaining = args.watch_seconds - (time.monotonic() - watch_started)
        if remaining > 0:
            time.sleep(remaining)
        watcher.stop()
        watcher.join(timeout=args.watch_seconds + 1)
        elapsed = time.monotonic() - watch_started
        if watcher.seen:
            for remote, count in sorted(watcher.seen.items(), key=lambda pair: -pair[1]):
                print(f"宿主外连 443：{remote}（{count}/{watcher.samples} 次采样命中）")
            if notify_attempted:
                print("判读：宿主已处理通知，并在采样期间有 443 外连；不能据此确认是 Lark 请求或群已收到。")
            else:
                print("判读：回执说明不该发送，但出现了外连，需要核对事件分支（可能是其他后台请求）。")
        else:
            print(f"宿主 {elapsed:.1f}s 内没有任何到 443 的外连（采样 {watcher.samples} 次）。")
            if notify_attempted:
                print("判读：宿主回执表示已调用通知函数，但未采到 443 外连；无法据此确认发送结果。")
            else:
                print("判读：本次回执说明根本没走到发送（未录制或被去重），没有外连是预期的。")
    return 0


def tcp_connections(pid: int) -> list[str]:
    """返回该进程当前 TCP 连接的远端地址（``ip:port``）；失败时回退 netstat。"""
    try:
        return _tcp_connections_iphlpapi(pid)
    except (OSError, AttributeError, ValueError):
        # iphlpapi 不可用（非 Windows/ctypes 失败）时退回 netstat：慢，但只是诊断辅助
        return _tcp_connections_netstat(pid)


def _tcp_connections_iphlpapi(pid: int) -> list[str]:
    import ctypes
    from ctypes import wintypes

    af_inet, tcp_table_owner_pid_all, error_insufficient_buffer = 2, 5, 122

    class Row(ctypes.Structure):
        _fields_ = [("state", wintypes.DWORD), ("local_addr", wintypes.DWORD),
                    ("local_port", wintypes.DWORD), ("remote_addr", wintypes.DWORD),
                    ("remote_port", wintypes.DWORD), ("owning_pid", wintypes.DWORD)]

    size = wintypes.DWORD(0)
    api = ctypes.windll.iphlpapi.GetExtendedTcpTable
    api(None, ctypes.byref(size), False, af_inet, tcp_table_owner_pid_all, 0)
    if not size.value:
        raise OSError("GetExtendedTcpTable returned no size")
    buffer = ctypes.create_string_buffer(size.value)
    result = api(buffer, ctypes.byref(size), False, af_inet, tcp_table_owner_pid_all, 0)
    if result not in (0, error_insufficient_buffer):
        raise OSError(f"GetExtendedTcpTable failed: {result}")
    count = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD)).contents.value
    rows = ctypes.cast(ctypes.byref(buffer, 4), ctypes.POINTER(Row * count)).contents
    hits = []
    for row in rows:
        if row.owning_pid != pid or not row.remote_addr or not row.remote_port:
            continue
        address = ".".join(str(byte) for byte in row.remote_addr.to_bytes(4, "little"))
        hits.append(f"{address}:{row.remote_port >> 8}")
    return hits


def _tcp_connections_netstat(pid: int) -> list[str]:
    try:
        out = subprocess.run(["netstat", "-ano", "-p", "tcp"], capture_output=True,
                             text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    hits = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[-1] != str(pid):
            continue
        hits.append(parts[2])
    return hits


def find_mfc_pid() -> int:
    """按进程名找宿主；找不到返回 0（不阻断测试）。"""
    try:
        out = subprocess.run(["tasklist", "/fi", "IMAGENAME eq MFCApplication1.exe", "/fo", "csv", "/nh"],
                             capture_output=True, text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    for line in out.splitlines():
        fields = [field.strip('"') for field in line.split('","')]
        if len(fields) >= 2 and fields[0].lower() == "mfcapplication1.exe":
            try:
                return int(fields[1])
            except ValueError:
                continue
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
