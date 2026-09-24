"""实测「暂停后进度栏自然消退」到底花了多久，并做正负对照。

背景：`monitor/start start_mode=from_start` 的收敛序列里，暂停之后要等控件
（进度栏）自然收回才恢复播放（`providers._wait_controls_hidden`）。接口侧首次
实测得到 `controls_hidden: true` 但 `controls_fade_seconds: 0.04` —— 即**首次
探测时控件就已经不在**。这有两种解释，必须分开：

  - 真的已经消退（暂停 + 指针不动超过站点的隐藏时长）；
  - 探针假阴性：把「读不到」当成「没有控件」。

`_wait_controls_hidden` 的判据本身没有任何反例约束，所以本探针做正负对照：

  1. 原生鼠标移动唤出控件 → 探针**必须**报 True（否则判据在「有控件」一侧坏掉，
     等待会立刻假成功）；
  2. 记录消退耗时（判据从 True 翻到 False 的间隔）——这才是校准
     `CONTROLS_FADE_TIMEOUT_SECONDS`（现记 10s）的依据；
  3. 探头在「暂停」与「播放」两种状态下都做一遍：站点在暂停时会不会保持常显，
     决定等待会不会白等满预算。

**轮询期间绝不移动指针**：任何真实位移都会重置站点的隐藏计时（这正是
`controls_visible` 必须是纯 DOM 探针的原因）。

用法：
  python tools/probe_controls_fade.py --provider disneyplus [--url "<play url>"] [--wait 600]
  python tools/probe_controls_fade.py --provider netflix --url "https://www.netflix.com/watch/<id>"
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

from providers import CONTROLS_FADE_POLL_MS, get_provider, hover_visible_player
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 单次观测的轮询上限：够长到能区分「站点隐藏时长」与「常显」
OBSERVE_TIMEOUT_SECONDS = 25.0
# 唤出控件后先等它真的出现，再开始计时（否则会把「唤出中」算成「消退中」）
REVEAL_TIMEOUT_SECONDS = 5.0


def sample(page: Page, provider: Any) -> dict[str, Any]:
    """一次只读采样：取 provider 状态里的正片位置/暂停/就绪等关键字段。"""
    state = provider.read_state(page)
    feature = (state or {}).get("_feature") or {}
    return {"contentT": feature.get("contentT"), "t": feature.get("t"),
            "paused": feature.get("paused"), "ready": feature.get("ready"),
            "size": feature.get("size")}


def wait_readable(page: Page, provider: Any, wait_seconds: int) -> dict[str, Any] | None:
    """等正片可读；`/play/<uuid>` 与 `/watch/<id>` 都会自己起播，读不到就留给人工点播放。"""
    deadline = time.monotonic() + wait_seconds
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = sample(page, provider)
        if state.get("contentT") is not None or state.get("t") is not None:
            print(f"[INFO] player: {json.dumps(state, ensure_ascii=False)}", flush=True)
            return state
        last = state
        page.wait_for_timeout(3_000)
    print(f"[INFO] nothing readable before the wait expired: {json.dumps(last, ensure_ascii=False)}",
          flush=True)
    return None


def reveal(page: Page, provider: Any) -> dict[str, Any]:
    """原生位移唤出控件，并等到探针看见它们（正对照的起点）。"""
    deadline = time.monotonic() + REVEAL_TIMEOUT_SECONDS
    attempts = 0
    while time.monotonic() < deadline:
        hover_visible_player(page, settle_ms=600)
        attempts += 1
        if provider.controls_visible(page):
            return {"visible": True, "attempts": attempts}
        page.wait_for_timeout(300)
    return {"visible": False, "attempts": attempts,
            "visible_now": provider.controls_visible(page)}


def observe_fade(page: Page, provider: Any) -> dict[str, Any]:
    """只轮询探针（零鼠标输入），记录从「可见」翻到「不可见」的耗时。"""
    started = time.monotonic()
    polls = 0
    while True:
        visible = provider.controls_visible(page)
        polls += 1
        if not visible:
            return {"hidden": True, "seconds": round(time.monotonic() - started, 2), "polls": polls}
        if time.monotonic() - started >= OBSERVE_TIMEOUT_SECONDS:
            return {"hidden": False, "seconds": round(time.monotonic() - started, 2),
                    "polls": polls}
        page.wait_for_timeout(CONTROLS_FADE_POLL_MS)


def set_paused(page: Page, provider: Any, wanted: bool) -> dict[str, Any]:
    """按 Worker 的口径切暂停/播放（先读后按，禁盲 toggle）。"""
    for _attempt in range(6):
        state = sample(page, provider)
        paused = state.get("paused")
        if paused is None:
            return {"ok": False, "reason": "feature_unreadable", "state": state}
        if bool(paused) == wanted:
            return {"ok": True, "state": state}
        hover_visible_player(page, settle_ms=0)
        page.keyboard.press("Space")
        page.wait_for_timeout(1_000)
    return {"ok": False, "reason": "key_did_not_take", "state": sample(page, provider)}


def observe(page: Page, provider: Any, label: str, *, paused: bool) -> dict[str, Any]:
    """一个对照点：切到目标播放状态 → 唤出控件 → 纯轮询测消退。"""
    switch = set_paused(page, provider, paused)
    if not switch.get("ok"):
        print(f"[FAIL] {label}: could not reach paused={paused}: "
              f"{json.dumps(switch, ensure_ascii=False)}", flush=True)
        return {"label": label, "ok": False, "switch": switch}
    revealed = reveal(page, provider)
    if not revealed["visible"]:
        print(f"[FAIL] {label}: controls never appeared after a real reveal → the probe is "
              f"blind on the visible side: {json.dumps(revealed, ensure_ascii=False)}", flush=True)
        return {"label": label, "ok": False, "reveal": revealed}
    fade = observe_fade(page, provider)
    print(f"[RESULT] {label}: reveal_attempts={revealed['attempts']} "
          f"fade={json.dumps(fade, ensure_ascii=False)}", flush=True)
    return {"label": label, "ok": True, "reveal": revealed, "fade": fade,
            "state": switch["state"]}


def main() -> int:
    """打开播放页，分别在暂停态与播放态做「唤出控件→纯轮询测消退」两个对照点。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="disneyplus")
    parser.add_argument("--url", default=None, help="省略则用 provider 首页，人工选片")
    parser.add_argument("--browser", default=None, help="省略则跟 provider 的首选浏览器")
    parser.add_argument("--wait", type=int, default=600, help="等正片可读/人工点播放的秒数")
    args = parser.parse_args()

    provider = get_provider(args.provider)
    browser = args.browser or provider.browsers[0]
    results: list[dict[str, Any]] = []
    with sync_playwright() as p:
        ctx = launch(p, browser=browser, native_window=True)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(args.url or provider.home_url, wait_until="domcontentloaded", timeout=60_000)
        print(f"[INFO] provider={provider.id} browser={browser} url={page.url}", flush=True)
        if wait_readable(page, provider, args.wait) is None:
            print("[FAIL] no feature player was readable before the wait expired", flush=True)
        else:
            # 两个对照点：暂停态（真实流程用的状态）与播放态。
            results.append(observe(page, provider, "paused", paused=True))
            results.append(observe(page, provider, "playing", paused=False))
        ctx.close()

    print(f"[SUMMARY] {json.dumps(results, ensure_ascii=False)}", flush=True)
    return 0 if results and all(item.get("ok") for item in results) else 1


if __name__ == "__main__":
    sys.exit(main())
