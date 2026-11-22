"""实测 Disney+「回到开头」的可行路径（CDP 数值判据，逐条策略对照）。

机制换代史（两次实机取证）：

  - **旧架构（2026-11-15 白天）**：进度条能定位到（``progress-bar__time-bar``），
    但 ``elementFromPoint`` 命中的是 ``MAIN-APP-CONTROLS-OVERLAY``，原生拖动完全
    无效；React fiber 上挂着站点播放器对象 ``seek(ms)``/``scrub``/``play``/``pause``，
    ``player.seek(0)`` 实测 7/7 成功（ready=4 时）。
  - **pbx 播放器换代（2026-11-15 晚）**：fiber 播放器对象随换代消失——
    ``<video>`` 祖先链上不再有 React fiber，整棵 React 树（129 个 fiber）扫不到
    任何控制对象（``tools/probe_disney_inject.py``、证据 ``shots/disney-inject.json``）；
    同时元素接口全通：``video.pause()/play()`` 即时生效，``video.currentTime = x``
    精确落点（30 → 落 30 继续推进；0 → 一拍落 0）。生产机制随之换成
    ``providers._disneyplus_seek_to_start``（``mechanism="media_element"``）。

本探针对照三条路径（每条都先复位到可测区间再测）：
  A. 生产机制：直接跑 ``providers._disneyplus_seek_to_start``（元素赋值 + 就绪门 + 落点轮询）
  B. 原生拖动进度条（对照组：确认覆盖层拦拖是否仍然成立）
  C. 键盘 ``ArrowLeft``/``Home``（对照组：原生输入的最后一条路）

用法：
  python tools/probe_disney_seek.py --url "https://www.disneyplus.com/es-es/play/<id>" \
      [--browser chrome] [--wait 900]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from providers import (
    Provider,
    _disneyplus_seek_to_start,
    disneyplus_position,
    get_provider,
    hover_visible_player,
)
from pv_browser import BROWSER_CHOICES, launch
from pv_seek import AT_START_SECONDS, drag_to_start

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROVIDER_ID = "disneyplus"
# 探针自己的复位/对照用：给元素前进赋值（**不是产线机制**，元素赋值路线已在
# 2026-11-21 被实机否决；这里只用来把位置推到可测区间）。
DISNEYPLUS_MEDIA_SEEK_JS = r"""([seconds]) => {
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
  if (!target) return {ok: false, reason: 'no_media_element'};
  const before = target.currentTime;
  target.currentTime = seconds;
  return {ok: true, before: Math.round(before * 100) / 100,
          after: Math.round(target.currentTime * 100) / 100,
          ready: target.readyState};
}"""
# 只把 0 附近当作「回到开头」的落点；与 Worker 的 seek 判据同源
AT_START = AT_START_SECONDS
# 每条策略前先把位置推到该门槛之上，否则「本来就在开头」会伪装成成功
MIN_START_POSITION_SECONDS = 30.0
SCROLL_FORWARD_SECONDS = 300.0
MAX_ARROW_PRESSES = 30
KEYS = ("ArrowLeft", "Home")


def sample(page: Page, provider: Provider) -> dict[str, Any]:
    """身份判别属性每拍可见（规则：先验证观测对象身份）。"""
    state = provider.read_state(page)
    feature = (state or {}).get("_feature") or {}
    return {"t": feature.get("t"), "paused": feature.get("paused"),
            "ready": feature.get("ready"), "size": feature.get("size"),
            "duration": feature.get("duration"), "ended": feature.get("ended")}


def wait_for_playback(page: Page, provider: Provider, wait_seconds: int) -> dict[str, Any] | None:
    """``/play/<uuid>`` 会自己续播；仍读不到就留给人工点播放。"""
    deadline = time.monotonic() + wait_seconds
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = sample(page, provider)
        if state.get("t") is not None:
            print(f"[INFO] player: {json.dumps(state, ensure_ascii=False)}", flush=True)
            return state
        last = state
        time.sleep(5)
    print(f"[INFO] nothing readable before the wait expired: {json.dumps(last, ensure_ascii=False)}",
          flush=True)
    return None


def element_seek(page: Page, seconds: float) -> dict[str, Any]:
    """元素接口赋值（受测机制的直接入口，也用于复位推进）。"""
    return page.evaluate(DISNEYPLUS_MEDIA_SEEK_JS, [seconds])


def resume(page: Page, provider: Provider) -> dict[str, Any]:
    """恢复播放：先 Space，落空时在播放器区域点一下（不盲 toggle：先读 paused）。"""
    before = sample(page, provider)
    if not before.get("paused"):
        return {"already_playing": True, "t": before.get("t")}
    hover_visible_player(page, settle_ms=0)
    page.keyboard.press("Space")
    page.wait_for_timeout(1_500)
    after_space = sample(page, provider)
    if not after_space.get("paused"):
        return {"resumed_by": "space", "t": after_space.get("t")}
    box = page.evaluate(
        "() => { const v = [...document.querySelectorAll('video')]"
        ".find((x) => x.clientWidth > 0); if (!v) return null;"
        " const r = v.getBoundingClientRect();"
        " return {x: r.x + r.width / 2, y: r.y + r.height / 2}; }"
    )
    if not box:
        return {"resumed_by": None, "reason": "no_visible_video"}
    page.mouse.move(box["x"], box["y"])
    page.wait_for_timeout(300)
    page.mouse.click(box["x"], box["y"])
    page.wait_for_timeout(1_500)
    after_click = sample(page, provider)
    return {"resumed_by": "click" if not after_click.get("paused") else None,
            "t": after_click.get("t"), "click_at": box}


def wait_until_ready(page: Page, provider: Provider, timeout: float = 60.0) -> dict[str, Any]:
    """等到位置真的可读（``ready>0`` 且有读数），否则复位/seek 都只是空跑。"""
    deadline = time.monotonic() + timeout
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = sample(page, provider)
        if state.get("t") is not None and (state.get("ready") or 0) > 0:
            return state
        page.wait_for_timeout(2_000)
    return state


def prepare(page: Page, provider: Provider) -> dict[str, Any]:
    """复位到可测区间：先用元素接口推到门槛之上（顺带验证它是否真的生效）。

    推完要等位置确实上去：元素赋值通常一拍生效，但重缓冲时也要轮询确认，
    不等就会把「还没应用」误判成「推送失败」。
    """
    wait_until_ready(page, provider)
    moved = element_seek(page, SCROLL_FORWARD_SECONDS)
    deadline = time.monotonic() + 30.0
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_500)
        state = sample(page, provider)
        position = disneyplus_position(page)
        if position is not None and position >= MIN_START_POSITION_SECONDS:
            break
        if position is None:
            element_seek(page, SCROLL_FORWARD_SECONDS)
    if state.get("paused"):
        state["resume"] = resume(page, provider)
    return {"scroll": moved, "state": state}


def production_seek_to_start(page: Page, _provider: Provider) -> dict[str, Any]:
    """A：生产机制 ``providers._disneyplus_seek_to_start``（元素赋值 + 就绪门 + 落点轮询）。"""
    return _disneyplus_seek_to_start(page, None)


def drag_scrubber(page: Page, provider: Provider) -> dict[str, Any]:
    """B：原生拖动（对照组）。轨道被测到 covered 时也照测，用来确认「确实无效」。"""
    from media_probe import find_scrubber_deep

    state = provider.read_state(page)
    scrubber = find_scrubber_deep(page, state)
    if scrubber["bar"] is None:
        return {"skipped": "scrubber_not_found", "candidates": scrubber.get("candidates", [])}
    drag = drag_to_start(page, scrubber["bar"], sample=lambda: disneyplus_position(page))
    return {"bar": scrubber["bar"], "drag": drag}


def keyboard_seek(page: Page) -> dict[str, Any]:
    """C：原生键盘兜底，逐键计数直到落点进门槛（同时验证 Home 有没有绑定）。"""
    attempts: list[dict[str, Any]] = []
    for key in KEYS:
        presses = 0
        while presses < MAX_ARROW_PRESSES:
            hover_visible_player(page, settle_ms=0)
            page.keyboard.press(key)
            presses += 1
            # 按压是异步生效的：不等就采样会把「还没应用」当成「按键无效」
            page.wait_for_timeout(1_200)
            position = disneyplus_position(page)
            if position is not None and position <= AT_START:
                break
        attempts.append({"key": key, "presses": presses})
        position = disneyplus_position(page)
        if position is not None and position <= AT_START:
            break
    return {"attempts": attempts}


STRATEGIES: list[tuple[str, Callable[[Page, Provider], dict[str, Any]]]] = [
    ("A_element_seek", production_seek_to_start),
    ("B_native_drag", drag_scrubber),
    ("C_keyboard", lambda page, _provider: keyboard_seek(page)),
]


def main() -> int:
    """依次跑 A/B/C 三条「回到开头」策略，每条先复位位置再测，汇总各自是否落进开头门槛。"""
    parser = argparse.ArgumentParser(description="Disney+ 回到开头的可行路径实测")
    parser.add_argument("url", nargs="?", default=None)
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="chrome",
                        help="Disney+ 必须用 chrome（Edge 实测不真正播放）")
    parser.add_argument("--wait", type=int, default=900, help="等待播放器可读的秒数")
    args = parser.parse_args()

    provider = get_provider(PROVIDER_ID)
    entry = args.url or provider.home_url
    outcomes: dict[str, bool] = {}

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(entry, wait_until="domcontentloaded", timeout=60_000)
            print(f"[INFO] landing url={page.url} is_target={provider.is_target_url(page.url)}",
                  flush=True)
            if wait_for_playback(page, provider, args.wait) is None:
                print("[FAIL] no player state before the wait expired", flush=True)
                return 1

            for name, strategy in STRATEGIES:
                reset = prepare(page, provider)
                before = sample(page, provider)
                print(f"[{name}] before={json.dumps(before, ensure_ascii=False)} "
                      f"reset={json.dumps(reset, ensure_ascii=False)[:220]}", flush=True)
                start_position = disneyplus_position(page)
                if start_position is None or start_position < MIN_START_POSITION_SECONDS:
                    print(f"[{name}] skipped: could not get above "
                          f"{MIN_START_POSITION_SECONDS}s (t={start_position})", flush=True)
                    continue
                try:
                    extra = strategy(page, provider)
                except PlaywrightError as exc:
                    print(f"[{name}] playwright error: {exc.__class__.__name__}", flush=True)
                    continue
                page.wait_for_timeout(1_500)
                after = sample(page, provider)
                landing = disneyplus_position(page)
                same_player = after.get("duration") == before.get("duration")
                landed = landing is not None and landing <= AT_START
                outcomes[name] = bool(landed)
                print(f"[{name}] landed={landed} same_player={same_player} "
                      f"position {start_position} -> {landing} "
                      f"(duration {before.get('duration')} -> {after.get('duration')}) "
                      f"paused {before.get('paused')} -> {after.get('paused')} "
                      f"extra={json.dumps(extra, ensure_ascii=False, default=str)[:400]}", flush=True)

            print(f"[SUMMARY] {json.dumps(outcomes, ensure_ascii=False)}", flush=True)
            return 0 if any(outcomes.values()) else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
