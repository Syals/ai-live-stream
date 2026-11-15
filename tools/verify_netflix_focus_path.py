"""实机验收：事故时序（/browse 开窗 → 人工选片 → 焦点切走 → monitor/start）在「先回前台」修复后必须全绿。

复现的事故时序（2026-11-15，Downloads/look）：
  open(/browse)+F11（无播放器壳，DOM 全屏 skipped）→ 人工选片进 /watch → 焦点切到宿主 UI
  → monitor/start 首次注入 requestFullscreen → 修复前：not granted → player_fullscreen_failed
  → MFC stop → start_cancelled。修复（providers._netflix_player_fullscreen）：调接口前
  focus_unique_chrome_window 回前台（零键盘零鼠标）。

判据：monitor/start 200、fullscreen.player_fullscreen.ok=true 且 clicks=[]（响应里是 start
末尾的幂等检查，开头那次含 foreground_prime 的证据在 /v1/debug 的 playback-debug.log）、
seek player_api、监控期无 player_fullscreen_failed、光标读数前后一致（仅参考）。

用法：python tools/verify_netflix_focus_path.py（窗口开在副屏；弹出后人工选一集并播放）
"""

import json
import subprocess
import sys
import time
from http.client import HTTPConnection
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent / "agent"))
import win_fullscreen as wf  # noqa: E402

PORT = 43199


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    conn = HTTPConnection("127.0.0.1", PORT, timeout=180)
    payload = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if payload else {}
    conn.request(method, path, body=payload, headers=headers)
    response = conn.getresponse()
    data = json.loads(response.read() or b"{}")
    conn.close()
    return response.status, data


def main() -> int:
    service = subprocess.Popen([sys.executable, "-u", "agent/playback_http_service.py", "--port", str(PORT)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            try:
                status, health = call("GET", "/v1/health")
                if status == 200:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            print("[FAIL] 服务没起来")
            return 1
        call("POST", "/v1/debug", {"enabled": True})

        status, opened = call("POST", "/v1/sessions",
                              {"provider": "netflix", "launch_mode": "web",
                               "display_target": "secondary", "fullscreen": True})
        print(f"[OPEN] {status} ok={opened.get('ok')}", flush=True)
        if not opened.get("ok"):
            print(json.dumps(opened.get("error"), ensure_ascii=True)[:400])
            return 1
        session = opened["data"]["session_id"]
        print(f"[WAIT] session={session}\n[WAIT] >> 请看【副屏】：窗口已开在副显示器上，人工选一集并播放；"
              f"选完后不要点其它应用，脚本会自动继续 <<", flush=True)

        watch_url = None
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            _s, state = call("GET", f"/v1/sessions/{session}")
            pages = (state.get("data") or {}).get("pages") or []
            if pages and "/watch/" in (pages[0].get("url") or ""):
                watch_url = pages[0]["url"]
                break
            time.sleep(2)
            print(".", end="", flush=True)
        if watch_url is None:
            print("\n[FAIL] 15 分钟没等到 /watch", flush=True)
            return 1
        print(f"\n[WATCH] {watch_url}；静置 8 秒后把前台切给桌面（模拟你点 MFC 按钮）…", flush=True)
        time.sleep(8)

        desktop = wf.user32.FindWindowW("Progman", None)
        wf._force_foreground(desktop)
        time.sleep(0.6)
        foreground = wf._hwnd_value(wf.user32.GetForegroundWindow())
        cursor_before = wf.cursor_position()
        print(f"[STEAL] 前台已切走（hwnd={foreground}，桌面={desktop}）", flush=True)

        status, started = call("POST", f"/v1/sessions/{session}/monitor/start",
                               {"start_mode": "from_start", "fullscreen": True,
                                "sample_interval_seconds": 5})
        cursor_after = wf.cursor_position()
        print(f"[START] {status} cursor {cursor_before} -> {cursor_after}"
              f"{' MOVED' if cursor_before != cursor_after else ''}", flush=True)
        if not started.get("ok"):
            print(json.dumps(started.get("error"), ensure_ascii=True)[:800])
            return 1
        metadata = (started.get("data") or {}).get("metadata") or {}
        fullscreen = ((started.get("data") or {}).get("fullscreen") or {})
        player = fullscreen.get("player_fullscreen") or metadata.get("fullscreen", {}).get("player_fullscreen") or {}
        seek = ((metadata.get("play_action") or {}).get("seek_to_start")) or {}
        print(f"[PLAYER-FULLSCREEN] {json.dumps(player, ensure_ascii=True)[:400]}")
        print(f"[SEEK] mechanism={seek.get('mechanism')} landed={seek.get('landed_at_start')} "
              f"position={seek.get('after_seek_position')}")

        ok = True
        # 响应里的 player_fullscreen 是 start **末尾**那次幂等检查（可能 already=true、
        # element_calls 空）；真正干活的开头那次（含 foreground_prime）在 /v1/debug 的日志里。
        if player.get("ok") is not True or player.get("clicks"):
            ok = False
            print("[FAIL] 播放器全屏未成功或出现了点击")
        if not (player.get("already") or player.get("mechanism") == "element_api"):
            ok = False
            print("[FAIL] 机制不是 element_api 也不是已建立")
        if seek.get("mechanism") not in ("player_api", "already_at_start"):
            ok = False
            print("[FAIL] seek 机制异常")
        if cursor_before != cursor_after:
            print("[WARN] 光标读数变了（用户自己在动鼠标会污染，仅供参考，不作判据）")

        for _ in range(6):
            time.sleep(5)
            _s, state = call("GET", f"/v1/sessions/{session}")
            last = (state.get("data") or {}).get("last_event") or {}
            print(f"[EVENT] {last.get('event')} status={((last.get('data') or {}).get('status'))}")
            if last.get("event") == "player_fullscreen_failed":
                ok = False
                print("[FAIL] 监控期出现 player_fullscreen_failed")
        call("POST", f"/v1/sessions/{session}/monitor/stop", {})
        call("DELETE", f"/v1/sessions/{session}")
        print(f"=== 结论 === {'通过' if ok else '失败'}")
        return 0 if ok else 2
    finally:
        try:
            call("POST", "/v1/shutdown", {})
        except OSError:
            pass
        service.wait(timeout=30)


if __name__ == "__main__":
    raise SystemExit(main())
