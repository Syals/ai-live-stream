"""实机取证：Disney+ 播放页的季/集坐标（T,E）到底藏在哪里，以及 VOD 三来源的读数。

背景：`next_episode_ready` 的 `episode.season/episode` 在 aws（季页清单）与 netflix
（`getVideoMetadata` 季×集树）都能读到，Disney+ 一直是缺的（`agent/disneyplus_vod.py`
的两条来源在 pbx 换代后都空手：fiber 播放器对象已拆、`document.title` 只有剧名）。
本探针就是补这一格的证据入口，回答四个问题：

  1. **控件收回（零输入）时 DOM 里还有没有季集标记？** 播放器信息栏实测文案形如
     `T1:E4 La bella cara de chimpancé`（`shots/disney-ads-transition.json`），它是随
     控件一起淡出还是常驻，决定 `read_vod` 能不能保持「零动作」契约。
  2. **唤出控件后命中哪个元素、命中的祖先链是什么？** 拿到稳定选择器/`data-qa` 才能
     写有针对性的读取，而不是在整棵 DOM 上猜。
  3. **全局对象里有没有结构化季集字段？** 扫 `window` 上所有非法 DOM 的对象 + 自定义元素
     实例（`pbx-*` / `main-app-controls-overlay`），在白名单键名里找 season/episode 数值。
  4. **`mediaSession` / `og:*` / JSON-LD 有没有坐标？** 若都没有，坐标就只能走 DOM 文案。

判据只用 DOM 属性与文本，不做像素比对（DRM 画面是黑帧）。

用法（用户实机跑，只读，不点击、不按键；`--play` 只用于把暂停的正片点起来）：
  python tools/probe_disney_vod.py --url "https://www.disneyplus.com/es-es/play/<uuid>"
  python tools/probe_disney_vod.py --url "<play url>" --browser chrome --settle 25 --fade 8
省略 ``--url`` 时只打印形态说明并退出（首页/详情页不是 VOD 读取的目标页）。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from disneyplus_episodes import play_id
from disneyplus_vod import (
    extract_player_metadata,
    parse_coordinates,
    parse_episode_number,
    read_dom_text,
    read_player_census,
    read_vod,
)
from providers import hover_visible_player
from pv_browser import SHOTS_DIR, launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

EVIDENCE_JSON = "disney-vod.json"

# 季集标记的**宽**匹配（只用于挑选候选节点，真正的解析仍是 disneyplus_vod 的模式表）：
# 两轴同现、`1x03`、`Season/Temporada + Episode/Episodio/Capítulo`、中文「第 N 季/集」，
# 外加单轴（Episode N）——单轴也要看到，用来判断「是不是只缺一轴」。
MARKER_JS = r"""() => {
  const MARK = /([ST]\d{1,2}\s*[:·.]?\s*E\d{1,3})|(\bE\d{1,3}\b)|(\bT?\d{1,2}\s*[x×]\s*\d{1,3}\b)|((?:season|temporada)\s+\d{1,2}\D{1,4}(?:episode|episod[ií]o|cap[ií]tulo)\s+\d{1,3})|(第\s*\d{1,3}\s*[季集])|((?:episode|episod[ií]o|cap[ií]tulo)\s+\d{1,4})/i;
  const TEXT = 160, LIMIT = 80, SCAN = 20000, CHAIN = 7;
  const roots = [document];
  for (let index = 0; index < roots.length; index += 1) {
    for (const el of roots[index].querySelectorAll('*')) {
      if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
    }
  }
  const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  // 有效可见性：祖先链上任一 display:none / visibility:hidden / opacity:0 都算不可见。
  // 只判自己会把「容器淡出、子节点仍在」误读成可见（Disney+ 的控件就是整套淡出）。
  const blocker = (node) => {
    let el = node;
    for (let step = 0; el && step < 12; step += 1) {
      let style;
      try { style = getComputedStyle(el); } catch (error) { style = null; }
      if (style) {
        if (style.display === 'none') return 'display:none';
        if (style.visibility === 'hidden') return 'visibility:hidden';
        if (Number(style.opacity) === 0) return 'opacity:0';
      }
      el = el.parentElement || (el.parentNode && el.parentNode.host) || null;
    }
    return null;
  };
  const chain = (node) => {
    const out = [];
    let el = node;
    for (let step = 0; el && step < CHAIN; step += 1) {
      const attrs = {};
      for (const name of ['data-qa', 'data-testid', 'data-gv2-element',
                          'data-automation-id', 'role', 'aria-label', 'title', 'id']) {
        const value = el.getAttribute ? el.getAttribute(name) : null;
        if (value) attrs[name] = clean(value).slice(0, 80);
      }
      const cls = typeof el.className === 'string' ? clean(el.className).slice(0, 100) : '';
      out.push({tag: (el.tagName || 'shadow-root').toLowerCase(), cls, attrs});
      el = el.parentElement || (el.parentNode && el.parentNode.host) || null;
    }
    return out;
  };
  const matched = [];
  let scanned = 0;
  for (const root of roots) {
    for (const el of root.querySelectorAll('*')) {
      if (scanned >= SCAN || matched.length >= LIMIT) break;
      scanned += 1;
      let own = '';
      for (const child of el.childNodes) {
        if (child.nodeType === Node.TEXT_NODE) own += child.textContent;
      }
      own = clean(own);
      const aria = clean(el.getAttribute('aria-label'));
      const title = clean(el.getAttribute('title'));
      const label = [own, aria, title].filter(Boolean).join(' | ');
      if (!label || !MARK.test(label)) continue;
      const rect = el.getBoundingClientRect();
      matched.push({
        tag: el.tagName.toLowerCase(),
        text: own.slice(0, TEXT),
        aria: aria.slice(0, TEXT),
        title: title.slice(0, TEXT),
        qa: clean(el.getAttribute('data-qa')).slice(0, 80),
        testid: clean(el.getAttribute('data-testid')).slice(0, 80),
        cls: typeof el.className === 'string' ? clean(el.className).slice(0, 100) : '',
        rect: [Math.round(rect.x), Math.round(rect.y),
               Math.round(rect.width), Math.round(rect.height)],
        inShadow: root !== document,
        hidden: blocker(el),
        chain: chain(el),
      });
    }
  }
  return {url: location.href, title: document.title, scanned,
          shadowRoots: roots.length - 1, matched};
}"""

# `window` 上与播放状态有关的对象，以及已知的几个现代 SPA hydration 全局。
GLOBALS_JS = r"""() => {
  const NAMES = /state|store|player|pbx|disney|bam|media|redux|router|hydrat|apollo|data|config|app|context/i;
  const describe = (value) => {
    if (value === null) return 'null';
    const type = typeof value;
    if (type === 'function') return 'fn:' + (value.name || 'anonymous');
    if (type !== 'object') return type;
    let ctor = 'Object';
    try { ctor = Object.getPrototypeOf(value)?.constructor?.name || 'Object'; } catch (e) { ctor = 'unknown'; }
    if (Array.isArray(value)) return 'array:' + value.length;
    let keys = 0;
    try { keys = Object.keys(value).length; } catch (e) { keys = -1; }
    return 'obj:' + ctor + ':keys=' + keys;
  };
  const keys = [];
  for (const name of Object.keys(window)) {
    if (!NAMES.test(name)) continue;
    let value;
    try { value = window[name]; } catch (error) { continue; }
    keys.push({name: name.slice(0, 60), shape: describe(value)});
    if (keys.length >= 60) break;
  }
  const known = {};
  for (const name of ['__PRELOADED_STATE__', '__INITIAL_STATE__', '__staticRouterHydrationData',
                      '__NEXT_DATA__', '__NUXT__', '__APOLLO_STATE__', '__REDUX_STATE__',
                      'disney', 'disneyplus', 'pbx', 'player', 'mainPlayer']) {
    let value;
    try { value = window[name]; } catch (error) { known[name] = 'inaccessible'; continue; }
    known[name] = describe(value);
  }
  const custom = [];
  for (const el of document.querySelectorAll('*')) {
    const tag = (el.tagName || '').toLowerCase();
    if (!tag.startsWith('pbx-') && tag !== 'main-app-controls-overlay') continue;
    let keys = [];
    try { keys = Object.keys(el).slice(0, 20); } catch (error) { keys = []; }
    custom.push({tag, shadow: Boolean(el.shadowRoot), keys,
                 cls: typeof el.className === 'string' ? el.className.slice(0, 80) : ''});
    if (custom.length >= 20) break;
  }
  return {keys, known, custom};
}"""

# 结构化坐标的大范围只读普查：从「window 上的状态类对象」+「pbx 自定义元素实例」出发，
# 在键名命中 season/episode 时记录 (path, value)。有界（深度/节点数/数组截断）。
COORDINATE_HUNT_JS = r"""() => {
  const KEY = /season|episode|temporada|episod/i;
  const ROOT_NAMES = /state|store|player|pbx|disney|bam|media|redux|router|hydrat|apollo|data|config|app|context|__/i;
  const DEPTH = 8, BUDGET = 20000, ARRAY = 40, HITS = 60, SEEDS = 60;
  const hits = [], seeds = [];
  let budget = BUDGET, visited = 0;
  const seen = new WeakSet();
  const isDom = (value) => {
    try { return Boolean(value) && typeof value === 'object'
      && (value.nodeType === 1 || value.nodeType === 9
          || value === window || value === document); } catch (error) { return true; }
  };
  const interesting = (value) => {
    if (!value || typeof value !== 'object' || isDom(value)) return false;
    let ctor = '';
    try { ctor = Object.getPrototypeOf(value)?.constructor?.name || ''; } catch (error) { return false; }
    return !['Function', 'Promise', 'RegExp', 'Date', 'WeakMap', 'WeakSet', 'Map', 'Set',
             'Blob', 'MediaSource', 'SourceBuffer', 'Event', 'Node', 'Element', 'Window']
      .includes(ctor);
  };
  const walk = (node, path, depth) => {
    if (budget <= 0 || hits.length >= HITS || depth > DEPTH) return;
    if (!interesting(node) || seen.has(node)) return;
    seen.add(node);
    budget -= 1; visited += 1;
    let keys = [];
    try { keys = Array.isArray(node) ? node.map((_, index) => index) : Object.keys(node); }
    catch (error) { return; }
    for (const key of keys.slice(0, ARRAY)) {
      let value;
      try { value = node[key]; } catch (error) { continue; }
      const child = Array.isArray(node) ? path + '[' + key + ']' : path + '.' + key;
      if (KEY.test(String(key))) {
        const type = typeof value;
        if (type === 'number' || type === 'string' || type === 'boolean' || value === null) {
          hits.push({path: child.slice(0, 220), key: String(key).slice(0, 60),
                     type, value: type === 'string' ? value.slice(0, 120) : value});
        }
      }
      if (value && typeof value === 'object') walk(value, child, depth + 1);
    }
  };
  for (const name of Object.keys(window)) {
    if (seeds.length >= SEEDS) break;
    if (!ROOT_NAMES.test(name)) continue;
    let value;
    try { value = window[name]; } catch (error) { continue; }
    if (!interesting(value)) continue;
    seeds.push(name);
    walk(value, name, 0);
  }
  // 自定义元素把播放器状态挂在自己的实例上（pbx 换代后 fiber 已经读不到）
  for (const el of document.querySelectorAll('*')) {
    const tag = (el.tagName || '').toLowerCase();
    if (!tag.startsWith('pbx-') && tag !== 'main-app-controls-overlay') continue;
    seeds.push(tag);
    walk(el, tag, 0);
    if (el.shadowRoot) walk(el.shadowRoot, tag + '#shadow', 0);
    if (seeds.length >= SEEDS + 20) break;
  }
  return {seeds, visited, budget_left: budget, hits,
          truncated: budget <= 0 || hits.length >= HITS};
}"""

# 页头自带的元数据（零动作）：mediaSession 拿到的是 OS 正在播放的那条。
META_JS = r"""() => {
  const meta = {};
  for (const el of document.querySelectorAll('meta')) {
    const key = el.getAttribute('property') || el.getAttribute('name');
    const value = el.getAttribute('content');
    if (!key || !value) continue;
    if (!/^(og:|twitter:|description|title)/i.test(key)) continue;
    meta[key] = String(value).replace(/\s+/g, ' ').trim().slice(0, 200);
  }
  const canonical = document.querySelector('link[rel=canonical]');
  const jsonld = [];
  for (const el of document.querySelectorAll('script[type="application/ld+json"]')) {
    jsonld.push(String(el.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 1500));
  }
  let mediaSession = null;
  try {
    const m = navigator.mediaSession && navigator.mediaSession.metadata;
    if (m) mediaSession = {title: m.title, artist: m.artist, album: m.album,
                           artwork: (m.artwork || []).length};
    else mediaSession = {metadata: null,
                         playbackState: navigator.mediaSession && navigator.mediaSession.playbackState};
  } catch (error) { mediaSession = {error: String(error).slice(0, 80)}; }
  return {meta, canonical: canonical ? canonical.href : null, jsonld, mediaSession};
}"""


def marker_report(page: Any, label: str) -> dict[str, Any]:
    """跑一次标记普查并打印「命中 + 有效可见性 + 祖先链」；失败返回带 error 的字典。"""
    try:
        report = page.evaluate(MARKER_JS)
    except Exception as exc:  # noqa: BLE001 — 探针要如实报出读取失败，不伪装成空结果
        print(f"[{label}] evaluate error: {exc.__class__.__name__}")
        return {"error": exc.__class__.__name__}
    if not isinstance(report, dict):
        return {"error": "unexpected_report"}
    matched = report.get("matched") or []
    print(f"[{label}] title={report.get('title')!r} scanned={report.get('scanned')} "
          f"shadow_roots={report.get('shadowRoots')} markers={len(matched)}")
    for item in matched:
        print(f"[{label} hit] {json.dumps({k: item[k] for k in ('tag', 'text', 'aria', 'title',
                                                              'qa', 'testid', 'cls', 'rect',
                                                              'inShadow', 'hidden')}, ensure_ascii=False)}")
        print(f"[{label} hit]   -> coordinates={parse_coordinates(item.get('text'))} "
              f"episode={parse_episode_number(item.get('text'))} "
              f"chain={json.dumps(item.get('chain'), ensure_ascii=False)}")
    return {"title": report.get("title"), "scanned": report.get("scanned"),
            "shadow_roots": report.get("shadowRoots"), "matched": matched}


def coordinate_state(report: dict[str, Any]) -> dict[str, Any]:
    """把一次标记普查归成「有没有可解析坐标 / 它是否真的可见」。

    半坐标（``13: E11 …``：站点省略了季号的 ``T`` 前缀）也算可用，记成
    ``coordinates=[None, 11]``；它进不了坐标比对，但集号会被生产读取器写进事件。
    """
    usable, blocked = [], []
    for item in report.get("matched") or []:
        coordinates = (parse_coordinates(item.get("text"))
                       or parse_coordinates(item.get("aria"))
                       or parse_coordinates(item.get("title")))
        if coordinates is None:
            episode = (parse_episode_number(item.get("text"))
                       or parse_episode_number(item.get("aria"))
                       or parse_episode_number(item.get("title")))
            coordinates = (None, episode) if episode is not None else None
        if coordinates is None:
            continue
        bucket = blocked if item.get("hidden") else usable
        bucket.append({"coordinates": list(coordinates), "text": item.get("text"),
                       "qa": item.get("qa"), "testid": item.get("testid"),
                       "cls": item.get("cls"), "hidden": item.get("hidden")})
    return {"usable": usable, "blocked": blocked}


def main() -> int:
    parser = argparse.ArgumentParser(description="Disney+ 季集坐标来源 + VOD 三来源只读取证")
    parser.add_argument("--url", default=None,
                        help="播放页 /[locale/]play/<uuid>；省略则打印形态说明后退出")
    parser.add_argument("--browser", default="chrome",
                        help="默认 chrome：Disney+ 在 Edge 上不真正播放（仓库实测）")
    parser.add_argument("--settle", type=int, default=20, help="等 SPA 渲染/起播的秒数")
    parser.add_argument("--fade", type=int, default=8,
                        help="唤出控件后再静置多少秒，用于复查标记是否随控件收回")
    parser.add_argument("--play", action="store_true",
                        help="正片暂停时按一次原生 Space 把它放起来（只在暂停时按，不盲 toggle）")
    args = parser.parse_args()

    if not args.url:
        print("[INFO] 需要 Disney+ 播放页 URL：形态 /[locale/]play/<uuid>"
              "（例 https://www.disneyplus.com/es-es/play/<uuid>，uuid 随集变化）。"
              "首页/详情页不是 VOD 读取的目标页。")
        return 2

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(args.settle * 1000)
            print(f"[INFO] url={page.url}")

            # 来源 a：URL uuid（content_id）
            content_id = play_id(page.url)
            print(f"[SOURCE-A url] content_id={content_id!r}")

            # 来源 b：fiber 播放器普查（原始输出全量打印，人工找季集/剧名/时长键）
            census = read_player_census(page)
            print(f"[SOURCE-B census-raw] {json.dumps(census, ensure_ascii=False)}")
            meta = extract_player_metadata(census)
            print(f"[SOURCE-B parsed] coordinates={meta['coordinates']} "
                  f"series={meta['series_title']!r} episode_title={meta['episode_title']!r} "
                  f"duration_seconds={meta['duration_seconds']} "
                  f"evidence={json.dumps(meta['evidence'], ensure_ascii=False)}")

            # 来源 c：DOM 文本（原始清单 + 逐条解析，校准多语言模式表）
            dom = read_dom_text(page)
            print(f"[SOURCE-C dom-raw] container={dom and dom.get('container')} "
                  f"shadow_roots={dom and dom.get('shadowRoots')} "
                  f"title={dom and dom.get('title')!r}")
            for item in (dom or {}).get("texts") or []:
                text = item.get("text") if isinstance(item, dict) else str(item)
                print(f"[SOURCE-C text] {json.dumps(item, ensure_ascii=False)} "
                      f"-> coordinates={parse_coordinates(text)}")

            # 三来源合并后的生产结果（零动作态）
            info = read_vod(page)
            print(f"[VOD] readable={info.readable} source={info.source}")
            print(f"[VOD payload] {json.dumps(info.to_payload(), ensure_ascii=False)}")
            print(f"[VOD evidence] {json.dumps(info.evidence, ensure_ascii=False)}")

            # ── 季集坐标来源普查（本探针的主体）────────────────────────────
            try:
                meta_report = page.evaluate(META_JS)
            except Exception as exc:  # noqa: BLE001
                meta_report = {"error": exc.__class__.__name__}
            print(f"[META] {json.dumps(meta_report, ensure_ascii=False)}")

            try:
                globals_report = page.evaluate(GLOBALS_JS)
            except Exception as exc:  # noqa: BLE001
                globals_report = {"error": exc.__class__.__name__}
            print(f"[GLOBALS] {json.dumps(globals_report, ensure_ascii=False)}")

            try:
                hunt_report = page.evaluate(COORDINATE_HUNT_JS)
            except Exception as exc:  # noqa: BLE001
                hunt_report = {"error": exc.__class__.__name__}
            print(f"[HUNT] seeds={json.dumps((hunt_report or {}).get('seeds'), ensure_ascii=False)} "
                  f"visited={(hunt_report or {}).get('visited')} "
                  f"truncated={(hunt_report or {}).get('truncated')}")
            for hit in (hunt_report or {}).get("hits") or []:
                print(f"[HUNT hit] {json.dumps(hit, ensure_ascii=False)}")

            # 起播状态（只读）：暂停时才按 Space（禁盲 toggle）
            video_state = page.evaluate(r"""() => {
              const videos = [...document.querySelectorAll('video')];
              const area = (v) => { const r = v.getBoundingClientRect(); return r.width * r.height; };
              const target = videos.filter((v) => area(v) > 0).sort((a, b) => area(b) - area(a))[0];
              if (!target) return {found: false, videos: videos.length};
              return {found: true, paused: target.paused, t: target.currentTime,
                      ready: target.readyState, videos: videos.length};
            }""")
            print(f"[VIDEO] {json.dumps(video_state, ensure_ascii=False)}")
            if args.play and isinstance(video_state, dict) and video_state.get("found") \
                    and video_state.get("paused"):
                page.keyboard.press("Space")
                page.wait_for_timeout(1_500)
                print("[PLAY] pressed native Space once (was paused)")

            # 1) 零输入静置之后的标记（用户视角的「控件已收回」）
            page.wait_for_timeout(1_000)
            idle = marker_report(page, "IDLE")

            # 2) 真实位移唤出控件
            page.mouse.move(40, 40)
            page.wait_for_timeout(200)
            metrics = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
            page.mouse.move(float(metrics.get("w", 1600)) / 2,
                            float(metrics.get("h", 900)) / 2)
            page.wait_for_timeout(1_000)
            revealed = marker_report(page, "REVEALED")

            # 3) 再静置，复查标记是否随控件收回（决定能否零动作读取）
            page.wait_for_timeout(args.fade * 1000)
            faded = marker_report(page, "FADED")

            idle_state = coordinate_state(idle)
            revealed_state = coordinate_state(revealed)
            faded_state = coordinate_state(faded)
            if idle_state["usable"]:
                verdict = "hidden_dom"      # 零动作就能读到 → read_vod 不需要任何动作
            elif revealed_state["usable"]:
                verdict = "reveal_only"     # 必须唤出控件（一次真实位移）才读得到
            else:
                verdict = "none"
            print(f"[VERDICT] coordinate_source={verdict}")
            print(f"[VERDICT] idle_usable={len(idle_state['usable'])} "
                  f"idle_blocked={len(idle_state['blocked'])} "
                  f"revealed_usable={len(revealed_state['usable'])} "
                  f"faded_usable={len(faded_state['usable'])} "
                  f"faded_blocked={len(faded_state['blocked'])}")
            # 半坐标单独可见：`13: E11 …` 的季号是 None、集号是 11（站点省了 T 前缀）
            for name, state in (("idle", idle_state), ("revealed", revealed_state),
                                ("faded", faded_state)):
                if state["usable"]:
                    print(f"[VERDICT] {name} coordinates="
                          f"{[item['coordinates'] for item in state['usable']][:6]}")

            # 4) 生产读取路径：控件已收回时给一次动作预算（`advance_episode` 就是这么调的）。
            # 这是「切集落地能不能拿到 T/E」的直接证据，不能靠唤出态的手动普查代替。
            budget_read = read_vod(
                page, reveal=lambda: hover_visible_player(page, settle_ms=300))
            title_bug_evidence = (budget_read.evidence or {}).get("title_bug") or {}
            print(f"[VOD-REVEAL] source={budget_read.source} "
                  f"coordinates={budget_read.coordinates} "
                  f"episode_title={budget_read.episode_title!r} "
                  f"reveal_calls={title_bug_evidence.get('reveal_calls')} "
                  f"subtitle={title_bug_evidence.get('subtitle')!r}")
            # 事后工具箱：控件已被唤出，再零动作读一次作为对照（两次应得出同一坐标）
            again = read_vod(page)
            print(f"[VOD-NOW] source={again.source} coordinates={again.coordinates} "
                  f"reveal_calls={(again.evidence.get('title_bug') or {}).get('reveal_calls')}")

            SHOTS_DIR.mkdir(exist_ok=True)
            path = SHOTS_DIR / EVIDENCE_JSON
            path.write_text(json.dumps({
                "url": page.url,
                "census_raw": census,
                "player_metadata": meta,
                "dom_raw": dom,
                "vod_payload": info.to_payload(),
                "vod_evidence": info.evidence,
                "meta": meta_report,
                "globals": globals_report,
                "coordinate_hunt": hunt_report,
                "video_state": video_state,
                "markers": {"idle": idle, "revealed": revealed, "faded": faded},
                "verdict": {"coordinate_source": verdict,
                            "idle_usable": idle_state["usable"],
                            "idle_blocked": idle_state["blocked"],
                            "revealed_usable": revealed_state["usable"],
                            "faded_usable": faded_state["usable"],
                            "budget_read": budget_read.to_payload(),
                            "budget_read_title_bug": title_bug_evidence,
                            "now_read": again.to_payload()},
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[INFO] evidence json -> {path}")
            if not info.readable:
                print("[WARN] readable=False：evaluate 抛错（页面导航/关闭），"
                      "重跑或延长 --settle")
                return 1
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
