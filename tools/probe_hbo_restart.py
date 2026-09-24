"""实测 HBO 原生 restart_button 的出现条件与落点（CDP 数值判据）。

背景：HBO 计划用原生 ``restart_button`` 做「回到开头」，理由是比拖进度条更准确
（真正从 0）。但实测它**并非总是存在**：详情页在「无观看进度」时只有 ``Ver …``
（观看），而笔记里记录的 ``Reanudar …``（续播）+ ``Reiniciar …``（重播）此前是在
「有观看进度」时观察到的。

本探针回答两个问题：
  1. 出现条件 —— 播放前后各取一次详情页控件，对比 ``play_button`` 文案与
     ``restart_button`` 有无。这决定它能否作为「回到开头」的唯一机制。
  2. 落点是否真为 0 —— 点击后记录 currentTime，与拖动实测落点（0.02-0.5s）对照，
     并确认随后继续推进、duration 未变（同一片源）。

判据全部走 CDP 数值（currentTime / paused / duration / readyState）：DRM 画面是黑帧。

用法：
  python tools/probe_hbo_restart.py "<hbo detail url>" [--play-seconds 100]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import feature_time, feature_video, read_player
from pv_browser import launch
from pv_page import shot

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 点 restart_button 后允许的落点（与 verify_hbo_replay.py 保持一致）
RESTART_AT_START_SECONDS = 5.0
DETAIL_READY_TIMEOUT_MS = 90_000

HERO_JS = r"""
() => {
  const grab = (sel) => [...document.querySelectorAll(sel)].map(el => {
    const r = el.getBoundingClientRect();
    return {
      label: (el.getAttribute('aria-label') || el.innerText || '')
        .replace(/\s+/g, ' ').trim().slice(0, 80),
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
    };
  });
  return {
    url: location.href,
    title: document.title,
    play: grab('[data-testid="play_button"]'),
    restart: grab('[data-testid="restart_button"]'),
    bars: grab('[data-testid="progress-bar"]'),
  };
}
"""


def wait_detail_ready(page: Page, timeout_ms: int = DETAIL_READY_TIMEOUT_MS) -> bool:
    """轮询 ``play_button`` 就绪，而不是固定 sleep。

    实测 HBO 的 ``domcontentloaded`` 只有 0.07-2.15s，而控件要 14-17.6s 才出现，
    且两次相差 3.5s；固定值会偶发采到空白壳（``title=''`` / ``visible_controls=1``）。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        try:
            if page.query_selector('[data-testid="play_button"]'):
                return True
        except PlaywrightError:
            # SPA 切路由时 execution context 被销毁；当作「还没就绪」继续轮询。
            pass
        page.wait_for_timeout(500)
    return False


def hero(page: Page) -> dict:
    """取详情页 hero 区 play/restart/进度条控件的位置与文案快照。"""
    return page.evaluate(HERO_JS)


def find_feature(ctx) -> tuple[Page, dict] | None:
    """在任意标签页里找「时长 > 300 秒」的正片。

    返回 ``(page, feature)``；找不到返回 ``None`` —— 单个可空元组比 ``(None, None)``
    更能让类型检查器收窄（后者会在每个调用点产生一连串“可能为 None”告警）。

    注意快照里的就绪字段名是 ``ready``（``media_probe.describe`` 的 JS key），
    不是 ``readyState``；用错 key 会让就绪判断恒假，白白等到超时。
    """
    for pg in ctx.pages:
        if pg.is_closed():
            continue
        player = read_player(pg)
        if player is None:
            continue
        feature = feature_video(player)
        if feature is not None:
            return pg, feature
    return None


def pick_feature(ctx, min_seconds: float = 300.0, min_ready: int = 2,
                 deadline_seconds: float = 120.0):
    """等一个已就绪的正片，返回 ``(page, feature)`` 或 ``None``。"""
    clock = ctx.pages[0] if ctx.pages else None
    if clock is None:
        return None
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        found = find_feature(ctx)
        if found is not None:
            feature = found[1]
            if (feature.get("duration") or 0) > min_seconds \
                    and (feature.get("ready") or 0) >= min_ready:
                return found
        clock.wait_for_timeout(250)
    return None


def click_first(page: Page, selector: str) -> dict | None:
    """原生鼠标点第一个匹配（本仓库约定：走原生输入，不用 DOM click）。"""
    el = page.query_selector(selector)
    if el is None:
        return None
    box = el.bounding_box()
    if box is None:
        return None
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.click(x, y)
    return {"x": round(x), "y": round(y)}


def mode_of(labels: list[str]) -> str:
    """详情页 hero 入口的两种文案对应两种状态，是 restart_button 的判别线索。"""
    if any(label.startswith("Reanudar") for label in labels):
        return "Reanudar(有进度)"
    if any(label.startswith("Ver") for label in labels):
        return "Ver(无进度)"
    return "未知"


def report(note: str, data: dict) -> None:
    """打印一次 hero 快照：play/restart/进度条数量、状态文案与几何信息。"""
    play = data.get("play") or []
    restart = data.get("restart") or []
    print(f"[{note}] url={data.get('url', '')[:88]}")
    print(f"[{note}] title={data.get('title')!r} play={len(play)} restart={len(restart)} "
          f"mode={mode_of([item['label'] for item in play])}")
    for item in play:
        print(f"[{note}]   play    y={item['y']:4d} x={item['x']:4d} "
              f"{item['w']:4d}x{item['h']:3d} {item['label']!r}")
    for item in restart:
        print(f"[{note}]   restart y={item['y']:4d} x={item['x']:4d} "
              f"{item['w']:4d}x{item['h']:3d} {item['label']!r}")
    for item in data.get("bars") or []:
        print(f"[{note}]   bar     y={item['y']:4d} x={item['x']:4d} "
              f"{item['w']:4d}x{item['h']:3d}")


def main() -> int:
    """播放前后各取一次详情页控件对比 restart_button 有无；若出现则点击并验证落点与继续推进。"""
    parser = argparse.ArgumentParser(description="HBO restart_button 出现条件与落点实测")
    parser.add_argument("url", help="HBO 详情页 https://play.hbomax.com/show/<uuid>")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--play-seconds", type=float, default=100.0,
                        help="先播这么久以产生观看进度（restart_button 可能需要进度才出现）")
    args = parser.parse_args()

    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            ready = wait_detail_ready(page)
            print(f"[BASE] detail ready={ready} frames={len(page.frames)}")
            report("BASE", hero(page))
            shot(page, "hbo_restart_00_base")

            # ---- 1. 播放以产生观看进度 -------------------------------------
            print(f"[PLAY] click play_button, then play {args.play_seconds:.0f}s")
            print(f"[PLAY] clicked at {click_first(page, '[data-testid=\"play_button\"]')}")

            found = pick_feature(ctx)
            if found is None:
                print("[FAIL] no feature player appeared")
                return 1
            player_page, feature = found
            print(f"[PLAY] feature ready: dur={feature.get('duration')} "
                  f"t={feature.get('t')} ready={feature.get('ready')}")

            position = feature.get("t")
            while position is None or position < args.play_seconds:
                player_page.wait_for_timeout(2_000)
                fresh = find_feature(ctx)
                position = fresh[1].get("t") if fresh else None
                if position is None:
                    break
            print(f"[PLAY] reached t={position}")

            # 暂停一次：HBO 通常在此刻落盘观看进度
            player_page.keyboard.press("Space")
            player_page.wait_for_timeout(3_000)
            paused = find_feature(ctx)
            if paused is None:
                print("[FAIL] feature player disappeared after pause")
                return 1
            played_t = paused[1].get("t")
            played_duration = paused[1].get("duration")
            print(f"[PLAY] paused at t={played_t} paused={paused[1].get('paused')}")

            # ---- 2. 回到详情页，看控件是否变化 ------------------------------
            print("[AFTER] back to the detail page")
            player_page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            print(f"[AFTER] detail ready={wait_detail_ready(player_page)}")
            after = hero(player_page)
            report("AFTER", after)
            page = player_page
            shot(page, "hbo_restart_01_after_play")

            restarts = after.get("restart") or []
            if not restarts:
                print(f"[RESULT] restart_button 不存在（已播到 t={played_t}）"
                      f"—— 该按钮在此之前也不存在，不能作为唯一的「回到开头」机制")
                return 0

            print(f"[RESULT] restart_button 出现，标签={restarts[0]['label']!r}")

            # ---- 3. 点 restart_button，测落点 ------------------------------
            print("[RESTART] click restart_button")
            print(f"[RESTART] clicked at {click_first(page, '[data-testid=\"restart_button\"]')}")

            # 关键时刻：点击后**尽早**采样，否则无法区分「从 0 重播」与「从暂停处续播」。
            # 上次用错 key（readyState 而非 ready）导致轮询白等到 105s，读到的落点
            # 104.98 两种解释都成立，等于没结论。
            landed = None
            clock = ctx.pages[0] if ctx.pages else page
            samples: list[dict] = []
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                found = find_feature(ctx)
                if found is not None:
                    feature_now = found[1]
                    samples.append({
                        "t": feature_now.get("t"),
                        "dur": feature_now.get("duration"),
                        "paused": feature_now.get("paused"),
                        "ready": feature_now.get("ready"),
                    })
                    if (feature_now.get("duration") or 0) > 300 \
                            and (feature_now.get("ready") or 0) >= 2:
                        landed = found
                        break
                clock.wait_for_timeout(250)
            print(f"[RESTART] samples={json.dumps(samples[:12], ensure_ascii=False)}")
            if landed is None:
                print("[FAIL] no feature player after restart click")
                return 1
            landed_page, landed_feature = landed

            landed_t = landed_feature.get("t")
            same_player = landed_feature.get("duration") == played_duration
            at_start = landed_t is not None and landed_t <= RESTART_AT_START_SECONDS
            print(f"[RESTART] landed t={landed_t} duration={landed_feature.get('duration')} "
                  f"(was t={played_t} / dur={played_duration})")
            print(f"[RESTART] url={landed_page.url[:88]}")
            print(f"[RESTART] same_player={same_player} at_start={at_start}")

            # ---- 4. 是否继续推进 ------------------------------------------
            if landed_feature.get("paused"):
                print("[RESTART] paused after restart; sending Space")
                landed_page.keyboard.press("Space")
                landed_page.wait_for_timeout(2_000)
            landed_page.wait_for_timeout(2_500)
            run_from = feature_time(read_player(landed_page))
            landed_page.wait_for_timeout(2_500)
            run_to = feature_time(read_player(landed_page))
            advancing = run_from is not None and run_to is not None and run_to > run_from

            print("=" * 70)
            print(f"[SUMMARY] restart_button=出现  落点={landed_t}（拖进度条实测落点 0.02-0.5s）")
            print(f"[SUMMARY] same_player={same_player} at_start={at_start} "
                  f"advancing={advancing} ({run_from} -> {run_to})")
            shot(page, "hbo_restart_02_landed")
            return 0 if (same_player and at_start and advancing) else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
