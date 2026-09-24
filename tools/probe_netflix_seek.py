"""实测 Netflix「回到开头」的可行路径（CDP 数值判据）。

背景（一次实机 + 两轮产品路径验证得到的事实）：Netflix 的进度条是
``role=slider`` 的 15x15 手柄（``aria-label="Barra de reproducción"``，
``aria-valuenow`` 为毫秒），不是 Prime 那种长条 ``<input>``。

已测出的三条事实：
  1. 手柄在指针静止时会从 DOM 里消失 —— 采样前必须先用原生鼠标移动唤出；
  2. 松手点在轨道**外**（Prime 式的越界 overshoot）时 Netflix 不提交 seek，
     还把这次交互当成点了播放器背景 → 暂停（``aria-valuenow`` 已到 0，但
     ``currentTime`` 不动）；
  3. 松手点在轨道**内**时会提交，但**不是立即生效**：松手后 2 秒读到的
     ``currentTime`` 仍是旧值且 ``paused=true``，恢复播放后才跳到落点
     （实测落点 5.5 秒 = 松手点距轨道左端的 0.14%）。

本探针据此只测「提交 + 恢复」的组合，并测量落点能否进到
``pv_seek.AT_START_SECONDS``（2.0s）以内；判据全部走 CDP 数值，DRM 画面是黑帧，
因此不做截图。不修改页面、不注入行为脚本；按键与拖动走原生输入。

直接打开 ``/watch/<id>`` 会自动播放（启动参数已放开 autoplay），因此传 ``--url``
即可无人值守跑完；不传则在首页等人工点播放。

用法：
  python tools/probe_netflix_seek.py [--url "https://www.netflix.com/watch/<id>"] [--wait 600]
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

from media_probe import deep_key, feature_video, read_player
from pv_browser import launch
from pv_seek import AT_START_SECONDS, drag_to_start

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BROWSE_URL = "https://www.netflix.com/browse"
# 探针要能区分「回到开头」与「本来就在开头」；每条策略前把位置恢复到该门槛之上
MIN_START_POSITION_SECONDS = 30.0
# Netflix 的 ArrowLeft 是 -10 秒；按压次数上限防止无限循环
MAX_ARROW_PRESSES = 30
SPACE_FALLBACK_KEY = " "

# 手柄与它最近的「宽且薄」祖先（= 真轨道）；真轨道的矩形是「松手点落在轨道内」的依据
SLIDER_JS = r"""() => {
  const out = [];
  for (const el of document.querySelectorAll('[role=slider]')) {
    const r = el.getBoundingClientRect();
    let track = null;
    let node = el.parentElement;
    while (node) {
      const tr = node.getBoundingClientRect();
      if (tr.width >= 150 && tr.height <= 16) {
        track = {x: tr.x, y: tr.y, w: tr.width, h: tr.height};
        break;
      }
      node = node.parentElement;
    }
    out.push({
      rect: {x: r.x, y: r.y, w: r.width, h: r.height},
      track,
      now: el.getAttribute('aria-valuenow'),
      max: el.getAttribute('aria-valuemax'),
      label: (el.getAttribute('aria-label') || '').slice(0, 60),
      hit: (() => {
        const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
        return !top ? null : (top === el || el.contains(top) ? 'self' : 'covered');
      })(),
    });
  }
  return out;
}"""


def reveal(page: Page) -> None:
    """用原生鼠标移动唤回被 Netflix 收回的控件（含 ``role=slider`` 手柄）。"""
    page.mouse.move(800, 450)
    page.wait_for_timeout(400)


def sample(page: Page) -> dict[str, Any]:
    """一次采样：正片 CDP 数值 + 手柄 aria-valuenow（手柄值用于区分「提交了没生效」）。"""
    player = read_player(page)
    feature = feature_video(player)
    reveal(page)
    sliders = page.evaluate(SLIDER_JS)
    return {
        "t": feature.get("t") if feature else None,
        "paused": feature.get("paused") if feature else None,
        "duration": feature.get("duration") if feature else None,
        "ready": feature.get("ready") if feature else None,
        "size": feature.get("size") if feature else None,
        "slider_now": sliders[0].get("now") if sliders else None,
        "sliders": sliders,
    }


def ensure_playing(page: Page) -> bool:
    """恢复播放：先按页面级 Space，落空时在正片 frame 内派发（禁止盲 toggle 之外的动作）。"""
    for attempt in ("page", "deep"):
        before = sample(page)
        if before["t"] is not None and not before["paused"]:
            return True
        if attempt == "page":
            page.keyboard.press("Space")
        else:
            deep_key(page, SPACE_FALLBACK_KEY, "Space")
        page.wait_for_timeout(1_500)
    after = sample(page)
    return bool(after["t"] is not None and not after["paused"])


def wait_for_human_playback(page: Page, wait_seconds: int) -> dict[str, Any] | None:
    """等人工点播放：正片在推进且已过门槛，否则每 5 秒看一次。"""
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        state = sample(page)
        if (
            state["t"] is not None
            and not state["paused"]
            and state["t"] > MIN_START_POSITION_SECONDS
            and (state["duration"] or 0) > 300
        ):
            return state
        time.sleep(5)
    return None


def seek_forward(page: Page, target_seconds: float) -> int:
    """用 ArrowRight 把位置推回可测区间（每条策略前复位，避免上一条的落点污染下一条）。"""
    presses = 0
    while presses < MAX_ARROW_PRESSES:
        state = sample(page)
        if state["t"] is None or state["t"] >= target_seconds:
            return presses
        page.keyboard.press("ArrowRight")
        presses += 1
        page.wait_for_timeout(600)
    return presses


def prepare(page: Page) -> bool:
    """策略前置：正在播放，且位置在可测区间内。"""
    if not ensure_playing(page):
        return False
    seek_forward(page, MIN_START_POSITION_SECONDS)
    return ensure_playing(page)


def report(name: str, before: dict[str, Any], after: dict[str, Any], extra: dict[str, Any]) -> bool:
    """对比策略前后采样，打印落点/暂停/手柄值变化，返回该策略是否成功落进开头。"""
    same_player = before["duration"] == after["duration"] and before["duration"] is not None
    landed = after["t"] is not None and after["t"] <= AT_START_SECONDS
    ok = bool(landed and same_player and not after["paused"])
    print(
        f"[{name}] ok={ok} landed={landed} same_player={same_player} "
        f"t {before['t']} -> {after['t']} paused {before['paused']} -> {after['paused']} "
        f"slider_now {before['slider_now']} -> {after['slider_now']} "
        f"dur={after['duration']} extra={json.dumps(extra, ensure_ascii=False)[:200]}",
        flush=True,
    )
    return ok


def drag_inside(page: Page, slider: dict[str, Any], *, steps: int = 20) -> dict[str, Any]:
    """手柄中心按下，拖到轨道内最左（release_x = track.x + 2，不越界）。"""
    rect, track = slider["rect"], slider["track"]
    if track is None:
        return {"skipped": "no_track_ancestor"}
    return drag_to_start(
        page, rect, sample=lambda: None, from_fraction=0.5, steps=steps,
        release_x=track["x"] + 2,
    )


def drag_inside_then_resume(page: Page, slider: dict[str, Any]) -> dict[str, Any]:
    """拖到轨道内最左 + 恢复播放（提交要等恢复后才反映到 currentTime）。"""
    dragged = drag_inside(page, slider)
    page.wait_for_timeout(1_000)
    resumed = ensure_playing(page)
    page.wait_for_timeout(2_000)
    return {**dragged, "resumed": resumed}


def drag_inside_resume_then_left(page: Page, slider: dict[str, Any]) -> dict[str, Any]:
    """上一条 + ArrowLeft 兜底（Netflix 为 -10 秒），直到落点进入门槛。"""
    result = drag_inside_then_resume(page, slider)
    presses = 0
    while presses < 3:
        state = sample(page)
        if state["t"] is not None and state["t"] <= AT_START_SECONDS:
            break
        page.keyboard.press("ArrowLeft")
        presses += 1
        page.wait_for_timeout(800)
    return {**result, "arrow_left_presses": presses}


def keyboard_left_only(page: Page, slider: dict[str, Any]) -> dict[str, Any]:
    """纯键盘兜底：ArrowLeft 连按到落点进门槛，记录需要几次（同时验证是否 clamp 到 0）。"""
    presses = 0
    while presses < MAX_ARROW_PRESSES:
        state = sample(page)
        if state["t"] is not None and state["t"] <= AT_START_SECONDS:
            break
        page.keyboard.press("ArrowLeft")
        presses += 1
        page.wait_for_timeout(500)
    return {"arrow_left_presses": presses}


STRATEGIES: list[tuple[str, Callable[[Page, dict[str, Any]], dict[str, Any]]]] = [
    ("A_drag_inside_then_resume", drag_inside_then_resume),
    ("B_drag_inside_resume_then_left", drag_inside_resume_then_left),
    ("C_keyboard_left_only", keyboard_left_only),
]


def main() -> int:
    """依次跑 A/B/C 三条「回到开头」策略，每条先复位播放与位置，再对比落点是否进 AT_START 门槛。"""
    parser = argparse.ArgumentParser(description="Netflix 回到开头的可行路径实测")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--url", default=BROWSE_URL, help="入口页；传 /watch/<id> 可直接自动播放")
    parser.add_argument("--wait", type=int, default=600, help="等待人工点播放的秒数")
    args = parser.parse_args()

    outcomes: dict[str, bool] = {}
    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            print(f"[INFO] landing url={page.url}", flush=True)
            played = wait_for_human_playback(page, args.wait)
            if played is None:
                print("[FAIL] nothing was playing before the wait expired", flush=True)
                return 1
            print(
                f"[INFO] playing: {json.dumps({k: played[k] for k in ('t', 'paused', 'duration')})}",
                flush=True,
            )
            for name, strategy in STRATEGIES:
                if not prepare(page):
                    print(f"[{name}] skipped: playback is not running", flush=True)
                    continue
                before = sample(page)
                if not before["sliders"]:
                    print(f"[{name}] skipped: no role=slider on this page", flush=True)
                    continue
                try:
                    extra = strategy(page, before["sliders"][0])
                except PlaywrightError as exc:
                    print(f"[{name}] playwright error: {exc.__class__.__name__}", flush=True)
                    continue
                after = sample(page)
                outcomes[name] = report(name, before, after, extra)
            print(f"[SUMMARY] {json.dumps(outcomes, ensure_ascii=False)}", flush=True)
            return 0 if any(outcomes.values()) else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
