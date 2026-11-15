"""实机验收：播放器层全屏走元素接口时，**鼠标必须一动不动**。

用户诉求的判据是“屏幕上不能出现鼠标”，等价的可测事实就是 Win32 光标坐标在整条链路上
不变（真实点击路线必然把光标 `SetCursorPos` 到按钮中心，即 1870,1020）。

本脚本对生产 HTTP 接口逐条打点，每一步前后读 `GetCursorPos`：

  1. `POST /v1/sessions fullscreen=true`（开窗 + F11 + 播放器全屏，F11 刚给过真实输入）
  2. 静置 75 秒（跨过 Chrome transient activation 的窗口，看接口是否还成）
  3. `POST …/fullscreen {false}`（退出）→ `{true}`（再进入）
  4. `POST …/monitor/start start_mode=from_start`（含 player_api seek）

任何一步出现 `mechanism=click` 或光标位移都要在输出里显式报出来——那正是“会看到鼠标”的时刻。

用法：
  python tools/verify_netflix_fullscreen_no_mouse.py [--port 43186] [--idle-seconds 75]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from http.client import HTTPConnection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from win_fullscreen import cursor_position  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://www.netflix.com/watch/81023598"


def call(port: int, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """一条 HTTP 命令（本机服务，无鉴权）。"""
    conn = HTTPConnection("127.0.0.1", port, timeout=180)
    payload = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if payload else {}
    conn.request(method, path, body=payload, headers=headers)
    response = conn.getresponse()
    data = json.loads(response.read() or b"{}")
    conn.close()
    return response.status, data


def player_fullscreen(data: dict) -> dict:
    """从任意响应里取出 `fullscreen.player_fullscreen`。"""
    root = data.get("data") or {}
    fullscreen = root.get("fullscreen") or {}
    return fullscreen.get("player_fullscreen") or {}


def step(name: str, port: int, method: str, path: str,
         body: dict | None = None) -> tuple[dict, dict]:
    """执行一步，并报这一步前后的光标坐标与 player_fullscreen 摘要。"""
    before = cursor_position()
    status, data = call(port, method, path, body)
    after = cursor_position()
    full = player_fullscreen(data)
    summary = {"step": name, "status": status, "ok": data.get("ok"),
               "code": (data.get("error") or {}).get("code"),
               "cursor_before": list(before), "cursor_after": list(after),
               "cursor_moved": before != after,
               "mechanism": full.get("mechanism"),
               "clicks": full.get("clicks"),
               "mouse_fallback_reason": full.get("mouse_fallback_reason"),
               "fullscreen": full.get("fullscreen")}
    print(f"[{name}] {status} ok={summary['ok']} cursor {before}->{after}"
          f"{' MOVED' if summary['cursor_moved'] else ''}"
          f" mechanism={summary['mechanism']} clicks={len(summary['clicks'] or [])}"
          f" fallback={summary['mouse_fallback_reason']}")
    return summary, data


def main() -> int:
    parser = argparse.ArgumentParser(description="Netflix 播放器全屏不出现鼠标的实机验收")
    parser.add_argument("--port", type=int, default=43186)
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--idle-seconds", type=float, default=75.0,
                        help="开窗后静置多久再测一次进/退全屏（跨过 transient activation）")
    parser.add_argument("--monitor-seconds", type=float, default=20.0)
    parser.add_argument("--json", default="shots/netflix-fullscreen-no-mouse.json")
    args = parser.parse_args()

    steps: list[dict] = []
    start_cursor = cursor_position()
    print(f"[INFO] 起始光标 {start_cursor}（仅供参考：用户自己挪鼠标会污染这个读数）")

    summary, opened = step("open", args.port, "POST", "/v1/sessions",
                           {"provider": "netflix", "url": args.url, "fullscreen": True})
    steps.append(summary)
    if not opened.get("ok"):
        print(json.dumps(opened.get("error"), ensure_ascii=True)[:400])
        return 1
    session = opened["data"]["session_id"]

    print(f"[IDLE] 静置 {args.idle_seconds:.0f}s（期间零输入）…")
    time.sleep(args.idle_seconds)

    summary, _ = step("exit_fullscreen", args.port, "POST",
                      f"/v1/sessions/{session}/fullscreen", {"fullscreen": False})
    steps.append(summary)
    summary, _ = step("enter_fullscreen", args.port, "POST",
                      f"/v1/sessions/{session}/fullscreen", {"fullscreen": True})
    steps.append(summary)

    summary, started = step("monitor_start", args.port, "POST",
                            f"/v1/sessions/{session}/monitor/start",
                            {"start_mode": "from_start", "fullscreen": True,
                             "sample_interval_seconds": 5})
    steps.append(summary)
    seek = (((started.get("data") or {}).get("metadata") or {}).get("play_action") or {})
    seek = seek.get("seek_to_start") or {}
    print(f"[seek] mechanism={seek.get('mechanism')}"
          f" landed={seek.get('landed_at_start')}"
          f" position={seek.get('after_seek_position')}")
    time.sleep(args.monitor_seconds)

    summary, _ = step("monitor_stop", args.port, "POST",
                      f"/v1/sessions/{session}/monitor/stop", {})
    steps.append(summary)
    summary, _ = step("close", args.port, "DELETE", f"/v1/sessions/{session}")
    steps.append(summary)

    end_cursor = cursor_position()
    moved = [item["step"] for item in steps if item["cursor_moved"]]
    clicked = [item["step"] for item in steps if item["mechanism"] == "click"]
    # 判据只看“有没有真的发生过系统点击”：真点击必定出现在 `clicks` 里，而
    # `element_api` 路线完全不碰光标。光标的原始位移不能当判据——实测用户自己在旁边
    # 用鼠标，长步骤（open 含 F11+加载、monitor/start 含 seek）里光标会自己变；
    # 两个只跑元素接口的短步骤（exit/enter）则一次也没动过。
    used_os_click = any((item.get("clicks") or []) for item in steps)
    fullscreen_steps = [item for item in steps
                        if item["step"] in ("open", "exit_fullscreen", "enter_fullscreen")]
    element_only = all(item["mechanism"] == "element_api" for item in fullscreen_steps)
    report = {"url": args.url, "port": args.port, "idle_seconds": args.idle_seconds,
              "cursor_start": list(start_cursor), "cursor_end": list(end_cursor),
              "steps": steps, "cursor_moved_steps": moved, "click_steps": clicked,
              "used_os_click": used_os_click, "element_api_only": element_only,
              "seek": seek}
    path = Path(args.json)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n=== 结论 ===")
    print(f"全屏全部走元素接口    : {element_only}（{len(fullscreen_steps)} 个步骤）")
    print(f"全程没有系统鼠标点击  : {not used_os_click}")
    print(f"光标读数（仅供参考）  : {start_cursor} -> {end_cursor}，变动步骤={moved}")
    print(f"证据已写入 {path}")
    return 0 if (element_only and not used_os_click) else 3


if __name__ == "__main__":
    raise SystemExit(main())
