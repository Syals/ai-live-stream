"""实测 Disney+ 进度条拖动失败的原因：透明覆盖层拦截，还是轨道本身不吃指针事件。

背景（2026-11-21 ``D:\\look`` 的 422 ``start_from_beginning_failed``）：
生产日志里轨道候选的 ``hit`` 全是 ``covered: MAIN-APP-CONTROLS-OVERLAY``，
``agent/providers.py`` 据此跳过拖动并退回 ``player.seek``，而后者随 pbx 换代
已不存在（``player_object_not_found``）。「覆盖层挡拖」只是那次结论；本探针要
把它证伪或证实，判据全部是 CDP 数值与 DOM 命中链，不用像素（DRM 黑帧）。

三步取证：

  1. **命中链普查**：进度条容器/轨道/已播放段的 ``getComputedStyle().pointerEvents``
     + ``elementsFromPoint`` 全栈。若轨道自身 ``pointer-events: none``，
     它根本不在命中栈里——覆盖层只是「恰好最上面」，不是拦截者。
  2. **拖动 A/B 对照**（每轮先复位到 ≥30 秒，原生鼠标）：
     T1 轨道 85% 处（生产按点）· T2 已播放段右端（旋钮）· 各做播放态/暂停态，
     T3 单点点击（不移动）看作站点是否收到按点。
  3. **生产路径回放**：直接调 ``providers._disneyplus_seek_to_start``，看它
     到底有没有拖、返回什么。

判据：位置读数用 ``provider.time_of``（contentT 优先，回退 ``currentTime``），
同时打印两者——``media_probe.sample_time``（时长 >300 判据）在 Disney+ 上恒为
``None``，不能用来判断落点。

用法：
  python tools/probe_disney_overlay_cause.py "https://www.disneyplus.com/es-es/play/<uuid>" \
      [--browser chrome] [--wait 600] [--out shots/disney-overlay-cause.json]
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

from media_probe import find_scrubber_deep
from providers import (
    _disneyplus_seek_to_start,
    disneyplus_site_position,
    get_provider,
    hover_visible_player,
)
from pv_browser import BROWSER_CHOICES, launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROVIDER_ID = "disneyplus"
# 复位后必须真的读到这个位置以上，否则这一轮「本来就在开头」会伪装成拖动成功
MIN_START_POSITION_SECONDS = 30.0
# 松手后等提交：Disney+ 的 seek 实测 2-4 秒才落到位置读数上
RELEASE_POLL_SECONDS = 8.0
RELEASE_POLL_INTERVAL = 0.5

CENSUS_JS = r"""() => {
  const clsOf = (el) => {
    const raw = el.className;
    if (typeof raw === 'string') return raw;
    if (raw && typeof raw.baseVal === 'string') return raw.baseVal;
    return '';
  };
  const out = [];
  const seen = new Set();
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      const cls = clsOf(el);
      const isSlider = el.getAttribute('role') === 'slider';
      if (isSlider || /progress|scrub|seek|timeline/i.test(cls)) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) {
          const cs = getComputedStyle(el);
          const key = `${el.tagName}|${cls}|${Math.round(r.x)},${Math.round(r.y)},`
            + `${Math.round(r.width)},${Math.round(r.height)}`;
          if (!seen.has(key)) {
            seen.add(key);
            out.push({
              tag: el.tagName.toLowerCase(), cls: cls.slice(0, 140),
              role: el.getAttribute('role'),
              label: String(el.getAttribute('aria-label') || '').slice(0, 80),
              x: Math.round(r.x), y: Math.round(r.y),
              w: Math.round(r.width), h: Math.round(r.height),
              pointerEvents: cs.pointerEvents, zIndex: cs.zIndex,
              opacity: cs.opacity, visibility: cs.visibility, display: cs.display,
              inlineLeft: el.style && el.style.left ? el.style.left : null,
              inlineWidth: el.style && el.style.width ? el.style.width : null,
              transform: el.style && el.style.transform ? el.style.transform : null,
            });
          }
        }
      }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  return out.sort((a, b) => (b.w * b.h) - (a.w * a.h)).slice(0, 40);
}"""

STACK_JS = r"""([x, y]) => {
  const clsOf = (el) => {
    const raw = el.className;
    if (typeof raw === 'string') return raw;
    if (raw && typeof raw.baseVal === 'string') return raw.baseVal;
    return '';
  };
  const describe = (el) => {
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return {
      tag: el.tagName.toLowerCase(), cls: clsOf(el).slice(0, 100),
      pointerEvents: cs.pointerEvents, zIndex: cs.zIndex, opacity: cs.opacity,
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
    };
  };
  const top = document.elementFromPoint(x, y);
  return {
    top: top ? describe(top) : null,
    stack: Array.from(document.elementsFromPoint(x, y)).slice(0, 12).map(describe),
  };
}"""

REGION_TEXT_JS = r"""([x0, y0, x1, y1]) => {
  const out = [];
  const walk = (root) => {
    for (const el of root.querySelectorAll('*')) {
      const r = el.getBoundingClientRect();
      if (r.width > 0 && r.height > 0 && r.bottom >= y0 && r.top <= y1
          && r.left >= x0 && r.right <= x1) {
        const direct = Array.from(el.childNodes)
          .filter((n) => n.nodeType === 3)
          .map((n) => n.textContent.trim())
          .join(' ').trim();
        if (direct) out.push(direct.slice(0, 40));
      }
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  return out.slice(0, 60);
}"""

ELEMENT_TIMING_JS = r"""() => {
  const vids = [];
  const walk = (root) => {
    for (const v of root.querySelectorAll('video')) vids.push(v);
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
  };
  walk(document);
  const sized = vids.filter((v) => v.clientWidth > 0 && v.clientHeight > 0);
  const pool = sized.length ? sized : vids;
  const v = pool.sort((a, b) =>
    (b.clientWidth * b.clientHeight) - (a.clientWidth * a.clientHeight))[0];
  if (!v) return {found: false};
  const range = (ranges) => Array.from({length: ranges.length}, (_, i) => [
    Math.round(ranges.start(i) * 100) / 100, Math.round(ranges.end(i) * 100) / 100]);
  return {
    found: true, size: `${v.clientWidth}x${v.clientHeight}`,
    currentTime: Math.round(v.currentTime * 100) / 100,
    duration: v.duration && isFinite(v.duration) ? Math.round(v.duration * 100) / 100 : null,
    paused: v.paused, readyState: v.readyState, muted: v.muted,
    seekable: range(v.seekable), buffered: range(v.buffered),
  };
}"""

RESET_POSITION_JS = r"""([seconds]) => {
  const vids = [];
  const walk = (root) => {
    for (const v of root.querySelectorAll('video')) vids.push(v);
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
  };
  walk(document);
  const sized = vids.filter((v) => v.clientWidth > 0 && v.clientHeight > 0);
  const pool = sized.length ? sized : vids;
  const target = pool.sort((a, b) =>
    (b.clientWidth * b.clientHeight) - (a.clientWidth * a.clientHeight))[0];
  if (!target) return {ok: false, reason: 'no_video'};
  const before = target.currentTime;
  target.currentTime = seconds;
  return {ok: true, before: Math.round(before * 100) / 100,
          after: Math.round(target.currentTime * 100) / 100,
          size: `${target.clientWidth}x${target.clientHeight}`,
          ready: target.readyState, muted: target.muted};
}"""


def identity(state: dict[str, Any] | None) -> dict[str, Any]:
    """每拍打印的判别属性：先确认观测对象是正片，再谈位置。"""
    feature = (state or {}).get("_feature") or {}
    return {"size": feature.get("size"), "t": feature.get("t"),
            "contentT": feature.get("contentT"), "paused": feature.get("paused"),
            "ready": feature.get("ready"), "duration": feature.get("duration"),
            "src": (str(feature.get("src"))[-20:] if feature.get("src") else None)}


def sample(page: Page, provider: Any) -> dict[str, Any]:
    state = provider.read_state(page)
    position = provider.time_of(state) if state else None
    return {"identity": identity(state), "position": position}


def wait_for_player(page: Page, provider: Any, wait_seconds: int) -> dict[str, Any] | None:
    """等播放器就绪；``/play/<uuid>`` 断点续播，起播需要若干次 ``play()`` 推力。

    实测（2026-11-22 本机）：``/play/<uuid>`` 的 ``<video>`` 约 8 秒才挂载，
    之后 ``readyState`` 可以停在 0 长达 30-40 秒；工作进程自己的启动阶段也是
    靠多拍 ``startup_probe`` + ``startup_resume`` 熬过这段时间的。
    """
    deadline = time.monotonic() + wait_seconds
    last: dict[str, Any] = {}
    nudges = 0
    while time.monotonic() < deadline:
        state = provider.read_state(page)
        feature = (state or {}).get("_feature") or {}
        if feature.get("size") and feature.get("size") != "0x0" and feature.get("t") is not None:
            paused = feature.get("paused")
            ready = feature.get("ready") or 0
            if ready >= 2 and paused is False:
                print(f"[INFO] player ready: {json.dumps(identity(state), ensure_ascii=False)}",
                      flush=True)
                return state
            if paused is True and nudges < 12:
                nudges += 1
                control = provider.set_playing_quiet(page, True)
                print(f"[INFO] nudge play #{nudges}: {json.dumps(control, ensure_ascii=False)[:180]}",
                      flush=True)
        last = identity(state)
        page.wait_for_timeout(2_000)
    print(f"[WARN] player not readable within {wait_seconds}s: "
          f"{json.dumps(last, ensure_ascii=False)}", flush=True)
    return None


def bootstrap(page: Page, provider: Any, target: str) -> dict[str, Any]:
    """先进站首页让 SPA 启动，再导航到播放页。

    实测直接 ``goto`` 播放页会落到 ``/welcome/unavailable``（全新 context 没有
    站内会话/引导痕迹）；先开首页再进播放页则正常出播放器。
    """
    page.goto(provider.home_url, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_timeout(8_000)
    home = page.url
    page.goto(target, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_timeout(2_000)
    return {"home": home, "landing": page.url,
            "unavailable": "/welcome/unavailable" in page.url}


def quiet_control(page: Page, provider: Any, want_playing: bool) -> dict[str, Any]:
    """静默切播放/暂停（元素接口），与产线同一装配（``provider.set_playing_quiet``）。"""
    result = provider.set_playing_quiet(page, want_playing)
    if not result.get("ok"):
        # 退回一次真实 Space（先读后按，禁止盲 toggle）：只在要暂停时用，
        # 因为暂停态拖动是本探针要测的变量，不能因「静默被压回」而跳过这一组。
        before = sample(page, provider)
        if before["identity"].get("paused") is not want_playing:
            hover_visible_player(page, settle_ms=0)
            page.keyboard.press("Space")
            page.wait_for_timeout(1_200)
            result = {"ok": True, "mechanism": "native_key", "fallback_from": result}
    return result


def reset_position(page: Page, provider: Any) -> dict[str, Any]:
    """把位置推到可测区间之上（元素前进赋值，探针复位用，不是产线机制）。

    必须证明赋值**真的应用了**：旧写法只要求读数 ≥30 秒，而当前位置本来就 ≥30 时
    会把「还没提交的复位」当成已完成，后续拖动结果就会被迟到的复位污染。
    """
    state = provider.read_state(page)
    # 不按元素 duration 判「是不是正片」：它是 MSE 分段（25-68 秒），不是整集。
    before = provider.time_of(state)
    if before is None:
        return {"ok": False, "reason": "position_unreadable"}
    target = before + 120.0
    call = page.evaluate(RESET_POSITION_JS, [target])
    deadline = time.monotonic() + 40.0
    position = None
    applied = False
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        position = provider.time_of(provider.read_state(page))
        if position is not None and position >= max(MIN_START_POSITION_SECONDS, before + 20):
            applied = True
            break
    # 复位提交是异步的：再等一拍确认没有「迟到的跳跃」把后面测的起点改掉
    page.wait_for_timeout(1_500)
    settled = provider.time_of(provider.read_state(page))
    resumed = quiet_control(page, provider, True) if applied else None
    return {"ok": applied, "target": target, "call": call, "before": before,
            "position": position, "settled": settled, "resume": resumed}


def element_timing(page: Page) -> dict[str, Any]:
    """正片元素的原始时间轴：currentTime / duration / seekable / buffered。

    ``seekable.start(0)`` 是「回到底部只能到那儿」的直接来源：站点把拖到最左的意图
    clamp 到 seekable 下界，不一定会落到 0。
    """
    return page.evaluate(ELEMENT_TIMING_JS)


def site_state(page: Page, provider: Any, bar: dict[str, Any]) -> dict[str, Any]:
    """一次现场快照：位置读数 + 站点自己的 ARIA 滑块/时间文案 + 已播放宽度。"""
    state = provider.read_state(page)
    census = page.evaluate(CENSUS_JS)
    played = [item for item in census if "progress-bar__progress" in item["cls"]]
    site = disneyplus_site_position(page, attempts=1, reveal=False)
    return {"position": provider.time_of(state), "identity": identity(state),
            "site_seconds": site.get("seconds") if site.get("mounted") else None,
            "site_found": bool(site.get("found")), "site_mounted": bool(site.get("mounted")),
            "texts": text_band(page, bar),
            "played": [{"x": item["x"], "w": item["w"],
                        "inlineWidth": item["inlineWidth"],
                        "pointerEvents": item["pointerEvents"], "zIndex": item["zIndex"]}
                       for item in played],
            "timing": element_timing(page)}


def reveal(page: Page) -> None:
    """真实位移唤出控件；已经停在中心时先偏开，否则站点不认为有活动。"""
    hover_visible_player(page, settle_ms=300)
    box = page.evaluate(
        "() => ({w: window.innerWidth, h: window.innerHeight})")
    page.mouse.move(box["w"] / 2 + 60, box["h"] / 2 + 40)
    page.wait_for_timeout(300)


def read_bar(page: Page, provider: Any) -> dict[str, Any]:
    state = provider.read_state(page)
    return find_scrubber_deep(page, state)


def progress_geometry(census: list[dict[str, Any]], bar: dict[str, Any]) -> dict[str, Any]:
    """从普查里找「已播放段」（进度宽度 > 0 的那条）与可能的旋钮。"""
    played = [item for item in census
              if "progress-bar__progress" in item["cls"] and item["w"] >= 3]
    played.sort(key=lambda item: (item["y"], item["h"]))
    knob = played[0] if played else None
    return {"bar": {"x": bar["x"], "y": bar["y"], "w": bar["w"], "h": bar["h"],
                    "hit": bar.get("hit")},
            "played": played[:4],
            "knob": knob,
            "played_right_x": (knob["x"] + knob["w"] - 3) if knob else None}


def text_band(page: Page, bar: dict[str, Any]) -> list[str]:
    return page.evaluate(REGION_TEXT_JS,
                         [bar["x"] - 120, bar["y"] - 90, bar["x"] + bar["w"] + 120,
                          bar["y"] + 40])


def drag_trial(page: Page, provider: Any, *, name: str, press_x: float,
               paused: bool, steps: int = 20, overshoot: int = 40) -> dict[str, Any]:
    """一轮对照：复位 → 定位 → （可选暂停）→ 原生拖动 → 轮询落点。"""
    reset = reset_position(page, provider)
    if not reset["ok"]:
        return {"name": name, "skipped": "reset_failed", "reset": reset}
    reveal(page)
    bar_state = read_bar(page, provider)
    bar = bar_state["bar"]
    if bar is None:
        return {"name": name, "skipped": "scrubber_not_found",
                "candidates": bar_state.get("candidates", []), "reset": reset}
    census = page.evaluate(CENSUS_JS)
    geometry = progress_geometry(census, bar)
    y = bar["y"] + bar["h"] / 2
    x0 = round(press_x(bar, geometry))
    stack = page.evaluate(STACK_JS, [x0, round(y)])
    control = quiet_control(page, provider, not paused)
    before = sample(page, provider)
    texts_before = text_band(page, bar)
    page.mouse.move(x0, y)
    page.wait_for_timeout(250)
    page.mouse.down()
    page.wait_for_timeout(250)
    after_down = {"texts": text_band(page, bar),
                  "census": page.evaluate(CENSUS_JS)}
    samples: list[dict[str, Any]] = []
    x1 = max(bar["x"] - overshoot, 2.0)
    checkpoints = {max(1, round(steps * fraction)) for fraction in (0.25, 0.5, 0.75, 1.0)}
    for index in range(1, steps + 1):
        page.mouse.move(x0 + (x1 - x0) * index / steps, y)
        page.wait_for_timeout(20)
        if index in checkpoints:
            samples.append({"x": round(x0 + (x1 - x0) * index / steps),
                            "position": provider.time_of(provider.read_state(page))})
    page.wait_for_timeout(300)
    hold = sample(page, provider)
    page.mouse.up()
    # 站点自己的读数才是权威：元素 currentTime 会随 MSE 源重挂归零，不能跨源比位置
    page.wait_for_timeout(700)
    reveal(page)
    site_soon = site_state(page, provider, bar)
    page.wait_for_timeout(2_500)
    site_later = site_state(page, provider, bar)
    polled: list[float | None] = []
    deadline = time.monotonic() + RELEASE_POLL_SECONDS
    while time.monotonic() < deadline:
        page.wait_for_timeout(int(RELEASE_POLL_INTERVAL * 1000))
        polled.append(provider.time_of(provider.read_state(page)))
    after = sample(page, provider)
    lowest = min([value for value in polled if value is not None], default=None)
    return {"name": name, "reset": reset, "control": control,
            "bar": bar, "geometry": geometry, "census": census,
            "press": {"x": x0, "y": round(y)}, "release_x": round(x1),
            "stack_at_press": stack, "texts_before": texts_before,
            "after_down": after_down, "hold_samples": samples, "hold": hold,
            "site_soon": site_soon, "site_later": site_later,
            "polled": polled, "after": after, "lowest_polled": lowest,
            # 落点判据用站点 ARIA 秒（元素 currentTime 与画面脱节，只作参考）
            "site_seconds_after": (site_soon or {}).get("site_seconds"),
            "landed": bool((site_soon or {}).get("site_seconds") is not None
                           and (site_soon or {}).get("site_seconds") <= 2.0),
            "moved_before": before["position"]}


def control_wait(page: Page, provider: Any, *, name: str, seconds: float = 8.0
                ) -> dict[str, Any]:
    """无输入对照：复位后只等，位置必须继续递增（用来排除「自己会跳」的假归因）。"""
    reset = reset_position(page, provider)
    if not reset["ok"]:
        return {"name": name, "skipped": "reset_failed", "reset": reset}
    reveal(page)
    bar_state = read_bar(page, provider)
    bar = bar_state["bar"]
    series: list[float | None] = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        page.wait_for_timeout(int(RELEASE_POLL_INTERVAL * 1000))
        series.append(provider.time_of(provider.read_state(page)))
    return {"name": name, "reset": reset, "bar": bar, "series": series,
            "site_after": site_state(page, provider, bar) if bar else None}


def click_trial(page: Page, provider: Any, *, name: str, press_x: float) -> dict[str, Any]:
    """单点按压（不移动）：看站点是否把这次按压当输入（位置/播放态是否变化）。"""
    reset = reset_position(page, provider)
    if not reset["ok"]:
        return {"name": name, "skipped": "reset_failed", "reset": reset}
    reveal(page)
    bar_state = read_bar(page, provider)
    bar = bar_state["bar"]
    if bar is None:
        return {"name": name, "skipped": "scrubber_not_found", "reset": reset}
    geometry = progress_geometry(page.evaluate(CENSUS_JS), bar)
    y = bar["y"] + bar["h"] / 2
    x0 = round(press_x(bar, geometry))
    before = sample(page, provider)
    page.mouse.move(x0, y)
    page.wait_for_timeout(250)
    page.mouse.down()
    page.wait_for_timeout(150)
    texts_after_down = text_band(page, bar)
    page.mouse.up()
    page.wait_for_timeout(700)
    reveal(page)
    site_soon = site_state(page, provider, bar)
    page.wait_for_timeout(2_500)
    site_later = site_state(page, provider, bar)
    polled: list[float | None] = []
    deadline = time.monotonic() + RELEASE_POLL_SECONDS
    while time.monotonic() < deadline:
        page.wait_for_timeout(int(RELEASE_POLL_INTERVAL * 1000))
        polled.append(provider.time_of(provider.read_state(page)))
    after = sample(page, provider)
    return {"name": name, "reset": reset, "bar": bar, "geometry": geometry,
            "press": {"x": x0, "y": round(y)},
            "stack_at_press": page.evaluate(STACK_JS, [x0, round(y)]),
            "texts_after_down": texts_after_down,
            "before": before, "site_soon": site_soon, "site_later": site_later,
            "polled": polled, "after": after}


def production_trial(page: Page, provider: Any) -> dict[str, Any]:
    """生产路径回放：它到底有没有拖、返回什么。"""
    reset = reset_position(page, provider)
    if not reset["ok"]:
        return {"name": "production", "skipped": "reset_failed", "reset": reset}
    before = sample(page, provider)
    started = time.monotonic()
    result = _disneyplus_seek_to_start(page, provider.read_state(page))
    duration = time.monotonic() - started
    after = sample(page, provider)
    return {"name": "production", "reset": reset, "before": before,
            "result": result, "result_keys": sorted(result.keys()),
            "dragged": "drag" in result, "duration_seconds": round(duration, 2),
            "after": after}


def main() -> int:
    parser = argparse.ArgumentParser(description="Disney+ 拖动失败归因实测")
    parser.add_argument("url", nargs="?", default=None)
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="chrome")
    parser.add_argument("--wait", type=int, default=600)
    parser.add_argument("--out", default="shots/disney-overlay-cause.json")
    args = parser.parse_args()

    provider = get_provider(PROVIDER_ID)
    entry = args.url or provider.home_url
    evidence: dict[str, Any] = {"url": entry, "trials": {}}

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.on("close", lambda _p: print("[EVENT] page closed", flush=True))
            page.on("crash", lambda _p: print("[EVENT] page crashed", flush=True))
            landing = bootstrap(page, provider, entry)
            evidence["landing"] = landing
            print(f"[INFO] landing {json.dumps(landing, ensure_ascii=False)}", flush=True)
            if landing["unavailable"]:
                print("[FAIL] 播放页落到 /welcome/unavailable", flush=True)
                return 1
            if wait_for_player(page, provider, args.wait) is None:
                print("[FAIL] 播放器一直读不到（可能未登录/未选中正片）", flush=True)
                return 1
            if quiet_control(page, provider, True).get("ok") is False:
                print("[WARN] 起播恢复未成功，后续按读数继续", flush=True)
            reveal(page)

            baseline = {"position": sample(page, provider),
                        "census": page.evaluate(CENSUS_JS),
                        "timing": element_timing(page),
                        "readout": {"disneyplus_position": _safe_position(page)}
                        }
            evidence["baseline"] = baseline
            print(f"[CENSUS] {json.dumps(baseline['census'][:6], ensure_ascii=False)}", flush=True)

            def bar_fraction(fraction: float):
                return lambda bar, _geometry: bar["x"] + bar["w"] * fraction

            def played_edge(bar, geometry):
                if geometry.get("played_right_x") is not None:
                    return geometry["played_right_x"]
                return bar["x"] + bar["w"] * 0.5

            plan = [
                ("T1_bar85_playing", bar_fraction(0.85), False),
                ("T2_bar85_paused", bar_fraction(0.85), True),
                ("T3_played_edge_playing", played_edge, False),
                ("T4_played_edge_paused", played_edge, True),
            ]
            for name, press, paused in plan:
                print(f"[RUN] {name}", flush=True)
                trial = drag_trial(page, provider, name=name, press_x=press, paused=paused)
                evidence["trials"][name] = trial
                site = trial.get("site_soon") or {}
                later = trial.get("site_later") or {}
                print(f"[{name}] moved {trial.get('moved_before')} -> lowest="
                      f"{trial.get('lowest_polled')} hold={trial.get('hold', {}).get('identity')} "
                      f"press={trial.get('press')} "
                      f"after_texts={site.get('texts')} -> {later.get('texts')} "
                      f"played_w={[p.get('inlineWidth') for p in site.get('played') or []]} "
                      f"seekable={(site.get('timing') or {}).get('seekable')} "
                      f"stack_top={(trial.get('stack_at_press') or {}).get('top', {}).get('tag')}",
                      flush=True)

            print("[RUN] T0_control_wait", flush=True)
            control_wait_result = control_wait(page, provider, name="T0_control_wait")
            evidence["trials"]["T0_control_wait"] = control_wait_result
            print(f"[T0] series={control_wait_result.get('series')} "
                  f"reset={json.dumps(control_wait_result.get('reset'), ensure_ascii=False)[:220]}",
                  flush=True)

            print("[RUN] T5_played_edge_click", flush=True)
            click = click_trial(page, provider, name="T5_played_edge_click", press_x=played_edge)
            evidence["trials"]["T5_played_edge_click"] = click
            print(f"[T5] before={click.get('before', {}).get('position')} "
                  f"tooltip={click.get('texts_after_down')} "
                  f"soon={(click.get('site_soon') or {}).get('texts')} "
                  f"later={(click.get('site_later') or {}).get('texts')} "
                  f"played_w={[p.get('inlineWidth') for p in (click.get('site_soon') or {}).get('played') or []]} "
                  f"polled={click.get('polled')[:4]}",
                  flush=True)

            print("[RUN] T6_click_half", flush=True)
            half = click_trial(page, provider, name="T6_click_half", press_x=bar_fraction(0.5))
            evidence["trials"]["T6_click_half"] = half
            print(f"[T6] before={half.get('before', {}).get('position')} "
                  f"tooltip={half.get('texts_after_down')} "
                  f"soon={(half.get('site_soon') or {}).get('texts')} "
                  f"later={(half.get('site_later') or {}).get('texts')} "
                  f"played_w={[p.get('inlineWidth') for p in (half.get('site_soon') or {}).get('played') or []]} "
                  f"polled={half.get('polled')[:4]}",
                  flush=True)

            print("[RUN] T7_click_left", flush=True)
            left_edge = click_trial(
                page, provider, name="T7_click_left",
                press_x=lambda bar, _geometry: bar["x"] + 1)
            evidence["trials"]["T7_click_left"] = left_edge
            print(f"[T7] before={left_edge.get('before', {}).get('position')} "
                  f"tooltip={left_edge.get('texts_after_down')} "
                  f"soon={(left_edge.get('site_soon') or {}).get('texts')} "
                  f"later={(left_edge.get('site_later') or {}).get('texts')} "
                  f"played_w={[p.get('inlineWidth') for p in (left_edge.get('site_soon') or {}).get('played') or []]} "
                  f"polled={left_edge.get('polled')[:4]}",
                  flush=True)

            print("[RUN] PRODUCTION", flush=True)
            production = production_trial(page, provider)
            evidence["trials"]["production"] = production
            print(f"[PRODUCTION] dragged={production.get('dragged')} "
                  f"result={json.dumps(production.get('result'), ensure_ascii=False, default=str)[:600]}",
                  flush=True)

            summary = {
                "bar_pointer_events": [item["pointerEvents"] for item in baseline["census"]
                                       if "time-bar" in item["cls"] or "container" in item["cls"]],
                "played_pointer_events": [item["pointerEvents"] for item in baseline["census"]
                                          if "progress-bar__progress" in item["cls"]],
                "stack_top_at_bar85": evidence["trials"].get("T1_bar85_playing", {})
                .get("stack_at_press", {}).get("top"),
                "stack_top_at_played_edge": evidence["trials"].get("T3_played_edge_playing", {})
                .get("stack_at_press", {}).get("top"),
                "drag_moved_position": {name: (trial.get("moved_before"), trial.get("lowest_polled"))
                                        for name, trial in evidence["trials"].items()
                                        if name.startswith("T") and isinstance(trial, dict)
                                        and "lowest_polled" in trial},
                "site_after_seek": {name: ({"soon": (trial.get("site_soon") or {}).get("texts"),
                                            "later": (trial.get("site_later") or {}).get("texts"),
                                            "played_w": [p.get("inlineWidth")
                                                         for p in (trial.get("site_soon") or {})
                                                         .get("played") or []]})
                                    for name, trial in evidence["trials"].items()
                                    if isinstance(trial, dict) and "site_soon" in trial},
                "seekable": (evidence["baseline"].get("timing") or {}).get("seekable"),
                "landed": {name: trial.get("landed")
                           for name, trial in evidence["trials"].items()
                           if isinstance(trial, dict)},
            }
            evidence["summary"] = summary
            print(f"[SUMMARY] {json.dumps(summary, ensure_ascii=False, default=str)}", flush=True)
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, default=str),
                           encoding="utf-8")
            print(f"[EVIDENCE] {out}", flush=True)
            return 0
        finally:
            ctx.close()


def _safe_position(page: Page) -> Any:
    """生产读数函数本身的可用性证据（它在 Disney+ 上可能是 None）。"""
    try:
        from providers import disneyplus_position

        return disneyplus_position(page)
    except Exception as exc:  # 探针不隐藏失败原因
        return f"{exc.__class__.__name__}: {exc}"


if __name__ == "__main__":
    sys.exit(main())
