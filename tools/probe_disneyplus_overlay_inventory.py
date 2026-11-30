"""诊断/取证：Disney+ 播放页控件浮层普查 + ``opacity:0`` 抑制方案验证。

为什么需要这个（而不是照抄 Netflix 那条注入）：

  1. **Disney+ 的播放器控件在 open shadow root 里**（实测：``button.play-next control``、
     ``[data-qa=title-bug.subtitle]`` 都在 shadow root）。document 级的 ``<style>`` 与
     ``document.querySelectorAll`` 都**不穿透** shadow 边界，所以「注入到 head」在这里
     等于零动作——必须把样式节点写进控件所在的那个 shadow root。
  2. **不能整块透明 controls overlay**：``[data-qa=title-bug.subtitle]`` 是季集坐标唯一
     来源，而 ``disneyplus_vod.TITLE_BUG_JS`` 沿祖先链判 ``opacity:0`` 即「不可见」。
     透明掉它的祖先会让 ``next_episode_ready`` 的 T/E 静默退回 ``source=url``。
     所以必须先拿到「进度条/控件条的最小容器」与「title-bug 的祖先链」，再确认两者不相交。
  3. **注入必须可证明生效**：``Netflix`` 现行实现只回报「style 元素已建」
     （``active=true``），选择器失效时同样为真。这里额外统计每个选择器在各 root 的命中
     元素数，并读目标的 computed ``opacity``。

只读部分：不点击、不按键、不改页面；唯一的写操作是临时注入一段样式并在结束时撤除。

判据（全部走 CDP/DOM，DRM 截图是黑帧，不做像素判断）：

  - 几何保留（``rect`` 宽高不变）→ ``controls_visible``/``find_scrubber``/站点 ARIA 读数照常；
  - 命中测试不变（``elementFromPoint`` 仍落在进度条自身）→ 原生拖动在抑制期间照常可用；
  - ``title-bug`` 祖先链无 ``opacity:0`` 阻断 → 季集坐标仍可读；
  - 字幕容器不在被透明范围内；
  - 撤除后 ``opacity`` 回到 1。

用法：
  python tools/probe_disneyplus_overlay_inventory.py                    # 开窗，等你选剧点播放后普查
  python tools/probe_disneyplus_overlay_inventory.py --no-inject        # 只普查，不试注入
  python tools/probe_disneyplus_overlay_inventory.py --css "sel1, sel2" # 指定要试的 CSS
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

from providers import get_provider  # noqa: E402
from pv_browser import launch  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://www.disneyplus.com/home"
STYLE_ID = "pv-controls-transparent-probe"

# 各 evaluate 共用的 shadow root 收集器：BFS 顺序固定，root 索引因此在多次调用间稳定。
ROOTS_JS = r"""
  const gatherRoots = () => {
    const roots = [document];
    for (let index = 0; index < roots.length; index += 1) {
      for (const el of roots[index].querySelectorAll('*')) {
        if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
      }
    }
    return roots;
  };
  const rootIndex = (node) => {
    const roots = gatherRoots();
    for (let index = 0; index < roots.length; index += 1) {
      if (roots[index] === node) return index;
    }
    for (let index = 0; index < roots.length; index += 1) {
      if (roots[index].contains && roots[index].contains(node)) return index;
    }
    return -1;
  };
"""

CENSUS_JS = r"""() => {""" + ROOTS_JS + r"""
  const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  const style = (el) => { try { return getComputedStyle(el); } catch (error) { return null; } };
  // 有效可见性：祖先链任一 display:none / visibility:hidden / opacity:0 即不可用。
  // 与 disneyplus_vod.TITLE_BUG_JS 的 blocker 判定保持一致（12 层）。
  const blocker = (node) => {
    let el = node;
    for (let step = 0; el && step < 12; step += 1) {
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
  const hitAt = (x, y) => {
    const top = document.elementFromPoint(x, y);
    if (!top) return null;
    const cs = style(top);
    return {tag: top.tagName.toLowerCase(), qa: top.getAttribute('data-qa'),
            cls: clean(String(top.className || '')).slice(0, 80),
            pe: cs ? cs.pointerEvents : null};
  };
  const brief = (el) => {
    const r = el.getBoundingClientRect();
    const cs = style(el);
    const cls = typeof el.className === 'string' ? clean(el.className).split(' ').slice(0, 4) : [];
    return {
      tag: el.tagName.toLowerCase(),
      qa: el.getAttribute('data-qa'),
      testid: el.getAttribute('data-testid'),
      role: el.getAttribute('role'),
      aria: clean(el.getAttribute('aria-label')).slice(0, 60),
      cls: cls,
      id: el.id || null,
      inShadow: rootIndex(el) > 0,
      root: rootIndex(el),
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      opacity: cs ? cs.opacity : null,
      visibility: cs ? cs.visibility : null,
      display: cs ? cs.display : null,
      pointerEvents: cs ? cs.pointerEvents : null,
      blocker: blocker(el),
      text: clean(el.textContent).slice(0, 40),
    };
  };

  const roots = gatherRoots();
  const viewport = {w: innerWidth, h: innerHeight};

  // ── 1. 进度条（站点 ARIA 滑块）与它的祖先链 ──────────────────────────
  const progress = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll(
        '[data-qa="progress-bar.seekableRange"], .progress-bar__seekable-range')) {
      progress.push(el);
    }
  }
  const progressEl = progress[0] || null;
  const progressBrief = progressEl ? {
    ...brief(progressEl),
    valuenow: progressEl.getAttribute('aria-valuenow'),
    valuemax: progressEl.getAttribute('aria-valuemax'),
    valuetext: progressEl.getAttribute('aria-valuetext'),
  } : null;
  const progressChain = [];
  if (progressEl) {
    let node = progressEl;
    for (let depth = 0; node && depth < 12; depth += 1) {
      const r = node.getBoundingClientRect();
      progressChain.push({...brief(node),
        wrapsBar: node.contains(progressEl),
        fullWidth: r.width > viewport.w * 0.85,
        bottomHalf: r.y > viewport.h * 0.5});
      node = node.parentElement
        || (node.parentNode && node.parentNode.host)
        || null;
    }
  }

  // ── 2. title-bug（季集坐标唯一来源）：祖先链必须保持可读 ─────────────
  const titleBug = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('[data-qa^="title-bug"], title-bug, [class*="title-bug"]')) {
      const entry = {...brief(el), chain: []};
      let node = el;
      for (let depth = 0; node && depth < 12; depth += 1) {
        const r = node.getBoundingClientRect();
        entry.chain.push({tag: node.tagName.toLowerCase(),
          qa: node.getAttribute('data-qa'),
          cls: typeof node.className === 'string'
            ? clean(node.className).split(' ').slice(0, 3) : [],
          rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
          opacity: (style(node) || {}).opacity});
        node = node.parentElement || (node.parentNode && node.parentNode.host) || null;
      }
      titleBug.push(entry);
      if (titleBug.length >= 8) break;
    }
  }

  // ── 3. 视口下半区可交互元素（控件条的构成：进度条/播放/字幕/音量/全屏/下一集）──
  const band = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('*')) {
      const r = el.getBoundingClientRect();
      if (r.width < 16 || r.height < 8) continue;
      if (r.y < viewport.h * 0.6) continue;
      if (r.height > viewport.h * 0.5) continue;
      if (!(el.getAttribute('data-qa') || el.getAttribute('role')
            || el.tagName === 'BUTTON' || el.tagName === 'INPUT')) continue;
      band.push(brief(el));
      if (band.length >= 90) break;
    }
    if (band.length >= 90) break;
  }

  // ── 4. 视口上半区（标题栏/返回/右上按钮）──────────────────────────
  const topBand = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('button, [role=button], [data-qa]')) {
      const r = el.getBoundingClientRect();
      if (r.width < 8 || r.height < 8) continue;
      if (r.y > viewport.h * 0.3) continue;
      topBand.push(brief(el));
      if (topBand.length >= 40) break;
    }
    if (topBand.length >= 40) break;
  }

  // ── 5. 字幕候选（必须不在被透明范围内）────────────────────────────
  const captions = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll(
        '[class*="caption"], [data-qa*="caption"], [class*="subtitle"], [data-qa*="subtitle"], [class*="timed-text"]')) {
      const r = el.getBoundingClientRect();
      if (r.width < 40 || r.height < 8) continue;
      captions.push(brief(el));
      if (captions.length >= 12) break;
    }
    if (captions.length >= 12) break;
  }

  // ── 6. 正片元素与命中载体 ──────────────────────────────────────────
  const videos = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('video')) {
      const r = el.getBoundingClientRect();
      videos.push({size: Math.round(r.width) + 'x' + Math.round(r.height),
                   currentTime: el.currentTime, paused: el.paused,
                   readyState: el.readyState, src: String(el.src || '').slice(0, 24)});
    }
  }
  const center = {x: Math.round(viewport.w / 2), y: Math.round(viewport.h / 2)};
  const hitProbe = {
    center: hitAt(center.x, center.y),
    bottom: hitAt(Math.round(viewport.w * 0.5), Math.round(viewport.h * 0.93)),
  };
  if (progressEl) {
    const r = progressEl.getBoundingClientRect();
    hitProbe.progressCenter = hitAt(Math.round(r.x + r.width / 2),
                                    Math.round(r.y + r.height / 2));
  }

  return {
    url: location.href,
    title: document.title,
    viewport: viewport,
    shadowRoots: roots.length - 1,
    videos: videos,
    progress: progressBrief,
    progressChain: progressChain,
    titleBug: titleBug,
    band: band,
    topBand: topBand,
    captions: captions,
    hitProbe: hitProbe,
  };
}"""

MATCH_JS = r"""([selector]) => {""" + ROOTS_JS + r"""
  const out = [];
  gatherRoots().forEach((root, index) => {
    let nodes = [];
    try { nodes = [...root.querySelectorAll(selector)]; } catch (error) { return; }
    if (!nodes.length) return;
    const sample = nodes[0];
    const r = sample.getBoundingClientRect();
    out.push({root: index, inShadow: index > 0, count: nodes.length,
              sample: {tag: sample.tagName.toLowerCase(),
                       qa: sample.getAttribute('data-qa'),
                       cls: String(sample.className || '').slice(0, 60),
                       rect: [Math.round(r.x), Math.round(r.y),
                              Math.round(r.width), Math.round(r.height)]}});
  });
  return out;
}"""

# 注入：样式节点写进命中的那个 root（document.head 或 shadowRoot 本身）。
INJECT_JS = r"""([css, id, rootHint]) => {""" + ROOTS_JS + r"""
  const roots = gatherRoots();
  const targets = [];
  roots.forEach((root, index) => {
    let matched = 0;
    try { matched = root.querySelectorAll(css).length; } catch (error) { matched = 0; }
    if (!matched) return;
    if (rootHint !== null && index !== rootHint) return;
    const holder = (root === document) ? (document.head || document.documentElement) : root;
    let node = holder.querySelector('style#' + id + '-' + index);
    if (!node) {
      node = document.createElement('style');
      node.id = id + '-' + index;
      holder.appendChild(node);
    }
    node.textContent = css + ' { opacity: 0 !important; }';
    targets.push({root: index, inShadow: index > 0, matched: matched, styleId: node.id});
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

PROBE_STATE_JS = r"""() => {""" + ROOTS_JS + r"""
  const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  const style = (el) => { try { return getComputedStyle(el); } catch (error) { return null; } };
  const blocker = (node) => {
    let el = node;
    for (let step = 0; el && step < 12; step += 1) {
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
  const roots = gatherRoots();
  const find = (selector) => {
    for (const root of roots) {
      const el = root.querySelector(selector);
      if (el) return el;
    }
    return null;
  };
  const describe = (selector) => {
    const el = find(selector);
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cs = style(el);
    const top = document.elementFromPoint(Math.round(r.x + r.width / 2),
                                          Math.round(r.y + r.height / 2));
    return {rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
            opacity: cs ? cs.opacity : null,
            pointerEvents: cs ? cs.pointerEvents : null,
            hitSelf: Boolean(top && (top === el || el.contains(top))),
            hitTop: top ? (top.getAttribute('data-qa') || top.tagName) : null};
  };
  const bar = find('[data-qa="progress-bar.seekableRange"], .progress-bar__seekable-range');
  const title = find('[data-qa^="title-bug"]');
  const caption = find('[class*="caption"], [data-qa*="caption"], [class*="subtitle"]');
  return {
    bar: describe('[data-qa="progress-bar.seekableRange"], .progress-bar__seekable-range'),
    titleBug: title ? {text: clean(title.textContent).slice(0, 80),
                       rect: (() => { const r = title.getBoundingClientRect();
                         return [Math.round(r.x), Math.round(r.y),
                                 Math.round(r.width), Math.round(r.height)]; })(),
                       opacity: (style(title) || {}).opacity,
                       blocker: blocker(title)} : null,
    caption: caption ? {cls: String(caption.className || '').slice(0, 60),
                        opacity: (style(caption) || {}).opacity,
                        blocker: blocker(caption)} : null,
    aria: bar ? {valuenow: bar.getAttribute('aria-valuenow'),
                 valuemax: bar.getAttribute('aria-valuemax'),
                 valuetext: bar.getAttribute('aria-valuetext')} : null,
  };
}"""


def feature_frame(page: Page) -> int:
    """正片所在 frame 序号（普查必须在对的 frame 里做；读不到回 0）。"""
    provider = get_provider("disneyplus")
    try:
        state = provider.read_state(page) or {}
    except Exception:  # noqa: BLE001 - SPA 切路由会销毁执行上下文
        return 0
    best: tuple[int, int] | None = None
    for video in state.get("videos") or []:
        try:
            width_text, height_text = str(video.get("size") or "0x0").split("x", 1)
            pixels = int(width_text) * int(height_text)
        except ValueError:
            pixels = 0
        if pixels <= 0:
            continue
        if best is None or pixels > best[0]:
            best = (pixels, int(video.get("frame") or 0))
    return best[1] if best else 0


def wait_for_play_page(context: Any, wait_seconds: float) -> Page | None:
    """等人工选剧并点播放：判据是「页面上有带画面的正片」，不依赖 URL 形态。

    之前的版本先按 ``/play/`` 过 URL 再探针，实机出现过「窗口已在播放、探针却一直报
    ``/home``」的情况，于是把 URL 变成只用于日志，就绪判据完全走项目自己的探针
    （``read_player`` 跨 frame / 穿 shadow root）。
    """
    provider = get_provider("disneyplus")
    deadline = time.monotonic() + wait_seconds
    polls = 0
    last_urls: list[str] = []
    while time.monotonic() < deadline:
        polls += 1
        for page in list(context.pages):
            try:
                url = (page.url or "")[:110]
            except Exception as exc:  # noqa: BLE001 - 页面已关闭
                print(f"[WAIT] page.url 不可读：{exc.__class__.__name__}", flush=True)
                continue
            if url not in last_urls:
                print(f"[URL] {url}", flush=True)
            try:
                state = provider.read_state(page)
            except Exception as exc:  # noqa: BLE001 - SPA 切路由会销毁执行上下文
                print(f"[WAIT] 探针不可读：{exc.__class__.__name__}: {exc}"[:240], flush=True)
                continue
            feature = (state or {}).get("_feature") or {}
            size = str(feature.get("size") or "0x0")
            if size in ("", "0x0"):
                continue
            print(f"[USER] 已检测到正片：{url}", flush=True)
            print(f"[USER] 标题={(state or {}).get('title')} size={size} "
                  f"paused={feature.get('paused')} t={feature.get('t')} "
                  f"frames={(state or {}).get('frames')} "
                  f"shadowHosts={(state or {}).get('shadowHosts')}", flush=True)
            return page
        last_urls = [p_.url[:110] for p_ in context.pages if p_.url]
        if polls % 5 == 0:
            print(f"[WAIT] poll={polls} pages={len(context.pages)} {last_urls}", flush=True)
        time.sleep(3)
    return None


def wait_player_ready(page: Page, seconds: float = 150.0) -> dict[str, Any]:
    """等「正片 + 控件条」都真的就绪，而不是刚挂上播放器就开始普查。

    实测教训（2026-11-26 首轮）：正片 ``<video>`` 一有尺寸就触发检测，但那一刻
    ``readyState=0``、页面还在 ``buffering-overlay``，进度条与 ``title-bug`` 都还没挂载，
    普查结果是一张空表、也选不出候选选择器。所以判据改成两段：
      a. 正片 ``readyState >= 2``（或站点内容时间可读）；
      b. 一次真实位移后，站点进度条 ``mounted``（ARIA 滑块出现）。
    """
    provider = get_provider("disneyplus")
    deadline = time.monotonic() + seconds
    feature: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            state = provider.read_state(page) or {}
        except Exception as exc:  # noqa: BLE001
            print(f"[READY] 探针不可读：{exc.__class__.__name__}", flush=True)
            time.sleep(2)
            continue
        feature = state.get("_feature") or {}
        ready = int(feature.get("ready") or 0)
        content = feature.get("contentT")
        print(f"[READY] ready={ready} paused={feature.get('paused')} "
              f"t={feature.get('t')} contentT={content} size={feature.get('size')}", flush=True)
        if ready >= 2 or content is not None:
            break
        time.sleep(2)
    # b. 唤出控件并确认进度条挂载（控件会 ~3.4s 自动收回，所以每轮都重新唤出）
    for attempt in range(1, 9):
        reveal_controls(page)
        progress = provider.content_progress(page) if provider.content_progress else None
        print(f"[READY] 唤出第 {attempt} 次：progress={progress}", flush=True)
        if progress and progress.get("mounted"):
            return {"feature": feature, "progress": progress, "attempts": attempt}
        time.sleep(1.5)
    return {"feature": feature, "progress": None, "attempts": 8}


def reveal_controls(page: Page) -> None:
    """一次真实指针位移唤出控件条（与产线 ``hover_visible_player`` 同口径）。"""
    metrics = page.evaluate("() => ({w: innerWidth, h: innerHeight})")
    page.mouse.move(metrics["w"] / 2, metrics["h"] / 2 - 40)
    page.mouse.move(metrics["w"] / 2 + 24, metrics["h"] / 2 - 40)
    page.wait_for_timeout(600)


def pick_candidates(census: dict[str, Any]) -> list[str]:
    """从进度条祖先链推候选选择器（data-qa 优先，其次稳定 class）。"""
    out: list[str] = []
    for row in census.get("progressChain") or []:
        qa = row.get("qa")
        if qa:
            selector = f'[data-qa="{qa}"]'
            if selector not in out:
                out.append(selector)
            continue
        for cls in row.get("cls") or []:
            if not cls or len(cls) < 3:
                continue
            if any(ch.isdigit() for ch in cls[-3:]):
                continue  # 哈希/序号类不放候选
            selector = f".{cls}"
            if selector not in out:
                out.append(selector)
            break
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Disney+ 控件浮层普查 + opacity 抑制验证")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--browser", default="chrome", choices=["chrome", "edge"])
    parser.add_argument("--wait-seconds", type=float, default=900.0,
                        help="等人工选剧/点播放的预算（秒）")
    parser.add_argument("--css", default="", help="指定要试的 CSS（默认从普查候选里挑）")
    parser.add_argument("--select", default="", help="指定单个候选选择器（按普查顺序，1 起）")
    parser.add_argument("--no-inject", action="store_true", help="只普查，不做注入试验")
    parser.add_argument("--keep-open", action="store_true",
                        help="普查结束后保持浏览器打开（等你关窗口或 Ctrl-C），便于连续迭代")
    parser.add_argument("--json",
                        default=str(Path(__file__).resolve().parents[1]
                                    / "shots" / "disneyplus-overlay-inventory.json"))
    args = parser.parse_args()

    provider = get_provider("disneyplus")
    report: dict[str, Any] = {"started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    with sync_playwright() as playwright:
        context = launch(playwright, browser=args.browser, native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            if args.url:
                page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            print("[USER] 浏览器已打开（Disney+）。请在窗口里挑选任意一部剧集并点播放；"
                  "脚本检测到 /play/<uuid> 且有正片画面后自动普查。", flush=True)
            page = wait_for_play_page(context, args.wait_seconds)
            if page is None:
                print("[FAIL] 超时未检测到播放页。")
                return 1

            ready = wait_player_ready(page)
            print(f"[READY] 结论：{ready['progress']}", flush=True)
            reveal_controls(page)
            index = feature_frame(page)
            target = page.frames[index] if index < len(page.frames) else page.main_frame
            print(f"[INFO] 普查 frame={index} url={(target.url or '')[:100]}", flush=True)
            census = target.evaluate(CENSUS_JS)
            census["ready"] = ready
            report["census"] = census
            report["url"] = census.get("url")
            report["title"] = census.get("title")

            print(f"\n[INFO] url={census['url']}")
            print(f"[INFO] title={census['title']}  viewport={census['viewport']} "
                  f"shadowRoots={census['shadowRoots']}")
            for video in census.get("videos") or []:
                print(f"[VIDEO] {video}")
            progress = census.get("progress")
            print(f"[BAR] {progress}")
            print("\n[BARCHAIN] 进度条祖先链（自底向上）")
            for row in census.get("progressChain") or []:
                print(f"  root={row['root']} {row['tag']} qa={row['qa']} cls={row['cls']} "
                      f"rect={row['rect']} full={row['fullWidth']} bottom={row['bottomHalf']} "
                      f"pe={row['pointerEvents']}")

            print("\n[TITLEBUG] 季集坐标来源（祖先链必须保持可读）")
            for entry in census.get("titleBug") or []:
                print(f"  {entry['tag']} qa={entry['qa']} root={entry['root']} "
                      f"rect={entry['rect']} text={entry['text']!r} blocker={entry['blocker']}")

            print("\n[BAND] 视口下半区可交互元素")
            for row in census.get("band") or []:
                print(f"  root={row['root']} {row['tag']} qa={row['qa']} role={row['role']} "
                      f"aria={row['aria']!r} cls={row['cls']} rect={row['rect']} "
                      f"pe={row['pointerEvents']} text={row['text']!r}")

            print("\n[TOPBAND] 视口上半区元素")
            for row in census.get("topBand") or []:
                print(f"  root={row['root']} {row['tag']} qa={row['qa']} cls={row['cls']} "
                      f"rect={row['rect']} aria={row['aria']!r}")

            print("\n[CAPTIONS] 字幕候选")
            for row in census.get("captions") or []:
                print(f"  root={row['root']} {row['tag']} cls={row['cls']} cls_qa={row['qa']} "
                      f"rect={row['rect']} opacity={row['opacity']}")
            print(f"\n[HIT] {census.get('hitProbe')}")

            candidates = pick_candidates(census)
            report["candidates"] = candidates
            print("\n[PICK] 候选选择器（按进度条祖先链由内向外）：")
            for number, selector in enumerate(candidates, start=1):
                matches = target.evaluate(MATCH_JS, [selector])
                print(f"  {number}) {selector}  matches={matches}")

            if args.no_inject:
                print("\n[INFO] --no-inject：只普查，不试注入。")
                return write_report(report, args.json)

            css = args.css
            if not css and candidates:
                pick = candidates[0]
                if args.select:
                    try:
                        pick = candidates[int(args.select) - 1]
                    except (ValueError, IndexError):
                        print(f"[WARN] --select={args.select} 无效，用候选 1")
                css = pick
            if not css:
                print("[FAIL] 没有可用候选选择器，用 --css 指定。")
                write_report(report, args.json)
                hold_open(context, args)
                return 2

            baseline = provider_probe(target)
            print(f"\n[BASE] 注入前：{baseline}")

            injected = target.evaluate(INJECT_JS, [css, STYLE_ID, None])
            page.wait_for_timeout(300)
            during = provider_probe(target)
            print(f"[HIDE] css={css}")
            print(f"[HIDE] 注入结果：{injected}")
            print(f"[HIDE] 注入后：{during}")

            sub_check = target.evaluate(
                "() => { const el = document.querySelector('[class*=\"caption\"], "
                "[data-qa*=\"caption\"], [class*=\"subtitle\"]');"
                " if (!el) return null;"
                " return {cls: String(el.className || '').slice(0, 60),"
                "         opacity: getComputedStyle(el).opacity}; }")

            # 逻辑不受影响：注入期间站点照样「显示/收回」控件（探针只看几何）
            page.mouse.move(census["viewport"]["w"] / 2 + 60, census["viewport"]["h"] / 2 - 40)
            page.wait_for_timeout(400)
            visible_during = provider.controls_visible(page)
            landing_during = provider.landing_position(page) if provider.landing_position else None

            removed = target.evaluate(REMOVE_JS, [STYLE_ID])
            page.wait_for_timeout(300)
            after = provider_probe(target)
            print(f"[RESTORE] 撤除 {removed} 个样式节点；结果：{after}")

            report.update({"css": css, "injected": injected, "before": baseline,
                           "during": during, "after": after,
                           "captions_during": sub_check,
                           "controls_visible_during": visible_during,
                           "landing_during": landing_during, "removed": removed})
            write_report(report, args.json)
            code = verdict(report)
            hold_open(context, args)
            return code
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001 - 用户已手动关窗
                pass


def provider_probe(page: Page) -> dict[str, Any]:
    """站点读数快照：进度条几何/opacity/命中、title-bug 可读性、字幕、ARIA 值。"""
    return page.evaluate(PROBE_STATE_JS)


def verdict(report: dict[str, Any]) -> int:
    """逐条判定 opacity:0 方案是否可用（几何、命中、元数据、字幕、可逆）。"""
    during = report.get("during") or {}
    after = report.get("after") or {}
    before = report.get("before") or {}
    bar_during = during.get("bar") or {}
    bar_before = before.get("bar") or {}
    title_during = during.get("titleBug")
    title_before = before.get("titleBug")
    caption_during = during.get("caption")
    injected = report.get("injected") or {}
    checks = {
        "样式已写入 root": bool(injected.get("targets")),
        "命中元素数 > 0": sum(int(t.get("matched") or 0)
                              for t in injected.get("targets") or []) > 0,
        "进度条 opacity 变 0": str(bar_during.get("opacity")) == "0",
        "进度条几何保留": (bar_during.get("rect") or [0, 0, 0, 0])[2] > 0,
        "进度条命中测试不变": bool(bar_during.get("hitSelf")) or bool(bar_before.get("hitSelf")),
        "title-bug 未被阻断": (title_during or {}).get("blocker") is None,
        "title-bug 文本仍可读": bool((title_during or {}).get("text")) or title_before is None,
        "字幕未被透明": str((caption_during or {}).get("opacity", "1")) != "0",
        "ARIA 位置读数保留": bool(during.get("aria") and during["aria"].get("valuenow") is not None),
        "撤除后恢复 opacity 1": str((after.get("bar") or {}).get("opacity")) == "1",
    }
    print("\n=== 结论 ===")
    for name, ok in checks.items():
        print(f"{name:<24}: {ok}")
    failed = [name for name, ok in checks.items() if not ok]
    print(f"\n判定：{'通过' if not failed else '未通过 → ' + '、'.join(failed)}")
    return 0 if not failed else 3


def hold_open(context: Any, args: Any) -> None:
    """--keep-open：保持窗口，直到用户关窗或 Ctrl-C（便于连续普查/换片）。"""
    if not args.keep_open:
        return
    print("[INFO] --keep-open：窗口保持打开，关闭浏览器窗口或 Ctrl-C 结束。", flush=True)
    try:
        while True:
            if not context.pages:
                print("[INFO] 浏览器窗口已关闭。", flush=True)
                return
            time.sleep(5)
    except KeyboardInterrupt:
        print("[INFO] 收到 Ctrl-C。", flush=True)


def write_report(report: dict[str, Any], path_text: str) -> int:
    path = Path(path_text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[INFO] 结果已写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
