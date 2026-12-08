"""实机：现有 Netflix / Disney+ 浮层抑制能否直接用在 Prime Video 播放页。

回答两件事，都走 CDP/DOM 数值（DRM 画面是黑帧，截图只用来看 HTML 控件）：

  1. 原样调用两套生产函数（选择器与注入点都不改）时，Prime 播放器控件有没有被藏住；
  2. 控件在不在 shadow root 里、和字幕/正片是不是分开的容器——决定 Netflix 那种
     ``document.head`` + ``opacity:0`` 的机制能不能换选择器后复用。

用法：
  python tools/probe_aws_overlay_reuse.py --browser edge
      打开播放器，注入透明样式后**停住**。窗口不会自己关。
      终端里按 Enter 才撤除样式并关闭；输入 s 再 Enter 可在藏住/露出之间切换。
  python tools/probe_aws_overlay_reuse.py --browser edge --measure
      旧的自动普查：注入、截图、写 JSON，然后立刻关窗。看不到停留效果。

证据（仅 ``--measure``）：``shots/aws-overlay-reuse.json``。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Page, sync_playwright
from playwright.sync_api import Error as PlaywrightError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from aws_vod import read_vod  # noqa: E402
from providers import get_provider  # noqa: E402
from pv_browser import SHOTS_DIR, launch, viewing_profile  # noqa: E402
from pv_page import (  # noqa: E402
    click_trigger,
    dismiss_consent,
    feature_state,
    find_play_trigger,
    read_state,
    shot,
    signed_out,
)
from pv_seek import reveal_controls  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URLS = (
    "https://www.primevideo.com/detail/0K16R3PLUFGC2JUE457C26O4OD",
    "https://www.primevideo.com/detail/0K94N2UBORZCLPIC46VTJQ093E",
    "https://www.primevideo.com/detail/0TTWBS3A3U82VWCID011BJHQC4",
)
PROBE_STYLE_ID = "pv-controls-transparent-probe-aws"
# 实机确认过的稳定容器：包住标题和全部按钮，不包含正片 <video>。
LOOK_SELECTOR = ".atvwebplayersdk-player-container"
NETFLIX_SELECTORS = (
    '[data-uia="controls-standard"]',
    '[data-uia="control-nav-back"]',
    '[data-uia="control-flag"]',
)
DISNEY_SELECTORS = (
    ".controls-footer",
    '[data-qa="title-bug.area"]',
    '[data-qa="title-bug.container"]',
    '[data-qa~="title-bug.backArrow"]',
    '[data-qa="toggle-mini-player.button-container"]',
)

# 普查 + 注入后读数共用。shadow 收集与 Disney 注入脚本同一套 BFS，root 0 是 document。
CENSUS_JS = r"""(args) => {
  const netflix = args.netflix;
  const disney = args.disney;
  const roots = [document];
  for (let index = 0; index < roots.length; index += 1) {
    for (const el of roots[index].querySelectorAll('*')) {
      if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
    }
  }
  const rootOf = (node) => {
    for (let index = 0; index < roots.length; index += 1) {
      if (roots[index] === node) return index;
    }
    const owner = node.getRootNode ? node.getRootNode() : null;
    for (let index = 0; index < roots.length; index += 1) {
      if (roots[index] === owner) return index;
    }
    return -1;
  };
  const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  const clsOf = (el) => (typeof el.className === 'string' ? clean(el.className) : '');
  const style = (el) => { try { return getComputedStyle(el); } catch (error) { return null; } };
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)];
  };
  const videos = [...document.querySelectorAll('video')];
  const feature = videos
    .filter((v) => (v.duration || 0) > 300 && !v.muted)
    .sort((a, b) => (b.duration || 0) - (a.duration || 0))[0]
    || videos.filter((v) => v.clientWidth * v.clientHeight > 100000)[0]
    || null;
  const countIn = (selector) => {
    let matched = 0;
    const samples = [];
    for (let index = 0; index < roots.length; index += 1) {
      let found = [];
      try { found = [...roots[index].querySelectorAll(selector)]; } catch (error) { found = []; }
      matched += found.length;
      for (const el of found.slice(0, 2)) {
        const cs = style(el);
        samples.push({root: index, tag: el.tagName.toLowerCase(), cls: clsOf(el).slice(0, 80),
                      opacity: cs ? cs.opacity : null, rect: rectOf(el)});
      }
    }
    return {selector, matched, samples};
  };
  const player = document.querySelector('#dv-web-player, [id*="dv-web-player"], .dv-player-fullscreen')
    || (feature ? feature.parentElement : null);
  let shadowInPlayer = 0;
  if (player) {
    const stack = [player];
    for (let index = 0; index < stack.length; index += 1) {
      for (const el of stack[index].querySelectorAll('*')) {
        if (el.shadowRoot) { shadowInPlayer += 1; stack.push(el.shadowRoot); }
      }
    }
  }
  const inputs = [...document.querySelectorAll('input')].filter((el) => {
    const r = el.getBoundingClientRect();
    return r.width > 150 && r.height > 0 && r.height <= 16;
  });
  const scrubber = inputs.sort((a, b) => b.getBoundingClientRect().width - a.getBoundingClientRect().width)[0] || null;
  const isCaption = (el) => /caption|subtitle|timed-?text|ttml/i.test(
    clsOf(el) + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || ''));
  const brief = (el) => {
    const cs = style(el);
    return {
      tag: el.tagName.toLowerCase(),
      id: el.id || null,
      cls: clsOf(el).slice(0, 180),
      testid: el.getAttribute('data-testid'),
      role: el.getAttribute('role'),
      aria: clean(el.getAttribute('aria-label')).slice(0, 80),
      rect: rectOf(el),
      opacity: cs ? cs.opacity : null,
      display: cs ? cs.display : null,
      pointerEvents: cs ? cs.pointerEvents : null,
      inShadow: rootOf(el) > 0,
      root: rootOf(el),
      text: clean(el.textContent).slice(0, 60),
    };
  };
  const chain = [];
  if (scrubber) {
    let node = scrubber;
    for (let depth = 0; node && depth < 14; depth += 1) {
      const row = brief(node);
      row.containsVideo = Boolean(feature && node.contains(feature));
      row.buttons = node.querySelectorAll('button, [role="button"]').length;
      row.captionDescendants = [...node.querySelectorAll('*')].filter(isCaption).length;
      chain.push(row);
      node = node.parentElement;
    }
  }
  const hitOf = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const x = r.x + r.width / 2;
    const y = r.y + r.height / 2;
    const top = document.elementFromPoint(x, y);
    if (!top) return {x: Math.round(x), y: Math.round(y), hit: null};
    return {x: Math.round(x), y: Math.round(y),
            hit: (top.getAttribute('data-testid') || top.getAttribute('aria-label')
                  || clsOf(top).slice(0, 80) || top.tagName).slice(0, 100),
            hitSelf: top === el || el.contains(top)};
  };
  const captions = [];
  for (const el of document.querySelectorAll('body *')) {
    if (!isCaption(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 2 && r.height < 2 && !clean(el.textContent)) continue;
    captions.push(brief(el));
    if (captions.length >= 8) break;
  }
  const tracks = feature ? [...(feature.textTracks || [])].map((track) => ({
    kind: track.kind, mode: track.mode, label: clean(track.label).slice(0, 40),
    cues: track.cues ? track.cues.length : 0,
  })) : [];
  const chrome = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('[class*="atvwebplayersdk"]')) {
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) continue;
    const token = clsOf(el).split(' ').find((item) => item.indexOf('atvwebplayersdk') === 0) || '';
    const key = token + '@' + Math.round(r.width) + 'x' + Math.round(r.height);
    if (!token || seen.has(key)) continue;
    seen.add(key);
    chrome.push({cls: token, tag: el.tagName.toLowerCase(), rect: rectOf(el),
                 text: clean(el.innerText || el.textContent).slice(0, 40),
                 opacity: (style(el) || {}).opacity || null});
    if (chrome.length >= 40) break;
  }
  // 底部控件条：进度条往上第一个「包住按钮、不包住正片、高度像一条栏」的祖先。
  let candidate = null;
  for (const row of chain) {
    const h = row.rect[3];
    if (row.containsVideo || row.captionDescendants) continue;
    if (h < 36 || h > 280 || row.rect[2] < 400) continue;
    if (row.buttons < 1) continue;
    const classes = (row.cls || '').split(' ').filter(Boolean);
    const token = classes.find((item) => item.indexOf('atvwebplayersdk') === 0)
      || classes.find((item) => item.length > 6);
    let selector = null;
    if (token && window.CSS && CSS.escape) selector = '.' + CSS.escape(token);
    else if (row.testid) selector = '[data-testid="' + row.testid.replace(/"/g, '') + '"]';
    else if (row.id && window.CSS && CSS.escape) selector = '#' + CSS.escape(row.id);
    candidate = {cls: row.cls, token: token || null, selector: selector, rect: row.rect,
                 buttons: row.buttons, captionDescendants: row.captionDescendants,
                 inShadow: row.inShadow, root: row.root, testid: row.testid, id: row.id};
  }
  const opaqueSdk = [...document.querySelectorAll('[class*="atvwebplayersdk"]')]
    .filter((el) => { const cs = style(el); return cs && cs.opacity === '0'; }).length;
  return {
    viewport: {w: innerWidth, h: innerHeight},
    shadowRoots: roots.length - 1,
    shadowRootsInPlayer: shadowInPlayer,
    iframes: document.querySelectorAll('iframe').length,
    player: player ? {id: player.id || null, cls: clsOf(player).slice(0, 160), rect: rectOf(player)} : null,
    video: feature ? {rect: rectOf(feature), opacity: (style(feature) || {}).opacity || null,
                      dur: isFinite(feature.duration) ? Math.round(feature.duration) : null,
                      t: Math.round(feature.currentTime * 100) / 100,
                      paused: feature.paused, ready: feature.readyState} : null,
    scrubber: scrubber ? {...brief(scrubber), value: scrubber.value, hit: hitOf(scrubber)} : null,
    chain,
    captions,
    tracks,
    chrome,
    candidate,
    netflix: netflix.map(countIn),
    disney: disney.map(countIn),
    opaqueSdk,
    probeStyle: Boolean(document.getElementById('pv-controls-transparent-probe-aws')),
    netflixStyle: Boolean(document.getElementById('pv-controls-transparent')),
  };
}"""


def _public_url(url: str | None) -> str | None:
    """证据里只留主机和路径，去掉 query。"""
    if not url:
        return None
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def _vod_brief(page: Page) -> dict[str, Any]:
    """清单坐标。播放器浮层透明不应改 hero；用来确认抑制没有误伤身份读取。"""
    info = read_vod(page)
    return {
        "readable": info.readable,
        "source": info.source,
        "season": info.season,
        "episode": info.episode,
        "content_id": info.content_id,
        "series_title": info.series_title,
    }


def _feature_brief(page: Page) -> dict[str, Any] | None:
    feature = feature_state(read_state(page))
    if not feature:
        return None
    return {"t": feature.get("t"), "dur": feature.get("dur"), "paused": feature.get("paused"),
            "ready": feature.get("ready"), "size": feature.get("size")}


def _census(page: Page) -> dict[str, Any]:
    return page.evaluate(CENSUS_JS, {"netflix": list(NETFLIX_SELECTORS), "disney": list(DISNEY_SELECTORS)})


def _ensure_controls(page: Page) -> None:
    """唤出底部控件。站点在指针静止后会收回，测量前各唤一次。"""
    reveal_controls(page, (0.5, 0.55))
    census = _census(page)
    if census.get("scrubber") is None:
        reveal_controls(page, (0.5, 0.97))


def _start_playback(page: Page, url: str) -> dict[str, Any] | None:
    """打开详情页并等到正片在播。未登录或无片源返回 None，调用方换下一条 URL。"""
    print(f"[INFO] goto {_public_url(url)}")
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_timeout(2_000)
    dismiss_consent(page)
    deadline = time.monotonic() + 50
    clicked = False
    while time.monotonic() < deadline:
        state = read_state(page)
        if state and signed_out(state):
            print(f"[FAIL] signed out at {_public_url(state.get('url'))}")
            return None
        feature = feature_state(state)
        if feature and (feature.get("ready") or 0) >= 2 and (feature.get("dur") or 0) > 300:
            print(f"[INFO] feature {json.dumps(feature, ensure_ascii=False)}")
            return state
        message = (state or {}).get("playerMessage")
        if message and "disponible" in message.lower():
            print(f"[WARN] content unavailable: {message}")
            return None
        if not clicked:
            trigger, label = find_play_trigger(page)
            if trigger is not None:
                print(f"[INFO] play trigger: {label!r} via {click_trigger(page, trigger)}")
                clicked = True
        page.wait_for_timeout(2_000)
    print("[WARN] feature did not start on this url")
    return None


SDK_JS = r"""() => {
  const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  const rectOf = (el) => {
    const r = el.getBoundingClientRect();
    return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)];
  };
  const ownOpacity = (el) => {
    try { return getComputedStyle(el).opacity; } catch (error) { return null; }
  };
  const ancestorOpacity = (el) => {
    let node = el;
    for (let step = 0; node && step < 14; step += 1) {
      if (ownOpacity(node) === '0') return {hidden: true, by: node.id || String(node.className || '').slice(0, 80)};
      node = node.parentElement;
    }
    return {hidden: false, by: null};
  };
  const video = [...document.querySelectorAll('video')]
    .filter((v) => (v.duration || 0) > 300 && !v.muted)
    .sort((a, b) => (b.duration || 0) - (a.duration || 0))[0] || null;
  const rows = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('[class*="atvwebplayersdk"], [id*="atvwebplayersdk"]')) {
    const key = (el.id || '') + '|' + String(el.className || '').slice(0, 120);
    if (seen.has(key)) continue;
    seen.add(key);
    const r = el.getBoundingClientRect();
    rows.push({
      tag: el.tagName.toLowerCase(),
      id: el.id || null,
      cls: clean(el.className).slice(0, 160),
      aria: clean(el.getAttribute('aria-label')).slice(0, 80),
      rect: rectOf(el),
      shown: r.width >= 2 && r.height >= 2,
      opacity: ownOpacity(el),
      ancestorHidden: ancestorOpacity(el).hidden,
      containsVideo: Boolean(video && el.contains(video)),
      text: clean(el.innerText || '').slice(0, 60),
    });
  }
  const titleHits = [];
  for (const el of document.querySelectorAll('#dv-web-player *')) {
    if (el.children.length) continue;
    const text = clean(el.textContent);
    if (!text || text.length > 80) continue;
    if (!/reacher|temporada|\bT\d+\b|\bE\d+\b/i.test(text)) continue;
    titleHits.push({tag: el.tagName.toLowerCase(), id: el.id || null,
                    cls: clean(el.className).slice(0, 120), text: text,
                    ancestorHidden: ancestorOpacity(el).hidden});
    if (titleHits.length >= 8) break;
  }
  return {
    sdk: rows,
    titles: titleHits,
    videoAncestorHidden: video ? ancestorOpacity(video) : null,
    videoOwnOpacity: video ? ownOpacity(video) : null,
  };
}"""


def _inject_probe(page: Page, selector: str) -> None:
    """按 Netflix 的机制把一条 opacity:0 写进 document.head（选择器换成普查到的那条）。"""
    css = f"{selector} {{ opacity: 0 !important; }}"
    page.evaluate(
        "([css, id]) => {"
        "  let el = document.getElementById(id);"
        "  if (!el) { el = document.createElement('style'); el.id = id; document.head.appendChild(el); }"
        "  el.textContent = css;"
        "}",
        [css, PROBE_STYLE_ID])


def _remove_probe(page: Page) -> None:
    page.evaluate(
        "(id) => { const el = document.getElementById(id); if (el) el.remove(); }",
        PROBE_STYLE_ID)


def _cleanup(page: Page) -> None:
    """撤掉两套生产样式和本探针的样式。失败也继续，避免把透明样式留在页面上。"""
    for name in ("netflix", "disneyplus"):
        toggle = get_provider(name).set_overlay_hidden
        if toggle is None:
            continue
        try:
            toggle(page, False)
        except PlaywrightError as exc:
            print(f"[WARN] remove {name} style failed: {exc.__class__.__name__}")
    try:
        _remove_probe(page)
    except PlaywrightError as exc:
        print(f"[WARN] remove probe style failed: {exc.__class__.__name__}")


def _effect(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """比较注入前后：选择器有没有命中、进度条透明度/几何/命中有没有变。"""
    def matched(rows: list[dict[str, Any]] | None) -> int:
        return sum(int(row.get("matched") or 0) for row in (rows or []))

    scrub_before = before.get("scrubber") or {}
    scrub_after = after.get("scrubber") or {}
    return {
        "netflix_matched": matched(after.get("netflix")),
        "disney_matched": matched(after.get("disney")),
        "scrubber_opacity_before": scrub_before.get("opacity"),
        "scrubber_opacity_after": scrub_after.get("opacity"),
        "scrubber_rect_same": scrub_before.get("rect") == scrub_after.get("rect") and bool(scrub_after),
        "scrubber_hit_same": (scrub_before.get("hit") or {}).get("hit") == (scrub_after.get("hit") or {}).get("hit"),
        "video_opacity_after": (after.get("video") or {}).get("opacity"),
        "opaque_sdk_before": before.get("opaqueSdk"),
        "opaque_sdk_after": after.get("opaqueSdk"),
        "captions_after": [
            {"cls": row.get("cls"), "opacity": row.get("opacity"), "rect": row.get("rect")}
            for row in (after.get("captions") or [])
        ],
    }


def _hold_visible(page: Page, selector: str) -> None:
    """注入后停住，直到终端里按 Enter。输入 s 在藏住和露出之间切换。"""
    hidden = True
    _inject_probe(page, selector)
    print()
    print("[LOOK] 播放器保持打开，样式已经注入，这次不会自动关窗。")
    print(f"[LOOK] 选择器 {selector} {{ opacity: 0 }}")
    print("[LOOK] 现在画面上不应再看到标题、关闭、进度条和暂停键。正片继续播。")
    print("[LOOK] 在这个终端输入 s 再按 Enter：藏住 / 露出 切换，用来对比。")
    print("[LOOK] 直接按 Enter：撤掉样式并关闭窗口。")
    while True:
        try:
            line = input("[LOOK] > ").strip().lower()
        except EOFError:
            print("[LOOK] 终端没有输入，撤除并关闭。")
            break
        if line == "s":
            if hidden:
                _remove_probe(page)
                _ensure_controls(page)
                hidden = False
                print("[LOOK] 已撤除。标题和进度条应重新出现。再输入 s 可藏回去。")
            else:
                _ensure_controls(page)
                _inject_probe(page, selector)
                hidden = True
                print("[LOOK] 已重新透明。控件还在页面上，只是看不见。")
            continue
        break
    _remove_probe(page)


def main() -> int:
    """默认停在打开的播放器上给人看；``--measure`` 才跑自动普查并关窗。"""
    parser = argparse.ArgumentParser(description="Prime Video 浮层抑制复用实机校验")
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--url", action="append", default=None)
    parser.add_argument("--measure", action="store_true",
                        help="自动普查并立刻关窗（看不到停留效果）")
    args = parser.parse_args()
    urls = tuple(args.url) if args.url else DEFAULT_URLS

    aws = get_provider("aws")
    netflix_toggle = get_provider("netflix").set_overlay_hidden
    disney_toggle = get_provider("disneyplus").set_overlay_hidden
    report: dict[str, Any] = {
        "browser": args.browser,
        "aws_set_overlay_hidden": aws.set_overlay_hidden is not None,
        "aws_suppress_from_open": aws.suppress_overlay_from_open,
        "aws_overlay_refresh_seconds": aws.overlay_refresh_seconds,
    }
    SHOTS_DIR.mkdir(exist_ok=True)

    with sync_playwright() as playwright:
        context = launch(playwright, browser=args.browser, native_window=True)
        page = None
        try:
            report["viewing_profile"] = viewing_profile(context)
            page = context.pages[0] if context.pages else context.new_page()
            started = None
            used = None
            for url in urls:
                started = _start_playback(page, url)
                if started is not None:
                    used = url
                    break
            if started is None:
                report["error"] = "playback_not_started"
                _write(report)
                return 1
            if not args.measure:
                _ensure_controls(page)
                feature = _feature_brief(page)
                print(f"[LOOK] 正片已起播 {json.dumps(feature, ensure_ascii=False)}")
                print("[LOOK] 先看两秒带控件的画面，然后藏起来。")
                page.wait_for_timeout(2_000)
                _hold_visible(page, LOOK_SELECTOR)
                return 0
            report["url"] = _public_url(page.url)
            report["entry"] = _public_url(used)
            _ensure_controls(page)
            baseline = _census(page)
            report["baseline"] = _shrink(baseline)
            report["vod_before"] = _vod_brief(page)
            report["feature_before"] = _feature_brief(page)
            shot(page, "aws-overlay-revealed")
            print(f"[CENSUS] shadowRoots={baseline.get('shadowRoots')} "
                  f"inPlayer={baseline.get('shadowRootsInPlayer')} "
                  f"scrubber={'yes' if baseline.get('scrubber') else 'no'} "
                  f"captions={len(baseline.get('captions') or [])}")

            _ensure_controls(page)
            before_netflix = _census(page)
            report["netflix_call"] = netflix_toggle(page, True)
            after_netflix = _census(page)
            report["netflix_effect"] = _effect(before_netflix, after_netflix)
            netflix_toggle(page, False)
            report["netflix_removed"] = not _census(page).get("netflixStyle")

            _ensure_controls(page)
            before_disney = _census(page)
            report["disney_call"] = disney_toggle(page, True)
            after_disney = _census(page)
            report["disney_effect"] = _effect(before_disney, after_disney)
            disney_toggle(page, False)

            candidate = baseline.get("candidate") or {}
            selector = candidate.get("selector")
            report["candidate"] = candidate or None
            if selector and not candidate.get("inShadow"):
                _ensure_controls(page)
                before_probe = _census(page)
                _inject_probe(page, selector)
                after_probe = _census(page)
                shot(page, "aws-overlay-opacity")
                report["probe_selector"] = selector
                report["probe_effect"] = _effect(before_probe, after_probe)
                report["probe_effect"]["scrubber_hidden"] = (
                    (after_probe.get("scrubber") or {}).get("opacity") == "0")
                report["probe_effect"]["video_still_opaque"] = (
                    (after_probe.get("video") or {}).get("opacity") not in (None, "0"))
                report["probe_effect"]["controls_visible"] = get_provider("aws").controls_visible(page)
                report["vod_during"] = _vod_brief(page)
                report["feature_during"] = _feature_brief(page)
                _remove_probe(page)
                restored = _census(page)
                report["probe_restored_opacity"] = (restored.get("scrubber") or {}).get("opacity")
            else:
                report["probe_selector"] = None
                report["probe_skipped"] = (
                    "candidate_in_shadow" if candidate.get("inShadow") else "no_light_dom_candidate")

            _ensure_controls(page)
            report["sdk"] = page.evaluate(SDK_JS)
            container = ".atvwebplayersdk-player-container"
            _inject_probe(page, container)
            report["container_selector"] = container
            report["container_during"] = page.evaluate(SDK_JS)
            shot(page, "aws-overlay-player-container")
            report["container_controls_visible"] = get_provider("aws").controls_visible(page)
            report["vod_container"] = _vod_brief(page)
            report["feature_container"] = _feature_brief(page)
            _remove_probe(page)
            restored_sdk = page.evaluate(SDK_JS)
            report["container_restored_video_opacity"] = restored_sdk.get("videoOwnOpacity")

            _cleanup(page)
            _write(report)
            _print_verdict(report)
            return 0
        finally:
            if page is not None:
                try:
                    _cleanup(page)
                except Exception:
                    pass
            context.close()


def _shrink(census: dict[str, Any]) -> dict[str, Any]:
    """落盘时丢掉过长的祖先链原文，保留能复核结论的字段。"""
    kept = dict(census)
    kept["chain"] = [
        {"tag": row.get("tag"), "cls": row.get("cls"), "rect": row.get("rect"),
         "opacity": row.get("opacity"), "inShadow": row.get("inShadow"),
         "containsVideo": row.get("containsVideo"), "buttons": row.get("buttons"),
         "captionDescendants": row.get("captionDescendants")}
        for row in (census.get("chain") or [])
    ]
    return kept


def _write(report: dict[str, Any]) -> None:
    path = SHOTS_DIR / "aws-overlay-reuse.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[JSON] {path}")


def _print_verdict(report: dict[str, Any]) -> None:
    """把复用结论打到 stdout，细节在 JSON。"""
    netflix = report.get("netflix_effect") or {}
    disney = report.get("disney_effect") or {}
    probe = report.get("probe_effect") or {}
    print("\n[RESULT]")
    print(f"  aws capability wired : {report.get('aws_set_overlay_hidden')}")
    print(f"  netflix selectors hit: {netflix.get('netflix_matched')} "
          f"scrubber opacity {netflix.get('scrubber_opacity_before')} -> {netflix.get('scrubber_opacity_after')}")
    print(f"  disney selectors hit : {disney.get('disney_matched')} "
          f"call={json.dumps(report.get('disney_call'), ensure_ascii=False)}")
    print(f"  shadow roots         : {(report.get('baseline') or {}).get('shadowRoots')} "
          f"(in player {(report.get('baseline') or {}).get('shadowRootsInPlayer')})")
    if probe:
        print(f"  head opacity on {report.get('probe_selector')}: "
              f"scrubber_hidden={probe.get('scrubber_hidden')} "
              f"rect_same={probe.get('scrubber_rect_same')} "
              f"hit_same={probe.get('scrubber_hit_same')} "
              f"video_opaque={probe.get('video_still_opaque')} "
              f"controls_visible={probe.get('controls_visible')} "
              f"restored={report.get('probe_restored_opacity')}")
    during = report.get("container_during") or {}
    if during:
        hidden = [row.get("id") or row.get("cls") for row in during.get("sdk") or []
                  if row.get("shown") and row.get("ancestorHidden")]
        print(f"  player-container trial: video_opacity={during.get('videoOwnOpacity')} "
              f"video_ancestor={during.get('videoAncestorHidden')} "
              f"titles={json.dumps(during.get('titles'), ensure_ascii=False)} "
              f"hidden_shown={hidden[:12]}")
    else:
        print(f"  head-injection trial : skipped ({report.get('probe_skipped')})")


if __name__ == "__main__":
    sys.exit(main())
