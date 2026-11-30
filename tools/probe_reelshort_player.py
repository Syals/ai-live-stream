"""诊断：ReelShort（reelshort.com）能不能像 Netflix 一样靠注入控制播放。

背景（2026-11 静态取证，未实机）：站点是 Next.js，播放器是 xgplayer（`.xgplayer*`
DOM 类名），SDK 实例挂在裸全局 ``window.playerSDK`` 上、页面侧读它取 ``.player``。
web 产物里 **没有任何 EME 调用**（``widevine`` / ``fairplay`` / ``requestMediaKeySystemAccess``
/ ``MediaKeys`` / ``m3u8`` 全为 0 命中），每集 ``play_info`` 是 528 字节密文（零公共前缀、
每集独立 IV、熵 7.5+），说明是「URL 保密 + 付费墙」而不是 DRM。所以控制面问题不是
「能不能解 DRM」，而是：**元素接口和 window.playerSDK 上到底有没有可用的控制方法，
以及「下一集」由谁驱动**（站点自动连播还是按钮）。

本探针回答五件事（判据全部是 CDP 数值，不用像素）：

  T1 播放页与身份：URL 形态、``<video>`` 普查（穿透 open shadow root）、正片几何/时长、身份字段
  T2 元素注入控制：``<video>.pause()`` / ``.play()`` 是否生效、是否唤出控件（零鼠标）
  T3 播放器对象普查：``window.playerSDK`` 形状、``.player`` 上的方法表与 ``length``、
     是否就是 xgplayer 实例（``player.root === .xgplayer``）
  T4 续集取证：播放器区按钮普查 + 打分、集清单 DOM、``--at-end`` 时观察站点是否自行连播
  T5 EME 复核：``pv_browser.widevine_report``，把「web 端没有 Widevine/FairPlay」
     从静态推断升级成运行时实证

边界（与仓库规矩一致）：
  - 零样式注入、零行为脚本注入、不改页面源码；只用 ``page.evaluate`` 读 DOM、
    调站点自己的元素/播放器对象方法。
  - 起播本来就是人工流程（登录/选片/点播放），``--auto-start`` 只是原生 Space/点击兜底。
  - **不碰** ``play_info`` 密文、不抓 m3u8、不解密：本探针只回答「控制是否可行」。

用法：
  python tools/probe_reelshort_player.py                      # 打开首页，人工登录并点播放后回车
  python tools/probe_reelshort_player.py --url "<播放页>"      # 直接进播放页（需已有登录态）
      [--browser chrome] [--settle 15] [--auto-start]
      [--probe-player-object] [--at-end] [--out shots/reelshort-player.json]

输出：``shots/reelshort-player.json``（全量证据）+ ``shots/reelshort-player.png``（截图）。

实机取证结果（2026-11-26，本机 Chrome 158 + 持久化 profile，两页各跑一轮，证据
``shots/reelshort-player.json`` / ``shots/reelshort-episode.json``）：

  - 真实集播页 URL：``/episodes/episode-<N>-<series-slug>-<24hex bookId>-<10位 chapterId>``
    （可带 ``?play_time=<n>``）；``/movie/<slug>-<24hex>`` 是**剧集详情页·嵌入播放器**，
    不是集播页。早先按 ``/movie/`` 写下的“播放页”假设因此被纠正。
  - 正片 ``<video>`` 在**主框架**内（无独立 iframe），尺寸 388x691，三页都是这一个。
  - 元素接口：``video.pause()`` → ``paused=true``（3.183 → 冻结），``video.play()`` →
    位置推进（10.48 → 11.46），**两条都成立，零鼠标**。
  - ``window.playerSDK`` 存在（15 个键：``player``/``playerContainer``/``mountingDom``/
    ``sdkPlugins``/``playerData``…），``playerSDK.player`` **就是 xgplayer 实例**
    （``player.root === .xgplayer``）；方法表：``play``/``pause``/``seek(2)``/``on``/``off``/
    ``emit``/``switchURL(2)``/``reload``/``destroy``/``start(1)``。调它的 ``pause``/``play``
    同样生效（与 ``providers.NETFLIX_PLAYER_PLAY_JS`` 同构）。**没有** ``next`` 之类切集方法。
  - 站点自己 **0 次** ``requestMediaKeySystemAccess``、**0 个** ``encrypted`` 事件 →
    ``site_drm=no``。注意 ``pv_browser.widevine_report`` 自己会调两次，必须先快照，
    否则探针会把自己算成站点（首版就这样误报过 ``site_drm=yes``）。
  - **片尾自动连播成立**：``/movie/`` 那轮把时钟推到片尾，10.2 秒后 URL 从
    ``...episode-1-...`` 换到 ``...episode-2-...`` 且新集从 ``t=1.16`` 继续播 →
    站点自己切集，页面上**没有**「下一集」按钮（``next_candidates=0``）。切集入口是
    播放器右侧的集页签（``EpisodePage_tabs_box__aoOUL``，``aria="Episode N"``，
    实机抓到 12 个节点）——下一轮接入 provider 时要用它，而不是找 next 按钮。
  - 播放起手是馆控策略：站点自动播时 ``muted=true``；``--auto-start`` 实测靠点站点
    自己的播放键成功（``auto_start=click``），原生 Space 在本页不起作用。
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import find_scrubber_deep, read_player  # noqa: E402
from pv_browser import SHOTS_DIR, launch, widevine_report  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HOME_URL = "https://www.reelshort.com/"

# 剧集 URL 的 book_id 形态：24 位小写 hex（实测 /movie/do-me-over-6397ddc3c94f6e46282ef803）
BOOK_ID_RE = re.compile(r"-([0-9a-f]{24})$")
# 集播页段的形态（实机取证 2026-11-26）：
#   /episodes/episode-2-before-we-break-playing-dirty-<24hex bookId>-<10位 chapterId>
BOOK_TOKEN_RE = re.compile(r"(?:^|-)([0-9a-f]{24})(?:-|$)")
EPISODE_PREFIX_RE = re.compile(r"^episode-(\d+)(?:-|$)", re.IGNORECASE)
CHAPTER_TOKEN_RE = re.compile(r"-([a-z0-9]{10})$")
# 已知路由前缀（_buildManifest.js 的产物：movie / episodes / full-episodes / shelf / tags）
PLAY_ROUTES = ("movie", "episodes", "full-episodes")
LOCALES = {"en", "zh-CN", "zh-TW", "vi", "th", "tr", "ru", "ro", "pt", "es", "fr", "de", "ja", "ko", "id", "ar"}

# 元素接口控制：只动「有画面且占视口 ≥20%」的 <video>。0.2 与 Python 侧 pick_video
# 同一条阈值 —— 两处不一致时，探针会去暂停贴片、却用另一个元素的读数判成败。
ELEMENT_CONTROL_JS = r"""
async ([action]) => {
  const area = (v) => { const r = v.getBoundingClientRect(); return r.width * r.height; };
  const min = window.innerWidth * window.innerHeight * 0.2;
  const videos = [...document.querySelectorAll('video')].filter((v) => area(v) >= min);
  const target = videos.sort((a, b) => area(b) - area(a))[0];
  if (!target) return {ok: false, reason: 'no_visible_video'};
  const before = {paused: target.paused, t: target.currentTime, ready: target.readyState};
  try {
    if (action === 'play') await target.play();
    else target.pause();
  } catch (error) {
    return {ok: false, reason: `${action}_rejected`, error: String((error && error.name) || error),
            before};
  }
  return {ok: true, action, before, paused: target.paused, t: target.currentTime,
          ready: target.readyState, ended: target.ended,
          size: `${target.clientWidth}x${target.clientHeight}`};
}"""

# T3：window.playerSDK 形状普查（只读；不调用任何方法，调用由 --probe-player-object 决定）
SDK_CENSUS_JS = r"""
() => {
  const METHODS = ['play', 'pause', 'seek', 'seekTo', 'currentTime', 'getCurrentTime',
                   'setCurrentTime', 'duration', 'muted', 'volume', 'on', 'off', 'emit',
                   'switchURL', 'reload', 'destroy', 'start', 'stop'];
  const describe = (value) => {
    const out = {type: typeof value, methods: {}, keyCount: 0, keys: []};
    if (!value || (typeof value !== 'object' && typeof value !== 'function')) return out;
    let keys = [];
    try { keys = Object.keys(value); } catch (error) { return out; }
    out.keyCount = keys.length;
    out.keys = keys.slice(0, 40);
    for (const name of METHODS) {
      let v;
      try { v = value[name]; } catch (error) { out.methods[name] = 'throw'; continue; }
      if (typeof v === 'function') out.methods[name] = `fn(${v.length})`;
      else if (v !== undefined) out.methods[name] = typeof v;
    }
    return out;
  };
  const out = {present: false, type: null, keys: [], hasPlayer: false, player: null,
               playerIsXgplayer: null, sdkEqualsPlayer: null, globals: [],
               xgplayerContainers: [], reason: null};
  let sdk;
  try { sdk = window.playerSDK; } catch (error) { out.reason = 'getter_threw'; }
  if (sdk === undefined) { out.reason = out.reason || 'undefined'; return out; }
  out.present = sdk !== null;
  out.type = sdk === null ? 'null' : typeof sdk;
  if (!out.present) return out;
  try { out.keys = Object.keys(sdk).slice(0, 40); } catch (error) { /* proxy 陷阱 */ }
  let player;
  try { player = sdk.player; } catch (error) { out.reason = 'player_getter_threw'; }
  if (player !== undefined && player !== null) {
    out.hasPlayer = true;
    out.player = describe(player);
    out.sdkEqualsPlayer = player === sdk;
    const containers = [...document.querySelectorAll('.xgplayer')];
    out.xgplayerContainers = containers.map((el) => {
      const r = el.getBoundingClientRect();
      return {size: `${Math.round(r.width)}x${Math.round(r.height)}`,
              x: Math.round(r.x), y: Math.round(r.y)};
    });
    let root = null;
    try { root = player.root || null; } catch (error) { root = null; }
    out.playerIsXgplayer = root === null ? null
      : (containers.length ? containers.includes(root) : null);
  }
  const globalKeys = [];
  for (const name of Object.getOwnPropertyNames(window)) {
    if (!/player|sdk|xg|hls|media|video/i.test(name)) continue;
    let value;
    try { value = window[name]; } catch (error) { continue; }
    if (value === undefined) continue;
    globalKeys.push({name, type: typeof value});
    if (globalKeys.length >= 25) break;
  }
  out.globals = globalKeys;
  return out;
}"""

# T3 附加：显式开启时才调播放器对象自己的 pause/play（对应 providers.NETFLIX_PLAYER_PLAY_JS）
SDK_CONTROL_JS = r"""
async ([action]) => {
  const out = {found: false, called: false, reason: null};
  try {
    const sdk = window.playerSDK;
    const player = sdk && sdk.player;
    if (!player) return {...out, reason: 'no_player_object'};
    if (typeof player[action] !== 'function') return {...out, reason: `no_${action}`};
    out.found = true;
    out.length = player[action].length;
    const result = player[action]();
    if (result && typeof result.then === 'function') await result;
    out.called = true;
    if (typeof player.paused === 'boolean') out.paused = player.paused;
  } catch (error) {
    out.reason = String((error && error.name) || error);
  }
  return out;
}"""

# T4：播放器区按钮普查（穿透 open shadow root；带几何与文案，供打分解算）
BUTTON_CENSUS_JS = r"""
() => {
  const out = [];
  const seenRoots = new Set();
  const push = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return;
    const label = (el.getAttribute('aria-label') || el.textContent || '')
      .replace(/\s+/g, ' ').trim();
    const data = {};
    for (const name of (el.getAttributeNames ? el.getAttributeNames() : [])) {
      if (name.startsWith('data-') || name === 'class' || name === 'id') {
        data[name] = String(el.getAttribute(name)).slice(0, 60);
      }
    }
    out.push({tag: el.tagName.toLowerCase(), label: label.slice(0, 60),
              x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2),
              w: Math.round(r.width), h: Math.round(r.height),
              disabled: el.disabled === true, attrs: data});
  };
  const walk = (root) => {
    if (seenRoots.has(root)) return;
    seenRoots.add(root);
    for (const el of root.querySelectorAll('button,[role=button],a[href]')) push(el);
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
  };
  walk(document);
  return out.slice(0, 80);
}"""

# T4：集清单/剧集链接普查（判断「下一集」是按钮还是列表导航）
EPISODE_DOM_JS = r"""
() => {
  const links = [...document.querySelectorAll('a[href]')]
    .filter((a) => /\/movie\//.test(a.getAttribute('href') || ''))
    .map((a) => ({href: a.getAttribute('href').slice(0, 120),
                  label: (a.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 60)}));
  const numbers = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('[class],[aria-label],[data-index]')) {
    const text = (el.textContent || '').trim();
    if (!/^\d{1,3}$/.test(text) || el.children.length > 1) continue;
    const r = el.getBoundingClientRect();
    if (r.width < 8 || r.height < 8) continue;
    const sig = `${text}|${Math.round(r.x)}|${Math.round(r.y)}`;
    if (seen.has(sig)) continue;
    seen.add(sig);
    numbers.push({text, x: Math.round(r.x), y: Math.round(r.y),
                  cls: String(el.className || '').slice(0, 60),
                  aria: el.getAttribute('aria-label')});
    if (numbers.length >= 40) break;
  }
  return {links: links.slice(0, 40), episodeNumbers: numbers,
          xgplayer: [...document.querySelectorAll('.xgplayer')].map((el) => {
            const r = el.getBoundingClientRect();
            return {size: `${Math.round(r.width)}x${Math.round(r.height)}`,
                    x: Math.round(r.x), y: Math.round(r.y)};
          })};
}"""

# T4 --at-end：把元素时钟推到片尾前，观察站点自己会不会连播
AT_END_JS = r"""
([tail]) => {
  const area = (v) => { const r = v.getBoundingClientRect(); return r.width * r.height; };
  const min = window.innerWidth * window.innerHeight * 0.2;
  const videos = [...document.querySelectorAll('video')].filter((v) => area(v) >= min);
  const target = videos.sort((a, b) => area(b) - area(a))[0];
  if (!target) return {ok: false, reason: 'no_visible_video'};
  const duration = target.duration;
  if (!isFinite(duration) || duration <= 0) return {ok: false, reason: 'duration_unusable'};
  const requested = Math.max(0, duration - tail);
  try { target.currentTime = requested; } catch (error) {
    return {ok: false, reason: 'assign_rejected', error: String((error && error.name) || error)};
  }
  return {ok: true, duration, requested, immediate: target.currentTime, ready: target.readyState};
}"""

# T5 站点侧 EME 探测：包一层 ``requestMediaKeySystemAccess`` 并监听 ``encrypted``。
# 这是探针的临时仪表：只记录调用，不改变站点逻辑（仍透传原函数、原返回值）。
# 只能区分「浏览器有这个 CDM」与「站点真的用了它」—— 首版把 ``widevine_report``
# 的可用性当成「站点有 DRM」，在首页就报了 ``eme_absent=false``，那是错的。
EME_PROBE_JS = r"""
() => {
  const existing = window.__pvEmeProbe;
  if (existing) return existing.snapshot();
  const calls = [];
  const original = navigator.requestMediaKeySystemAccess
    ? navigator.requestMediaKeySystemAccess.bind(navigator) : null;
  const encrypted = [];
  const attach = (video) => {
    if (!video || video.__pvEncryptedBound) return;
    video.__pvEncryptedBound = true;
    video.addEventListener('encrypted', (event) => {
      const init = event.initData
        ? Array.from(new Uint8Array(event.initData)).slice(0, 4).map((b) => b.toString(16)).join('')
        : null;
      encrypted.push({initDataType: event.initDataType || null, initDataHead: init});
    });
  };
  [...document.querySelectorAll('video')].forEach(attach);
  const observer = new MutationObserver(() => {
    [...document.querySelectorAll('video')].forEach(attach);
  });
  observer.observe(document.documentElement, {childList: true, subtree: true});
  if (original) {
    navigator.requestMediaKeySystemAccess = function (keySystem, configs) {
      calls.push({keySystem: String(keySystem)});
      return original(keySystem, configs);
    };
  }
  const created = {
    snapshot: () => ({installed: true, requestCalls: calls.slice(0, 20),
                      requestCount: calls.length, encrypted: encrypted.slice(0, 10),
                      encryptedCount: encrypted.length,
                      videoCount: document.querySelectorAll('video').length,
                      mediaKeysSupported: typeof MediaKeys !== 'undefined'}),
  };
  window.__pvEmeProbe = created;
  return created.snapshot();
}"""

# 拒绝词：把「上一集/集清单/分享/下载」这类同区按钮排除在 next 候选之外
REJECT_TOKENS = ("prev", "previous", "back", "list", "share", "download", "unlock",
                 "subscribe", "trailer", "comment", "feedback", "report", "mute",
                 "volume", "setting", "fullscreen", "quality")
NEXT_TOKENS = ("next", "下一集", "下一", "siguiente", "suivant", "nächste", "다음")


def parse_play_url(url: str | None) -> dict[str, Any]:
    """从播放页 URL 解析 (route, locale, book_id, serial)。查不到就是 ``None``，绝不猜。

    实测形态：``/movie/<slug>-<24hex book_id>``；``_buildManifest.js`` 里还存在
    ``/episodes/[slug]`` 与 ``/full-episodes/[...slug]`` 两个路由，其 slug 结构本轮
    未取证，所以 ``serial`` 只从查询参数取（``ep`` / ``episode`` / ``ep_num``）。
    """
    out: dict[str, Any] = {"url": url, "route": None, "locale": None,
                          "bookId": None, "slug": None, "serial": None,
                          "chapterId": None}
    if not url:
        return out
    # 必须用 urlsplit：直接按 "?" 切会把 scheme/host 当成路径段，fragment 也会污染末段，
    # 结果就是 /movie/<slug>-<id>#comments 解析不出 book_id（本文件首版实测踩过）。
    parts = urlsplit(url)
    query = parts.query
    segments = [part for part in parts.path.split("/") if part]
    if segments and segments[0] in LOCALES:
        out["locale"] = segments.pop(0)
    route = next((seg for seg in segments if seg in PLAY_ROUTES), None)
    if route is None:
        return out
    out["route"] = route
    tail = segments[segments.index(route) + 1:]
    if not tail:
        return out
    raw = tail[-1]
    # 集播页：episode-<N>-<slug>-<bookId>-<chapterId>（实机 URL，2026-11-26）
    episode_match = EPISODE_PREFIX_RE.match(raw)
    if episode_match:
        out["serial"] = int(episode_match.group(1))
        raw = raw[episode_match.end():]
    book_match = BOOK_TOKEN_RE.search(raw)
    if book_match:
        out["bookId"] = book_match.group(1)
    chapter_match = CHAPTER_TOKEN_RE.search(raw)
    if chapter_match and chapter_match.group(1) != out["bookId"]:
        out["chapterId"] = chapter_match.group(1)
    # slug = 去掉 bookId / chapterId 与 episode- 前缀后的剩余部分
    slug = raw
    for token in (out["bookId"], out["chapterId"]):
        if token:
            slug = slug.replace(f"-{token}", "")
    out["slug"] = slug.strip("-") or None
    for pair in query.split("&") if query else []:
        key, _, value = pair.partition("=")
        if key in ("ep", "episode", "ep_num") and value.isdigit():
            out["serial"] = int(value)
            break
    return out


def _size_px(value: Any) -> tuple[int, int]:
    """``"1600x900"`` → (1600, 900)；读不出就 (0, 0)。"""
    if not isinstance(value, str) or "x" not in value:
        return (0, 0)
    left, _, right = value.partition("x")
    try:
        return (int(left), int(right))
    except ValueError:
        return (0, 0)


def pick_video(videos: list[dict[str, Any]], viewport: dict[str, Any] | None) -> dict[str, Any] | None:
    """选正片：**不能**用 ``media_probe.feature_video``。

    那是长视频站点的判据（时长 > 300 秒），ReelShort 单集只有 1-3 分钟，用它永远选不中。
    这里按「有画面且面积最大」选，并要求占视口面积 ≥ 20%（贴片/预览都是小尺寸）。
    """
    area_base = 0.0
    if viewport:
        area_base = float(viewport.get("w") or 0) * float(viewport.get("h") or 0)
    best: tuple[float, dict[str, Any]] | None = None
    for video in videos or []:
        width, height = _size_px(video.get("size"))
        area = float(width * height)
        if area <= 0:
            continue
        if area_base and area < area_base * 0.2:
            continue
        if best is None or area > best[0]:
            best = (area, video)
    return best[1] if best else None


def _label_of(candidate: dict[str, Any]) -> str:
    """候选按钮的可判读文案：``label`` 优先，退回 ``aria-label``/``title``。"""
    parts = [candidate.get("label") or ""]
    attrs = candidate.get("attrs") or {}
    for name in ("aria-label", "title"):
        if attrs.get(name):
            parts.append(str(attrs[name]))
    return " ".join(part for part in parts if part).strip().lower()


def score_next_candidate(candidate: dict[str, Any], viewport: dict[str, Any] | None) -> int:
    """给「下一集」候选打分；0 = 不是候选。

    判据参考 ``netflix_episodes.candidate_score``：文案权重最高，其次几何（播放器区右下），
    最后元素类型。命中拒绝词直接 0（``previous`` 与 ``next`` 都出现在同一排控件里）。
    """
    label = _label_of(candidate)
    width, height = _size_px(f"{candidate.get('w')}x{candidate.get('h')}")
    if any(token in label for token in REJECT_TOKENS):
        return 0
    # 没有任何「next」语义的按钮一律不是候选：几何只能加权，不能把一个纯图标按钮
    # 推断成下一集（那样报告里的 next_candidates 就变成猜测）。
    if not any(token in label for token in NEXT_TOKENS):
        return 0
    score = 40
    if viewport:
        view_w = float(viewport.get("w") or 0)
        view_h = float(viewport.get("h") or 0)
        center_x = float(candidate.get("x") or 0)
        center_y = float(candidate.get("y") or 0)
        if view_w and center_x > view_w * 0.55:
            score += 20
        if view_h and center_y > view_h * 0.45:
            score += 15
    if candidate.get("tag") == "button":
        score += 10
    if width and height and width <= 220 and height <= 120:
        score += 5
    if candidate.get("disabled") is True:
        score -= 20
    return max(0, score)


def rank_next_candidates(candidates: list[dict[str, Any]],
                        viewport: dict[str, Any] | None) -> list[dict[str, Any]]:
    """过滤 + 打分 + 排序（高分在前）；只回带分数的候选，便于证据复核。"""
    scored = [(score_next_candidate(c, viewport), c) for c in candidates or []]
    ranked = [{"score": score, **candidate} for score, candidate in scored if score > 0]
    ranked.sort(key=lambda item: -item["score"])
    return ranked


def summarize(report: dict[str, Any]) -> dict[str, Any]:
    """把证据压成判断结论（落盘与 stdout 都用它，避免两处口径不一致）。"""
    pause_block = report.get("inject_pause") or {}
    play_block = report.get("inject_play") or {}
    pause_ok = bool(pause_block.get("ok"))
    play_ok = bool(play_block.get("ok"))
    pause_valid = bool(pause_block.get("valid", True))
    sdk = report.get("sdk_census") or {}
    player = sdk.get("player") or {}
    methods = [name for name, kind in (player.get("methods") or {}).items()
               if isinstance(kind, str) and kind.startswith("fn(")]
    next_block = report.get("next_candidates")
    next_candidates = next_block if isinstance(next_block, list) else []
    # 三件不同的事实，必须分开：
    #   widevine_available —— 浏览器里有这个 CDM（``pv_browser.widevine_report``）
    #   site_eme_requests  —— **站点**解调了 requestMediaKeySystemAccess（探针包层计数）
    #   site_encrypted     —— 真有 CENC 内容（``encrypted`` 事件）
    # 注意：``widevine_report`` 自己会调两次 requestMediaKeySystemAccess，所以它必须在
    # 快照**之后**调，否则探针会把自己算成站点（首版就这样误报过 site_drm=yes）。
    widevine = report.get("widevine") or {}
    widevine_available = any("widevine" in str(value).lower() for value in widevine.values())
    eme = report.get("eme_probe") or {}
    site_eme_calls = int(eme.get("requestCount") or 0)
    site_encrypted = int(eme.get("encryptedCount") or 0)
    key_systems = sorted({str(call.get("keySystem")) for call in (eme.get("requestCalls") or [])
                          if isinstance(call, dict)})
    if site_encrypted:
        site_drm = "yes"
    elif site_eme_calls:
        site_drm = "probe_only"
    else:
        site_drm = "no"
    verdict = []
    if not pause_valid:
        verdict.append("element_pause_skipped")
    else:
        verdict.append("element_control_ok" if (pause_ok and play_ok) else "element_control_failed")
    verdict.append("player_object_found" if sdk.get("hasPlayer") else "player_object_missing")
    if next_block is None:
        verdict.append("next_control_skipped")
    else:
        verdict.append("next_control_found" if next_candidates else "next_control_missing")
    if report.get("feature_readable") is not True:
        verdict.append("no_feature_video")
    return {"element_pause": pause_ok, "element_pause_valid": pause_valid,
            "element_play": play_ok,
            "feature_readable": report.get("feature_readable"),
            "player_sdk_present": bool(sdk.get("present")),
            "player_object_methods": methods,
            "next_candidates": len(next_candidates),
            "next_top_score": next_candidates[0]["score"] if next_candidates else None,
            "widevine_available": widevine_available,
            "site_eme_requests": site_eme_calls,
            "site_eme_key_systems": key_systems,
            "site_encrypted_events": site_encrypted,
            "site_drm": site_drm,
            "auto_advance": report.get("auto_advance"),
            "verdict": " + ".join(verdict)}


def _viewport(page: Page) -> dict[str, Any]:
    """真实视口尺寸：native_window 下 ``page.viewport_size`` 是 None，必须问页面。"""
    try:
        size = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
    except Exception:  # noqa: BLE001 - 导航中 context 已销毁
        return {}
    return size if isinstance(size, dict) else {}


def controls_visible(page: Page) -> bool:
    """站点进度条是否在页面上（纯 DOM 探针，零鼠标输入）。"""
    return find_scrubber_deep(page, read_player(page))["bar"] is not None


def sample(page: Page) -> dict[str, Any]:
    """一拍读数：身份字段必须每拍可见（规则：先验证观测对象的身份）。"""
    snapshot = read_player(page) or {}
    viewport = _viewport(page)
    feature = pick_video(snapshot.get("videos") or [], viewport)
    summary: dict[str, Any] | None = None
    if feature:
        summary = {key: feature.get(key) for key in
                   ("size", "duration", "t", "paused", "ended", "muted", "ready", "error")}
        summary["src"] = (feature.get("src") or "")[-32:]
    return {"url": snapshot.get("url"), "title": snapshot.get("title"),
            "videos": len(snapshot.get("videos") or []), "feature": summary,
            "viewport": viewport, "frameErrors": snapshot.get("frameErrors"),
            "parse": parse_play_url(snapshot.get("url"))}


def is_playing(state: dict[str, Any]) -> bool:
    """在播 = 正片可读、未暂停、位置可读。"""
    feature = state.get("feature") or {}
    return feature.get("paused") is False and feature.get("t") is not None


def poll(page: Page, *, want_paused: bool | None, advancing: bool = False,
         seconds: float = 10.0) -> dict[str, Any]:
    """轮询到目标状态；``advancing=True`` 时还要求位置真的推进。"""
    started = time.monotonic()
    first = sample(page)
    positions = [(first.get("feature") or {}).get("t")]
    last = first
    while time.monotonic() - started < seconds:
        page.wait_for_timeout(1_000)
        last = sample(page)
        positions.append((last.get("feature") or {}).get("t"))
        paused = (last.get("feature") or {}).get("paused")
        paused_ok = want_paused is None or paused is want_paused
        advance_ok = not advancing or (positions[0] is not None and positions[-1] is not None
                                       and positions[-1] > positions[0])
        if paused_ok and advance_ok:
            break
    paused = (last.get("feature") or {}).get("paused")
    moved = positions[0] is not None and positions[-1] is not None and positions[-1] > positions[0]
    return {"ok": (want_paused is None or paused is want_paused) and (not advancing or moved),
            "positions": positions[-6:], "moved": moved, "last": last,
            "elapsed_seconds": round(time.monotonic() - started, 2)}


def wait_feature(page: Page, seconds: float = 30.0) -> dict[str, Any]:
    """等正片可读；超时返回最后一次读数（不抛错，交调用方判断）。"""
    deadline = time.monotonic() + seconds
    state = sample(page)
    while time.monotonic() < deadline:
        if (state.get("feature") or {}).get("t") is not None:
            return state
        page.wait_for_timeout(1_500)
        state = sample(page)
    return state


def auto_start(page: Page, rounds: int = 3) -> dict[str, Any]:
    """起播兜底：先原生 Space，再点站点自己的播放键（原生点击）。起播是人工流程。"""
    log: dict[str, Any] = {"attempts": []}
    for attempt in range(1, rounds + 1):
        page.keyboard.press("Space")
        page.wait_for_timeout(2_500)
        state = sample(page)
        log["attempts"].append({"attempt": attempt, "via": "space", "state": state})
        if is_playing(state):
            log["started_by"] = "space"
            return log
        buttons = page.evaluate(BUTTON_CENSUS_JS)
        candidates = [b for b in buttons
                      if any(word in _label_of(b) for word in ("play", "resume", "reproducir"))]
        log["attempts"].append({"attempt": attempt, "via": "census",
                                "buttons": [b.get("label") for b in buttons[:10]],
                                "candidates": [b.get("label") for b in candidates]})
        if candidates:
            target = candidates[0]
            page.mouse.click(target["x"], target["y"])
            page.wait_for_timeout(4_000)
            state = sample(page)
            log["attempts"].append({"attempt": attempt, "via": "click", "state": state})
            if is_playing(state):
                log["started_by"] = "click"
                return log
    log["started_by"] = None
    return log


def watch_end(page: Page, tail: int = 5, seconds: float = 45.0) -> dict[str, Any]:
    """``--at-end``：把时钟推到片尾前，观察站点是否自行连播（换 URL / 换 src / 位置归零）。"""
    call = page.evaluate(AT_END_JS, [tail])
    log: dict[str, Any] = {"call": call, "samples": [], "transition": None}
    if not call.get("ok"):
        return log
    started = time.monotonic()
    first = sample(page)
    while time.monotonic() - started < seconds:
        page.wait_for_timeout(2_000)
        state = sample(page)
        feature = state.get("feature") or {}
        log["samples"].append({"at": round(time.monotonic() - started, 1),
                               "url": state.get("url"), "t": feature.get("t"),
                               "paused": feature.get("paused"), "ended": feature.get("ended"),
                               "src": feature.get("src")})
        previous = (first.get("feature") or {}).get("src")
        url_changed = state.get("url") != first.get("url")
        src_changed = feature.get("src") != previous
        restarted = (feature.get("t") is not None and feature.get("t") < 3.0
                     and (feature.get("ended") in (True, None)))
        if url_changed or src_changed or restarted:
            log["transition"] = {"url_changed": url_changed, "src_changed": src_changed,
                                 "restarted": restarted,
                                 "from": first.get("url"), "to": state.get("url")}
            break
    return log


def launch_browser(pw: Any, browser: str, attempts: int = 3,
                   wait_seconds: float = 6.0) -> Any:
    """带重试的启动：同一个 profile 在上一轮浏览器还没退完时会 TargetClosedError。

    实机踩过：连续跑两次探针，第二次 ``launch_persistent_context`` 直接
    ``Target page, context or browser has been closed``（Chrome 发现 profile 正被占用后退出）。
    这里只延时重试，**不**杀任何已有进程（用户自己的浏览器可能正开着）。
    """
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return launch(pw, browser=browser, native_window=True)
        except Exception as exc:  # noqa: BLE001 - 重试后仍失败要把原始异常抛给调用方
            last = exc
            print(f"[WARN] launch attempt {attempt}/{attempts} failed: "
                  f"{type(exc).__name__}; 等 {wait_seconds:.0f}s 重试（profile 可能还在被上一轮占用）",
                  flush=True)
            time.sleep(wait_seconds)
    assert last is not None
    raise last


def main() -> int:
    parser = argparse.ArgumentParser(description="ReelShort 注入控制实测（xgplayer + window.playerSDK）")
    parser.add_argument("--url", default=HOME_URL, help="播放页 URL；默认打开首页等人工选片")
    parser.add_argument("--browser", default="chrome", help="chrome | edge（各自独立 profile）")
    parser.add_argument("--settle", type=int, default=15, help="进页面后等渲染的秒数")
    parser.add_argument("--auto-start", action="store_true", help="播放未开始时尝试原生 Space/点击起播")
    parser.add_argument("--probe-player-object", action="store_true",
                        help="额外调 window.playerSDK.player 的 pause/play（默认只读普查）")
    parser.add_argument("--at-end", action="store_true", help="跑到片尾观察站点是否自行连播")
    parser.add_argument("--out", default=str(SHOTS_DIR / "reelshort-player.json"))
    args = parser.parse_args()

    report: dict[str, Any] = {"url": args.url, "browser": args.browser,
                              "started_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as pw:
        ctx = launch_browser(pw, args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(args.settle * 1000)
            # EME 仪表必须**在起播前**装上：它只能记录之后的调用与 encrypted 事件。
            report["eme_probe_install"] = page.evaluate(EME_PROBE_JS)

            # T1 页面与正片身份
            landing = wait_feature(page, seconds=30.0)
            report["landing"] = landing
            print(f"[T1] url={landing.get('url')} parse={json.dumps(landing.get('parse'), ensure_ascii=False)}",
                  flush=True)
            print(f"[T1] videos={landing.get('videos')} feature={json.dumps(landing.get('feature'), ensure_ascii=False)}",
                  flush=True)

            # 起播：人工优先，--auto-start 才代劳（起播不是受测项）
            if not is_playing(landing):
                if args.auto_start:
                    report["auto_start"] = auto_start(page)
                    print(f"[INFO] auto_start={report['auto_start'].get('started_by')}", flush=True)
                else:
                    print("[WAIT] 请在窗口里人工登录/选片/点播放；完成后按回车继续…", flush=True)
                    try:
                        input()
                    except EOFError:
                        pass
                landing = wait_feature(page, seconds=30.0)
            report["before_control"] = landing
            report["feature_readable"] = (landing.get("feature") or {}).get("t") is not None
            print(f"[T1] before_control paused={(landing.get('feature') or {}).get('paused')} "
                  f"t={(landing.get('feature') or {}).get('t')} "
                  f"feature_readable={report['feature_readable']}", flush=True)

            controls_before = controls_visible(page)

            # T2 元素注入控制（零鼠标）。暂停测试必须**先确认在播**：本页首拍是 paused/t=0，
            # 在暂停态上调 pause() 永远「成功」，那个 ok 是假的（首版就这么报过）。
            if not is_playing(sample(page)):
                kick = page.evaluate(ELEMENT_CONTROL_JS, ["play"])
                kick_check = poll(page, want_paused=False, advancing=True, seconds=15.0)
                report["pre_pause_play"] = {"call": kick, "check": kick_check}
                print(f"[T2] pre-pause ensure playing -> advancing={kick_check['ok']} "
                      f"call={json.dumps(kick, ensure_ascii=False)[:200]}", flush=True)
            pause_valid = is_playing(sample(page))

            pause_call = page.evaluate(ELEMENT_CONTROL_JS, ["pause"])
            pause_check = poll(page, want_paused=True, seconds=12.0)
            report["inject_pause"] = {"valid": pause_valid, "call": pause_call,
                                      "check": pause_check,
                                      "ok": bool(pause_valid and pause_check["ok"]),
                                      "controls_after": controls_visible(page)}
            print(f"[T2] element pause -> valid={pause_valid} "
                  f"paused={(pause_check['last'].get('feature') or {}).get('paused')} "
                  f"call={json.dumps(pause_call, ensure_ascii=False)}", flush=True)

            play_call = page.evaluate(ELEMENT_CONTROL_JS, ["play"])
            play_check = poll(page, want_paused=False, advancing=True, seconds=15.0)
            report["inject_play"] = {"call": play_call, "check": play_check,
                                     "ok": bool(play_check["ok"]),
                                     "controls_after": controls_visible(page)}
            print(f"[T2] element play -> advancing={play_check['ok']} positions={play_check['positions']}",
                  flush=True)
            report["controls_visible_before_control"] = controls_before

            # T3 播放器对象普查
            sdk = page.evaluate(SDK_CENSUS_JS)
            report["sdk_census"] = sdk
            print(f"[T3] playerSDK present={sdk.get('present')} type={sdk.get('type')} "
                  f"hasPlayer={sdk.get('hasPlayer')} keys={len(sdk.get('keys') or [])}", flush=True)
            if sdk.get("hasPlayer"):
                player = sdk.get("player") or {}
                named = {k: v for k, v in (player.get("methods") or {}).items()
                         if isinstance(v, str) and v.startswith("fn(")}
                print(f"[T3] player methods={json.dumps(named, ensure_ascii=False)} "
                      f"isXgplayer={sdk.get('playerIsXgplayer')} "
                      f"globals={[g.get('name') for g in (sdk.get('globals') or [])][:12]}", flush=True)

            if args.probe_player_object and sdk.get("hasPlayer"):
                # 顺序：先 pause 再 play，结束时保持「在播」，避免探针把播放器留在暂停态
                sdk_pause = page.evaluate(SDK_CONTROL_JS, ["pause"])
                sdk_pause_check = poll(page, want_paused=True, seconds=8.0)
                sdk_play = page.evaluate(SDK_CONTROL_JS, ["play"])
                sdk_play_check = poll(page, want_paused=False, advancing=True, seconds=12.0)
                report["sdk_control"] = {"pause": sdk_pause, "pause_check": sdk_pause_check,
                                         "play": sdk_play, "play_check": sdk_play_check}
                print(f"[T3] object pause -> paused="
                      f"{(sdk_pause_check['last'].get('feature') or {}).get('paused')} "
                      f"call={json.dumps(sdk_pause, ensure_ascii=False)}", flush=True)
                print(f"[T3] object play -> advancing={sdk_play_check['ok']}", flush=True)

            # T4 续集取证。没有正片就不打分：首版在**首页**给轮播按钮打出了 90 分
            # （"Next banner thumbnails"），报告因此谎报 next_control_found。
            viewport = _viewport(page)
            buttons = page.evaluate(BUTTON_CENSUS_JS)
            report["buttons_census"] = buttons
            report["episode_dom"] = page.evaluate(EPISODE_DOM_JS)
            if report["feature_readable"]:
                ranked = rank_next_candidates(buttons, viewport)
                report["next_candidates"] = ranked
                print(f"[T4] next candidates={len(ranked)} "
                      f"top={json.dumps(ranked[:3], ensure_ascii=False)[:400]}", flush=True)
            else:
                report["next_candidates"] = None
                report["next_skipped"] = "no_feature_video"
                print("[T4] next candidates skipped: 本页没有正片（首页/详情页不参与打分）",
                      flush=True)
            print(f"[T4] episode links={len((report['episode_dom'] or {}).get('links') or [])} "
                  f"number nodes={len((report['episode_dom'] or {}).get('episodeNumbers') or [])}",
                  flush=True)

            if args.at_end:
                report["end_watch"] = watch_end(page)
                transition = report["end_watch"].get("transition")
                report["auto_advance"] = None if transition is None else bool(
                    transition.get("url_changed") or transition.get("src_changed")
                    or transition.get("restarted"))
                print(f"[T4] at_end transition={json.dumps(transition, ensure_ascii=False)}", flush=True)

            # T5 三件事实分开。**快照必须先于 widevine_report**：后者自己会调两次
            # requestMediaKeySystemAccess，先调的话会被算成「站点在用 DRM」。
            report["eme_probe"] = page.evaluate(EME_PROBE_JS)
            report["widevine"] = widevine_report(page)
            report["eme_probe_after_cdm_probe"] = page.evaluate(EME_PROBE_JS)
            eme = report["eme_probe"]
            print(f"[T5] widevine(cdm)={json.dumps(report['widevine'], ensure_ascii=False)[:200]}",
                  flush=True)
            print(f"[T5] site eme: requestCount={eme.get('requestCount')} "
                  f"keySystems={eme.get('requestCalls')} "
                  f"encrypted={eme.get('encryptedCount')} videos={eme.get('videoCount')} "
                  f"mediaKeysSupported={eme.get('mediaKeysSupported')}", flush=True)
            print(f"[T5] after cdm probe: requestCount="
                  f"{(report['eme_probe_after_cdm_probe'] or {}).get('requestCount')}"
                  f"（差额是探针自己调的）", flush=True)

            # 截图（证据附件；DRM 站点会是黑帧，这里只作为 DOM/布局旁证）
            shot = out_path.with_suffix(".png")
            try:
                page.screenshot(path=str(shot))
                report["screenshot"] = str(shot)
            except Exception as exc:  # noqa: BLE001 - 截图失败不能把整轮取证判死
                report["screenshot_error"] = exc.__class__.__name__

            report["summary"] = summarize(report)
            out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[SUMMARY] {json.dumps(report['summary'], ensure_ascii=False)}", flush=True)
            print(f"[INFO] evidence -> {out_path}", flush=True)
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
