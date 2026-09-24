"""HBO 详情页「中断 → 恢复 → 重播」全流程验证（对齐 aws 的四项控制）。

与 tools/hbo_playback.py 的分工：那个脚本假设**人工**已经在播、且只验控件；
本脚本从**详情页入口**开始，自动点 `[data-testid=play_button]`，把「进入播放」
这一段也纳入验证，并额外对比 **`restart_button`（原生重播）** 与**拖进度条**
两条重播路径。

判据全部走 CDP 数值（currentTime / paused / duration），不用截图：DRM 画面是黑帧。

对齐说明（与 tests/test_playback.py 的 aws 流程逐项对应）：
  进入播放  aws=关键词匹配 CTA 点击   hbo=[data-testid=play_button] 点击
  中断      aws=Space（兜底 'k'）     hbo=Space（兜底 frame 内派发）
  恢复      aws=Space                 hbo=Space
  重播      aws=拖进度条到开头         hbo=restart_button 或拖进度条
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import (
    deep_key,
    feature_time,
    feature_video,
    find_scrubber_deep,
    identify,
    read_player,
)
from pv_browser import launch
from pv_page import shot
from pv_seek import AT_START_SECONDS, drag_to_start

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CONTROL_WAIT_MS = 2_500
# 拖动前必须已播过这么久，否则「回到开头」无法与「本来就在开头」区分
SEEK_MIN_BEFORE_SECONDS = 10.0
# 点击重播后允许的落点：实测起点是 0.x 秒
RESTART_AT_START_SECONDS = 5.0


def snapshot(ctx, note: str) -> dict:
    """正片快照：跨页面找那个「时长 > 300 秒」的 <video>，并打印判别属性。"""
    best: dict = {"note": note, "found": False}
    for index, page in enumerate(ctx.pages):
        if page.is_closed():
            continue
        player = read_player(page)
        if player is None:
            continue
        feature = feature_video(player)
        if feature is None:
            continue
        best = {
            "note": note,
            "found": True,
            "page_index": index,
            "page_url": player["url"][:90],
            "frame": feature["frame"],
            "duration": feature.get("duration"),
            "t": feature_time(player),
            "paused": feature.get("paused"),
            "ready": feature.get("readyState"),
            "identity": identify(player),
        }
        break
    print(f"[SNAP] {note}: {json.dumps(best, ensure_ascii=False)}")
    return best


def wait_paused(ctx, wanted: bool, timeout_ms: int = 12_000) -> dict:
    """等 paused 达到期望值，返回那一刻的快照。"""
    waited = 0
    while waited < timeout_ms:
        state = snapshot(ctx, f"wait_paused({wanted})")
        if state.get("found") and bool(state.get("paused")) is wanted:
            return state
        ctx.pages[0].wait_for_timeout(700)
        waited += 700
    return snapshot(ctx, f"wait_paused({wanted}) TIMEOUT")


def wait_playable(ctx, min_seconds: float, timeout_ms: int = 60_000) -> dict | None:
    """等正片出现且已播过 ``min_seconds``，返回那时的快照；超时返回 None。

    为何需要它：拖动测试必须同时满足两个前提，而这两个前提会被前面的步骤破坏——
      - **页面确实是播放页**：3a 把标签页导航回了详情页（为了 restart_button），
        那里没有播放器，拖动必然失败（实测报 “position None …”）；
      - **位置确实离开开头**：3a 成功后 restart 使 t≈0，此时「回到开头」无法与
        「本来就在开头」区分（实测报 “position 0.5 is too close to the start”）。
    两者都是假失败，必须先等到可拖动的位置再拖。
    """
    waited = 0
    while waited < timeout_ms:
        state = snapshot(ctx, "wait_playable")
        if state.get("found") and (state.get("t") or 0) >= min_seconds:
            return state
        active_page(ctx).wait_for_timeout(2_000)
        waited += 2_000
    return None


def ensure_playing(ctx, detail_url: str, min_seconds: float,
                   timeout_ms: int = 120_000) -> dict | None:
    """确保处在「正片已播过 min_seconds」的状态，否则先点播放入口。

    HBO 会把「观看进度」落盘后才在详情页露出 ``restart_button``，而脚本原本只播
    32 秒就暂停——实测那一刻详情页仍是 ``Ver …``（无进度），所以 3a 必然找不到按钮、
    3b 又因停在详情页而无播放器可拖。这里先补足进度量再往下走。
    """
    state = wait_playable(ctx, min_seconds, timeout_ms=8_000)
    if state is not None:
        return state
    page = active_page(ctx)
    if page.query_selector('[data-testid="play_button"]') is None:
        print(f"[INFO] no play_button on {page.url[:70]}; going back to the detail page")
        page.goto(detail_url, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(8_000)
    clicked = click_testid(ctx, "play_button")
    print(f"[INFO] re-entered playback: {clicked}")
    return wait_playable(ctx, min_seconds, timeout_ms=timeout_ms)


def active_page(ctx) -> Page:
    """取第一个未关闭的标签页；全关时抛错（后续步骤无法继续）。"""
    for page in ctx.pages:
        if not page.is_closed():
            return page
    raise RuntimeError("no open page")


def click_testid(ctx, testid: str) -> str:
    """按坐标发原生鼠标点击；不用 handle.click()（带可操作性等待，易超时）。"""
    page = active_page(ctx)
    handle = page.query_selector(f'[data-testid="{testid}"]')
    if handle is None:
        return f"not found: {testid}"
    try:
        handle.scroll_into_view_if_needed(timeout=5_000)
    except PlaywrightError as exc:
        print(f"[WARN] scroll_into_view failed: {exc.__class__.__name__}")
    box = handle.bounding_box()
    if not box:
        handle.evaluate("el => el.click()")
        return f"dom-click {testid} (no bbox)"
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    return (f"native-mouse {testid} ({box['x'] + box['width'] / 2:.0f},"
            f"{box['y'] + box['height'] / 2:.0f})")


def list_testids(ctx, limit: int = 40) -> list[dict]:
    """列出页面上可见的 data-testid 控件（去重、限量），便于人工核对当前页面形态。"""
    page = active_page(ctx)
    items = page.evaluate("""() => {
      const out = [];
      for (const el of document.querySelectorAll('[data-testid]')) {
        const r = el.getBoundingClientRect();
        if (r.width < 1 || r.height < 1) continue;
        const label = (el.getAttribute('aria-label') || el.innerText || '')
          .replace(/\\s+/g, ' ').trim().slice(0, 70);
        out.push({testid: el.getAttribute('data-testid'),
                  x: Math.round(r.x), y: Math.round(r.y),
                  w: Math.round(r.width), h: Math.round(r.height), label});
      }
      return out;
    }""")
    # 同一 testid 只留第一个，避免同一控件的多层包装刷屏
    seen: set[str] = set()
    unique: list[dict] = []
    for item in items:
        if item["testid"] in seen:
            continue
        seen.add(item["testid"])
        unique.append(item)
    print(f"[INFO] visible testids ({len(unique)} unique):")
    for item in unique[:limit]:
        print(f"  {item['testid'][:40]:40s} y={item['y']:4d} {item['w']:4d}x{item['h']:3d} "
              f"{item['label']!r}")
    return unique


def main() -> int:
    """全流程验证：进入播放→中断冻结→恢复推进→restart_button 与拖动两条重播路径。"""
    parser = argparse.ArgumentParser(description="HBO 中断/恢复/重播全流程验证")
    parser.add_argument("url", help="HBO 详情页 https://play.hbomax.com/show/<uuid>")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--settle", type=int, default=30, help="等 SPA 渲染的秒数")
    parser.add_argument("--skip-restart", action="store_true",
                        help="跳过 restart_button 重播路径（只验拖动）")
    parser.add_argument("--no-play", action="store_true",
                        help="不自动点 play_button，改由人工点播放")
    parser.add_argument("--play-seconds", type=float, default=90.0,
                        help="验 restart_button 前先看这么久（实测 32s 太短，详情页仍是 Ver …）")
    args = parser.parse_args()

    evidence: dict = {"url": args.url}
    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(args.settle * 1000)
            print(f"[INFO] landed url={page.url[:100]} title={page.title()!r} "
                  f"frames={len(page.frames)}")
            list_testids(ctx)
            shot(page, "hbo_verify_00_detail")

            # ---- 0. 进入播放 -------------------------------------------------
            if args.no_play:
                print("[STEP 0] waiting for human to press play (up to 300s)")
                evidence["play_action"] = "human"
                waited = 0
                while waited < 300_000:
                    state = snapshot(ctx, "human-play-wait")
                    if state.get("found") and (state.get("t") or 0) > 0:
                        break
                    page.wait_for_timeout(2_000)
                    waited += 2_000
            else:
                print("[STEP 0] click [data-testid=play_button]")
                evidence["play_action"] = click_testid(ctx, "play_button")
                print(f"[INFO] {evidence['play_action']}")
                page.wait_for_timeout(6_000)

            # 详情页点播可能新开标签页，或原地切到 /video/watch/<id>
            print(f"[INFO] pages={[pg.url[:80] for pg in ctx.pages if not pg.is_closed()]}")

            started = None
            for _ in range(12):
                state = snapshot(ctx, "after-play")
                if state.get("found") and (state.get("t") or 0) > 0:
                    started = state
                    break
                active_page(ctx).wait_for_timeout(2_500)
            evidence["started"] = started
            print(f"[CHECK] playback started: {bool(started)}")
            if not started:
                print("[FAIL] no advancing feature player after the play click")
                return 1

            page = active_page(ctx)
            shot(page, "hbo_verify_01_playing")

            # ---- 0b. 先看够进度，否则 HBO 不落盘观看进度 ----------------------
            # 实测：播 32 秒时详情页仍是「Ver …」（无进度）→ restart_button 不存在；
            # 播 100 秒并暂停后变成「Reanudar …」+「Reiniciar …」。
            if not args.skip_restart and (started.get("t") or 0) < args.play_seconds:
                print(f"[STEP 0b] 先看到 {args.play_seconds:.0f}s（否则 restart_button 不出现）")
                resumed_state = ensure_playing(ctx, args.url, args.play_seconds)
                if resumed_state is None:
                    print(f"[FAIL] 等不到 t >= {args.play_seconds:.0f}s")
                    return 1
                print(f"[CHECK] 进度已到 t={resumed_state.get('t')}，暂停以落盘")
                active_page(ctx).keyboard.press("Space")
                active_page(ctx).wait_for_timeout(3_000)

            # ---- 1. 中断（暂停）----------------------------------------------
            print("[STEP 1] Space -> pause, verify frozen")
            page.keyboard.press("Space")
            paused = wait_paused(ctx, True)
            if not bool(paused.get("paused")):
                print("[RETRY] page-level Space did not pause; dispatching inside the frame")
                deep_key(page)
                paused = wait_paused(ctx, True)
            paused_at = paused.get("t")
            page.wait_for_timeout(CONTROL_WAIT_MS)
            frozen = snapshot(ctx, "frozen-check").get("t")
            evidence["interrupt"] = {
                "paused_flag": paused.get("paused"), "paused_at": paused_at,
                "frozen_at": frozen,
                "ok": bool(paused.get("paused")) and paused_at is not None and paused_at == frozen,
            }
            print(f"[CHECK] interrupted & frozen: {evidence['interrupt']['ok']} "
                  f"(paused={paused.get('paused')} {paused_at} -> {frozen})")
            shot(page, "hbo_verify_02_paused")

            # ---- 2. 恢复（续播）----------------------------------------------
            print("[STEP 2] Space -> resume")
            page.keyboard.press("Space")
            resumed = wait_paused(ctx, False)
            resumed_at = resumed.get("t")
            page.wait_for_timeout(CONTROL_WAIT_MS)
            resumed_to = snapshot(ctx, "resumed-check").get("t")
            evidence["resume"] = {
                "resumed_at": resumed_at, "resumed_to": resumed_to,
                "ok": resumed_at is not None and resumed_to is not None and resumed_to > resumed_at,
            }
            print(f"[CHECK] resumed & advancing: {evidence['resume']['ok']} "
                  f"({resumed_at} -> {resumed_to})")
            shot(page, "hbo_verify_03_resumed")

            # ---- 3. 重播：优先原生 restart_button ------------------------------
            # ⚠️ 已知限制（已停止追查，见下）：本脚本的 3a 分支在 HBO 上常报
            # ``not found: restart_button``，**但这不代表产品不可用**：
            #   - tools/probe_hbo_restart.py 同条件能找到（play=2 restart=1）并点击成功；
            #   - tools/verify_seek_provider.py 走产品路径
            #     （provider.seek_to_start）能得到重启落点 t 91.9 -> 0.27；
            #   - 产品路径实际走 provider.seek_to_start，不依赖本脚本的 3a。
            # 已试过且**被数据否定**的两个假设，勿重复：
            #   1. 渲染慢 → 多等 45s 轮询仍找不到（三份脚本同一页面同一进度）；
            #   2. 离开时还在播 → 先暂停再导航仍找不到（play_button 已显示 'Reanudar …'）。
            # restart_button 的权威验证以 probe_hbo_restart.py 为准。
            # 本分支失败不影响 exit 码：重播只要 restart 与 drag 任一成功即通过。
            replay_ok = False
            if not args.skip_restart:
                # restart_button 只存在于详情页：点 play_button 后标签页已切到
                # /video/watch/<id>，那里没有这个按钮，必须先回到详情页。
                print("[STEP 3a] back to the detail page for restart_button (native replay)")
                page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
                page.wait_for_timeout(args.settle * 1000)
                resume_hint = page.evaluate(
                    """() => {
                      const el = document.querySelector('[data-testid="play_button"]');
                      return el ? (el.getAttribute('aria-label') || el.innerText || '')
                        .replace(/\\s+/g, ' ').trim().slice(0, 90) : null;
                    }""")
                print(f"[INFO] play_button says: {resume_hint!r}")
                evidence["resume_hint_label"] = resume_hint
                before_state = snapshot(ctx, "before-restart")
                before_t = before_state.get("t")
                before_duration = before_state.get("duration")
                evidence["restart_click"] = click_testid(ctx, "restart_button")
                print(f"[INFO] {evidence['restart_click']}")
                page.wait_for_timeout(6_000)
                print(f"[INFO] pages={[pg.url[:80] for pg in ctx.pages if not pg.is_closed()]}")
                landed = snapshot(ctx, "after-restart")
                restarted = (
                    landed.get("found")
                    and landed.get("t") is not None
                    and landed["t"] <= RESTART_AT_START_SECONDS
                    and landed.get("duration") == before_duration
                )
                evidence["restart"] = {
                    "before_t": before_t, "before_duration": before_duration,
                    "landed": landed.get("t"),
                    "same_player": landed.get("duration") == before_duration, "ok": restarted,
                }
                print(f"[CHECK] restart_button landed at the start: {restarted} "
                      f"(t {before_t} -> {landed.get('t')}, "
                      f"duration unchanged: {landed.get('duration') == before_duration})")
                if restarted:
                    if landed.get("paused"):
                        print("[INFO] paused after restart; sending Space")
                        page.keyboard.press("Space")
                        page.wait_for_timeout(2_000)
                    page.wait_for_timeout(CONTROL_WAIT_MS)
                    run_from = snapshot(ctx, "restart-running").get("t")
                    page.wait_for_timeout(CONTROL_WAIT_MS)
                    run_to = snapshot(ctx, "restart-advanced").get("t")
                    replay_ok = bool(
                        run_from is not None and run_to is not None and run_to > run_from
                    )
                    print(f"[CHECK] plays on after restart: {replay_ok} ({run_from} -> {run_to})")
                    evidence["restart"]["plays_on"] = replay_ok
            shot(page, "hbo_verify_04_restart")

            # ---- 3b. 重播：拖进度条到开头（兜底 / 对照）------------------------
            # 必须在 3a 之后重新等一个可拖动的位置：3a 会先导航回详情页，
            # 成功后又把位置重置到 0。直接拖会得到两种假失败（详见 wait_playable）。
            print("[STEP 3b] drag the scrubber back to the start")
            ready_state = ensure_playing(ctx, args.url, SEEK_MIN_BEFORE_SECONDS)
            if ready_state is None:
                print(f"[FAIL] 等不到可拖动的位置（需 t >= {SEEK_MIN_BEFORE_SECONDS}s）")
            page = active_page(ctx)
            before_t = ready_state.get("t") if ready_state else None
            before_dur = ready_state.get("duration") if ready_state else None
            player = read_player(page)
            scrubber = find_scrubber_deep(page, player)
            print(f"[INFO] scrubber frame={scrubber['frame']} "
                  f"bar={json.dumps(scrubber['bar'], ensure_ascii=False)}")
            evidence["scrubber"] = scrubber["bar"]
            evidence["scrubber_candidates"] = scrubber["candidates"]
            drag_ok = False
            if ready_state is None:
                print("[FAIL] no playable position to drag from")
            elif scrubber["bar"] is None:
                print("[FAIL] no progress bar matched")
            elif before_t is None or before_t < SEEK_MIN_BEFORE_SECONDS:
                print(f"[FAIL] position {before_t} is too close to the start to prove a seek")
            else:
                drag = drag_to_start(page, scrubber["bar"],
                                     sample=lambda: feature_time(read_player(page)))
                print(f"[INFO] drag: {json.dumps(drag, ensure_ascii=False)}")
                evidence["drag"] = drag
                page.wait_for_timeout(400)
                landing = snapshot(ctx, "after-drag").get("t")
                drag_ok = landing is not None and landing <= AT_START_SECONDS
                print(f"[CHECK] drag landed at the start: {drag_ok} (t {before_t} -> {landing})")
                if drag_ok and snapshot(ctx, "post-drag-paused").get("paused"):
                    print("[INFO] paused itself after the seek; sending Space")
                    page.keyboard.press("Space")
                    page.wait_for_timeout(2_000)
                if drag_ok:
                    page.wait_for_timeout(CONTROL_WAIT_MS)
                    run_state = snapshot(ctx, "drag-running")
                    run_from = run_state.get("t")
                    page.wait_for_timeout(CONTROL_WAIT_MS)
                    run_to = snapshot(ctx, "drag-advanced").get("t")
                    drag_ok = bool(
                        run_state.get("duration") == before_dur
                        and run_from is not None and run_to is not None and run_to > run_from
                    )
                    print(f"[CHECK] plays on after drag: {drag_ok} ({run_from} -> {run_to})")
            evidence["drag_replay_ok"] = drag_ok
            shot(page, "hbo_verify_05_drag")

            print("=" * 70)
            print(f"[SUMMARY] interrupt={evidence['interrupt']['ok']} "
                  f"resume={evidence['resume']['ok']} "
                  f"restart_button={evidence.get('restart', {}).get('ok')} "
                  f"drag={drag_ok}")
            print(f"[SUMMARY] replay via either path: {replay_ok or drag_ok}")
            return 0 if (evidence["interrupt"]["ok"] and evidence["resume"]["ok"]
                         and (replay_ok or drag_ok)) else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
