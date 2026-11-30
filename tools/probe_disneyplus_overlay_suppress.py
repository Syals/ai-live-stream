"""诊断/取证：Disney+ 控件浮层「抑制方案」矩阵（同一页面内逐个试，可逆）。

前置普查（``tools/probe_disneyplus_overlay_inventory.py``）已经确定两件事：

  1. **必须写进对应的 shadow root**：播放页有 20+ 个 shadow root，
     ``document.head`` 的 ``<style>`` 与 ``document.querySelectorAll`` 都不穿透；
  2. **两种机制各有边界**（本工具就是为了量清楚）：
     - ``opacity: 0`` 能穿透 shadow 边界合成整棵子树（背景、图标一起消失），
       但 ``getComputedStyle`` 会读到 ``opacity:0``，而 ``disneyplus_vod.TITLE_BUG_JS``
       的 ``blocker()`` 把「祖先链 opacity:0」判成「不可用」——标题栏一旦被透明，
       季集坐标（``next_episode_ready`` 的 T/E）就静默丢失；
     - 「涂白」（``color``/``fill``/``background`` 置透明）保留 computed opacity，
       坐标读取不受影响；但 CSS 的 ``*`` **不穿透 shadow 边界**，所以只覆盖注入所用
       root 内的元素，嵌套 shadow root 里的背景/图标仍会显示。

期望组合（第 7 组）：底部控件条用 ``opacity: 0``（跨 root 生效，含进度条与全部按钮），
标题栏用涂白（保住 ``title-bug.subtitle`` 的可读性）。

每组都在同一页面上「唤出控件 → 基线 → 注入 → 测量 → 撤除 → 复验」，全部可逆。测量：

  - 进度条：几何、自身 opacity、祖先链是否被 ``opacity:0`` 阻断、涂白后的 color/background 透明度；
  - 命中测试：注入前后 ``elementFromPoint`` 结果必须**相同**（Disney+ 的
    ``main-app-controls-overlay`` 本来就盖在进度条上，所以要求「命中自身」是错判据）；
  - ``title-bug.subtitle`` 的可读性（``blocker`` 必须为 None）；
  - **真跑产线 ``vod_reader``**（``disneyplus_vod.read_vod``）：抑制期间仍要给出季集；
  - 字幕 opacity/blocker、站点 ARIA 位置读数（``aria-valuenow``）。

用法：
  python tools/probe_disneyplus_overlay_suppress.py            # 等人工选剧后跑全矩阵
  python tools/probe_disneyplus_overlay_suppress.py --only 7   # 只跑指定序号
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

from probe_disneyplus_overlay_inventory import (  # noqa: E402
    ROOTS_JS,
    STYLE_ID,
    reveal_controls,
)
from providers import get_provider  # noqa: E402
from pv_browser import launch  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://www.disneyplus.com/home"

FOOTER = ".controls-footer"
CONTAINER = ".controls-container"
TITLE = '[data-qa="title-bug.container"]'
PIP = '[data-qa="toggle-mini-player.button-container"]'

PAINT_DECL = (
    "color: transparent !important;"
    " -webkit-text-fill-color: transparent !important;"
    " text-shadow: none !important;"
    " background: transparent !important;"
    " background-image: none !important;"
    " border-color: transparent !important;"
    " box-shadow: none !important;"
    " filter: none !important;"
    " fill: transparent !important;"
    " stroke: transparent !important;"
)

# 通用项：任何组合都必须成立
COMMON = ["matched", "bar_geometry", "hit_same", "title_readable", "vod_coords",
          "caption_ok", "aria_ok", "restored"]

MATRIX: list[dict[str, Any]] = [
    {"label": "1 底部控件条 opacity",
     "parts": [(FOOTER, "opacity")],
     "expect": COMMON + ["bar_hidden_opacity"]},
    {"label": "2 底部控件条 涂白（预期挡不住进度条）",
     "parts": [(FOOTER, "paint")],
     "expect": COMMON},
    {"label": "3 整层 controls-container opacity",
     "parts": [(CONTAINER, "opacity")],
     "expect": COMMON + ["bar_hidden_opacity"]},
    {"label": "4 标题栏 涂白",
     "parts": [(TITLE, "paint")],
     "expect": ["matched", "hit_same", "title_readable", "vod_coords",
                "title_hidden_paint", "restored"]},
    {"label": "5 标题栏 opacity（对照组，预期丢坐标）",
     "parts": [(TITLE, "opacity")],
     "expect": ["matched", "hit_same", "title_hidden_opacity", "restored"]},
    {"label": "6 画中画按钮 opacity",
     "parts": [(PIP, "opacity")],
     "expect": COMMON},
    {"label": "7 组合：控件条 opacity + 标题栏 涂白",
     "parts": [(FOOTER, "opacity"), (TITLE, "paint")],
     "expect": COMMON + ["bar_hidden_opacity", "title_hidden_paint"]},
]


def build_css(parts: list[tuple[str, str]]) -> str:
    """(选择器, 机制) 列表 → 一段 CSS；涂白带 ``*`` 与伪元素覆盖 root 内子节点。"""
    chunks: list[str] = []
    for selector, mode in parts:
        if mode == "opacity":
            chunks.append(f"{selector} {{ opacity: 0 !important; }}")
        else:
            chunks.append(
                f"{selector}, {selector} *, {selector} *::before, {selector} *::after"
                f" {{ {PAINT_DECL} }}")
    return "\n".join(chunks)


FAST_STATE_JS = r"""() => {""" + ROOTS_JS + r"""
  // 主 frame 内、穿 shadow root 的快速读数：不跨 frame、不爬 fiber。
  // 为什么不用 provider.read_state：它会对每个子 frame 调 evaluate 并爬 React fiber，
  // 实测在「刚换集、渲染线程忙」时可以把整个探测挂住好几分钟（无 evaluate 超时）。
  const roots = gatherRoots();
  const videos = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('video')) {
      const r = el.getBoundingClientRect();
      videos.push({size: Math.round(r.width) + 'x' + Math.round(r.height),
                   ready: el.readyState, paused: el.paused,
                   t: Math.round(el.currentTime * 100) / 100,
                   duration: Number.isFinite(el.duration)
                     ? Math.round(el.duration * 100) / 100 : null});
    }
  }
  let bar = null;
  for (const root of roots) {
    const el = root.querySelector('[data-qa="progress-bar.seekableRange"], .progress-bar__seekable-range');
    if (!el) continue;
    const r = el.getBoundingClientRect();
    bar = {rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
           mounted: r.width > 0 && r.height > 0,
           now: el.getAttribute('aria-valuenow'),
           max: el.getAttribute('aria-valuemax'),
           text: el.getAttribute('aria-valuetext')};
    break;
  }
  return {url: location.href, title: document.title,
          visibility: document.visibilityState, roots: roots.length,
          videos: videos, bar: bar};
}"""


INJECT_JS = r"""([cssText, id]) => {""" + ROOTS_JS + r"""
  const roots = gatherRoots();
  const probes = cssText.split('\n')
    .map((line) => line.split('{')[0].split(',').map((item) => item.trim())
      .filter((item) => item && item.indexOf('*') < 0))
    .reduce((all, list) => all.concat(list), []);
  const targets = [];
  roots.forEach((root, index) => {
    let matched = 0;
    for (const probe of probes) {
      try { matched += root.querySelectorAll(probe).length; } catch (error) { /* 非法选择器 */ }
    }
    if (!matched) return;
    const holder = (root === document) ? (document.head || document.documentElement) : root;
    let node = holder.querySelector('style#' + id + '-' + index);
    if (!node) {
      node = document.createElement('style');
      node.id = id + '-' + index;
      holder.appendChild(node);
    }
    node.textContent = cssText;
    targets.push({root: index, inShadow: index > 0, matched: matched});
  });
  return {targets: targets, roots: roots.length};
}"""

REMOVE_JS = r"""([id]) => {
  const removed = [];
  const kill = (holder) => {
    if (!holder) return;
    for (const node of [...holder.querySelectorAll('style')]) {
      if (node.id && node.id.indexOf(id + '-') === 0) { node.remove(); removed.push(node.id); }
    }
  };
  kill(document);
  const roots = [document];
  for (let index = 0; index < roots.length; index += 1) {
    for (const el of roots[index].querySelectorAll('*')) {
      if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
    }
  }
  for (const root of roots.slice(1)) kill(root);
  return removed;
}"""

SNAPSHOT_JS = r"""() => {""" + ROOTS_JS + r"""
  const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  const style = (el) => { try { return getComputedStyle(el); } catch (error) { return null; } };
  const roots = gatherRoots();
  const find = (selector) => {
    for (const root of roots) {
      const el = root.querySelector(selector);
      if (el) return el;
    }
    return null;
  };
  const blockChain = (node) => {
    let el = node;
    for (let step = 0; el && step < 14; step += 1) {
      const cs = style(el);
      if (cs) {
        if (cs.display === 'none') return 'display:none';
        if (cs.visibility === 'hidden') return 'visibility:hidden';
        if (Number(cs.opacity) === 0) return 'opacity:0';
      }
      el = el.parentElement || (el.parentNode && el.parentNode.host) || null;
    }
    return null;
  };
  const alphaOf = (value) => {
    const text = String(value == null ? '' : value).trim();
    if (!text) return null;
    if (text === 'transparent') return 0;
    if (text.indexOf('rgba(') === 0) {
      const part = Number(text.slice(text.lastIndexOf(',') + 1, text.lastIndexOf(')')).trim());
      return Number.isFinite(part) ? part : null;
    }
    return text.indexOf('rgb(') === 0 ? 1 : null;
  };
  const paintOf = (el) => {
    if (!el) return null;
    const cs = style(el) || {};
    return {colorAlpha: alphaOf(cs.color),
            backgroundAlpha: alphaOf(cs.backgroundColor),
            opacity: cs.opacity, color: cs.color, background: cs.backgroundColor};
  };
  const describe = (selector) => {
    const el = find(selector);
    if (!el) return {found: false};
    const r = el.getBoundingClientRect();
    const cs = style(el) || {};
    const x = Math.round(r.x + r.width / 2), y = Math.round(r.y + r.height / 2);
    const top = document.elementFromPoint(x, y);
    return {found: true,
            rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
            opacity: cs.opacity,
            hitSelf: Boolean(top && (top === el || el.contains(top))),
            hitTop: top ? (top.getAttribute('data-qa') || top.tagName) : null};
  };
  const subtree = (selector) => {
    // 涂白只能覆盖同一 root 内的子节点：统计 same（可命中）与 nested（嵌套 shadow host，命中不到）
    const host = find(selector);
    if (!host) return null;
    let same = 0, nested = 0;
    for (const el of host.querySelectorAll('*')) {
      if (el.shadowRoot) nested += 1;
      else same += 1;
    }
    return {same, nested};
  };
  // 「涂白」到底挡住了多少：进度条矩形范围内仍以不透明背景绘制的元素（含嵌套 shadow root，
  // 那些是 `*` 选择器命中不到的）。这是 case 2 的真实判据，不能只看进度条元素自身。
  const leaksIn = (bar) => {
    const r = bar.getBoundingClientRect();
    const leaks = [];
    for (const root of roots) {
      for (const el of root.querySelectorAll('*')) {
        const b = el.getBoundingClientRect();
        if (b.width < 4 || b.height < 2) continue;
        if (b.bottom < r.top - 2 || b.top > r.bottom + 2) continue;
        if (b.right < r.left || b.left > r.right) continue;
        const cs = style(el);
        if (!cs) continue;
        const alpha = alphaOf(cs.backgroundColor);
        if (alpha !== null && alpha > 0) {
          leaks.push({root: rootIndex(el), tag: el.tagName.toLowerCase(),
                      cls: String(el.className || '').slice(0, 40),
                      rect: [Math.round(b.x), Math.round(b.y),
                             Math.round(b.width), Math.round(b.height)],
                      background: cs.backgroundColor});
        }
        if (leaks.length >= 8) return leaks;
      }
    }
    return leaks;
  };
  const barSelector = '[data-qa="progress-bar.seekableRange"], .progress-bar__seekable-range';
  const barEl = find(barSelector);
  const caption = find('[class*="hive-subtitle-renderer-wrapper"]');
  const title = find('[data-qa="title-bug.subtitle"]');
  const titleBox = find('[data-qa="title-bug.container"]');
  return {
    bar: describe(barSelector),
    barHiddenBy: barEl ? blockChain(barEl) : null,
    barPaint: paintOf(barEl),
    barPaintLeaks: barEl ? leaksIn(barEl) : null,
    aria: barEl ? {valuenow: barEl.getAttribute('aria-valuenow'),
                   valuemax: barEl.getAttribute('aria-valuemax'),
                   valuetext: barEl.getAttribute('aria-valuetext')} : null,
    title: title ? {text: clean(title.textContent).slice(0, 80),
                    opacity: (style(title) || {}).opacity,
                    blocker: blockChain(title),
                    paint: paintOf(title)} : null,
    titleBoxHiddenBy: titleBox ? blockChain(titleBox) : null,
    caption: caption ? {opacity: (style(caption) || {}).opacity,
                        blocker: blockChain(caption)} : null,
    footerSubtree: subtree('.controls-footer'),
    titleSubtree: subtree('[data-qa="title-bug.container"]'),
  };
}"""


def vod_summary(page: Page) -> dict[str, Any]:
    """真跑产线 ``vod_reader``（季集坐标）；抑制期间必须仍能给出季集。"""
    provider = get_provider("disneyplus")
    if not provider.vod_reader:
        return {"skipped": "no_vod_reader"}
    try:
        info = provider.vod_reader(page)
    except Exception as exc:  # noqa: BLE001 - 探针异常要如实记录
        return {"error": f"{exc.__class__.__name__}: {exc}"[:200]}
    return {"readable": getattr(info, "readable", None),
            "source": getattr(info, "source", None),
            "season": getattr(info, "season", None),
            "episode": getattr(info, "episode", None),
            "series_title": getattr(info, "series_title", None),
            "episode_title": getattr(info, "episode_title", None),
            "duration_seconds": getattr(info, "duration_seconds", None)}


def wait_for_playing_page(context: Any, wait_seconds: float) -> Page | None:
    """等「主 frame 里有带画面的 <video>」；判据走 FAST_STATE_JS（不跨 frame、不爬 fiber）。"""
    deadline = time.monotonic() + wait_seconds
    polls = 0
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        polls += 1
        for page in list(context.pages):
            try:
                state = page.evaluate(FAST_STATE_JS)
            except Exception as exc:  # noqa: BLE001 - 渲染线程忙/切路由时可能抛错
                print(f"[WAIT] 读数失败：{exc.__class__.__name__}", flush=True)
                continue
            last = state
            features = [v for v in state.get("videos") or []
                        if v.get("size") not in ("0x0", "", None)]
            if features:
                # 注意：不能拿 <video> 的 duration 判片尾——Disney+ 的元素时钟是 MSE
                # 分段时钟，实测 t 与 duration 每秒同时 +2（差值恒 ~11s），既不是内容
                # 位置也不是内容时长。真实内容长度只在站点进度条的 aria-valuemax 上。
                print(f"[USER] 已检测到正片：{state['url'][:100]}", flush=True)
                print(f"[USER] title={state['title']} vis={state['visibility']} "
                      f"videos={state['videos']} bar={state['bar']}", flush=True)
                return page
        if polls % 5 == 0:
            print(f"[WAIT] poll={polls} url={(last.get('url') or '')[:80]} "
                  f"vis={last.get('visibility')} videos={last.get('videos')}", flush=True)
        time.sleep(2)
    return None


def measure(page: Page, target: Any, parts: list[tuple[str, str]]) -> dict[str, Any]:
    """单组：唤出 → 基线 → 注入 → 测量 → 撤除 → 复验。"""
    css = build_css(parts)
    reveal_controls(page)
    base = target.evaluate(SNAPSHOT_JS)
    injected = target.evaluate(INJECT_JS, [css, STYLE_ID])
    page.wait_for_timeout(350)
    during = target.evaluate(SNAPSHOT_JS)
    vod_during = vod_summary(page)
    provider = get_provider("disneyplus")
    landing = None
    if provider.landing_position:
        try:
            landing = provider.landing_position(page)
        except Exception as exc:  # noqa: BLE001
            landing = {"error": exc.__class__.__name__}
    removed = target.evaluate(REMOVE_JS, [STYLE_ID])
    page.wait_for_timeout(250)
    after = target.evaluate(SNAPSHOT_JS)

    bar_base, bar_during = base.get("bar") or {}, during.get("bar") or {}
    title_during = during.get("title") or {}
    title_paint = title_during.get("paint") or {}
    bar_paint = during.get("barPaint") or {}
    return {
        "css": css, "injected": injected, "base": base, "during": during,
        "after": after, "vod_during": vod_during, "landing_during": landing,
        "removed": removed,
        "checks": {
            "matched": sum(int(t.get("matched") or 0)
                           for t in injected.get("targets") or []) > 0,
            "bar_hidden_opacity": during.get("barHiddenBy") == "opacity:0",
            # 涂白是否真的挡住：进度条矩形范围内不能还有不透明背景在画
            "bar_hidden_paint": bool(during.get("barPaintLeaks") is not None
                                     and len(during.get("barPaintLeaks") or []) == 0),
            "title_hidden_opacity": during.get("titleBoxHiddenBy") == "opacity:0",
            "title_hidden_paint": (title_paint.get("colorAlpha") == 0
                                   or title_paint.get("backgroundAlpha") == 0),
            "bar_geometry": (bar_during.get("rect") or [0, 0, 0, 0])[2] > 0,
            "hit_same": (bar_base.get("hitSelf") == bar_during.get("hitSelf")
                         and bar_base.get("hitTop") == bar_during.get("hitTop")),
            "title_readable": title_during.get("blocker") is None,
            "vod_coords": bool(vod_during.get("readable")
                               and vod_during.get("season") and vod_during.get("episode")),
            "caption_ok": (str((during.get("caption") or {}).get("opacity")) == "1"
                           and (during.get("caption") or {}).get("blocker") is None),
            "aria_ok": bool((during.get("aria") or {}).get("valuenow") is not None),
            "restored": (after.get("barHiddenBy") is None
                         and (after.get("title") or {}).get("blocker") is None),
        },
    }


def print_case(label: str, row: dict[str, Any], expect: list[str]) -> None:
    """把一组的关键读数与判定打出来（证据优先于结论）。"""
    during = row.get("during") or {}
    bar = during.get("bar") or {}
    title = during.get("title") or {}
    vod = row.get("vod_during") or {}
    checks = row.get("checks") or {}
    failed = [name for name in expect if not checks.get(name)]
    print(f"\n--- {label} ---")
    roots = [(t['root'], t['matched']) for t in (row.get('injected') or {}).get('targets') or []]
    print(f" 注入 roots/matched={roots}")
    print(f" 进度条 opacity={bar.get('opacity')} rect={bar.get('rect')} "
          f"祖先阻断={during.get('barHiddenBy')} 涂白={during.get('barPaint')}")
    print(f" 命中 hitSelf={bar.get('hitSelf')} (基线 {row['base']['bar'].get('hitSelf')}) "
          f"hitTop={bar.get('hitTop')} (基线 {row['base']['bar'].get('hitTop')})")
    print(f" title-bug text={title.get('text')!r} opacity={title.get('opacity')} "
          f"blocker={title.get('blocker')} 涂白={title.get('paint')}")
    print(f" 子树 same/nested：footer={during.get('footerSubtree')} "
          f"title={during.get('titleSubtree')}")
    picked = {k: vod.get(k) for k in ('readable', 'source', 'season', 'episode', 'series_title')}
    print(f" read_vod={picked}")
    print(f" aria={during.get('aria')} landing={row.get('landing_during')}")
    for name in expect:
        print(f"   {name:<20}: {checks.get(name)}")
    print(f" 结论：{'通过' if not failed else '未通过 → ' + '、'.join(failed)}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Disney+ 控件浮层抑制方案矩阵")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--browser", default="chrome", choices=["chrome", "edge"])
    parser.add_argument("--wait-seconds", type=float, default=1800.0)
    parser.add_argument("--only", default="", help="只跑指定序号（逗号分隔，如 7）")
    parser.add_argument("--json", default=str(Path(__file__).resolve().parents[1]
                                              / "shots" / "disneyplus-overlay-suppress.json"))
    parser.add_argument("--cdp", default="",
                        help="连到已开的调试端口（如 http://127.0.0.1:9222），不自己启动浏览器；"
                             "这样浏览器与人工选片状态可在多次脚本之间复用")
    args = parser.parse_args()

    wanted = {item.strip() for item in args.only.split(",") if item.strip()}
    cases = [case for index, case in enumerate(MATRIX, start=1)
             if not wanted or str(index) in wanted]

    report: dict[str, Any] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "cases": []}
    with sync_playwright() as playwright:
        own_context = not args.cdp
        if args.cdp:
            browser = playwright.chromium.connect_over_cdp(args.cdp)
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            print(f"[INFO] 已连上 {args.cdp}："
                  f"{len(context.pages)} 个标签页", flush=True)
        else:
            context = launch(playwright, browser=args.browser, native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.url and not args.cdp:
                page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            print("[USER] 请在窗口里挑选任意一部剧集并点播放；正片就绪后自动跑矩阵。", flush=True)
            page = wait_for_playing_page(context, args.wait_seconds)
            if page is None:
                print("[FAIL] 超时未检测到播放中的正片。")
                return 1
            print(f"[READY] {page.evaluate(FAST_STATE_JS).get('bar')}", flush=True)
            page.bring_to_front()
            target = page.main_frame
            report["url"] = page.url
            report["title"] = page.title()
            print(f"[INFO] url={page.url[:110]} title={report['title']}", flush=True)

            verdicts = []
            page_url = page.url
            for case in cases:
                if page.url != page_url:
                    print(f"[WARN] 矩阵期间站点换了页面：{page_url[:80]} → {page.url[:80]}"
                          f"（以下各组的证据要按新页面解读）", flush=True)
                    page_url = page.url
                row = measure(page, target, case["parts"])
                print_case(case["label"], row, case["expect"])
                failed = [name for name in case["expect"] if not (row["checks"] or {}).get(name)]
                verdicts.append({"label": case["label"], "ok": not failed, "failed": failed})
                report["cases"].append({"label": case["label"], "parts": case["parts"],
                                        "expect": case["expect"], **row})
                page.wait_for_timeout(400)

            print("\n=== 汇总 ===")
            for verdict in verdicts:
                print(f"{verdict['label']}: "
                      + ("通过" if verdict["ok"] else "未通过 → " + "、".join(verdict["failed"])))
            report["verdicts"] = verdicts
            path = Path(args.json)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[INFO] 结果已写入 {path}")
            return 0
        finally:
            if own_context:
                try:
                    context.close()
                except Exception:  # noqa: BLE001 - 用户可能已手动关窗
                    pass
            else:
                print("[INFO] --cdp：脚本不关闭浏览器，标签页保持原状。", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
