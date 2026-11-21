"""诊断：Disney+ 新播放器（pbx）能否像 Netflix 一样全程注入控制（零鼠标）。

背景（2026-11-15 实机，Downloads/look 的 422 事故）：`monitor/start from_start` 报
`player_object_not_found` —— 旧探针 ``DISNEYPLUS_PLAYER_JS`` 在 React fiber 上找不到
``seek/scrub/play/pause`` 播放器对象；随后只读普查发现连此前 7/7 成功的 Sherlock
正片页也找不到，页面 DOM 里出现了此前从未记录的 ``pbx-harness-theater`` /
``pbx-player-surface``。即 Disney+ 更换了播放器架构，控制 API 的挂载点变了。

本探针回答三件事（判据全用 CDP 数值，不用像素）：
  1. 元素接口 ``video.pause()/play()`` 在 pbx 播放器上是否仍生效（事故日志里
     pause 已证明可用，play 顺带补齐）；
  2. 控制 API 现在挂在哪里：对 video fiber / pbx harness fiber / window
     全局做方法普查（任意命中 seek/seekTo/scrub/play/pause 即记录）；
  3. 元素接口直接 seek（``video.currentTime = x``）：它是生产机制
     （``providers._disneyplus_seek_to_start``，mechanism=media_element）的实测入口。

历史：旧 fiber 播放器探针（seek/scrub/play/pause 四件套）已随 2026-11-15 的
pbx 播放器换代退役——实测在播状态下也找不到对象（T3 旧项已删）。

起播允许原生输入（hover + Space/点击站点播放键）——人工选片/点播放本来就是既定
流程；受测的是起播之后的「控制」是否可全注入。

用法：
  python tools/probe_disney_inject.py --url "https://www.disneyplus.com/es-es/play/<uuid>" \
      [--browser chrome] [--settle 20]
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

from media_probe import read_player
from providers import get_provider, hover_visible_player
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 元素接口 seek（受测项 5）：直接给 <video>.currentTime 赋值。旧架构当时直接用了
# player.seek，这条从未测过；它若成立，Disney+ 的 pause/play/seek 就全部零鼠标。
ELEMENT_SEEK_JS = r"""
([seconds]) => {
  const videos = [...document.querySelectorAll('video')];
  const area = (v) => { const r = v.getBoundingClientRect(); return r.width * r.height; };
  const target = videos.filter((v) => area(v) > 0).sort((a, b) => area(b) - area(a))[0];
  if (!target) return {ok: false, reason: 'no_visible_video'};
  const before = target.currentTime;
  try { target.currentTime = seconds; } catch (error) {
    return {ok: false, reason: 'assign_rejected', error: error && error.name, before};
  }
  return {ok: true, before, requested: seconds, immediate: target.currentTime,
          seeking: target.seeking, ready: target.readyState};
}"""

# 受测项 6：从 React 根容器整树下扫（video 上已经没有 fiber，控制 API 若仍在
# React 里，只能从根往下找；不在 React 里则本普查空手而归， equally 是结论）
ROOT_CENSUS_JS = r"""
() => {
  const METHODS = ['seek', 'seekTo', 'scrub', 'play', 'pause', 'seekBy',
                   'seekToLive', 'restart'];
  const hits = [];
  const seen = new WeakSet();
  const record = (value, where) => {
    if (!value || typeof value !== 'object' || seen.has(value) || hits.length >= 40) return;
    seen.add(value);
    let keys;
    try { keys = Object.keys(value); } catch (error) { return; }
    const methods = METHODS.filter((m) => {
      try { return typeof value[m] === 'function'; } catch (error) { return false; }
    });
    if (methods.length) {
      let positionMs = null;
      try {
        const raw = value.timeline && value.timeline.info
          && value.timeline.info.playheadPositionMs;
        if (typeof raw === 'number') positionMs = raw;
      } catch (error) { positionMs = null; }
      hits.push({where, methods, positionMs, keys: keys.slice(0, 16),
                 keyCount: keys.length});
    }
  };
  let container = null;
  for (const el of document.querySelectorAll('*')) {
    const key = Object.keys(el).find((k) => k.startsWith('__reactContainer$'));
    if (key) { container = el[key]; break; }
  }
  if (!container) return {found: false, reason: 'no_react_container'};
  let count = 0;
  const stack = [container];
  const seenFibers = new WeakSet();
  while (stack.length && count < 8000) {
    const fiber = stack.pop();
    if (!fiber || typeof fiber !== 'object' || seenFibers.has(fiber)) continue;
    seenFibers.add(fiber);
    count++;
    try {
      if (fiber.memoizedProps && typeof fiber.memoizedProps === 'object') {
        record(fiber.memoizedProps, `fiber@${count}.props`);
        for (const key of Object.keys(fiber.memoizedProps).slice(0, 60)) {
          let child;
          try { child = fiber.memoizedProps[key]; } catch (error) { continue; }
          record(child, `fiber@${count}.props.${key}`);
        }
      }
      if (fiber.memoizedState && typeof fiber.memoizedState === 'object')
        record(fiber.memoizedState, `fiber@${count}.state`);
      if (fiber.stateNode && typeof fiber.stateNode === 'object'
          && !(fiber.stateNode instanceof Element))
        record(fiber.stateNode, `fiber@${count}.stateNode`);
    } catch (error) { /* 导航中 context 可能销毁 */ }
    if (fiber.child) stack.push(fiber.child);
    if (fiber.sibling) stack.push(fiber.sibling);
  }
  return {found: true, fibers_scanned: count, hits};
}"""


# 起播兜底：控件可能收在 shadow root 里，普查要穿透
BUTTON_CENSUS_JS = r"""
() => {
  const out = [];
  const seenRoots = new Set();
  const walk = (root) => {
    if (seenRoots.has(root)) return;
    seenRoots.add(root);
    for (const el of root.querySelectorAll('button,[role=button]')) {
      const r = el.getBoundingClientRect();
      if (r.width < 4 || r.height < 4) continue;
      const label = (el.getAttribute('aria-label') || el.textContent || '')
        .replace(/\s+/g, ' ').trim();
      out.push({label: label.slice(0, 60),
                x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2),
                w: Math.round(r.width), h: Math.round(r.height)});
    }
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) walk(el.shadowRoot);
    }
  };
  walk(document);
  return out.slice(0, 40);
}"""

# 元素接口控制（受测项 1）：只动有画面的那个 <video>
MEDIA_CONTROL_JS = r"""
async ([action]) => {
  const videos = [...document.querySelectorAll('video')];
  const area = (v) => { const r = v.getBoundingClientRect(); return r.width * r.height; };
  const target = videos.filter((v) => area(v) > 0).sort((a, b) => area(b) - area(a))[0];
  if (!target) return {ok: false, reason: 'no_visible_video'};
  try {
    if (action === 'play') await target.play();
    else target.pause();
  } catch (error) {
    return {ok: false, reason: `${action}_rejected`, error: error && error.name};
  }
  const r = target.getBoundingClientRect();
  return {ok: true, action, size: `${Math.round(r.width)}x${Math.round(r.height)}`,
          paused: target.paused, t: target.currentTime, ready: target.readyState};
}"""

# 受测项 3：控制 API 现在挂在哪里。不要求旧四件套签名——任意命中即记录，
# 否则「pbx 播放器少了 scrub」这种改名会被漏掉。
CONTROL_CENSUS_JS = r"""
() => {
  const METHODS = ['seek', 'seekTo', 'scrub', 'play', 'pause', 'seekBy',
                   'seekToLive', 'restart', 'seekBack', 'seekForward'];
  const hits = [];
  const seen = new WeakSet();
  const scan = (value, where, depth) => {
    if (!value || typeof value !== 'object' || seen.has(value) || hits.length >= 60) return;
    seen.add(value);
    let keys;
    try { keys = Object.keys(value); } catch (error) { return; }
    const methods = METHODS.filter((m) => {
      try { return typeof value[m] === 'function'; } catch (error) { return false; }
    });
    if (methods.length) {
      let positionMs = null;
      try {
        const raw = value.timeline && value.timeline.info
          && value.timeline.info.playheadPositionMs;
        if (typeof raw === 'number') positionMs = raw;
      } catch (error) { positionMs = null; }
      hits.push({where, methods, positionMs,
                 keys: keys.slice(0, 20), keyCount: keys.length});
    }
    if (depth <= 0) return;
    for (const key of keys.slice(0, 60)) {
      let child;
      try { child = value[key]; } catch (error) { continue; }
      if (child && typeof child === 'object') scan(child, `${where}.${key}`, depth - 1);
    }
  };
  const fiberScan = (root, label) => {
    let node = root;
    while (node) {
      const fkey = Object.keys(node).find(
        (k) => k.startsWith('__reactFiber$') || k.startsWith('__reactInternalInstance$'));
      if (fkey) {
        let fiber = node[fkey];
        let steps = 0;
        while (fiber && steps < 80) {
          try {
            if (fiber.memoizedProps) scan(fiber.memoizedProps, `${label}[${steps}].props`, 2);
            if (fiber.memoizedState) scan(fiber.memoizedState, `${label}[${steps}].state`, 2);
            if (fiber.stateNode && fiber.stateNode !== node
                && typeof fiber.stateNode === 'object')
              scan(fiber.stateNode, `${label}[${steps}].stateNode`, 2);
          } catch (error) { /* SPA 导航中 execution context 可能被销毁 */ }
          fiber = fiber.return;
          steps++;
        }
        return true;
      }
      node = node.parentElement;
    }
    return false;
  };
  const videoAttached = [...document.querySelectorAll('video')]
    .map((video) => fiberScan(video, 'video'));
  const harness = document.querySelector('[data-testid*="pbx"]');
  const pbxAttached = harness ? fiberScan(harness, 'pbx') : null;
  const globalKeys = [];
  for (const key of Object.getOwnPropertyNames(window)) {
    if (!/player|pbx|bam|dss|media|video/i.test(key)) continue;
    let value;
    try { value = window[key]; } catch (error) { continue; }
    if (value && typeof value === 'object') {
      globalKeys.push(key);
      scan(value, `window.${key}`, 2);
    }
  }
  return {hits, videoAttached, pbxAttached,
          pbxTestid: harness ? harness.getAttribute('data-testid') : null,
          globalKeys: globalKeys.slice(0, 30),
          videoCount: document.querySelectorAll('video').length};
}"""


def sample(page: Page, provider: Any) -> dict[str, Any]:
    """身份判别属性必须每拍可见（规则：先验证观测对象身份）。"""
    state = provider.read_state(page)
    feature = (state or {}).get("_feature") or {}
    return {"size": feature.get("size"), "duration": feature.get("duration"),
            "t": feature.get("t"), "paused": feature.get("paused"),
            "ready": feature.get("ready"), "ended": feature.get("ended"),
            "src": (feature.get("src") or "")[-24:], "url": (state or {}).get("url")}


def wait_readable(page: Page, provider: Any, seconds: float) -> dict[str, Any]:
    """等正片可读（拿得到 t/contentT）；最多 seconds 秒。"""
    deadline = time.monotonic() + seconds
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = sample(page, provider)
        if state.get("t") is not None or state.get("contentT") is not None:
            return state
        page.wait_for_timeout(2_000)
    return state


def is_playing(state: dict[str, Any]) -> bool:
    """在播 = 未暂停且位置可读（两次采样位置变比单拍 paused 更硬，这里先用 paused 门）。"""
    return state.get("paused") is False and (state.get("t") is not None
                                             or state.get("contentT") is not None)


def start_playback(page: Page, provider: Any, rounds: int = 3) -> dict[str, Any]:
    """起播兜底：先 Space（原生键），不行再点站点播放键（原生点击）。

    起播本来就走人工/站点入口；受测的是之后的控制是否可全注入。
    """
    log: dict[str, Any] = {"attempts": []}
    for attempt in range(1, rounds + 1):
        hover_visible_player(page, settle_ms=600)
        page.keyboard.press("Space")
        page.wait_for_timeout(3_000)
        state = sample(page, provider)
        log["attempts"].append({"attempt": attempt, "via": "space", "state": state})
        if is_playing(state):
            log["started_by"] = "space"
            return log
        buttons = page.evaluate(BUTTON_CENSUS_JS)
        candidates = [b for b in buttons
                      if any(word in (b.get("label") or "").lower()
                             for word in ("reproducir", "reanudar", "play", "continuar"))]
        log["attempts"].append({"attempt": attempt, "via": "census",
                                "buttons": buttons[:12], "candidates": candidates})
        if candidates:
            target = candidates[0]
            page.mouse.move(target["x"], target["y"])
            page.wait_for_timeout(300)
            page.mouse.click(target["x"], target["y"])
            page.wait_for_timeout(5_000)
            state = sample(page, provider)
            log["attempts"].append({"attempt": attempt, "via": "click", "state": state})
            if is_playing(state):
                log["started_by"] = "click"
                return log
        page.wait_for_timeout(2_000)
    log["started_by"] = None
    return log


def poll(page: Page, provider: Any, *, want_paused: bool | None,
         advancing: bool = False, seconds: float = 10.0) -> dict[str, Any]:
    """轮询到目标状态（paused 匹配；advancing=True 时还要求位置变化）。"""
    deadline = time.monotonic() + seconds
    first = sample(page, provider)
    positions = [first.get("contentT") if first.get("contentT") is not None else first.get("t")]
    last: dict[str, Any] = first
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        last = sample(page, provider)
        position = last.get("contentT") if last.get("contentT") is not None else last.get("t")
        positions.append(position)
        paused_ok = want_paused is None or last.get("paused") is want_paused
        advance_ok = (not advancing) or (positions[0] is not None and position is not None
                                         and position > positions[0])
        if paused_ok and advance_ok:
            break
    return {"ok": (want_paused is None or last.get("paused") is want_paused)
            and ((not advancing) or (positions[0] is not None and positions[-1] is not None
                                     and positions[-1] > positions[0])),
            "positions": positions, "last": last}


def main() -> int:
    parser = argparse.ArgumentParser(description="Disney+ 注入控制实测（pbx 播放器）")
    parser.add_argument("--url", required=True, help="/play/<uuid> 播放页")
    parser.add_argument("--browser", default="chrome")
    parser.add_argument("--settle", type=int, default=20, help="等 SPA 渲染的秒数")
    args = parser.parse_args()

    provider = get_provider("disneyplus")
    report: dict[str, Any] = {"url": args.url, "browser": args.browser}

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(args.settle * 1000)
            report["landing"] = sample(page, provider)
            print(f"[INFO] landing={json.dumps(report['landing'], ensure_ascii=False)}", flush=True)

            state = wait_readable(page, provider, seconds=20.0)
            if not is_playing(state):
                report["start_playback"] = start_playback(page, provider)
                state = sample(page, provider)
            report["before_control"] = state
            print(f"[INFO] before_control={json.dumps(state, ensure_ascii=False)}", flush=True)
            if not is_playing(state):
                print("[FAIL] 无法起播（人工点播放后再跑）", flush=True)
                return 1

            # 受测项 1：元素接口 pause/play（零鼠标）
            pause_call = page.evaluate(MEDIA_CONTROL_JS, ["pause"])
            pause_check = poll(page, provider, want_paused=True)
            report["inject_pause"] = {"call": pause_call, "check": pause_check}
            print(f"[T1] inject pause -> paused={pause_check['last'].get('paused')} "
                  f"(call={json.dumps(pause_call, ensure_ascii=False)})", flush=True)

            play_call = page.evaluate(MEDIA_CONTROL_JS, ["play"])
            play_check = poll(page, provider, want_paused=False, advancing=True)
            report["inject_play"] = {"call": play_call, "check": play_check}
            print(f"[T2] inject play -> advancing={play_check['ok']} "
                  f"positions={play_check['positions']}", flush=True)

            # 受测项 3：控制 API 普查（无论成败都跑——控制面对象已随 pbx 播放器
            # 搬出 React，此普查确认它没在别处重新出现）
            page.wait_for_timeout(1_000)
            census = page.evaluate(CONTROL_CENSUS_JS)
            report["control_census"] = census
            interesting = [h for h in (census or {}).get("hits", [])
                           if any(m in h["methods"] for m in ("seek", "seekTo", "scrub"))]
            print(f"[T4] control census: hits={len((census or {}).get('hits', []))} "
                  f"seek-capable={len(interesting)} "
                  f"videoFiber={census.get('videoAttached')} "
                  f"pbx={census.get('pbxTestid')} attached={census.get('pbxAttached')} "
                  f"globals={census.get('globalKeys')}", flush=True)
            for hit in (interesting or [])[:8]:
                print(f"    seek-capable: {json.dumps(hit, ensure_ascii=False)[:300]}",
                      flush=True)

            # 受测项 5：元素接口 seek（快进 30s → 回 0），全程零鼠标
            forward = page.evaluate(ELEMENT_SEEK_JS, [30])
            forward_check = poll(page, provider, want_paused=None, advancing=False, seconds=8.0)
            back = page.evaluate(ELEMENT_SEEK_JS, [0])
            back_positions = []
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                page.wait_for_timeout(1_000)
                state_now = sample(page, provider)
                position = state_now.get("t")
                back_positions.append(position)
                if position is not None and position <= 2.0:
                    break
            report["inject_seek"] = {"forward": forward, "forward_check": forward_check,
                                    "back": back, "back_positions": back_positions}
            print(f"[T5] inject seek: forward call={json.dumps(forward, ensure_ascii=False)} "
                  f"t_after={forward_check['positions'][-3:]}", flush=True)
            print(f"[T5] inject seek: back(0) t={back_positions} "
                  f"landed={bool(back_positions and back_positions[-1] is not None and back_positions[-1] <= 2.0)}",
                  flush=True)

            # 受测项 6：整树普查（修复 DISNEYPLUS_PLAYER_JS 的线索）
            root_census = page.evaluate(ROOT_CENSUS_JS)
            report["root_census"] = root_census
            seek_capable = [h for h in (root_census or {}).get("hits", [])
                            if any(m in h["methods"] for m in ("seek", "seekTo", "scrub"))]
            print(f"[T6] root census: scanned={root_census.get('fibers_scanned')} "
                  f"hits={len((root_census or {}).get('hits', []))} "
                  f"seek-capable={len(seek_capable)}", flush=True)
            for hit in seek_capable[:8]:
                print(f"    seek-capable: {json.dumps(hit, ensure_ascii=False)[:300]}", flush=True)

            out = Path(__file__).resolve().parents[1] / "shots" / "disney-inject.json"
            out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[INFO] evidence -> {out}", flush=True)
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
