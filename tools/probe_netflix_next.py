"""实测 Netflix 的「下一集从哪来」：片尾控件、页面内部模型与落点 URL。

要把 aws 的连续单集搬到 Netflix，先得回答一个问题：**当前这一集结束以后，
「下一集」这个事实由页面里的什么载体给出**。Prime 那边是季页 DOM 的集入口锚点
（``a[data-testid=episodes-playbutton]``）+ 季选择器，Netflix 没有这套形态，
所以只能先在真机上普查三类候选：

  A. 播放器自带的「下一集」控件（原生可点，最贴近站点语义）；
  B. 播放页内部模型（``window.netflix`` 上的 playerApp / reactContext，只读）；
  C. 当前页面上指向别的 ``/watch/<id>`` 的链接。

本探针**只读**（``page.evaluate`` + 采样），唯一的主动作是播放本身：直接打开
``/watch/<id>`` 会自动播放；``--force-end``（默认开）再把进度拖到片尾 0.5% 处，
观察片尾/自动连播那一刻 DOM 与模型里出现了什么。DRM 画面是黑帧，所以判据全部
走 CDP 数值与 DOM 属性，不截图、不做像素比对。

用法：
  python tools/probe_netflix_next.py [--url "https://www.netflix.com/watch/<id>"]
                                     [--browser edge] [--no-force-end]

四种取证模式（可叠加，按优先级）：

  --click-next      片尾出现「下一集」时原生点一下，观察切集落点；
  --autoplay N      片尾不点任何东西，等 N 秒看站点是否自己切集；
  --walk-next N     从当前集连续点「下一集」直到控件消失（季末取证，用的是生产函数）；
  --last-episode    从播放器元数据取剧 id → 剧集页找最后一集 → 检查它有没有控件；
  --title-listing   只打印剧集页 ``[data-uia="episode-selector"]`` 的集清单（集数旁证）。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import deep_key, feature_video, read_player
from netflix_episodes import click_next_control, find_next_control, watch_id
from providers import hover_visible_player
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WATCH_URL = "https://www.netflix.com/watch/81023598"
# 正片时长门槛：详情页/首页的预告与推荐位短得多，别把它们当被测对象
FEATURE_MIN_SECONDS = 300.0
# 片尾观察窗口：自动连播/下一集卡片通常在最后 10-30 秒内出现
TAIL_OBSERVE_SECONDS = 150
# 拖动落点：片尾前 0.5%（4077 秒的片源约等于最后 20 秒）
TAIL_FRACTION = 0.995

# 1. DOM 普查：带 data-uia 的可见控件、名字里带 next/episod 的元素、
#    以及任何指向 /watch/<id> 的链接。文本只取前 80 字，避免整页回显。
DOM_JS = r"""() => {
  const text = (el) => (el.innerText || el.getAttribute('aria-label') || '')
    .replace(/\s+/g, ' ').trim().slice(0, 80);
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)};
  };
  const uia = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('[data-uia]')) {
    const key = el.getAttribute('data-uia');
    if (seen.has(key)) continue;
    seen.add(key);
    const b = box(el);
    uia.push({uia: key, text: text(el), visible: b.w > 0 && b.h > 0, ...b});
  }
  const nextish = [];
  for (const el of document.querySelectorAll('button,a,[role=button],[data-uia],[class]')) {
    const desc = `${el.getAttribute('aria-label') || ''} ${String(el.className || '')} `
      + `${el.getAttribute('data-uia') || ''} ${text(el)}`;
    if (!/next|episod|siguiente|cap[ií]tulo|following|seamless/i.test(desc)) continue;
    const b = box(el);
    if (!(b.w > 0 && b.h > 0)) continue;
    nextish.push({tag: el.tagName.toLowerCase(), text: text(el), ...b,
                  cls: String(el.className || '').slice(0, 120)});
  }
  const watchLinks = [];
  for (const a of document.querySelectorAll('a[href*="/watch/"]')) {
    const b = box(a);
    watchLinks.push({href: a.href.slice(0, 160), text: text(a),
                     visible: b.w > 0 && b.h > 0});
  }
  return {url: location.href, title: document.title, uia, nextish,
          watchLinks: watchLinks.slice(0, 20)};
}"""

# 2. 内部模型普查（只读）：netflix 全局上挂着 playerApp 与 reactContext。
#    逐个 try/catch，拿不到就如实报错，绝不把「读不到」当「没有」。
MODEL_JS = r"""() => {
  const out = {};
  const guard = (name, fn) => {
    try { out[name] = fn(); } catch (e) { out[name] = 'ERR ' + e.name + ': ' + String(e.message).slice(0, 120); }
  };
  const keys = (v) => (v && typeof v === 'object') ? Object.keys(v).slice(0, 60) : typeof v;
  guard('netflix_keys', () => keys(window.netflix));
  guard('appContext_keys', () => keys(window.netflix && window.netflix.appContext));
  guard('state_keys', () => keys(window.netflix && window.netflix.appContext.state));
  guard('playerApp_keys', () => keys(window.netflix && window.netflix.appContext.state.playerApp));
  guard('session_ids', () => window.netflix.appContext.state.playerApp.getAPI()
    .videoPlayer.getAllPlayerSessionIds());
  guard('player_methods', () => {
    const api = window.netflix.appContext.state.playerApp.getAPI().videoPlayer;
    const sid = api.getAllPlayerSessionIds()[0];
    const player = api.getVideoPlayerBySessionId(sid);
    const names = new Set(Object.getOwnPropertyNames(player));
    let proto = Object.getPrototypeOf(player);
    while (proto && proto !== Object.prototype) {
      for (const n of Object.getOwnPropertyNames(proto)) names.add(n);
      proto = Object.getPrototypeOf(proto);
    }
    return [...names].sort();
  });
  guard('player_sample', () => {
    const api = window.netflix.appContext.state.playerApp.getAPI().videoPlayer;
    const sid = api.getAllPlayerSessionIds()[0];
    const player = api.getVideoPlayerBySessionId(sid);
    const pick = {};
    for (const method of ['getCurrentVideoId', 'getCurrentVideoIdHash', 'getDuration',
                          'getCurrentTime', 'getBookmark', 'getTrackList']) {
      if (typeof player[method] !== 'function') continue;
      try { pick[method] = player[method](); } catch (e) { pick[method] = 'ERR ' + e.name; }
    }
    return {session_id: sid, ...pick};
  });
  guard('playerApp_state', () => {
    const st = window.netflix.appContext.state.playerApp.getState();
    const shallow = {};
    for (const key of Object.keys(st)) {
      const value = st[key];
      shallow[key] = (value && typeof value === 'object')
        ? (Array.isArray(value) ? value.slice(0, 8) : Object.keys(value).slice(0, 40))
        : value;
    }
    return shallow;
  });
  guard('reactContext_keys', () => keys(window.netflix && window.netflix.reactContext));
  guard('models', () => {
    const models = window.netflix.reactContext.models || {};
    const summary = {};
    for (const name of Object.keys(models)) {
      const data = models[name] && models[name].data;
      summary[name] = keys(data);
    }
    return summary;
  });
  guard('video_models', () => {
    const models = window.netflix.reactContext.models || {};
    const picked = {};
    for (const name of Object.keys(models)) {
      if (!/video|player|next|episode|playback|postplay|billboard/i.test(name)) continue;
      const data = models[name] && models[name].data;
      if (!data) continue;
      const flat = {};
      for (const key of Object.keys(data)) {
        const value = data[key];
        if (value === null || ['string', 'number', 'boolean'].includes(typeof value)) {
          flat[key] = typeof value === 'string' ? value.slice(0, 120) : value;
        } else if (Array.isArray(value)) {
          flat[key] = `array(${value.length})`;
        } else {
          flat[key] = `object{${Object.keys(value).slice(0, 12).join(',')}}`;
        }
      }
      picked[name] = flat;
    }
    return picked;
  });
  guard('playbackState', () => {
    const st = window.netflix && window.netflix.appContext.state;
    const pb = st && (st.playbackState || (st.playerApp && st.playerApp.getState));
    return keys(pb);
  });
  return out;
}"""


def sample(page: Page) -> dict[str, Any]:
    """一次采样：正片 CDP 数值 + URL（URL 变化就是「自动连播已切集」的判据）。"""
    player = read_player(page)
    feature = feature_video(player)
    try:
        url = page.url
    except PlaywrightError:
        url = None
    return {
        "url": url,
        "t": feature.get("t") if feature else None,
        "paused": feature.get("paused") if feature else None,
        "duration": feature.get("duration") if feature else None,
        "ready": feature.get("ready") if feature else None,
        "size": feature.get("size") if feature else None,
    }


def wait_for_playback(page: Page, wait_seconds: int) -> dict[str, Any] | None:
    """等正片真正在播（时长 > 门槛、未暂停、位置 > 0），否则返回 None。"""
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        state = sample(page)
        print(f"[wait] {json.dumps(state, ensure_ascii=False)}", flush=True)
        if (
            state["t"] is not None
            and not state["paused"]
            and (state["duration"] or 0) > FEATURE_MIN_SECONDS
            and state["t"] > 0
        ):
            return state
        time.sleep(3)
    return None


def dump(page: Page, label: str) -> dict[str, Any]:
    """打印一轮 DOM + 内部模型普查，返回给调用方决策。

    模型按 key 分行打印：截断整体 JSON 会把 ``models``/``playerApp_state`` 这类
    最需要的字段切掉（首次实测就被切了），排查时只能反复重跑。
    """
    dom = page.evaluate(DOM_JS)
    model = page.evaluate(MODEL_JS)
    print(f"[{label}] url={dom['url']}", flush=True)
    compact = [f"{item['uia']}:{item['text'][:20]}" for item in dom["uia"]]
    print(f"[{label}] uia({len(dom['uia'])}): "
          f"{json.dumps(compact, ensure_ascii=False)[:2000]}", flush=True)
    print(f"[{label}] nextish({len(dom['nextish'])}): "
          f"{json.dumps(dom['nextish'], ensure_ascii=False)[:1500]}", flush=True)
    print(f"[{label}] watchLinks({len(dom['watchLinks'])}): "
          f"{json.dumps(dom['watchLinks'], ensure_ascii=False)[:1000]}", flush=True)
    for key, value in model.items():
        if key in {"player_methods", "state_keys", "appContext_keys", "netflix_keys",
                   "playerApp_keys", "reactContext_keys"}:
            continue
        print(f"[{label}] model.{key}: {json.dumps(value, ensure_ascii=False)[:2500]}",
              flush=True)
    return {"dom": dom, "model": model}


def slider(page: Page) -> dict[str, Any] | None:
    """唤出控件后取 Netflix 的 ``role=slider`` 手柄与它最近的「宽且薄」祖先（真轨道）。"""
    page.mouse.move(800, 450)
    page.wait_for_timeout(400)
    return page.evaluate(r"""() => {
      for (const el of document.querySelectorAll('[role=slider]')) {
        const r = el.getBoundingClientRect();
        if (!(r.width > 0 && r.height > 0)) continue;
        let node = el.parentElement, track = null;
        while (node) {
          const tr = node.getBoundingClientRect();
          if (tr.width >= 150 && tr.height <= 16) {
            track = {x: tr.x, y: tr.y, w: tr.width, h: tr.height};
            break;
          }
          node = node.parentElement;
        }
        return {rect: {x: r.x, y: r.y, w: r.width, h: r.height}, track,
                now: el.getAttribute('aria-valuenow'),
                max: el.getAttribute('aria-valuemax')};
      }
      return null;
    }""")


def drag_near_end(page: Page) -> dict[str, Any]:
    """原生鼠标把手柄拖到轨道 99.5% 处（松手点在轨道内，Netflix 才提交 seek）。"""
    handle = slider(page)
    if handle is None or handle.get("track") is None:
        return {"ok": False, "reason": "no_slider_or_track"}
    track = handle["track"]
    y = handle["rect"]["y"] + handle["rect"]["h"] / 2
    x0 = handle["rect"]["x"] + handle["rect"]["w"] / 2
    x1 = track["x"] + track["w"] * TAIL_FRACTION
    page.mouse.move(x0, y)
    page.wait_for_timeout(250)
    page.mouse.down()
    for step in range(1, 21):
        page.mouse.move(x0 + (x1 - x0) * step / 20, y)
        page.wait_for_timeout(20)
    page.wait_for_timeout(300)
    page.mouse.up()
    return {"ok": True, "press": round(x0), "release": round(x1), "track": track}


def resume(page: Page) -> bool:
    """恢复播放：先页面级 Space，落空则在正片 frame 内派发。"""
    for attempt in ("page", "deep", "page"):
        state = sample(page)
        if state["t"] is not None and not state["paused"]:
            return True
        if attempt == "deep":
            deep_key(page, " ", "Space")
        else:
            page.keyboard.press("Space")
        page.wait_for_timeout(1_500)
    state = sample(page)
    return bool(state["t"] is not None and not state["paused"])


NEXT_BUTTON_JS = r"""() => {
  const el = document.querySelector('[data-uia^="next-episode-seamless-button"]');
  if (!el) return null;
  const r = el.getBoundingClientRect();
  return {
    uia: el.getAttribute('data-uia'),
    text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60),
    x: Math.round(r.x), y: Math.round(r.y),
    w: Math.round(r.width), h: Math.round(r.height),
  };
}"""

# 播放器内部身份：getMovieId() 是当前正片的 movieId（与 /watch/<id> 同一内容身份）
PLAYER_ID_JS = r"""() => {
  try {
    const api = window.netflix.appContext.state.playerApp.getAPI().videoPlayer;
    const session = api.getAllPlayerSessionIds()[0];
    const player = api.getVideoPlayerBySessionId(session);
    return {session, movieId: player.getMovieId(), paused: player.getPaused(),
            t: player.getCurrentTime(), dur: player.getDuration()};
  } catch (e) { return 'ERR ' + e.name + ': ' + String(e.message).slice(0, 100); }
}"""

# 控件栏里与「下一集」相关的三个按钮。control-next 在**播放中常驻**（首次实测 t=15.97s
# 就在），seamless 按钮只在片尾出现（带 -draining 后缀时是自动连播倒计时）。
CONTROL_NEXT_JS = r"""() => {
  const box = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height),
            text: (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 40)};
  };
  return {
    control_next: box(document.querySelector('[data-uia="control-next"]')),
    seamless: box(document.querySelector('[data-uia^="next-episode-seamless-button"]')),
    episodes_button: box(document.querySelector('[data-uia^="control-episodes"]')),
  };
}"""

EPISODE_PANEL_JS = r"""() => {
  const seen = new Set();
  const watchLinks = [];
  for (const a of document.querySelectorAll('a[href*="/watch/"]')) {
    if (seen.has(a.href)) continue;
    seen.add(a.href);
    const r = a.getBoundingClientRect();
    watchLinks.push({href: a.href.slice(0, 160), w: Math.round(r.width),
                     h: Math.round(r.height),
                     text: (a.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60)});
  }
  // 集列表在面板里是行元素（不是链）；按 class/data-uia 里带 episode 的可见元素收集，
  // 用来数「这一季到底几集」和当前选中哪一集。
  const items = [];
  const seenItems = new Set();
  for (const el of document.querySelectorAll('[class],[data-uia]')) {
    const desc = `${String(el.className || '')} ${el.getAttribute('data-uia') || ''}`;
    if (!/episode[-_ ]?item|episodeItem/i.test(desc)) continue;
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) continue;
    const text = (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120);
    if (!text || seenItems.has(text)) continue;
    seenItems.add(text);
    items.push({text, current: el.getAttribute('aria-current'),
                cls: String(el.className || '').slice(0, 60)});
  }
  const current = document.querySelector('[aria-current="true"]');
  return {watchLinks: watchLinks.slice(0, 40), items: items.slice(0, 40),
          current: current ? (current.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 60) : null};
}"""


# 播放器状态里的内容元数据：看能不能拿到 season/episode 号（事件载荷要不要带季/集）。
METADATA_JS = r"""() => {
  const flat = (obj, depth) => {
    if (obj === null || obj === undefined) return obj === undefined ? 'undefined' : null;
    if (typeof obj !== 'object') return (typeof obj === 'string') ? obj.slice(0, 100) : obj;
    if (Array.isArray(obj)) return `array(${obj.length})`;
    const out = {};
    for (const key of Object.keys(obj).slice(0, 40)) {
      const value = obj[key];
      // undefined 必须单独处理：它既不是 null 也不是 object，
      // 旧写法会落到 Object.keys(undefined) 抛 TypeError，把整份元数据变成 ERR。
      if (value === undefined) {
        out[key] = 'undefined';
      } else if (value === null || ['string', 'number', 'boolean'].includes(typeof value)) {
        out[key] = typeof value === 'string' ? value.slice(0, 100) : value;
      } else if (typeof value === 'object' && depth > 0) {
        out[key] = flat(value, depth - 1);
      } else {
        out[key] = (typeof value === 'object')
          ? `object{${Object.keys(value).slice(0, 12).join(',')}}`
          : `${typeof value}`;
      }
    }
    return out;
  };
  const safe = (name, fn) => { try { return fn(); } catch (e) { return `ERR ${e.name}: ${String(e.message).slice(0,100)}`; } };
  return {
    movieIds: safe('ids', () => Object.keys(window.netflix.appContext.state.playerApp
      .getState().videoPlayer.videoMetadata || {})),
    videoMetadata: safe('meta', () => {
      const meta = window.netflix.appContext.state.playerApp.getState().videoPlayer.videoMetadata || {};
      const ids = Object.keys(meta);
      return ids.length ? flat(meta[ids[0]], 2) : null;
    }),
    playbackState: safe('pb', () => {
      const vp = window.netflix.appContext.state.playerApp.getState().videoPlayer || {};
      const states = vp.playbackStateBySessionId || {};
      const id = Object.keys(states)[0];
      return id ? flat(states[id], 2) : null;
    }),
  };
}"""


def player_metadata(page: Page) -> Any:
    """只读读取播放器状态里的内容元数据（季/集号是否可得）。"""
    try:
        return page.evaluate(METADATA_JS)
    except PlaywrightError as exc:
        return {"error": exc.__class__.__name__}


def reveal_and_read(page: Page) -> dict[str, Any]:
    """先真实移动指针唤出控件，再读「下一集」三个按钮是否在 DOM 里。

    不能跳过裸读：Netflix 在指针静止几秒后收起整个控件栏，此时直接查
    ``[data-uia=control-next]`` 会误报「没有下一集」。
    """
    page.mouse.move(780, 460)
    page.wait_for_timeout(400)
    page.mouse.move(820, 470)
    page.wait_for_timeout(600)
    return page.evaluate(CONTROL_NEXT_JS)


def open_episode_panel(page: Page) -> dict[str, Any]:
    """原生点「集数」按钮，读面板里的集入口链接（供「下一集」判据的兜底与校验）。"""
    controls = reveal_and_read(page)
    button = controls.get("episodes_button")
    if not button:
        return {"ok": False, "reason": "no_episodes_button", "controls": controls}
    x = button["x"] + button["w"] / 2
    y = button["y"] + button["h"] / 2
    page.mouse.move(x, y)
    page.wait_for_timeout(200)
    page.mouse.click(x, y)
    page.wait_for_timeout(2_000)
    return {"ok": True, "controls": controls, "panel": page.evaluate(EPISODE_PANEL_JS)}


def player_identity(page: Page) -> Any:
    """读播放器自报的内容身份与数值（只读）。"""
    try:
        return page.evaluate(PLAYER_ID_JS)
    except PlaywrightError as exc:
        return {"error": exc.__class__.__name__}


def click_next(page: Page) -> dict[str, Any]:
    """原生鼠标点播放器自带的「下一集」按钮（只在片尾出现，见 NEXT_BUTTON_JS）。"""
    button = page.evaluate(NEXT_BUTTON_JS)
    if button is None:
        return {"ok": False, "reason": "no_next_button"}
    x = button["x"] + button["w"] / 2
    y = button["y"] + button["h"] / 2
    page.mouse.move(x, y)
    page.wait_for_timeout(200)
    page.mouse.click(x, y)
    return {"ok": True, "button": button, "clicked_at": {"x": round(x), "y": round(y)}}


def observe_switch(page: Page, label: str, seconds: int = 20) -> dict[str, Any]:
    """点击后逐秒采样：URL 是否变、movieId 是否变、新一集是否在播。"""
    deadline = time.monotonic() + seconds
    first = None
    while time.monotonic() < deadline:
        state = sample(page)
        identity = player_identity(page)
        if first is None:
            first = {"state": state, "identity": identity}
        print(f"[{label}] {json.dumps({'state': state, 'player': identity}, ensure_ascii=False)[:600]}",
              flush=True)
        page.wait_for_timeout(1_000)
    after = dump(page, f"{label}-after")
    return {"before": first, "after": after}


def observe_tail(page: Page, *, click_next_button: bool = False,
                 watch_autoplay_seconds: int = 0) -> dict[str, Any] | None:
    """片尾观察：URL 一变（自动连播）或出现下一集控件就停住、普查，并按需点按钮。"""
    deadline = time.monotonic() + TAIL_OBSERVE_SECONDS
    first = sample(page)
    print(f"[tail] start {json.dumps(first, ensure_ascii=False)}", flush=True)
    while time.monotonic() < deadline:
        state = sample(page)
        print(f"[tail] {round(time.monotonic() - (deadline - TAIL_OBSERVE_SECONDS), 1)}s "
              f"{json.dumps(state, ensure_ascii=False)}", flush=True)
        navigated = first["url"] and state["url"] and state["url"] != first["url"]
        if navigated:
            print("[tail] URL changed (自动连播已切集)", flush=True)
            page.keyboard.press("Space")  # 立刻停住，别把下一集继续看下去
            page.wait_for_timeout(1_000)
            return dump(page, "tail-navigated")
        if state["t"] is None or state["duration"] is None:
            page.wait_for_timeout(2_000)
            continue
        remaining = state["duration"] - state["t"]
        if remaining <= 30:
            evidence = dump(page, "tail-near-end")
            if evidence["dom"]["nextish"]:
                if not click_next_button and not watch_autoplay_seconds:
                    return evidence
                if watch_autoplay_seconds:
                    # 不点任何东西，看站点自己会不会切集：这决定 monitor_tick 必不必须
                    # 把「watch id 变了」当成一集结束（否则位置倒追会被当成停滞）。
                    deadline = time.monotonic() + watch_autoplay_seconds
                    print("[autoplay] watching whether Netflix advances on its own", flush=True)
                    while time.monotonic() < deadline:
                        current = sample(page)
                        print(f"[autoplay] {json.dumps(current, ensure_ascii=False)}", flush=True)
                        if current["url"] and current["url"] != state["url"]:
                            print("[autoplay] advanced on its own", flush=True)
                            page.keyboard.press("Space")
                            page.wait_for_timeout(1_000)
                            return {**evidence, "autoplay": current}
                        page.wait_for_timeout(2_000)
                    print("[autoplay] no self-advance inside the window", flush=True)
                    return {**evidence, "autoplay": None}
                clicked = click_next(page)
                print(f"[tail] click_next {json.dumps(clicked, ensure_ascii=False)}", flush=True)
                if not clicked.get("ok"):
                    return evidence
                switched = observe_switch(page, "after-click", seconds=20)
                return {**evidence, "switch": switched}
        if state["duration"] and state["t"] and state["t"] < state["duration"] * 0.9:
            # 拖到片尾没生效：说明 seek 没提交，继续等没有意义
            print("[tail] seek did not apply", flush=True)
            return None
        page.wait_for_timeout(2_000)
    return None


# 剧集页 ``/title/<id>`` 的集列表。不能用播放器里的「集数」面板：实测那个面板里
# ``a[href*="/watch/"]`` 是 0 条（行是按钮，不是链），所以只能从标题页拿集入口。
TITLE_EPISODES_JS = r"""() => {
  const rows = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/watch/"]')) {
    if (seen.has(a.href)) continue;
    seen.add(a.href);
    const r = a.getBoundingClientRect();
    rows.push({
      href: a.href.slice(0, 160),
      text: (a.innerText || a.getAttribute('aria-label') || '')
        .replace(/\s+/g, ' ').trim().slice(0, 90),
      w: Math.round(r.width), h: Math.round(r.height),
    });
  }
  const uia = [...new Set([...document.querySelectorAll('[data-uia]')]
    .map(e => e.getAttribute('data-uia')))].slice(0, 60);
  const seasonTexts = [...document.querySelectorAll('[data-uia*="selector"], [role="tab"]')]
    .map(e => (e.innerText || e.getAttribute('aria-label') || '')
      .replace(/\s+/g, ' ').trim().slice(0, 40))
    .filter(Boolean).slice(0, 20);
  // 集清单实际是下拉框（不是锚点）：把每个 select 的 option 都吐出来，
  // 只要 value 是纯数字就可能是视频/季 id —— 两个都可能数字，所以连 class/id 一起看。
  const selects = [...document.querySelectorAll('select')].map(sel => ({
    name: sel.name, id: sel.id, cls: String(sel.className || '').slice(0, 100),
    uia: sel.getAttribute('data-uia'),
    options: [...sel.options].slice(0, 80).map(opt => ({
      value: opt.value,
      text: (opt.text || '').replace(/\s+/g, ' ').trim().slice(0, 70),
      dataUia: opt.getAttribute('data-uia'),
    })),
  }));
  return {url: location.href, rows: rows.slice(0, 60), uia, seasonTexts, selects};
}"""


def title_id(metadata: Any) -> str | None:
    """从播放器元数据里取剧集 ID（``/title/<id>``）。

    实测结构：``videoMetadata._metadataObject.video = {type: "show", id: 80237957,
    currentEpisode: 81023598, …}``——``video.id`` 是**剧**的 id，``currentEpisode``
    才是正在播的集。这里只取剧 id；读不到返回 None。
    """
    meta = (metadata or {}).get("videoMetadata") if isinstance(metadata, dict) else None
    video = ((meta or {}).get("_metadataObject") or {}).get("video") \
        if isinstance(meta, dict) else None
    if isinstance(video, dict):
        if str(video.get("type") or "") not in {"show", "movie"} and "id" not in video:
            return None
        value = video.get("id")
        if isinstance(value, (int, str)) and str(value).isdigit():
            return str(value)
    return None


def probe_last_episode(page: Page, metadata: Any) -> int:
    """去剧集页取最后一集，验证它到底有没有「下一集」控件。

    `no_next_episode` 目前的判据是「唤出控件后仍然没有 control-next / seamless」；
    这个模式就是去拿这条推断的证据（或推翻它）。
    """
    target_title = title_id(metadata)
    print(f"[INFO] title_id={target_title}", flush=True)
    if target_title is None:
        print("[FAIL] player metadata exposed no titleId; cannot open the title page", flush=True)
        return 2
    page.goto(f"https://www.netflix.com/title/{target_title}",
              wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_timeout(4_000)
    listing = page.evaluate(TITLE_EPISODES_JS)
    print(f"[title] url={listing['url']} rows={len(listing['rows'])}", flush=True)
    print(f"[title] uia={json.dumps(listing['uia'], ensure_ascii=False)[:1200]}", flush=True)
    print(f"[title] seasons={json.dumps(listing['seasonTexts'], ensure_ascii=False)}", flush=True)
    for row in listing["rows"]:
        print(f"[title-row] {json.dumps(row, ensure_ascii=False)}", flush=True)
    for select in listing["selects"]:
        print(f"[title-select] {json.dumps(select, ensure_ascii=False)[:1800]}", flush=True)
    rows = [row for row in listing["rows"] if watch_id(row["href"])]
    episode_select = next(
        (item for item in listing["selects"]
         if item.get("options") and ("episode" in f"{item.get('cls') or ''}{item.get('id') or ''}"
                                     f"{item.get('name') or ''}{item.get('uia') or ''}".lower())),
        None,
    )
    if episode_select is not None:
        target = episode_select["options"][-1]
        print(f"[INFO] episode select last option {json.dumps(target, ensure_ascii=False)}",
              flush=True)
        if not str(target["value"]).isdigit():
            print("[FAIL] the episode select value is not a video id", flush=True)
            return 2
        last = {"href": f"https://www.netflix.com/watch/{target['value']}",
                "text": target["text"]}
    elif rows:
        last = rows[-1]
    else:
        print("[FAIL] the title page exposed neither an episode select nor /watch/ links",
              flush=True)
        return 2
    print(f"[INFO] last listed episode {last['href']} text={last['text']!r}", flush=True)
    page.goto(last["href"], wait_until="domcontentloaded", timeout=60_000)
    if wait_for_playback(page, 90) is None:
        print("[FAIL] the last listed episode never started", flush=True)
        return 1
    controls = reveal_and_read(page)
    print(f"[last-controls] {json.dumps(controls, ensure_ascii=False)}", flush=True)
    print(f"[last-identity] {json.dumps(player_identity(page), ensure_ascii=False)}", flush=True)
    print(f"[last-metadata] {json.dumps(player_metadata(page), ensure_ascii=False)[:1200]}",
          flush=True)
    has_next = bool(controls.get("control_next") or controls.get("seamless"))
    print(f"[SUMMARY] last_episode_has_next_control={has_next} detail_id={watch_id(page.url)}",
          flush=True)
    return 0


def current_feature(page: Page) -> dict[str, Any] | None:
    """当前正片（与 worker 同判据：时长门槛 + 有画面）；没有则 None。"""
    video = feature_video(read_player(page))
    if video is None or (video.get("duration") or 0) <= FEATURE_MIN_SECONDS:
        return None
    return video


VIDEO_TITLE_JS = r"""() => {
  const el = document.querySelector('[data-uia="video-title"]');
  return el ? (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80) : null;
}"""

# find_next_control 只用到 controls.reveal；这里给个最小壳，不与别的工具交叉 import。
_REVEAL_ONLY = SimpleNamespace(reveal=hover_visible_player)


def dump_title_listing(page: Page) -> int:
    """剧集页的集清单到底长什么样（计数与集号独立旁证）。

    `no_next_episode` 需要两个事实：① 最后一集没有控件；② 它确实是最后一集。
    ① 已由 `--walk-next` 取证；这里去拿 ②：集数 + 最后一集的集号。
    """
    listing = page.evaluate(TITLE_EPISODES_JS)
    print(f"[title] url={listing['url']}", flush=True)
    page.evaluate("() => window.scrollBy(0, 1400)")
    page.wait_for_timeout(3_000)
    deep = page.evaluate(r"""() => {
      const out = [];
      const push = (el, kind) => {
        const r = el.getBoundingClientRect();
        const text = (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 140);
        if (!text) return;
        out.push({kind, tag: el.tagName.toLowerCase(),
                  uia: el.getAttribute('data-uia'),
                  role: el.getAttribute('role'),
                  cls: String(el.className || '').slice(0, 70),
                  w: Math.round(r.width), h: Math.round(r.height), text});
      };
      for (const el of document.querySelectorAll('[data-uia*="episode"], [data-uia*="Episode"]')) push(el, 'uia');
      for (const el of document.querySelectorAll('select')) push(el, 'select');
      const selector = document.querySelector('[data-uia="episode-selector"]');
      const full = selector ? (selector.innerText || '').replace(/\n{2,}/g, '\n').trim() : null;
      const items = selector
        ? [...selector.querySelectorAll('[class*="episodeItem"], [class*="episode-item"]')].map(
            e => (e.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120))
        : [];
      return {nodes: out.slice(0, 12), selectorText: full ? full.slice(0, 3500) : null,
              selectorItems: items.slice(0, 40), selectorItemCount: items.length};
    }""")
    for node in deep["nodes"]:
        print(f"[title-node] {json.dumps(node, ensure_ascii=False)}", flush=True)
    print(f"[episode-selector] items={deep['selectorItemCount']} "
          f"{json.dumps(deep['selectorItems'], ensure_ascii=False)[:900]}", flush=True)
    print(f"[episode-selector-text] {json.dumps(deep['selectorText'], ensure_ascii=False)}",
          flush=True)
    selects = listing["selects"]
    print(f"[title] selects={len(selects)}", flush=True)
    for select in selects:
        print(f"[title-select] {json.dumps(select, ensure_ascii=False)[:1200]}", flush=True)
    return 0


def walk_to_the_last_episode(page: Page, max_steps: int = 15) -> int:
    """从当前集开始一直点「下一集」，直到控件消失 —— 这就是「最后一集没有下一集」的取证。

    每一步都走生产函数（`find_next_control` 带 3 次真实指针位移重试 + `click_next_control`
    原生点击），所以「没有控件」这个结论和 `advance_episode` 报 `no_next_episode` 的判据
    完全一致；同时打印 `video-title`（「第 N 集」）作为集号旁证。
    """
    for step in range(1, max_steps + 1):
        current = watch_id(page.url)
        button = find_next_control(page, _REVEAL_ONLY)
        # 标题要在唤出控件之后读：控件栏被收回时 video-title 也不在 DOM 里
        title = page.evaluate(VIDEO_TITLE_JS)
        print(f"[walk {step}] detail_id={current} title={title!r} "
              f"next={json.dumps(button, ensure_ascii=False)}", flush=True)
        if button is None:
            panel = open_episode_panel(page)
            print(f"[walk] boundary episode panel "
                  f"{json.dumps((panel or {}).get('panel'), ensure_ascii=False)[:1500]}", flush=True)
            print(f"[SUMMARY] no_next_episode at detail_id={current} title={title!r} "
                  f"(stopped after {step - 1} advances)", flush=True)
            print(f"[walk] final metadata "
                  f"{json.dumps(player_metadata(page), ensure_ascii=False)[:900]}", flush=True)
            page.keyboard.press("Space")  # 停在最后一集，别让它继续播下去
            page.wait_for_timeout(1_500)
            final = sample(page)
            print(f"[walk] paused final {json.dumps(final, ensure_ascii=False)}", flush=True)
            return 0
        clicked = click_next_control(page, button)
        print(f"[walk {step}] clicked {json.dumps(clicked, ensure_ascii=False)}", flush=True)
        previous = current
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            page.wait_for_timeout(1_000)
            landed = watch_id(page.url)
            if landed is None or landed == previous:
                continue
            video = current_feature(page)
            if video is not None and not video.get("paused") and (video.get("t") or 0) > 0:
                print(f"[walk {step}] advanced {previous} -> {landed} "
                      f"t={video.get('t')} dur={video.get('duration')}", flush=True)
                break
        else:
            print(f"[FAIL] episode did not advance after clicking next at {previous}", flush=True)
            return 1
    print(f"[FAIL] still finding a next control after {max_steps} steps", flush=True)
    return 1


def main() -> int:
    """打开真实剧集、普查三类「下一集」载体，再把进度推到片尾观察站点自己的行为。"""
    parser = argparse.ArgumentParser(description="Netflix 下一集来源实测")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--url", default=WATCH_URL, help="入口页；/watch/<id> 会自动播放")
    parser.add_argument("--wait", type=int, default=180, help="等待起播的秒数")
    parser.add_argument("--no-force-end", action="store_true", help="只普查，不拖到片尾")
    parser.add_argument("--click-next", action="store_true",
                        help="片尾出现「下一集」按钮时原生点一下，观察切集落点")
    parser.add_argument("--episodes", action="store_true",
                        help="读剧集面板的集入口链接，并检查「最后一集」是否还有 control-next")
    parser.add_argument("--autoplay", type=int, default=0, metavar="SECONDS",
                        help="片尾不点任何东西，等这么久看站点是否自己切集")
    parser.add_argument("--last-episode", action="store_true",
                        help="去剧集页取最后一集，验证它到底有没有「下一集」控件")
    parser.add_argument("--walk-next", type=int, default=0, metavar="STEPS",
                        help="连续点「下一集」直到控件消失（取证最后一集没有控件）")
    parser.add_argument("--title-listing", action="store_true",
                        help="只打印剧集页的集清单结构（集数/集号的旁证）")
    args = parser.parse_args()

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            print(f"[INFO] landing url={page.url}", flush=True)
            playing = wait_for_playback(page, args.wait)
            if playing is None:
                print("[FAIL] no feature playback before the wait expired", flush=True)
                return 1
            print(f"[INFO] playing {json.dumps(playing, ensure_ascii=False)}", flush=True)
            dump(page, "playing")
            meta = player_metadata(page)
            print(f"[metadata] {json.dumps(meta, ensure_ascii=False)[:4000]}", flush=True)
            if args.last_episode:
                return probe_last_episode(page, meta)
            if args.title_listing:
                target_title = title_id(meta)
                print(f"[INFO] title_id={target_title}", flush=True)
                if target_title is None:
                    return 2
                page.goto(f"https://www.netflix.com/title/{target_title}",
                          wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(6_000)
                return dump_title_listing(page)
            if args.walk_next:
                return walk_to_the_last_episode(page, args.walk_next)
            if args.episodes:
                controls = reveal_and_read(page)
                print(f"[controls] {json.dumps(controls, ensure_ascii=False)}", flush=True)
                panel = open_episode_panel(page)
                print(f"[panel] {json.dumps(panel, ensure_ascii=False)[:2500]}", flush=True)
                links = [item["href"] for item in (panel.get("panel") or {}).get("watchLinks", [])]
                if not links:
                    print("[FAIL] the episode panel exposed no /watch/ links", flush=True)
                    return 1
                last = links[-1]
                print(f"[INFO] navigating to the last listed episode {last}", flush=True)
                page.goto(last, wait_until="domcontentloaded", timeout=60_000)
                if wait_for_playback(page, 90) is None:
                    print("[FAIL] the last listed episode never started", flush=True)
                    return 1
                last_controls = reveal_and_read(page)
                print(f"[last-controls] {json.dumps(last_controls, ensure_ascii=False)}", flush=True)
                print(f"[INFO] player {json.dumps(player_identity(page), ensure_ascii=False)}",
                      flush=True)
                return 0
            if args.no_force_end:
                return 0
            dragged = drag_near_end(page)
            print(f"[INFO] drag_near_end {json.dumps(dragged, ensure_ascii=False)}", flush=True)
            if not dragged.get("ok"):
                return 1
            page.wait_for_timeout(2_000)
            print(f"[INFO] resumed={resume(page)}", flush=True)
            evidence = observe_tail(page, click_next_button=args.click_next,
                                   watch_autoplay_seconds=args.autoplay)
            print(f"[SUMMARY] tail_evidence={'yes' if evidence else 'no'}", flush=True)
            return 0 if evidence else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
