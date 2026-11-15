"""端到端验证 provider.seek_to_start 的两条机制（不经 HTTP，直接驱动 provider）。

为什么单独验证：单元测试用 fake page，只能证明「分支逻辑对」，不能证明
「真的能回到开头」。而 provider 内部的机制差异恰恰是实测才暴露问题的地方：

  A. 详情页 + 有观看进度 → 点原生 restart_button（实测落点 0.01s）
  B. 播放页 → 无 restart_button → 回退拖进度条（实测落点 0.02-0.5s）

本脚本直接调 ``provider.seek_to_start(page, snapshot)``，机制部分与 Worker 走的是
**同一个函数**，因此能证明该实现真实可用（HTTP 层只是转发）；差别是 Worker 现在
**先暂停再调它**（`playback_worker._seek_to_start`），本脚本保持播放态调用 ——
即本脚本测的是「机制本身」，不覆盖暂停态下的行为。

判据全部走 CDP 数值（currentTime / paused / duration / readyState）。

用法：python tools/verify_seek_provider.py ["<hbo detail url>"]
"""

from __future__ import annotations

import argparse
import io
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import read_player
from providers import get_provider
from pv_browser import launch
from pv_page import shot
from pv_seek import AT_START_SECONDS

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_DETAIL = "https://play.hbomax.com/show/c68e69d7-9317-428a-a615-cdf8fe5a2e06"
PLAY_SECONDS = 90.0


def wait_detail(page: Page, timeout_ms: int = 90_000) -> bool:
    """轮询等详情页 ``play_button`` 出现；evaluate 抛错（SPA 导航）当作未就绪继续等。"""
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        try:
            if page.query_selector('[data-testid="play_button"]'):
                return True
        except Exception as exc:  # noqa: BLE001
            # SPA 切路由时 execution context 被销毁；必须把原因打出来，
            # 静默吞掉会把「读不到页面」伪装成「按钮不存在」。
            print(f"[INFO] detail poll skipped: {exc.__class__.__name__}")
        page.wait_for_timeout(500)
    return False


def wait_feature(ctx, min_seconds: float = 300.0, timeout_s: float = 120.0):
    """等一个就绪的正片，返回 (page, feature)。快照 key 是 ``ready`` 不是 ``readyState``。"""
    clock = ctx.pages[0]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for candidate in ctx.pages:
            if candidate.is_closed():
                continue
            player = read_player(candidate)
            if player is None:
                continue
            videos = [v for v in (player.get("videos") or [])
                      if (v.get("duration") or 0) > min_seconds]
            if not videos:
                continue
            feature = max(videos, key=lambda v: v.get("duration") or 0)
            if (feature.get("ready") or 0) >= 2:
                return candidate, feature
        clock.wait_for_timeout(500)
    return None


def main() -> int:
    """先播一段产生进度，再分别验证详情页（restart_button）与播放页（拖动）两条 seek 机制。"""
    parser = argparse.ArgumentParser(description="验证 provider.seek_to_start 两条机制")
    parser.add_argument("url", nargs="?", default=DEFAULT_DETAIL)
    parser.add_argument("--browser", default="edge")
    args = parser.parse_args()

    provider = get_provider("hbo")
    failures: list[str] = []

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            if not wait_detail(page):
                print("[FAIL] 详情页未就绪")
                return 1
            print("[INFO] 详情页就绪")

            # ---- 先播一段以产生观看进度（restart_button 需要它）------------
            print(f"[STEP] 点 play_button，播到 {PLAY_SECONDS:.0f}s")
            page.click('[data-testid="play_button"]')
            found = wait_feature(ctx)
            if found is None:
                print("[FAIL] 未出现正片")
                return 1
            player_page, feature = found
            print(f"[INFO] 正片 dur={feature.get('duration')} t={feature.get('t')}")
            while (feature.get("t") or 0) < PLAY_SECONDS:
                player_page.wait_for_timeout(2_000)
                refreshed = wait_feature(ctx, timeout_s=30)
                if refreshed is None:
                    print("[FAIL] 播放中丢失正片")
                    return 1
                player_page, feature = refreshed
            played_t = feature.get("t")
            played_dur = feature.get("duration")
            player_page.keyboard.press("Space")   # 暂停一次，落盘进度
            player_page.wait_for_timeout(3_000)
            print(f"[INFO] 已播到 t={played_t}（暂停以落盘进度）")

            # ---- A. 详情页上 seek → 应点原生 restart_button -----------------
            # **必须先测 A**：restart_button 只在有观看进度时出现，而 B 的拖动会把
            # 进度推回 0、使按钮消失（首次验证就是因为先跑 B 而误报 A 失败）。
            print("\n[STEP A] 回详情页调 provider.seek_to_start → 预期点 restart_button")
            player_page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            wait_detail(player_page)
            has_restart = player_page.query_selector('[data-testid="restart_button"]') is not None
            print(f"[A] 详情页存在 restart_button: {has_restart}")
            before_a = provider.read_state(player_page)
            result_a = provider.seek_to_start(player_page, before_a)
            print(f"[A] mechanism={result_a.get('mechanism')} "
                  f"clicked_at={result_a.get('clicked_at')}")
            found_a = wait_feature(ctx, timeout_s=90)
            if found_a is None:
                failures.append("A: 点击后未回到正片")
                after_a = None
            else:
                _, feature_a = found_a
                after_a = feature_a.get("t")
                same = feature_a.get("duration") == played_dur
                landed_a = after_a is not None and after_a <= AT_START_SECONDS
                print(f"[A] t {played_t} -> {after_a} "
                      f"same_player={same} landed_at_start={landed_a}")
                if result_a.get("mechanism") != "restart_button":
                    failures.append(f"A: 详情页应点 restart_button（实际 {result_a.get('mechanism')}）")
                if not landed_a:
                    failures.append(f"A: restart_button 未落到开头 (after_t={after_a})")
            shot(player_page, "seek_provider_A_detail")

            # ---- B. 播放页上 seek → 应回退拖进度条 --------------------------
            print("\n[STEP B] 在**播放页**调 provider.seek_to_start → 预期回退拖动")
            if found_a is None:
                print("[SKIP] B 需要播放页，A 未回到正片")
            else:
                play_page, _ = found_a
                # 重新播一段，让位置远离 0（否则「回到开头」无法与「本来就在开头」区分）
                if (provider.time_of(provider.read_state(play_page)) or 0) < 10:
                    play_page.keyboard.press("Space")   # 若处于暂停则恢复
                    play_page.wait_for_timeout(8_000)
                    play_page.keyboard.press("Space")
                    play_page.wait_for_timeout(1_000)
                before_b = provider.time_of(provider.read_state(play_page))
                snapshot_b = provider.read_state(play_page)
                result_b = provider.seek_to_start(play_page, snapshot_b)
                play_page.wait_for_timeout(1_500)
                after_b = provider.time_of(provider.read_state(play_page))
                landed_b = after_b is not None and after_b <= AT_START_SECONDS
                print(f"[B] mechanism={result_b.get('mechanism')} "
                      f"fallback={result_b.get('fallback_reason')}")
                print(f"[B] t {before_b} -> {after_b}  landed_at_start={landed_b}")
                if result_b.get("mechanism") != "drag":
                    failures.append("B: 播放页应回退拖动")
                if not landed_b:
                    failures.append(f"B: 拖动未落到开头 (after_t={after_b})")
                shot(play_page, "seek_provider_B_playpage")

            print("\n" + "=" * 70)
            if failures:
                print("[SUMMARY] 失败项：")
                for item in failures:
                    print(f"  - {item}")
                return 1
            print("[SUMMARY] 两条机制均通过（B=拖动回退，A=原生 restart_button）")
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
