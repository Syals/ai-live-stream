"""实测：能不能**不碰鼠标**就把 Netflix 播放器切成 DOM 全屏（注入/站点接口路线）。

背景（`tools/probe_netflix_fullscreen.py` 已证）：真实鼠标点击（`send_click`）是能成的那条路，
但它会把指针挪到右下角、屏幕上出现鼠标；CDP 的 `page.mouse.click` 则 3/3 被站点拒绝
（`requestFullscreen` 要 transient user activation，抛 `NotAllowedError`）。

本探针逐条试别的路，全部只读 + 调用页面自己的元素/接口，不改页面源码、不注入行为脚本：

  A `el.requestFullscreen()`（`[data-uia="watch-video"]`）—— 经 `page.evaluate` 调用
  B `document.documentElement.requestFullscreen()`
  C 正片 `<video>.requestFullscreen()`
  D 站点播放器对象的全屏能力（枚举 `videoPlayer` / `player` 上与 full/screen 有关的键并尝试调用）
  E 对照 1：`page.mouse.click`（CDP 合成点击，预期被拒）
  F 对照 2：`send_click`（真实鼠标，预期成功；证据只用来确认判据没坏）

每条都读回 `document.fullscreenElement`（tag + data-uia）与错误名，成功即 `document.exitFullscreen()`
复原。判据全走 CDP 数值与 DOM，不截图（DRM 黑帧）。

用法：
  python tools/probe_netflix_fullscreen_inject.py [--url "https://www.netflix.com/watch/<id>"]
  python tools/probe_netflix_fullscreen_inject.py --skip-os-click
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from probe_netflix_silent_resume import DEFAULT_URL, launch, wait_for_feature  # noqa: E402
from providers import get_provider, hover_visible_player  # noqa: E402
from win_fullscreen import (  # noqa: E402
    client_origin_on_screen,
    client_size,
    focus_unique_chrome_window,
    send_click,
)

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SETTLE_MS = 900
BUTTON_JS = r"""() => {
  const rect = (el) => {
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)};
  };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const button = Array.from(document.querySelectorAll('button[data-uia="control-fullscreen-enter"]'))
    .filter(visible)[0] || null;
  const shell = document.querySelector('[data-uia="watch-video"]');
  const video = Array.from(document.querySelectorAll('video'))
    .filter((v) => v.getBoundingClientRect().width > 0)[0] || null;
  const el = document.fullscreenElement;
  const videoBox = (v) => {
    const r = v.getBoundingClientRect();
    return {rect: {x: Math.round(r.x), y: Math.round(r.y),
                   w: Math.round(r.width), h: Math.round(r.height)},
            intrinsic: `${v.videoWidth}x${v.videoHeight}`,
            objectFit: getComputedStyle(v).objectFit};
  };
  return {
    button: button ? rect(button) : null,
    has_shell: !!shell, shell_rect: shell ? rect(shell) : null,
    has_video: !!video,
    video: video ? videoBox(video) : null,
    fullscreen: el ? {tag: el.tagName.toLowerCase(),
                      data_uia: el.getAttribute('data-uia'), rect: rect(el)} : null,
    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
    html_class: document.documentElement.className,
    body_class: document.body ? document.body.className : null,
    // Netflix 自己是否把“全屏”当状态（控件可见性与自动消隐都可能跟它挂）：
    // 只读属性集合，不做任何写入。
    body_flags: Array.from(document.body ? document.body.attributes : [])
      .filter((a) => /data-|class/.test(a.name))
      .map((a) => `${a.name}=${String(a.value).slice(0, 60)}`),
  };
}"""

# 元素级 requestFullscreen：只调页面自己的方法；await 出真实错误名（同步只拿到 Promise，
# 真正拒绝在微任务里），否则证据里只有 "Promise" 看不出是 NotAllowedError 还是别的。
ELEMENT_FULLSCREEN_JS = r"""async ([target]) => {
  const shell = document.querySelector('[data-uia="watch-video"]');
  const video = Array.from(document.querySelectorAll('video'))
    .filter((v) => v.getBoundingClientRect().width > 0)[0] || null;
  const table = {shell, video, root: document.documentElement};
  const el = table[target];
  const out = {target, found: !!el};
  if (!el) { out.reason = 'element_not_found'; return out; }
  out.method = typeof el.requestFullscreen === 'function' ? 'requestFullscreen'
    : (typeof el.webkitRequestFullscreen === 'function' ? 'webkitRequestFullscreen' : null);
  if (!out.method) { out.reason = 'no_request_fullscreen'; return out; }
  try {
    await el[out.method]();
    out.resolved = true;
  } catch (error) {
    out.resolved = false;
    out.error = String((error && error.name) || error);
    out.message = String((error && error.message) || '').slice(0, 200);
  }
  return out;
}"""

# 与上面同一个动作，但走裸 CDP 并在 `Runtime.evaluate` 上声明 ``userGesture: true``：
# Playwright 的 `page.evaluate` 不带这个标记，所以上面必被拒；这个标记才是“无需鼠标就能有
# 用户手势”的唯一官方途径。
CDP_FULLSCREEN_EXPRESSION = r"""(async () => {
  const shell = document.querySelector('[data-uia="watch-video"]');
  if (!shell) return {resolved: false, error: 'element_not_found'};
  try { await shell.requestFullscreen(); return {resolved: true}; }
  catch (error) {
    return {resolved: false, error: String((error && error.name) || error),
            message: String((error && error.message) || '').slice(0, 200)};
  }
})()"""

# 站点播放器对象上的全屏能力普查（只读枚举，不调用）
PLAYER_FULLSCREEN_JS = r"""() => {
  const out = {found: false, reason: null, keys: [], calls: []};
  try {
    const app = window.netflix && window.netflix.appContext;
    if (!app) { out.reason = 'no_netflix_app_context'; return out; }
    const playerApp = app.state && app.state.playerApp;
    const api = playerApp && typeof playerApp.getAPI === 'function' ? playerApp.getAPI() : null;
    if (!api) { out.reason = 'no_player_api'; return out; }
    out.apiKeys = Object.keys(api);
    const vp = api.videoPlayer;
    if (!vp) { out.reason = 'no_video_player_api'; return out; }
    const ids = typeof vp.getAllPlayerSessionIds === 'function' ? vp.getAllPlayerSessionIds() : [];
    if (!ids.length) { out.reason = 'no_player_session'; return out; }
    const player = vp.getVideoPlayerBySessionId(ids[0]);
    if (!player) { out.reason = 'no_player_for_session'; return out; }
    out.found = true;
    out.playerKeys = Object.keys(player).filter((k) => /full|screen|display|present/i.test(k));
    out.videoPlayerKeys = Object.keys(vp).filter((k) => /full|screen|display|present/i.test(k));
    for (const [owner, name] of [['player', out.playerKeys], ['videoPlayer', out.videoPlayerKeys]]) {
      for (const key of name) {
        let kind = 'unknown';
        try { kind = typeof (owner === 'player' ? player : vp)[key]; } catch (e) { kind = 'throws'; }
        out.keys.push(`${owner}.${key}:${kind}`);
      }
    }
  } catch (e) {
    out.reason = String((e && e.name) || e);
  }
  return out;
}"""


def read_state(page: Page) -> dict[str, Any]:
    """读一次状态：按钮/壳/正片/当前 fullscreenElement。"""
    return page.evaluate(BUTTON_JS)


def exit_fullscreen(page: Page) -> dict[str, Any]:
    """无条件复原（`exitFullscreen` 不需要用户手势）。"""
    try:
        page.evaluate("() => (document.fullscreenElement ? document.exitFullscreen() : null)")
        page.wait_for_timeout(600)
    except Exception as exc:  # 探针：复原失败也要继续，把现场留下
        return {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
    return {"ok": page.evaluate("() => document.fullscreenElement === null")}


def describe(state: dict[str, Any]) -> str:
    """把一次状态压成一行证据。"""
    full = state.get("fullscreen")
    video = state.get("video") or {}
    return (f"viewport={state.get('innerWidth')}x{state.get('innerHeight')} "
            f"video={json.dumps(video.get('rect'), ensure_ascii=True)} "
            f"intrinsic={video.get('intrinsic')} fit={video.get('objectFit')} "
            f"fullscreenElement={'null' if full is None else json.dumps(full, ensure_ascii=False)}")


def try_element(page: Page, target: str) -> dict[str, Any]:
    """用页面自己的元素方法进全屏，返回调用结果与两拍后的状态。"""
    before = read_state(page)
    call = page.evaluate(ELEMENT_FULLSCREEN_JS, [target])
    page.wait_for_timeout(SETTLE_MS)
    after = read_state(page)
    return {"target": target, "call": call, "before": describe(before),
            "after": describe(after), "ok": after.get("fullscreen") is not None}


def try_cdp_user_gesture(page: Page) -> dict[str, Any]:
    """裸 CDP ``Runtime.evaluate`` + ``userGesture: true`` 调 shell.requestFullscreen。

    与 ``page.evaluate`` 唯一差别就是这个标记（Playwright 不传它）。若这条能成，全屏就
    不需要任何鼠标动作。
    """
    before = read_state(page)
    session = page.context.new_cdp_session(page)
    try:
        raw = session.send("Runtime.evaluate", {
            "expression": CDP_FULLSCREEN_EXPRESSION,
            "userGesture": True, "awaitPromise": True, "returnByValue": True,
        })
    finally:
        try:
            session.detach()
        except Exception:  # 探针：detach 失败不影响证据
            pass
    call = ((raw.get("result") or {}).get("value") if isinstance(raw, dict) else None) or raw
    page.wait_for_timeout(SETTLE_MS)
    after = read_state(page)
    return {"target": "cdp_user_gesture", "call": call, "before": describe(before),
            "after": describe(after), "ok": after.get("fullscreen") is not None}


def os_click(page: Page) -> dict[str, Any]:
    """真实鼠标点击按钮（对照）：证据里只保留坐标与最终状态。"""
    state = read_state(page)
    rect = state.get("button")
    if rect is None:
        return {"ok": False, "reason": "button_not_visible"}
    target = focus_unique_chrome_window(page.title())
    if target is None:
        return {"ok": False, "reason": "window_identity"}
    dpr = float(page.evaluate("() => window.devicePixelRatio") or 1)
    metrics = page.evaluate("() => ({w: innerWidth, h: innerHeight})")
    client_w, client_h = client_size(target.hwnd)
    inset = (client_w - int(metrics["w"]), client_h - int(metrics["h"]))
    sent = send_click(target.hwnd, round((rect["x"] + rect["w"] / 2) * dpr) + inset[0],
                      round((rect["y"] + rect["h"] / 2) * dpr) + inset[1])
    page.wait_for_timeout(SETTLE_MS)
    after = read_state(page)
    return {"ok": after.get("fullscreen") is not None, "rect": rect,
            "client_origin": list(client_origin_on_screen(target.hwnd)),
            "inset": list(inset), "sent": sent, "after": describe(after)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Netflix 播放器全屏的「无鼠标」路线实测")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--wait-feature", type=int, default=90)
    parser.add_argument("--skip-os-click", action="store_true", help="跳过真实鼠标对照")
    parser.add_argument("--prime-shift", action="store_true",
                        help="元素接口被拒后先敲一下裸 Shift（实测不算用户手势，仅对照）")
    parser.add_argument("--prime-key", default="",
                        choices=["", "scrolllock", "shift"],
                        help="元素接口被拒后敲一下该键刷新用户手势再重试")
    parser.add_argument("--no-f11", action="store_true",
                        help="不进 F11（只测窗口态下的注入路线）")
    parser.add_argument("--json", default="shots/netflix-fullscreen-inject.json")
    args = parser.parse_args()

    provider = get_provider("netflix")
    report: dict[str, Any] = {"url": args.url, "browser": args.browser, "attempts": []}
    with sync_playwright() as p:
        context = launch(p, browser=args.browser, native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.on("pageerror", lambda exc: report.setdefault("pageerrors", []).append(str(exc)[:200]))
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            feature = wait_for_feature(page, provider, args.wait_feature)
            if feature is None:
                return 1
            page.wait_for_timeout(1_500)
            hover_visible_player(page, settle_ms=600)
            baseline = read_state(page)
            print(f"[BASE] {describe(baseline)} button={baseline.get('button')}")
            report["baseline"] = {"state": describe(baseline), "button": baseline.get("button"),
                                  "raw": baseline}

            if not args.no_f11:
                from win_fullscreen import send_f11

                target = focus_unique_chrome_window(page.title())
                if target is None:
                    print("[FAIL] 窗口身份不唯一，不发 F11")
                    return 2
                send_f11(target.hwnd)
                page.wait_for_timeout(SETTLE_MS + 500)
                f11 = read_state(page)
                print(f"[F11] {describe(f11)}")
                report["f11"] = {"state": describe(f11), "raw": f11}

            for target in ("shell", "root", "video"):
                attempt = try_element(page, target)
                print(f"[{attempt['target'].upper()}] call={json.dumps(attempt['call'], ensure_ascii=True)}"
                      f" -> {attempt['after']}")
                report["attempts"].append(attempt)
                if attempt["ok"]:
                    report["winner"] = attempt["target"]
                    report["exit"] = exit_fullscreen(page)
                    break

            if "winner" not in report and args.prime_key:
                # 真实按键刷新用户手势（不移动光标、不改页面状态），再调一次元素接口
                from win_fullscreen import tap_scroll_lock, tap_shift

                taps = {"scrolllock": tap_scroll_lock, "shift": tap_shift}
                target = focus_unique_chrome_window(page.title())
                primed = {"control": f"tap_{args.prime_key}", "ok": False,
                          "reason": "window_identity"}
                if target is not None and args.prime_key in taps:
                    taps[args.prime_key](target.hwnd)
                    page.wait_for_timeout(150)
                    retry = try_element(page, "shell")
                    primed.update({"ok": retry["ok"], "call": retry["call"],
                                   "after": retry["after"]})
                    if retry["ok"]:
                        report["winner"] = f"shell_after_tap_{args.prime_key}"
                        report["exit"] = exit_fullscreen(page)
                print(f"[TAP-{args.prime_key.upper()}] ok={primed['ok']} "
                      f"{json.dumps(primed.get('call'), ensure_ascii=True)}")
                report["attempts"].append(primed)

            if "winner" not in report and args.prime_shift:
                # 用裸 Shift 刷新一次用户手势（不改状态、不移光标），再调一次元素接口
                from win_fullscreen import tap_shift

                target = focus_unique_chrome_window(page.title())
                primed = {"control": "tap_shift", "ok": False, "reason": "window_identity"}
                if target is not None:
                    tap_shift(target.hwnd)
                    retry = try_element(page, "shell")
                    primed.update({"ok": retry["ok"], "call": retry["call"],
                                   "after": retry["after"]})
                    if retry["ok"]:
                        report["winner"] = "shell_after_tap_shift"
                        report["exit"] = exit_fullscreen(page)
                print(f"[TAP-SHIFT] ok={primed['ok']} "
                      f"{json.dumps(primed.get('call'), ensure_ascii=True)}")
                report["attempts"].append(primed)

            if "winner" not in report:
                cdp = try_cdp_user_gesture(page)
                print(f"[CDP-USER-GESTURE] call={json.dumps(cdp['call'], ensure_ascii=True)}"
                      f" -> {cdp['after']}")
                report["attempts"].append(cdp)
                if cdp["ok"]:
                    report["winner"] = "cdp_user_gesture"
                    report["exit"] = exit_fullscreen(page)

            census = page.evaluate(PLAYER_FULLSCREEN_JS)
            print(f"[PLAYER] found={census.get('found')} keys={census.get('keys')}"
                  f" reason={census.get('reason')}")
            report["player_api"] = census

            if "winner" not in report and not args.skip_os_click:
                cd = {"control": "page.mouse.click"}
                rect = read_state(page).get("button")
                if rect:
                    page.mouse.click(rect["x"] + rect["w"] / 2, rect["y"] + rect["h"] / 2)
                    page.wait_for_timeout(SETTLE_MS)
                    cd["after"] = describe(read_state(page))
                else:
                    cd["reason"] = "button_not_visible"
                print(f"[CDP-CLICK] {cd}")
                report["attempts"].append(cd)
                report["exit_after_cdp"] = exit_fullscreen(page)

                os_result = os_click(page)
                print(f"[OS-CLICK] ok={os_result.get('ok')} {os_result.get('after')}")
                report["attempts"].append({"control": "send_click", **os_result})
                if os_result.get("ok"):
                    after_dom = read_state(page)
                    report["dom_fullscreen"] = {"state": describe(after_dom), "raw": after_dom}
                    report["diff_dom_vs_f11"] = {
                        "viewport_same": (report.get("f11") or {}).get("raw", {}).get("innerWidth")
                        == after_dom["innerWidth"]
                        and (report.get("f11") or {}).get("raw", {}).get("innerHeight")
                        == after_dom["innerHeight"],
                        "video_same": ((report.get("f11") or {}).get("raw") or {})
                        .get("video") == after_dom["video"],
                        "html_class_same": ((report.get("f11") or {}).get("raw") or {})
                        .get("html_class") == after_dom["html_class"],
                        "body_flags_same": ((report.get("f11") or {}).get("raw") or {})
                        .get("body_flags") == after_dom["body_flags"],
                    }
                    print(f"[DIFF F11 vs DOM 全屏] {json.dumps(report['diff_dom_vs_f11'], ensure_ascii=True)}")
                    print(f"  f11.video={json.dumps((report.get('f11') or {}).get('raw', {}).get('video'), ensure_ascii=True)}")
                    print(f"  dom.video={json.dumps(after_dom['video'], ensure_ascii=True)}")
                    report["exit_after_os"] = exit_fullscreen(page)
        finally:
            context.close()

    path = Path(args.json)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n=== 结论 ===")
    print(f"无需鼠标就进全屏 : {'YES via ' + report['winner'] if 'winner' in report else 'NO'}")
    print(f"证据已写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
