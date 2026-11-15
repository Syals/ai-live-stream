"""实测：MFC 生产路径「/browse 开窗+F11 → 人工选片 → 首次注入播放器全屏被拒」的现场与无鼠标解锁方案。

事故背景（2026-11-15，Downloads/look）：开窗在 /browse（无播放器壳，DOM 全屏 skipped）→
人工进 /watch/<id> → monitor/start 里第一次调 shell.requestFullscreen() → TypeError: not granted
→ 删掉鼠标兜底后发 player_fullscreen_failed → MFC 收到即 stop，start 被取消。

旧验收（verify_netflix_fullscreen_no_mouse.py）直接开 /watch/81023598，开窗阶段就进了
DOM 全屏，没覆盖「首屏无壳、后续才首次注入」的路径——所以那轮全绿，这轮翻车。

本探针按生产顺序复现（Edge + F11 + 人工选片），逐项读：
  1. 拒绝现场：userActivation.isActive / hasBeenActive、fullscreenEnabled、hasFocus、
     visibilityState、壳矩形、fullscreenElement —— 先把「为什么被拒」钉死。
  2. 无鼠标解锁候选（全部真实键盘 SendInput 或 evaluate，每条前后读光标坐标证零鼠标）：
     - 对照（预期无效）：CDP userGesture、CDP 合成 Space、裸 Shift、裸 ScrollLock
       （HTML 规定 modifier 键不给 transient activation，Shift/ScrollLock 正属此类）
     - 候选（非 modifier 真实键，按下即给 activation）：Space、Enter、F13
       （F13 在浏览器与 Netflix 均无绑定，若成立即是可用的「无副作用激活刷新键」；
       Space/Enter 会影响播放状态，仅作对照验证「非 modifier 键是否都行」）
  3. 每条解锁后立刻 evaluate shell.requestFullscreen()，读回 document.fullscreenElement；
     成功即 exitFullscreen 复原（退出不需要手势）。

判据全走 CDP 数值；DRM 黑帧不看像素。证据写 shots/netflix-first-inject.json。

用法：
  python tools/probe_netflix_first_inject.py            # 开 /browse，等人工选片（复现 MFC 路径）
  python tools/probe_netflix_first_inject.py --url "https://www.netflix.com/watch/<id>"
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import win_fullscreen as wf  # noqa: E402
from pv_browser import launch  # noqa: E402
from win_fullscreen import cursor_position, send_f11  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BROWSE_URL = "https://www.netflix.com/browse"
# 真实键位 → Windows VK 码（SendInput 用）；Shift/ScrollLock 是 modifier，预期不给 activation
VK = {"space": 0x20, "enter": 0x0D, "f13": 0x7C, "shift": 0xA0, "scrolllock": 0x91}

STATE_JS = r"""() => {
  const rect = (el) => { const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)}; };
  const shell = document.querySelector('[data-uia="watch-video"]');
  const el = document.fullscreenElement;
  return {
    url: location.pathname,
    has_shell: !!shell, shell_rect: shell ? rect(shell) : null,
    fullscreen: el ? {tag: el.tagName.toLowerCase(),
                      data_uia: el.getAttribute('data-uia')} : null,
    userActivation: navigator.userActivation
      ? {isActive: navigator.userActivation.isActive,
         hasBeenActive: navigator.userActivation.hasBeenActive} : null,
    fullscreenEnabled: document.fullscreenEnabled,
    hasFocus: document.hasFocus(), visibility: document.visibilityState,
    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
  };
}"""

REQUEST_JS = r"""(async () => {
  const shell = document.querySelector('[data-uia="watch-video"]');
  if (!shell) return {resolved: false, error: 'element_not_found'};
  try { await shell.requestFullscreen(); return {resolved: true}; }
  catch (error) {
    return {resolved: false, error: String((error && error.name) || error),
            message: String((error && error.message) || '').slice(0, 120)};
  }
})()"""

RELEASE_JS = r"""(async () => {
  if (!document.fullscreenElement) return {resolved: true, already: true};
  try { await document.exitFullscreen(); return {resolved: true}; }
  catch (error) { return {resolved: false, error: String(error && error.name || error)}; }
})()"""


def read_state(page: Any) -> dict[str, Any]:
    return page.evaluate(STATE_JS)


def request_fs(page: Any) -> dict[str, Any]:
    return dict(page.evaluate(REQUEST_JS) or {})


def release_fs(page: Any) -> dict[str, Any]:
    return dict(page.evaluate(RELEASE_JS) or {})


def wait_for_shell(page: Any, timeout_s: float = 900.0) -> str:
    """等人工选片进入播放页（壳出现即算，不看 <video>，与生产判据一致）。"""
    print("[WAIT] 请在弹出的窗口里人工选片并进入播放页（/watch/…），最长等 15 分钟；"
          "进入后请不要再动鼠标键盘")
    deadline = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < deadline:
        try:
            state = read_state(page)
        except Exception:  # noqa: BLE001 - SPA 切路由瞬间 execution context 会销毁
            state = {}
        if state.get("has_shell"):
            print(f"[WAIT] 播放器壳已出现：{state.get('url')}")
            return state.get("url") or ""
        if (state.get("url") or "") != last:
            last = state.get("url") or ""
            print(f"[WAIT] 当前页面：{last or '…'}")
        page.wait_for_timeout(2_000)
    raise SystemExit("[FAIL] 15 分钟内没等到播放页，退出（不改变任何状态）")


def send_real_key(page: Any, key: str) -> dict[str, Any]:
    """对**本进程启动的那个浏览器窗口**发一次真实按键（SendInput，窗口须前台）。"""
    target = wf.focus_unique_chrome_window(page.title())
    if target is None:
        return {"ok": False, "reason": "window_identity"}
    wf._send_key(target.hwnd, VK[key])
    page.wait_for_timeout(600)
    return {"ok": True, "hwnd": target.hwnd, "vk": hex(VK[key])}


def cdp_user_gesture_request(page: Any) -> Any:
    """裸 CDP Runtime.evaluate + userGesture:true（对照组，旧实测无效）。"""
    session = page.context.new_cdp_session(page)
    try:
        raw = session.send("Runtime.evaluate", {
            "expression": REQUEST_JS, "userGesture": True,
            "awaitPromise": True, "returnByValue": True})
    finally:
        try:
            session.detach()
        except Exception:  # noqa: BLE001
            pass
    return ((raw.get("result") or {}).get("value") if isinstance(raw, dict) else None) or raw


def attempt(page: Any, label: str, run) -> dict[str, Any]:
    """一条候选：光标前后读数 + 输入 + requestFullscreen + 复原。"""
    record: dict[str, Any] = {"label": label}
    record["cursor_before"] = list(cursor_position())
    record["state_before"] = read_state(page)
    try:
        record["input"] = run()
    except Exception as exc:  # noqa: BLE001 - 候选失败也要留现场
        record["input_error"] = f"{exc.__class__.__name__}: {exc}"
    page.wait_for_timeout(900)
    record["state_after_input"] = read_state(page)
    record["activation_after_input"] = record["state_after_input"].get("userActivation")
    record["call"] = request_fs(page)
    page.wait_for_timeout(900)
    record["state_after_call"] = read_state(page)
    record["cursor_after"] = list(cursor_position())
    record["mouse_moved"] = record["cursor_before"] != record["cursor_after"]
    record["ok"] = (record["state_after_call"].get("fullscreen") is not None
                    and not record["mouse_moved"])
    print(f"[{label}] input={json.dumps(record.get('input'), ensure_ascii=True)} "
          f"activation={json.dumps(record['activation_after_input'], ensure_ascii=True)} "
          f"call={json.dumps(record['call'], ensure_ascii=True)} "
          f"fullscreen={(record['state_after_call'].get('fullscreen') or {}).get('data_uia')} "
          f"mouse_moved={record['mouse_moved']}")
    if record["state_after_call"].get("fullscreen"):
        record["restored"] = release_fs(page)
        page.wait_for_timeout(600)
        print(f"[{label}] 复原 exitFullscreen：{json.dumps(record['restored'], ensure_ascii=True)}")
    return record


def steal_focus_from_browser() -> dict[str, Any]:
    """把前台切给桌面窗口（零鼠标零键盘：FindWindow + _force_foreground 的窗口层操作）。

    bash 环境没有自己的控制台窗口（首次实测 no_console_window），改用桌面（Progman）
    作学步窗口；事故现场里「另一个应用拿走前台」正是用户点 MFC 按钮触发 start 时发生的。
    """
    import win_fullscreen as w
    desktop = w.user32.FindWindowW("Progman", None)
    if not desktop:
        return {"ok": False, "reason": "no_desktop_window"}
    try:
        w._force_foreground(desktop)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"force_failed:{exc.__class__.__name__}"}
    time.sleep(0.5)
    foreground_now = w._hwnd_value(w.user32.GetForegroundWindow())
    return {"ok": foreground_now == desktop, "desktop_hwnd": desktop,
            "foreground": foreground_now}


def focus_test(page: Any, report: dict[str, Any]) -> None:
    """验证「焦点丢失是否才是 not granted 的真因」。零鼠标零键盘：只切前台窗口。"""
    print("[FOCUS-TEST] 把前台切离浏览器（仅 SetForegroundWindow，零输入）…")
    report["focus_test"] = {}
    report["focus_test"]["steal"] = steal_focus_from_browser()
    page.wait_for_timeout(800)
    unfocused = read_state(page)
    report["focus_test"]["state_unfocused"] = unfocused
    print(f"[FOCUS-TEST] hasFocus={unfocused.get('hasFocus')} "
          f"activation={json.dumps(unfocused.get('userActivation'), ensure_ascii=True)}")
    call_unfocused = request_fs(page)
    page.wait_for_timeout(900)
    after_unfocused = read_state(page)
    report["focus_test"]["call_unfocused"] = {
        "call": call_unfocused,
        "fullscreen": (after_unfocused.get("fullscreen") or {}).get("data_uia")}
    print(f"[FOCUS-TEST] 失焦下调 requestFullscreen："
          f"{json.dumps(call_unfocused, ensure_ascii=True)} -> "
          f"{(after_unfocused.get('fullscreen') or {}).get('data_uia')}")
    if after_unfocused.get("fullscreen"):
        release_fs(page)
        page.wait_for_timeout(600)
    # 复原：把前台切回浏览器（仍是零输入）再调一次 —— 若这就成了，修复方案就是「调接口前先抢回前台」
    target = wf.focus_unique_chrome_window(page.title())
    report["focus_test"]["refocus"] = {"ok": target is not None,
                                        "hwnd": getattr(target, "hwnd", None)}
    page.wait_for_timeout(800)
    refocused = read_state(page)
    report["focus_test"]["state_refocused"] = refocused
    print(f"[FOCUS-TEST] 切回前台后 hasFocus={refocused.get('hasFocus')}")
    call_refocused = request_fs(page)
    page.wait_for_timeout(900)
    after_refocused = read_state(page)
    report["focus_test"]["call_refocused"] = {
        "call": call_refocused,
        "fullscreen": (after_refocused.get("fullscreen") or {}).get("data_uia")}
    print(f"[FOCUS-TEST] 回焦下调 requestFullscreen："
          f"{json.dumps(call_refocused, ensure_ascii=True)} -> "
          f"{(after_refocused.get('fullscreen') or {}).get('data_uia')}")
    if after_refocused.get("fullscreen"):
        release_fs(page)
        page.wait_for_timeout(600)


def main() -> int:
    parser = argparse.ArgumentParser(description="首次注入全屏被拒的现场与无鼠标解锁对照")
    parser.add_argument("--url", default=None, help="直接进播放页；省略则开 /browse 等人工选片")
    parser.add_argument("--idle-seconds", type=float, default=12.0,
                        help="F11 之后静置多久再首次注入（测激活窗口：事故那轮约 40 秒）")
    parser.add_argument("--focus-test", action="store_true",
                        help="静置后先验证「焦点丢失 → not granted → 回焦即成」（事故复现主假设）")
    parser.add_argument("--json", default="shots/netflix-first-inject.json")
    args = parser.parse_args()

    wf.set_browser_executable(wf.browser_executable_for("edge"))
    report: dict[str, Any] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                              "browser": "edge", "attempts": []}
    with sync_playwright() as pw:
        context = launch(pw, browser="edge", native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(args.url or BROWSE_URL, wait_until="domcontentloaded", timeout=60_000)
            if not args.url:
                wait_for_shell(page)
                # 生产顺序复刻：开窗即 F11（生产在 /browse 上按的）；直接进 /watch 时也补一次，
                # 保证「真实输入」发生过、且随后静置到激活过期——两种路径的首次注入都测。
            target = wf.focus_unique_chrome_window(page.title())
            if target is None:
                print("[FAIL] 窗口身份不唯一（你自己的浏览器可能也停在 Netflix），退出")
                return 2
            send_f11(target.hwnd)
            page.wait_for_timeout(2_500)
            report["f11_state"] = read_state(page)
            print(f"[F11] {json.dumps(report['f11_state'], ensure_ascii=True)}")

            if args.url:
                wait_for_shell(page)
            print(f"[IDLE] 静置 {args.idle_seconds:.0f} 秒（零输入），测 activation 存活…")
            deadline_idle = time.monotonic() + args.idle_seconds
            activation_trace = []
            while time.monotonic() < deadline_idle:
                try:
                    activation_trace.append(
                        {"t": round(args.idle_seconds - (deadline_idle - time.monotonic()), 1),
                         "activation": read_state(page).get("userActivation")})
                except Exception:  # noqa: BLE001
                    pass
                page.wait_for_timeout(3_000)
            report["activation_trace"] = activation_trace

            baseline = read_state(page)
            print(f"[BASE] {json.dumps(baseline, ensure_ascii=True)}")
            report["baseline"] = baseline
            refused = request_fs(page)
            page.wait_for_timeout(900)
            after = read_state(page)
            print(f"[REFUSED] call={json.dumps(refused, ensure_ascii=True)} "
                  f"fullscreen={(after.get('fullscreen') or {}).get('data_uia')}")
            report["idle_seconds"] = args.idle_seconds
            report["first_call"] = {"call": refused, "state_after": after}
            if refused.get("resolved"):
                # 首调就成：激活窗口未过期。若开了 --focus-test，先跑焦点对照再收工
                if args.focus_test:
                    release_fs(page)
                    page.wait_for_timeout(600)
                    focus_test(page, report)
                print("[SKIP] activation 仍有效、首调已成功；加大 --idle-seconds 再测被拒分支")
                report["restored_final"] = release_fs(page)
                report["solved_by"] = ["activation_still_valid"]
                Path(args.json).parent.mkdir(parents=True, exist_ok=True)
                Path(args.json).write_text(
                    json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                context.close()
                print(f"=== 结论 === 首调即成功（静置 {args.idle_seconds:.0f}s 后 activation 仍有效）")
                return 0

            candidates = [
                ("cdp_user_gesture", lambda: cdp_user_gesture_request(page)),
                ("page_keyboard_space", lambda: page.keyboard.press("Space")),
                ("sendinput_shift", lambda: send_real_key(page, "shift")),
                ("sendinput_scrolllock", lambda: send_real_key(page, "scrolllock")),
                ("sendinput_space", lambda: send_real_key(page, "space")),
                ("sendinput_enter", lambda: send_real_key(page, "enter")),
                ("sendinput_f13", lambda: send_real_key(page, "f13")),
            ]
            for label, run in candidates:
                report["attempts"].append(attempt(page, label, run))
                page.wait_for_timeout(2_000)

            report["solved_by"] = [a["label"] for a in report["attempts"] if a["ok"]]
            report["restored_final"] = release_fs(page)
        finally:
            wf.set_browser_executable(None)
            Path(args.json).parent.mkdir(parents=True, exist_ok=True)
            Path(args.json).write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[EVIDENCE] {args.json}")
            context.close()
    print(f"=== 结论 === 可用方案：{report.get('solved_by') or '无'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
