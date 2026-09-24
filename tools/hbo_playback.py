"""HBO Max 播放控制与监控（第一步：人工选剧，脚本确认）。

分工：脚本只负责启动 Edge、打开 hbomax、确认正片在播、跑四项控制验证、然后持续采样；
登录、选剧集、点播放全部由人工在窗口内完成。

关于「打开什么」：HBO **有**可预判的详情页形态（`/show/<uuid>`、`/movie/<uuid>`，另有
`/topical/`、`/mini-series/`；播放页是 `/video/watch/<uuid>`），详情页 hero 区也有稳定的
`[data-testid=play_button]`/`[data-testid=restart_button]`。早期文档写的「没有可预判详情页、
没有可靠入口」已被实测推翻（见 AGENTS.md）。本脚本仍保留人工流程，但允许直接传详情页 URL。

流程：
  0. Edge 普通网页窗口打开给定 URL（默认首页，也可直接传详情页）
  1. HITL：等人工登录 / 选剧集 / 点播放；脚本每 3 秒只读采样，检测到「正片推进」即继续
  2. 确认播放：currentTime 单调递增
  3. Space 暂停 -> currentTime 冻结
  4. Space 恢复 -> currentTime 继续递增
  5. 原生鼠标把进度条拖到最左端（落点越出左边缘）-> 回到开头并继续推进
     （拖动前必须已播过 SEEK_MIN_BEFORE_SECONDS，否则「回到开头」无法与「本来就在开头」区分）
  6. 监控循环：每 --interval 秒采样，输出 heartbeat / paused / stalled / ended / media_error，
     Ctrl-C 结束后优雅关闭（落盘 cookie）

不做的事：不修改页面源码、不注入行为脚本、不自动点击播放入口（自动入口见
`tools/verify_hbo_replay.py`，它会点 `play_button` 并验证 restart/拖动两条重播路径）。
按键与拖动走原生输入；DRM 画面截图恒为黑帧，判据只用 CDP 数值。
"""

from __future__ import annotations

import argparse
import io
import json
import signal
import sys
import time
from pathlib import Path

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import (
    chrome_evidence,
    deep_key,
    feature_time,
    feature_video,
    find_scrubber_deep,
    identify,
    read_player,
    sample_time,
)
from pv_browser import (
    BROWSER_CHOICES,
    PROFILE_NAME,
    SHOTS_DIR,
    drm_components,
    launch,
    profile_dir,
    widevine_report,
)
from pv_page import shot
from pv_seek import AT_START_SECONDS, drag_to_start

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://play.hbomax.com/home"
HOME_HOSTS = ("hbomax.com", "max.com", "hbo.com")

# HITL 阶段的上限：留足登录 + 挑剧集的时间，超时只是放弃本轮，不改动任何状态
HUMAN_WAIT_SECONDS = 1800
ADVANCE_ATTEMPTS = 4
ADVANCE_POLL_SECONDS = 3.0
CONTROL_WAIT_SECONDS = 2.5
# 「拖到开头」的判据：拖动前必须已经播过这么久，否则「回到开头」无法证明
SEEK_MIN_BEFORE_SECONDS = 10.0
DEFAULT_INTERVAL_SECONDS = 5.0
STALL_LIMIT = 3


def parse_args() -> argparse.Namespace:
    """解析入口/详情页 URL、浏览器、监控间隔与监控时长等参数。"""
    parser = argparse.ArgumentParser(description="HBO Max 播放控制与监控（人工选剧）")
    parser.add_argument("url", nargs="?", default=DEFAULT_URL, help="HBO Max 入口或详情页 URL")
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="edge")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS,
                        help=f"监控采样间隔秒（默认 {DEFAULT_INTERVAL_SECONDS}）")
    parser.add_argument("--wait", type=int, default=HUMAN_WAIT_SECONDS,
                        help="等待人工选剧/点播放的上限秒数")
    parser.add_argument("--no-monitor", action="store_true",
                        help="四项验证结束后不进入监控循环")
    parser.add_argument("--monitor-seconds", type=int, default=0,
                        help="监控循环的最长秒数；0 表示直到 Ctrl-C（非交互调用建议给值）")
    return parser.parse_args()


def wait_for_eval(page: Page, script: str, attempts: int = 4) -> object | None:
    """页面正在导航时 evaluate 会抛错；重试而不是中断整轮。"""
    for _ in range(attempts):
        try:
            return page.evaluate(script)
        except PlaywrightError:
            page.wait_for_timeout(1_500)
    return None


def parse_duration(text: str) -> float | None:
    """把 ``1:23:45`` / ``12:34`` 解析成秒；解析不出就返回 None。"""
    parts = text.strip().split(":")
    if not 2 <= len(parts) <= 3:
        return None
    try:
        values = [int(part) for part in parts]
        seconds = 0
        for value in values:
            seconds = seconds * 60 + value
        return float(seconds)
    except ValueError:
        return None


def page_duration(page: Page) -> float | None:
    """页面上的总时长文案：日志在没有正片 <video> 时也要能看出识别到了什么。"""
    script = """() => {
      for (const el of document.querySelectorAll('*')) {
        if (el.children.length) continue;
        const text = (el.textContent || '').trim();
        if (/^\\d{1,2}:\\d{2}(:\\d{2})?$/.test(text)) return text;
      }
      return null;
    }"""
    text = wait_for_eval(page, script)
    return parse_duration(text) if isinstance(text, str) else None


def off_site(url: str) -> bool:
    """URL 是否已离开 HBO 相关域（用于监控中发现跳站/登出页）。"""
    return not any(host in url for host in HOME_HOSTS)


def read_failure(player: dict | None) -> str:
    """采样为空时的原因：区分「没有 <video>」与「frame 读不到（context 被销毁）」。"""
    if player is None:
        return "no frame list"
    failures = player.get("frameErrors") or []
    if failures:
        return "frame read failed: " + ",".join(failures)
    return f"no <video> ({len(player.get('videos') or [])} seen)"


def hitl_wait(page: Page, limit_seconds: int, stop: dict) -> float | None:
    """等人工登录、选剧、点播放；检测到正片 currentTime 推进即返回。

    只读采样：期间不做任何页面操作，也不把「还没播放」当成失败 —— 人工流程本来就慢。
    """
    started = time.monotonic()
    previous: float | None = None
    last_report = 0.0
    while not stop["stop"]:
        elapsed = time.monotonic() - started
        if elapsed >= limit_seconds:
            return None
        player = read_player(page)
        if player is not None:
            position = feature_time(player)
            if position is not None:
                print(f"[HITL {elapsed:4.0f}s] {identify(player)} t={position}")
                if previous is not None and position > previous:
                    print(f"[OK] feature playback detected: t {previous} -> {position}")
                    print(f"[INFO] page={player['url'][:90]} frames={player['frames']}")
                    return position
                previous = position
            elif elapsed - last_report >= 15:
                last_report = elapsed
                print(f"[HITL {elapsed:4.0f}s] no feature yet "
                      f"({identify(player)}, {read_failure(player)}, "
                      f"page_duration={page_duration(page)}, url={player['url'][:80]})")
        page.wait_for_timeout(3_000)
    return None


def wait_paused(page: Page, wanted: bool, timeout_seconds: float = 8.0) -> dict | None:
    """等到正片 paused 达到期望值；返回那一刻的播放器快照。"""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        player = read_player(page)
        feature = feature_video(player)
        if feature is not None and bool(feature.get("paused")) is wanted:
            return player
        page.wait_for_timeout(500)
    return read_player(page)


def failed_commands(player: dict | None) -> list[str]:
    """收集各 frame 视频 reported 的错误信息；无错误返回空列表。"""
    videos = (player or {}).get("videos") or []
    return [f"frame{video['frame']} {video['error']}" for video in videos if video.get("error")]


def verify_controls(page: Page) -> dict:
    """暂停 / 恢复 / 拖到开头三项控制验证；只返回事实，不抛异常。"""
    outcome: dict = {"paused_ok": False, "resumed_ok": False, "seek_ok": False, "seek_drag": {}}

    print("[STEP 3] Space -> pause, verify frozen")
    page.keyboard.press("Space")
    paused_player = wait_paused(page, True)
    if not bool((feature_video(paused_player) or {}).get("paused")):
        print("[RETRY] page-level Space did not pause; dispatching keydown inside the player frame")
        deep_key(page)
        paused_player = wait_paused(page, True)
    paused_at = feature_time(paused_player)
    page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
    frozen_at = sample_time(page)
    outcome["paused_ok"] = bool(
        bool((feature_video(paused_player) or {}).get("paused"))
        and paused_at is not None and frozen_at == paused_at
    )
    print(f"[CHECK] paused & frozen: {outcome['paused_ok']} ({paused_at} -> {frozen_at})")
    shot(page, "hbo_02_after_pause")

    print("[STEP 4] Space -> resume")
    page.keyboard.press("Space")
    resumed_player = wait_paused(page, False)
    resumed_at = feature_time(resumed_player)
    page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
    resumed_to = sample_time(page)
    outcome["resumed_ok"] = bool(
        resumed_at is not None and resumed_to is not None and resumed_to > resumed_at
    )
    print(f"[CHECK] resumed & advancing: {outcome['resumed_ok']} ({resumed_at} -> {resumed_to})")
    shot(page, "hbo_03_after_resume")

    print("[STEP 5] drag the scrubber back to the start")
    before_player = read_player(page)
    before = feature_time(before_player)
    before_duration = (feature_video(before_player) or {}).get("duration")
    outcome["position_before"] = before
    print(f"[INFO] controls: {json.dumps(chrome_evidence(before_player), ensure_ascii=False)}")
    scrubber = find_scrubber_deep(page, before_player)
    print(f"[INFO] scrubber frame={scrubber['frame']} "
          f"bar={json.dumps(scrubber['bar'], ensure_ascii=False)}")
    print(f"[INFO] scrubber candidates: {json.dumps(scrubber['candidates'], ensure_ascii=False)}")
    outcome["scrubber"] = scrubber["bar"]
    outcome["scrubber_candidates"] = scrubber["candidates"]
    if scrubber["bar"] is None:
        print("[FAIL] no progress bar matched under the pointer")
    elif before is None or before < SEEK_MIN_BEFORE_SECONDS:
        print(f"[FAIL] position {before} is too close to the start to prove a seek")
    else:
        page.mouse.move(800, 450)
        page.wait_for_timeout(300)
        outcome["seek_drag"] = drag_to_start(page, scrubber["bar"], sample=lambda: sample_time(page))
        print(f"[INFO] drag: {json.dumps(outcome['seek_drag'], ensure_ascii=False)}")
        page.wait_for_timeout(400)
        landing = sample_time(page)
        outcome["seek_landing"] = landing
        outcome["seek_ok"] = landing is not None and landing <= AT_START_SECONDS
        print(f"[CHECK] seek landed at the start: {outcome['seek_ok']} (t {before} -> {landing})")
        if outcome["seek_ok"] and bool((feature_video(read_player(page)) or {}).get("paused")):
            print("[INFO] player paused itself after the seek; sending Space")
            page.keyboard.press("Space")
            page.wait_for_timeout(2_000)
        if outcome["seek_ok"]:
            page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
            after_player = read_player(page)
            after = feature_time(after_player)
            page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
            later = sample_time(page)
            same_player = (feature_video(after_player) or {}).get("duration") == before_duration
            outcome["seek_ok"] = bool(
                same_player and after is not None and later is not None and later > after
            )
            print(f"[CHECK] plays on from the start: {outcome['seek_ok']} "
                  f"({after} -> {later}, duration unchanged: {same_player})")
    shot(page, "hbo_04_seek_start")
    return outcome


def monitor(page: Page, interval: float, stop: dict, limit_seconds: int = 0) -> dict:
    """心跳监控：只在 paused / 停滞 / 结束 / 媒体错误时改变状态语义。

    ``limit_seconds`` > 0 时到点自行退出，让 finally 里的 ctx.close() 正常执行 ——
    被外部 kill 的进程不会落盘 cookie。
    """
    started = time.monotonic()
    stats: dict = {"samples": 0, "last_position": None, "stall": 0, "status": "playing"}
    while not stop["stop"]:
        if limit_seconds and time.monotonic() - started >= limit_seconds:
            stats["status"] = "monitor_window_elapsed"
            print(f"[MON] monitor window of {limit_seconds}s elapsed")
            break
        player = read_player(page)
        stats["samples"] += 1
        if player is None:
            stats["status"] = "page_navigating"
            print(f"[MON] #{stats['samples']} page navigating")
        else:
            errors = failed_commands(player)
            feature = feature_video(player)
            position = feature_time(player)
            if off_site(player["url"]):
                stats["status"] = "off_site"
                print(f"[MON] #{stats['samples']} off-site: {player['url'][:90]}")
            elif errors:
                stats["status"] = "media_error"
                print(f"[MON] #{stats['samples']} MEDIA ERROR {errors} {identify(player)}")
                break
            elif player.get("contentError"):
                stats["status"] = "content_error"
                print(f"[MON] #{stats['samples']} content error: {player['contentError']!r}")
                break
            elif feature is None:
                stats["stall"] += 1
                stats["status"] = "feature_missing"
                print(f"[MON] #{stats['samples']} no feature player; {read_failure(player)}; "
                      f"duration_text={page_duration(page)}")
            elif feature.get("paused"):
                stats["stall"] = 0
                stats["status"] = "paused"
                print(f"[MON] #{stats['samples']} paused t={position}")
            elif (
                position is not None and feature.get("duration") is not None
                and position >= feature["duration"] - 1
            ):
                stats["status"] = "ended"
                print(f"[MON] #{stats['samples']} ended t={position}")
                break
            elif position is not None and (
                stats["last_position"] is None or position > stats["last_position"]
            ):
                stats["last_position"] = position
                stats["stall"] = 0
                stats["status"] = "playing"
                print(f"[MON] #{stats['samples']} playing t={position} {identify(player)}")
            else:
                stats["stall"] += 1
                stats["status"] = "stalled"
                print(f"[MON] #{stats['samples']} not advancing t={position} "
                      f"stall={stats['stall']} {identify(player)}")
            if stats["stall"] >= STALL_LIMIT:
                print(f"[MON] stalled for {STALL_LIMIT} samples; keeping the browser open")
                break
        page.wait_for_timeout(round(interval * 1000))
    return stats


def main() -> int:
    """主流程：预检 profile→HITL 等人工播放→确认推进→暂停/恢复/拖动三项验证→监控循环。"""
    args = parse_args()
    target_profile = profile_dir(args.browser)
    print(f"[INFO] browser: {args.browser}")
    print(f"[INFO] entry: {args.url}")
    print(f"[INFO] profile: {target_profile}")
    if not (target_profile / "Local State").exists():
        print(f"[ERROR] Local State missing: {target_profile}")
        return 2
    if not (target_profile / PROFILE_NAME / "Network/Cookies").exists():
        print(f"[ERROR] cookie store missing: {target_profile / PROFILE_NAME}")
        return 2
    for name, mark in drm_components(args.browser).items():
        print(f"[INFO] {name}: {mark}")

    result: dict = {"entry_url": args.url}
    stop = {"stop": False}

    def request_stop(_signum: int, _frame: object) -> None:
        """SIGINT 处理器：只置停止标记，让主循环自己退出以便 finally 落盘 cookie。"""
        stop["stop"] = True

    previous_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, request_stop)
    try:
        with sync_playwright() as p:
            ctx = launch(p, browser=args.browser)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(5_000)
                shot(page, "hbo_00_landing")

                print("[STEP 1] waiting for you: sign in, pick an episode, press play")
                print("[INFO] the script samples read-only and never clicks the player itself")
                started_at = hitl_wait(page, args.wait, stop)
                if started_at is None:
                    result["hitl"] = "aborted" if stop["stop"] else "timeout"
                    print(f"[FAIL] no feature playback ({result['hitl']}); url={page.url} "
                          f"duration_text={page_duration(page)}")
                    shot(page, "hbo_fail_no_playback")
                    return 4
                result["hitl"] = "playing"
                result["started_at"] = started_at

                print("[STEP 2] confirm playback advances")
                samples = []
                for _ in range(ADVANCE_ATTEMPTS):
                    page.wait_for_timeout(round(ADVANCE_POLL_SECONDS * 1000))
                    snapshot = read_player(page)
                    samples.append(feature_time(snapshot))
                    if samples[-1] is None:
                        print(f"[WARN] sample {len(samples)} empty: {read_failure(snapshot)}")
                advancing = all(x is not None for x in samples) and samples[-1] > samples[0] > 0
                print(f"[CHECK] advancing: {advancing} samples={samples}")
                result["advancing"] = advancing
                result["samples"] = samples

                result.update(verify_controls(page))

                final_player = read_player(page)
                print("\n[RESULT]")
                print(f"  player        : {identify(final_player)}")
                print(f"  frames        : {(final_player or {}).get('frames')}")
                print(f"  advancing     : {advancing}")
                print(f"  pause_works   : {result['paused_ok']}")
                print(f"  resume_works  : {result['resumed_ok']}")
                print(f"  seek_to_start : {result['seek_ok']} "
                      f"(t {result.get('position_before')} -> {result.get('seek_landing')})")
                print(f"  media_errors  : {failed_commands(final_player)}")
                print(f"  content_error : {(final_player or {}).get('contentError')}")
                print(f"  widevine      : {json.dumps(widevine_report(page), ensure_ascii=False)}")
                result.update({
                    "player": identify(final_player),
                    "media_errors": failed_commands(final_player),
                    "content_error": (final_player or {}).get("contentError"),
                    "widevine": widevine_report(page),
                })

                if not args.no_monitor:
                    print(f"\n[STEP 6] monitoring every {args.interval}s; Ctrl-C to stop")
                    result["monitor"] = monitor(
                        page, args.interval, stop, args.monitor_seconds)

                ok = (
                    advancing and result["paused_ok"] and result["resumed_ok"]
                    and result["seek_ok"]
                )
                return 0 if ok else 1
            finally:
                result["shots_dir"] = str(SHOTS_DIR)
                print(f"[RESULT-JSON] {json.dumps(result, ensure_ascii=False, default=str)}")
                print("[INFO] closing browser (cookies flushed)")
                ctx.close()
    finally:
        signal.signal(signal.SIGINT, previous_handler)


if __name__ == "__main__":
    sys.exit(main())
