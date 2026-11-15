"""实测 Netflix「播放器右下角全屏按钮」：控件普查 + 与浏览器 F11 的几何对照。

要回答的问题：会话里的全屏动作只有浏览器级 F11（``win_fullscreen``，隐藏浏览器 UI，
``document.fullscreenElement`` 仍为 null）。用户实机对比认为 Netflix 还必须点播放器自己的
全屏按钮才「真正全屏」。本探针只做两件事：

  1. **普查**：找到那个控件（``data-uia`` / ``aria-label`` / class / 文案），给出矩形与
     可见性；控件可能随底部控制栅一起被收回，所以先做一次真实指针位移；
  2. **对照**：分别在「窗口态 / F11 / 播放器按钮」三种状态下读同一组读数——
     ``innerWidth/Height``、``document.fullscreenElement``、每个 ``<video>`` 的矩形、
     窗口 client 区与显示器几何，用来判断两者差在哪（不是靠观感）。

判据全部走 CDP 数值与 DOM 计算（DRM 画面是黑帧，不做截图/像素比对）。不修改页面源码、
不注入行为脚本；点击走原生鼠标（``page.mouse``）。

用法：
  python tools/probe_netflix_fullscreen.py [--url "https://www.netflix.com/watch/<id>"]
  python tools/probe_netflix_fullscreen.py --no-f11          # 只测播放器按钮
  python tools/probe_netflix_fullscreen.py --json shots/netflix-fullscreen.json
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from media_probe import feature_video, read_player  # noqa: E402
from probe_netflix_silent_resume import (  # noqa: E402
    DEFAULT_URL,
    launch,
    wait_for_feature,
)
from providers import get_provider, hover_visible_player  # noqa: E402
from win_fullscreen import (  # noqa: E402
    chrome_windows,
    client_origin_on_screen,
    client_size,
    focus_unique_chrome_window,
    measure_browser_fullscreen,
    send_click,
    send_f11,
)
from win_fullscreen import snapshot as window_snapshot  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 控件可能随底部控制栅一起被站点收回，读之前先做一次真实位移（同 Netflix 读「下一集」）
REVEAL_SETTLE_MS = 600
# 状态切换后等渲染稳定，再读几何
SETTLE_MS = 1_200

# 几何读数：视口、DOM 全屏元素、显示器、每个 <video> 的矩形（穿透 shadow root）
MEASURE_JS = r"""() => {
  const rect = (el) => {
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)};
  };
  const videos = [];
  const seen = new Set();
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.tagName === 'VIDEO') {
        const dur = el.duration && isFinite(el.duration) ? Math.round(el.duration) : null;
        videos.push({rect: rect(el), w: el.videoWidth, h: el.videoHeight, duration: dur,
                     paused: Boolean(el.paused)});
      }
      if (el.shadowRoot && !seen.has(el.shadowRoot)) { seen.add(el.shadowRoot); walk(el.shadowRoot); }
    }
  };
  walk(document);
  const el = document.fullscreenElement;
  return {
    innerWidth: window.innerWidth, innerHeight: window.innerHeight,
    dpr: window.devicePixelRatio, hasFocus: document.hasFocus(),
    screenX: window.screenX, screenY: window.screenY,
    userActivation: navigator.userActivation
      ? {isActive: navigator.userActivation.isActive,
         hasBeenActive: navigator.userActivation.hasBeenActive} : null,
    documentFullscreen: el ? {tag: el.tagName.toLowerCase(),
                              data_uia: el.getAttribute('data-uia'),
                              cls: typeof el.className === 'string' ? el.className.slice(0, 80) : null,
                              rect: rect(el)} : null,
    screen: {w: window.screen.width, h: window.screen.height,
             availW: window.screen.availWidth, availH: window.screen.availHeight},
    videos,
  };
}"""

# 全屏控件普查：data-uia / aria-label / title / class / 文案任一命中 fullscreen 类词
CENSUS_JS = r"""() => {
  const out = [];
  const seen = new Set();
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot && !seen.has(el.shadowRoot)) { seen.add(el.shadowRoot); walk(el.shadowRoot); }
      const dataUia = el.getAttribute('data-uia') || '';
      const aria = el.getAttribute('aria-label') || '';
      const title = el.getAttribute('title') || '';
      const cls = typeof el.className === 'string' ? el.className : '';
      const text = (el.textContent || '').trim().slice(0, 40);
      const hay = [dataUia, aria, title, cls].join(' ');
      if (!/fullscreen|full_screen|pantalla|completa/i.test(hay)) continue;
      const r = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      out.push({
        tag: el.tagName.toLowerCase(), data_uia: dataUia, aria_label: aria, title,
        cls: cls.slice(0, 60), text,
        rect: {x: Math.round(r.x), y: Math.round(r.y),
               w: Math.round(r.width), h: Math.round(r.height)},
        visible: Boolean(r.width && r.height) && style.visibility !== 'hidden'
                 && style.display !== 'none',
        opacity: style.opacity,
      });
    }
  };
  walk(document);
  return out;
}"""


def measure(page: Page) -> dict[str, Any]:
    """一次完整读数：页面几何 + 窗口几何（窗口身份不唯一时只给 reason）。"""
    page_side = page.evaluate(MEASURE_JS)
    feature = feature_video(read_player(page))
    result: dict[str, Any] = {
        "page": page_side,
        "feature": None if feature is None else {
            "size": feature.get("size"), "t": feature.get("t"),
            "duration": feature.get("duration"), "paused": feature.get("paused")},
    }
    try:
        expected = page.title()
        candidates = chrome_windows(expected)
        if len(candidates) == 1:
            hwnd = candidates[0].hwnd
            result["window"] = window_snapshot(hwnd).to_dict()
            result["geometry"] = measure_browser_fullscreen(hwnd)
        else:
            result["window"] = {"known": False, "candidates": len(candidates)}
    except Exception as exc:  # 探针：读不到窗口也要把页面几何留下
        result["window"] = {"known": False, "reason": f"{exc.__class__.__name__}: {exc}"}
    return result


def focus_window(page: Page) -> bool:
    """把唯一标题匹配的浏览器窗口置前：未在前台时原生点击可能被丢弃。"""
    try:
        return focus_unique_chrome_window(page.title()) is not None
    except Exception as exc:  # 探针：置前失败也要如实记录，不静默当成功
        print(f"[WARN] 置前失败：{exc.__class__.__name__}: {exc}")
        return False


def reveal_controls(page: Page, provider: Any) -> None:
    """真实指针位移唤回被收回的控制栅（同一位置再移一次不算活动）。"""
    hover_visible_player(page)
    page.wait_for_timeout(REVEAL_SETTLE_MS)


def summarize(label: str, data: dict[str, Any]) -> None:
    p = data["page"]
    fs = p.get("documentFullscreen")
    print(f"\n[{label}]")
    print(f"  viewport      : {p['innerWidth']}x{p['innerHeight']} (dpr={p['dpr']}, "
          f"hasFocus={p['hasFocus']})")
    print(f"  screen        : {p['screen']['w']}x{p['screen']['h']} "
          f"avail={p['screen']['availW']}x{p['screen']['availH']}")
    print(f"  documentFullscreen: "
          + ("null" if not fs else f"{fs['tag']} data-uia={fs['data_uia']} "
             f"cls={fs['cls']} rect={fs['rect']}"))
    for i, v in enumerate(p["videos"]):
        print(f"  video[{i}]      : rect={v['rect']} intrinsic={v['w']}x{v['h']} "
              f"dur={v['duration']} paused={v['paused']}")
    feature = data.get("feature")
    if feature:
        print(f"  feature       : size={feature['size']} t={feature['t']} "
              f"dur={feature['duration']} paused={feature['paused']}")
    else:
        print("  feature       : None（没识别到正片）")
    win = data.get("window") or {}
    if win.get("known") is False:
        print(f"  window        : unknown ({win})")
    elif win:
        print(f"  window        : title={win.get('title')!r} rect={win.get('rect')} "
              f"client={win.get('client')} foreground={win.get('foreground')}")
        print(f"  geometry      : {data.get('geometry')}")


def find_fullscreen_button(page: Page) -> dict[str, Any] | None:
    """普查全屏控件并挑出可点的那个：可见、小尺寸按钮优先（控制栅里的图标按钮）。"""
    hits = page.evaluate(CENSUS_JS)
    print(f"\n[CENSUS] 命中 {len(hits)} 个候选：")
    for hit in hits:
        print(f"  - {hit['tag']} data-uia={hit['data_uia']!r} aria={hit['aria_label']!r} "
              f"cls={hit['cls']!r} text={hit['text']!r} rect={hit['rect']} "
              f"visible={hit['visible']} opacity={hit['opacity']}")
    candidates = [hit for hit in hits
                  if hit["visible"] and 0 < hit["rect"]["w"] <= 120
                  and 0 < hit["rect"]["h"] <= 120]
    if not candidates:
        return None
    # 最靠右下角的那个是控制栅里的全屏按钮；优先选按钮/可点语义的
    candidates.sort(key=lambda hit: hit["rect"]["y"] + hit["rect"]["x"], reverse=True)
    return candidates[0]


HIT_JS = r"""([x, y]) => {
  const out = [];
  let el = document.elementFromPoint(x, y);
  while (el && out.length < 6) {
    out.push(el.tagName.toLowerCase()
             + (el.getAttribute('data-uia') ? '[' + el.getAttribute('data-uia') + ']' : '')
             + (el.getAttribute('aria-label') ? '{' + el.getAttribute('aria-label') + '}' : ''));
    el = el.parentElement;
  }
  return out;
}"""


def click_rect(page: Page, rect: dict[str, int]) -> dict[str, Any]:
    """原生鼠标点击矩形中心；落点命中链一并带出（点不中时唯一能解释的证据）。"""
    x = rect["x"] + rect["w"] / 2
    y = rect["y"] + rect["h"] / 2
    page.mouse.move(x, y)
    page.wait_for_timeout(120)
    hit_chain = page.evaluate(HIT_JS, [x, y])
    page.mouse.click(x, y)
    return {"x": round(x), "y": round(y), "hit_chain": hit_chain}


def os_click_rect(page: Page, rect: dict[str, int], hwnd: int, dpr: float) -> dict[str, Any]:
    """真实左键点击控件中心：requestFullscreen 要用户手势，CDP 点击会被拒（实测）。"""
    x = rect["x"] + rect["w"] / 2
    y = rect["y"] + rect["h"] / 2
    hit_chain = page.evaluate(HIT_JS, [x, y])
    # 页面 viewport 在客户区里的偏移：Chromium 把标签栏+工具栏画在**客户区内部**，
    # 于是 ClientToScreen(0,0) 给的是标签栏顶部而不是页面顶部（实测差 84px = 客户区高
    # 892 - innerHeight 808）。window.screenX/screenY 也不是 viewport 原点（报的是窗口矩形）。
    client_left, client_top = client_origin_on_screen(hwnd)
    client_w, client_h = client_size(hwnd)
    metrics = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
    inset_x = client_w - metrics["w"]
    inset_y = client_h - metrics["h"]
    sent = send_click(hwnd, round(x * dpr) + inset_x, round(y * dpr) + inset_y)
    return {"x": round(x), "y": round(y), "hit_chain": hit_chain,
            "client_origin": [client_left, client_top], "inset": [inset_x, inset_y],
            **sent}


ALL_UIA_JS = r"""() => {
  const out = [];
  for (const el of document.querySelectorAll('[data-uia]')) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    out.push({data_uia: el.getAttribute('data-uia'),
              aria: el.getAttribute('aria-label'),
              rect: {x: Math.round(r.x), y: Math.round(r.y),
                     w: Math.round(r.width), h: Math.round(r.height)}});
  }
  return out;
}"""


PLAY_BUTTON_JS = r"""() => {
  const out = [];
  for (const el of document.querySelectorAll('[data-uia]')) {
    const uia = el.getAttribute('data-uia') || '';
    if (!/control-play-pause-(play|pause)$/.test(uia)) continue;
    const r = el.getBoundingClientRect();
    out.push({data_uia: uia, aria: el.getAttribute('aria-label'),
              rect: {x: Math.round(r.x), y: Math.round(r.y),
                     w: Math.round(r.width), h: Math.round(r.height)}});
  }
  return out;
}"""


def diagnose_click_mapping(page: Page, provider: Any) -> int:
    """校准「页面坐标 → 窗口客户区坐标」的偏移：用播放/暂停按钮做可观测的落点判据。

    全屏按钮点不动时无法区分「坐标映射错」与「站点不认这次点击」。播放/暂停按钮在
    同一根控制栅里、且效果可读（paused 翻转），所以拿它逐个试偏移量。
    """
    hwnd_info = focus_unique_chrome_window(page.title())
    if hwnd_info is None:
        print("[FAIL] 窗口身份不唯一，拒绝发系统点击")
        return 2
    hwnd = hwnd_info.hwnd
    client_left, client_top = client_origin_on_screen(hwnd)
    client_w, client_h = client_size(hwnd)
    metrics = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
    print(f"[MAP] client_origin=({client_left},{client_top}) client={client_w}x{client_h} "
          f"viewport={metrics['w']}x{metrics['h']}")
    for inset in (0, client_h - metrics["h"], (client_h - metrics["h"]) // 2):
        reveal_controls(page, provider)
        buttons = page.evaluate(PLAY_BUTTON_JS)
        print(f"[MAP] inset_y={inset} 控件={buttons}")
        if not buttons:
            print("[MAP] 没有播放/暂停控件可试，换下一档")
            continue
        button = buttons[0]["rect"]
        x = button["x"] + button["w"] / 2
        y = button["y"] + button["h"] / 2
        before = page.evaluate("() => document.querySelectorAll('video').length")
        hit_chain = page.evaluate(HIT_JS, [x, y])
        paused_before = page.evaluate(
            "() => { const v = document.querySelector('video'); return v ? v.paused : null; }")
        result = send_click(hwnd, round(x) + (client_w - metrics["w"]), round(y) + inset)
        page.wait_for_timeout(1_000)
        paused_after = page.evaluate(
            "() => { const v = document.querySelector('video'); return v ? v.paused : null; }")
        print(f"[MAP] click={result} hit={hit_chain[:3]} videos={before} "
              f"paused={paused_before}->{paused_after} "
              f"{'HIT' if paused_before != paused_after else 'MISS'}")
        if paused_after is not None and paused_after != paused_before:
            # 复位：同一个点再点一次
            send_click(hwnd, round(x) + (client_w - metrics["w"]), round(y) + inset)
            page.wait_for_timeout(600)
            return 0
    return 1


def enter_player_fullscreen(page: Page, provider: Any, attempts: int,
                           os_input: bool = False) -> dict[str, Any]:
    """点播放器全屏按钮并确认 ``document.fullscreenElement`` 出现（最多 ``attempts`` 轮）。

    每轮都重新置前 + 真实位移唤出控制栅 + 重新定位控件：控件是站点自己渲染/收回的，
    一次失败可能只是「读的时候控件没挂载」或「点击没有被当成用户手势」。
    """
    rounds: list[dict[str, Any]] = []
    for attempt in range(1, attempts + 1):
        focused = focus_window(page)
        reveal_controls(page, provider)
        hit = find_fullscreen_button(page)
        if hit is None:
            rounds.append({"attempt": attempt, "focused": focused, "button": None})
            print(f"[TRY {attempt}] 没有可见的全屏按钮候选")
            continue
        if os_input:
            target = focus_unique_chrome_window(page.title())
            if target is None:
                rounds.append({"attempt": attempt, "focused": False, "button": hit,
                               "reason": "window_identity"})
                print(f"[TRY {attempt}] 窗口身份不唯一，拒绝发系统点击")
                continue
            dpr = float(page.evaluate("() => window.devicePixelRatio") or 1)
            point = os_click_rect(page, hit["rect"], target.hwnd, dpr)
        else:
            point = click_rect(page, hit["rect"])
        page.wait_for_timeout(SETTLE_MS)
        state = page.evaluate(MEASURE_JS)
        entered = state["documentFullscreen"] is not None
        rounds.append({"attempt": attempt, "focused": focused, "button": hit,
                       "click": point, "entered": entered,
                       "documentFullscreen": state["documentFullscreen"]})
        print(f"[TRY {attempt}] data-uia={hit['data_uia']!r} click={point['x']},{point['y']} "
              f"entered={entered} fullscreenElement={state['documentFullscreen']} "
              f"screen={point.get('screen')} cursor={point.get('cursor')} "
              f"activation={state.get('userActivation')}")
        if entered:
            return {"ok": True, "attempts": attempt, "rounds": rounds}
    return {"ok": False, "attempts": attempts, "rounds": rounds}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--wait-feature", type=int, default=90)
    parser.add_argument("--no-f11", action="store_true", help="跳过 F11 对照，只测播放器按钮")
    parser.add_argument("--keep-f11", action="store_true",
                        help="按生产顺序：先 F11 并保持，再点播放器全屏按钮")
    parser.add_argument("--attempts", type=int, default=3, help="点击重试轮数")
    parser.add_argument("--os-click", action="store_true",
                        help="用 SendInput 真实左键点击（requestFullscreen 需要用户手势）")
    parser.add_argument("--f11-after", action="store_true",
                        help="进入播放器全屏后再发一次 F11，看两者叠加的结果")
    parser.add_argument("--census", action="store_true",
                        help="只打印控制栅里所有带 data-uia 的可见元素")
    parser.add_argument("--diagnose-click", action="store_true",
                        help="先校准页面坐标→窗口坐标的偏移（用播放/暂停控件）")
    parser.add_argument("--advance", action="store_true",
                        help="跑产线函数 providers._netflix_player_fullscreen（不用探针自己的点击）")
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    provider = get_provider("netflix")
    report: dict[str, Any] = {"url": args.url, "browser": args.browser, "steps": []}
    print(f"[INFO] provider={provider.id} url={args.url} browser={args.browser}")

    with sync_playwright() as p:
        context = launch(p, browser=args.browser, native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            logs: list[dict[str, Any]] = []
            page.on("console", lambda msg: logs.append(
                {"type": msg.type, "text": msg.text[:300]}))
            page.on("pageerror", lambda exc: logs.append(
                {"type": "pageerror", "text": str(exc)[:300]}))
            report["console"] = logs
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            feature = wait_for_feature(page, provider, args.wait_feature)
            if feature is None:
                return 1
            page.wait_for_timeout(1_500)
            reveal_controls(page, provider)

            baseline = measure(page)
            summarize("BASELINE 窗口态", baseline)
            report["steps"].append({"label": "baseline", **baseline})

            if not args.no_f11:
                expected = page.title()
                target = focus_unique_chrome_window(expected)
                if target is None:
                    print("[FAIL] 窗口身份不唯一，无法发 F11（safety：不乱按键）")
                    return 2
                before = measure(page)["page"]
                send_f11(target.hwnd)
                page.wait_for_timeout(SETTLE_MS)
                f11 = measure(page)
                f11["geometry_judged"] = measure_browser_fullscreen(target.hwnd)
                summarize("F11 全屏", f11)
                report["steps"].append({"label": "f11", **f11})
                print(f"  height_gain   : "
                      f"{f11['page']['innerHeight'] - before['innerHeight']}")
                if args.keep_f11:
                    # 生产顺序：F11 留着，再点播放器全屏按钮
                    print("[STEP] F11 保持开启，接着点播放器按钮")
                else:
                    # 退回窗口态，后面的按钮测量从同一基线开始
                    send_f11(target.hwnd)
                page.wait_for_timeout(SETTLE_MS)
                back = measure(page)
                summarize("F11 已退出", back)
                report["steps"].append({"label": "f11_off", **back})
                reveal_controls(page, provider)

            if args.census:
                reveal_controls(page, provider)
                for item in page.evaluate(ALL_UIA_JS):
                    print(f"[UIA] {item['data_uia']!r} aria={item['aria']!r} "
                          f"rect={item['rect']}")
                return 0

            if args.diagnose_click:
                code = diagnose_click_mapping(page, provider)
                print(f"[MAP] diagnose 结果 exit={code}")
                if code != 0:
                    return code

            print("\n[CLICK] 点播放器右下角全屏按钮")
            if args.advance:
                import providers

                result = providers._netflix_player_fullscreen(page, True)
                print(f"[ADVANCE] 产线函数返回：{json.dumps(result, ensure_ascii=False)}")
                report["advance"] = result
                return 0 if result.get("ok") else 4
            entered = enter_player_fullscreen(page, provider, args.attempts, args.os_click)
            report["enter"] = entered
            if not entered["ok"]:
                print("[FAIL] 多轮点击后 document.fullscreenElement 仍为空")
                print(f"[CONSOLE] 最近 {len(logs)} 条：")
                for item in logs[-10:]:
                    print(f"  - {item['type']}: {item['text']}")
                return 3
            clicked = measure(page)
            summarize("播放器按钮之后（DOM 全屏）", clicked)
            report["steps"].append({"label": "player_button", **clicked})

            if args.f11_after:
                expected = page.title()
                target = focus_unique_chrome_window(expected)
                if target is None:
                    print("[SKIP] 窗口身份不唯一，不发 F11")
                else:
                    send_f11(target.hwnd)
                    page.wait_for_timeout(SETTLE_MS)
                    combo = measure(page)
                    summarize("DOM 全屏 + F11 叠加", combo)
                    report["steps"].append({"label": "player_button_plus_f11", **combo})

            # 再点一次退出（控件此时应变成 control-fullscreen-exit），确认可逆
            again = find_fullscreen_button(page)
            if again is not None:
                print(f"\n[CLICK] 再点一次退出：data-uia={again['data_uia']!r} "
                      f"rect={again['rect']}")
                if args.os_click:
                    target = focus_unique_chrome_window(page.title())
                    dpr = float(page.evaluate("() => window.devicePixelRatio") or 1)
                    if target is not None:
                        print(f"[OS-CLICK] {os_click_rect(page, again['rect'], target.hwnd, dpr)}")
                else:
                    print(f"[FOCUS] 置前：{focus_window(page)}")
                    page.wait_for_timeout(300)
                    click_rect(page, again["rect"])
                page.wait_for_timeout(SETTLE_MS)
                exited = measure(page)
                summarize("按钮退出之后", exited)
                report["steps"].append({"label": "player_button_off", **exited})
            return 0
        finally:
            try:
                context.close()
            except Exception:
                pass
            if args.json:
                path = Path(args.json)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                encoding="utf-8")
                print(f"\n[OK] 结果写入 {path}")


if __name__ == "__main__":
    sys.exit(main())
