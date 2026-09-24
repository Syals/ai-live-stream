"""测「拖动进度条后弹出的字幕提示」在屏幕上停留多久。

背景：Worker 的 `monitor_tick` 把 `provider.content_error(snapshot)` 非空当成
`content_or_player_error`，而 `_escalate` 会 `monitoring=False` + 转 INTERRUPTED_WAITING
—— 监控直接停止。但 HBO 拖动后会弹一次 `Subtítulos no disponibles`（字幕提示，
不是播放失败），且两个站点用的正则都能命中它。

如果该提示在屏幕上停留超过采样间隔，一次人工拖动就能误停监控。
本探针量化这个时间窗：点播放 -> 等正片推进 -> 拖到开头 -> 每秒采样 contentError。

只读判据：currentTime / paused / contentError / playerMessage。

用法：python tools/probe_toast_window.py ["<hbo detail url>"]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import feature_time, feature_video, find_scrubber_deep, read_player
from providers import get_provider
from pv_browser import launch
from pv_page import shot
from pv_seek import drag_to_start

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://play.hbomax.com/show/c68e69d7-9317-428a-a615-cdf8fe5a2e06"
# 拖动前必须已播过这么久，否则「回到开头」无法与「本来就在开头」区分
SEEK_MIN_BEFORE_SECONDS = 10.0
# 采样窗口：覆盖 Worker 允许的最大采样间隔（5s）的数倍
SAMPLE_SECONDS = 20


def current_error(page: Page, provider) -> dict:
    """按 Worker 的方式取一次快照并判定内容错误。"""
    player = read_player(page)
    if player is None:
        return {"readable": False}
    return {
        "readable": True,
        "content_error": provider.content_error(player),
        "player_error": provider.player_error(player),
        "t": feature_time(player),
        "paused": (feature_video(player) or {}).get("paused"),
    }


def main() -> int:
    """进入 HBO 正片并拖到开头，每秒采样 contentError，量化字幕提示的可见时间窗。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("url", nargs="?", default=DEFAULT_URL)
    args = parser.parse_args()

    provider = get_provider("hbo")
    with sync_playwright() as pw:
        ctx = launch(pw, browser="edge")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            # 1. 点详情页的播放入口，进入正片
            print("[STEP] 等待详情页就绪并点击 play_button ...")
            page.wait_for_selector("[data-testid=play_button]", timeout=60_000)
            page.click("[data-testid=play_button]")
            print(f"[STEP] 点击后 url={page.url[:90]}")

            # 2. 等正片推进到可拖动的程度
            print(f"[STEP] 等正片播过 {SEEK_MIN_BEFORE_SECONDS}s ...")
            deadline = time.monotonic() + 90
            t0 = None
            while time.monotonic() < deadline:
                state = current_error(page, provider)
                t0 = state.get("t")
                if t0 and t0 >= SEEK_MIN_BEFORE_SECONDS:
                    break
                page.wait_for_timeout(1000)
            print(f"[STEP] 拖动前 t={t0}")

            # 3. 拖到开头（这是触发字幕提示的动作）
            print("[STEP] 拖进度条到开头 ...")
            scrubber = find_scrubber_deep(page, read_player(page))
            if scrubber["bar"] is None:
                print(f"[FAIL] 没找到进度条: {json.dumps(scrubber['candidates'], ensure_ascii=False)[:200]}")
                return 1
            moved = drag_to_start(page, scrubber["bar"])
            print(f"[STEP] drag_to_start -> {json.dumps(moved, ensure_ascii=False)[:200]}")

            # 4. 每秒采样 contentError，测提示的存活窗口
            print(f"\n[SAMPLE] 拖动后每秒采样 contentError（共 {SAMPLE_SECONDS}s）")
            print(f"{'elapsed':>8} {'t':>8} {'paused':>7}  {'content_error':<30} {'player_error'}")
            hits: list[float] = []
            started = time.monotonic()
            for _ in range(SAMPLE_SECONDS):
                state = current_error(page, provider)
                elapsed = round(time.monotonic() - started, 1)
                err = state.get("content_error")
                if err:
                    hits.append(elapsed)
                print(f"{elapsed:>8} {state.get('t')!s:>8} {state.get('paused')!s:>7}  "
                      f"{str(err)[:30]:<30} {str(state.get('player_error'))[:30]}")
                time.sleep(1)

            print("\n[RESULT]")
            if not hits:
                print("  字幕提示从未被 content_error 命中：不会误停监控")
            else:
                window = round(hits[-1] - hits[0] + 1, 1)
                print(f"  命中窗口: {hits[0]}s -> {hits[-1]}s  (持续 {window}s, {len(hits)}/{SAMPLE_SECONDS} 次)")
                print("  采样间隔 <= 该窗口即会误报 content_or_player_error 并停止监控")
            shot(page, "toast_window")
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
