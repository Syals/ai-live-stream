"""实测 Disney+「回到开头」的可行路径（CDP 数值判据，逐条策略对照）。

一次性实机取证得到的事实（``/es-es/play/<uuid>``，正片在播）：

  1. 进度条能定位到 —— ``div.progress-bar__total-duration progress-bar__time-bar``
     （实测 1432x4 @ y=681），但 ``elementFromPoint`` 命中的是
     ``MAIN-APP-CONTROLS-OVERLAY``（整个播放器区域都被它盖住，hit chain 里还有
     ``mini-player-inner``），**原生拖动完全无效**：按住期间 sampling 三次都是
     56.98，松手后仍是 56.98（``applied`` 30 次重试都没变化）。
     这与 HBO 的「信息浮层比真轨道更宽」是同类陷阱，只是 Disney+ 覆盖得更彻底。
  2. 播放器对象挂在 ``<video>`` 上方的 React fiber 上，具备 ``seek``/``scrub``/``play``/
     ``pause``；但同一 context 里**没有** ``seekTo``（实测 ``hasSeekTo=false``），
     所以可用的提交入口是 ``player.seek(ms)``。
  3. 内容时间与 ``currentTime`` 分离（同帧：``currentTime=20.03``、
     ``playheadPositionMs=51362``），所以落点判据必须读后者。

本探针据此对照三条路径（每条都先复位到可测区间再测）：
  A. 站点播放器对象 ``player.seek(0)``（上述第 2 条的直接验证）
  B. 原生拖动进度条（保留为对照组：用来确认它到底有没有生效）
  C. 键盘 ``ArrowLeft``/``Home``（原生输入的最后一条路）

用法：
  python tools/probe_disney_seek.py [--url "https://www.disneyplus.com/es-es/play/<id>"] [--wait 900]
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
    DISNEYPLUS_SEEK_JS,
    Provider,
    _wait_for_disneyplus_position,
    get_provider,
    hover_visible_player,
    safe_probe,
)
from pv_browser import BROWSER_CHOICES, launch
from pv_seek import AT_START_SECONDS, drag_to_start

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROVIDER_ID = "disneyplus"
# 只把 0 附近当作「回到开头」的落点；与 Worker 的 seek 判据同源
AT_START = AT_START_SECONDS
# 每条策略前先把位置推到该门槛之上，否则「本来就在开头」会伪装成成功
MIN_START_POSITION_SECONDS = 30.0
SCROLL_FORWARD_MS = 300_000
MAX_ARROW_PRESSES = 30
KEYS = ("ArrowLeft", "Home")


def sample(page: Page, provider: Provider) -> dict[str, Any]:
    """两个时间读数并列打印：分不出它们就无法判断 seek 到底有没有生效。"""
    state = provider.read_state(page)
    feature = (state or {}).get("_feature") or {}
    probe = safe_probe(page) or {}
    hover_visible_player(page, settle_ms=200)
    return {
        "t": feature.get("t"),
        "contentT": feature.get("contentT"),
        "paused": feature.get("paused"),
        "ready": feature.get("ready"),
        "size": feature.get("size"),
        "duration": feature.get("duration"),
        "found": probe.get("found"),
        "hasSeekTo": probe.get("hasSeekTo"),
    }


def wait_for_playback(page: Page, provider: Provider, wait_seconds: int) -> dict[str, Any] | None:
    """``/play/<uuid>`` 会自己续播；仍读不到就留给人工点播放。"""
    deadline = time.monotonic() + wait_seconds
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = sample(page, provider)
        if state.get("contentT") is not None or state.get("t") is not None:
            print(f"[INFO] player: {json.dumps(state, ensure_ascii=False)}", flush=True)
            return state
        last = state
        time.sleep(5)
    print(f"[INFO] nothing readable before the wait expired: {json.dumps(last, ensure_ascii=False)}",
          flush=True)
    return None


def player_seek(page: Page, position_ms: int) -> dict[str, Any]:
    """直接调用站点播放器对象（``player.seek(ms)``；``preferSeekTo=False``）。"""
    probe = safe_probe(page)
    if probe is None or not probe.get("found"):
        return {"ok": False, "reason": "player_object_not_found", "probe": probe}
    try:
        result = page.evaluate(DISNEYPLUS_SEEK_JS, [position_ms, False])
    except PlaywrightError as exc:
        return {"ok": False, "reason": exc.__class__.__name__}
    return {**(result or {}), "hasSeekTo": probe.get("hasSeekTo"),
            "baseline_ms": probe.get("positionMs"), "target_ms": position_ms}


def resume(page: Page, provider: Provider) -> dict[str, Any]:
    """恢复播放：先 Space，落空时在播放器区域点一下（不盲 toggle：先读 paused）。"""
    before = sample(page, provider)
    if not before.get("paused"):
        return {"already_playing": True, "t": before.get("contentT")}
    hover_visible_player(page, settle_ms=0)
    page.keyboard.press("Space")
    page.wait_for_timeout(1_500)
    after_space = sample(page, provider)
    if not after_space.get("paused"):
        return {"resumed_by": "space", "t": after_space.get("contentT")}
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
            "t": after_click.get("contentT"), "click_at": box}


def wait_until_ready(page: Page, provider: Provider, timeout: float = 60.0) -> dict[str, Any]:
    """等到位置真的可读（``ready>0`` 且探针有值）。

    实测：刚导航完时播放器对象已存在、``seek()`` 也返回 ``ok``，但 ``positionMs`` 是
    ``null`` —— 那次 seek 实际什么都没干（``baseline_ms=null``），于是策略被当成
    「位置不够靠后」白白跳过。所以必须先等到可读再开始测。
    """
    deadline = time.monotonic() + timeout
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = sample(page, provider)
        if state.get("contentT") is not None and (state.get("ready") or 0) > 0:
            return state
        page.wait_for_timeout(2_000)
    return state


def prepare(page: Page, provider: Provider) -> dict[str, Any]:
    """复位到可测区间：先用播放器对象推到门槛之上（顺带验证它是否真的生效）。

    推完要等位置确实上去：实测推送是异步的（``89.77 → 300.7`` 在两秒后才读到），
    不等就会把「还没应用」误判成「推送失败」。
    """
    wait_until_ready(page, provider)
    moved = player_seek(page, SCROLL_FORWARD_MS)
    deadline = time.monotonic() + 30.0
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_500)
        state = sample(page, provider)
        position = state.get("contentT") if state.get("contentT") is not None else state.get("t")
        if position is not None and position >= MIN_START_POSITION_SECONDS:
            break
        if position is None:
            player_seek(page, SCROLL_FORWARD_MS)
    if state.get("paused"):
        state["resume"] = resume(page, provider)
    return {"scroll": moved, "state": state}


def api_seek_to_start(page: Page, provider: Provider) -> dict[str, Any]:
    """A：站点播放器对象 seek(0)，再按 Worker 的口径回读确认。"""
    result = player_seek(page, 0)
    applied = _wait_for_disneyplus_position(page)
    return {"call": result, "applied": applied}


def drag_scrubber(page: Page, provider: Provider) -> dict[str, Any]:
    """B：原生拖动（对照组）。轨道被测到 covered 时也照测，用来确认「确实无效」。"""
    from media_probe import find_scrubber_deep

    state = provider.read_state(page)
    scrubber = find_scrubber_deep(page, state)
    if scrubber["bar"] is None:
        return {"skipped": "scrubber_not_found", "candidates": scrubber.get("candidates", [])}
    drag = drag_to_start(page, scrubber["bar"],
                         sample=lambda: provider.time_of(provider.read_state(page)))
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
            probe = safe_probe(page) or {}
            position_ms = probe.get("positionMs")
            if isinstance(position_ms, (int, float)) and position_ms / 1000.0 <= AT_START:
                break
        attempts.append({"key": key, "presses": presses})
        probe = safe_probe(page) or {}
        position_ms = probe.get("positionMs")
        if isinstance(position_ms, (int, float)) and position_ms / 1000.0 <= AT_START:
            break
    return {"attempts": attempts}


STRATEGIES: list[tuple[str, Callable[[Page, Provider], dict[str, Any]]]] = [
    ("A_player_api_seek", api_seek_to_start),
    ("B_native_drag", drag_scrubber),
    ("C_keyboard", lambda page, _provider: keyboard_seek(page)),
]


def main() -> int:
    """依次跑 A/B/C 三条「回到开头」策略，每条先复位位置再测，汇总各自是否落进开头门槛。"""
    parser = argparse.ArgumentParser(description="Disney+ 回到开头的可行路径实测")
    parser.add_argument("url", nargs="?", default=None)
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="edge")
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
                start_position = before.get("contentT") if before.get("contentT") is not None \
                    else before.get("t")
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
                landing = after.get("contentT") if after.get("contentT") is not None \
                    else after.get("t")
                same_player = after.get("duration") == before.get("duration")
                landed = landing is not None and landing <= AT_START
                outcomes[name] = bool(landed)
                print(f"[{name}] landed={landed} same_player={same_player} "
                      f"contentT {before.get('contentT')} -> {after.get('contentT')} "
                      f"(currentTime {before.get('t')} -> {after.get('t')}) "
                      f"paused {before.get('paused')} -> {after.get('paused')} "
                      f"extra={json.dumps(extra, ensure_ascii=False, default=str)[:400]}", flush=True)

            print(f"[SUMMARY] {json.dumps(outcomes, ensure_ascii=False)}", flush=True)
            return 0 if any(outcomes.values()) else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
