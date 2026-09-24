"""Netflix 播放控制与监控（人工模式：人工登录/选片/点播放，脚本确认四项控制）。

分工与 `tools/hbo_playback.py` 一致：登录、选片、点播放全部由人工在窗口内完成，
脚本只做只读确认与后续控制。可以不在首页停留，直接传 `/watch/<id>`（会自播）就能
无人值守跑完，这也是本仓库验证 Netflix 接入时的常用入口。

流程：
  0. Edge 普通网页窗口打开给定 URL（默认 `/browse`，也可直接传 `/watch/<id>`）
  1. HITL：等人工登录 / 选片 / 点播放；脚本每 3 秒只读采样，检测到「正片推进」即继续
  2. 确认播放：currentTime 单调递增
  3. Space 暂停 -> currentTime 冻结
  4. Space 恢复 -> currentTime 继续递增
  5. 回开头：**走 provider 的机制**（`POST /v1/sessions/{id}/seek-to-start` 用的同一段代码：
     手柄拖到轨道内最左 → 等 seek 应用 → 恢复播放 → ArrowLeft 收进开头），
     然后按 Worker 的口径复核（机制返回 1.5 秒后位置仍 ≤ `AT_START_SECONDS`），再确认继续推进
  6. 可选 --f11：Windows 原生 F11 浏览器全屏，验证几何变化、同一正片继续推进、退出后几何恢复并继续推进
  7. 监控循环：每 --interval 秒采样，输出 heartbeat / paused / stalled / ended / content_error

判据全部走 CDP 数值（DRM 画面是黑帧，不做截图比对）；不修改页面源码、不注入行为脚本；
按键与拖动走原生输入。真实窗口（`native_window=True`）是必要的：Netflix 在指针静止几秒后
会收回控件，窗口比例/可见区域与实际一致才能复现产品路径的 hover 行为。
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

from media_probe import (  # noqa: E402
    chrome_evidence,
    deep_key,
    identify,
    sample_time,
)
from providers import Provider, get_provider, hover_visible_player  # noqa: E402
from pv_browser import (  # noqa: E402
    BROWSER_CHOICES,
    PROFILE_NAME,
    SHOTS_DIR,
    drm_components,
    launch,
    profile_dir,
    widevine_report,
)
from pv_page import shot  # noqa: E402
from pv_seek import AT_START_SECONDS  # noqa: E402
from win_fullscreen import (  # noqa: E402
    chrome_windows,
    focus_unique_chrome_window,
    send_f11,
)
from win_fullscreen import snapshot as window_snapshot  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://www.netflix.com/browse"
PROVIDER_ID = "netflix"

# HITL 阶段的上限：留足登录 + 挑片的时间，超时只是放弃本轮，不改动任何状态
HUMAN_WAIT_SECONDS = 1800
ADVANCE_ATTEMPTS = 4
ADVANCE_POLL_SECONDS = 3.0
CONTROL_WAIT_SECONDS = 2.5
# Worker 在 seek 机制返回后等这么久才读位置，判据是 AT_START_SECONDS —— 复核要用同一口径
SEEK_VERIFY_WAIT_SECONDS = 1.5
DEFAULT_INTERVAL_SECONDS = 5.0
STALL_LIMIT = 3
PAUSE_ATTEMPTS = 3
F11_SETTLE_SECONDS = 3.0
# 退出 F11 后 Windows 的 client-area 可因缩放/窗口边框有轻微差异；超过该值说明未恢复。
F11_RESTORE_HEIGHT_TOLERANCE = 40
WINDOW_METRICS_JS = """() => ({
  innerWidth: window.innerWidth,
  innerHeight: window.innerHeight,
  outerWidth: window.outerWidth,
  outerHeight: window.outerHeight,
  documentFullscreen: Boolean(document.fullscreenElement),
})"""


def read_player(page: Page) -> dict | None:
    """带 ``_feature`` 的 provider 快照。

    ``provider.feature_state`` 只认 ``read_state`` 的形状（``_feature`` 由它补上）；
    直接传 ``media_probe.read_player`` 的结果会让它恒为 None（实测监播一度报
    ``feature_missing`` 而视频实际在正常推进）。
    """
    return get_provider(PROVIDER_ID).read_state(page)


def parse_args() -> argparse.Namespace:
    """解析入口 URL、浏览器、监控间隔、F11 与监控时长等参数。"""
    parser = argparse.ArgumentParser(description="Netflix 播放控制与监控（人工模式）")
    parser.add_argument("url", nargs="?", default=DEFAULT_URL, help="Netflix 入口或 /watch/<id> URL")
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="edge")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS,
                        help=f"监控采样间隔秒（默认 {DEFAULT_INTERVAL_SECONDS}）")
    parser.add_argument("--wait", type=int, default=HUMAN_WAIT_SECONDS,
                        help="等待人工登录/选片/点播放的上限秒数")
    parser.add_argument("--no-monitor", action="store_true",
                        help="四项验证结束后不进入监控循环")
    parser.add_argument("--f11", action="store_true",
                        help="原生 Windows F11 浏览器全屏验收；验证进入/退出几何和正片持续推进")
    parser.add_argument("--monitor-seconds", type=int, default=0,
                        help="监控循环的最长秒数；0 表示直到 Ctrl-C（非交互调用建议给值）")
    return parser.parse_args()


def window_metrics(page: Page) -> dict:
    """读浏览器几何；``documentFullscreen`` 必须为 false，证明不是页面级全屏。"""
    try:
        return page.evaluate(WINDOW_METRICS_JS)
    except PlaywrightError as exc:
        raise RuntimeError("could not read browser window metrics") from exc


def enter_browser_f11(page: Page) -> tuple[int | None, dict]:
    """只对唯一标题匹配且已前台的 Edge 窗口发送真实 F11。"""
    expected_title = page.title()
    page.bring_to_front()
    before_page = window_metrics(page)
    candidates = chrome_windows(expected_title)
    target = focus_unique_chrome_window(expected_title)
    if target is None:
        return None, {
            "entered": False,
            "reason": "window_identity",
            "expected_title": expected_title,
            "candidates": [candidate.to_dict() for candidate in candidates],
        }
    try:
        send_f11(target.hwnd)
        page.wait_for_timeout(1_500)
        after_page = window_metrics(page)
        after_window = window_snapshot(target.hwnd)
    except (OSError, PlaywrightError, RuntimeError) as exc:
        return None, {"entered": False, "reason": exc.__class__.__name__}
    height_gain = after_page["innerHeight"] - before_page["innerHeight"]
    return target.hwnd, {
        "entered": after_window.foreground and height_gain >= 60
        and not after_page["documentFullscreen"],
        "height_gain": height_gain,
        "before_page": before_page,
        "after_page": after_page,
        "before_window": target.to_dict(),
        "after_window": after_window.to_dict(),
    }


def exit_browser_f11(page: Page, hwnd: int) -> dict:
    """原生 F11 退出并验证浏览器 client-area 明确变小。"""
    expected_title = page.title()
    page.bring_to_front()
    target = focus_unique_chrome_window(expected_title)
    if target is None or target.hwnd != hwnd:
        return {"exited": False, "reason": "window_identity"}
    before_page = window_metrics(page)
    try:
        send_f11(hwnd)
        page.wait_for_timeout(1_000)
        after_page = window_metrics(page)
        after_window = window_snapshot(hwnd)
    except (OSError, PlaywrightError, RuntimeError) as exc:
        return {"exited": False, "reason": exc.__class__.__name__}
    return {
        "exited": after_window.foreground
        and before_page["innerHeight"] - after_page["innerHeight"] >= 60,
        "before_page": before_page,
        "after_page": after_page,
        "after_window": after_window.to_dict(),
    }


def verify_browser_f11(page: Page, provider: Provider) -> dict:
    """验收真实 F11：同一正片持续推进，退出后窗口几何恢复且仍推进。"""
    before = read_player(page)
    feature = provider.feature_state(before)
    before_t = provider.time_of(before)
    before_duration = provider.duration_of(feature or {})
    before_url = page.url
    if feature is None or before_t is None or before_duration is None or feature.get("paused"):
        return {"ok": False, "reason": "player_not_advancing_before_f11", "before": before}

    hwnd, entered = enter_browser_f11(page)
    result: dict = {"entered": entered, "before_t": before_t,
                    "before_duration": before_duration, "before_url": before_url}
    if hwnd is None or not entered.get("entered"):
        result["ok"] = False
        return result
    try:
        page.wait_for_timeout(round(F11_SETTLE_SECONDS * 1_000))
        during = read_player(page)
        during_feature = provider.feature_state(during)
        during_t = provider.time_of(during)
        same_during = (
            page.url == before_url
            and provider.duration_of(during_feature or {}) == before_duration
        )
        playing_during = during_t is not None and during_t > before_t
        shot(page, "netflix_05_f11_entered")
        exited = exit_browser_f11(page, hwnd)
        result["exited"] = exited
        if exited.get("exited"):
            hwnd = None
        page.wait_for_timeout(round(F11_SETTLE_SECONDS * 1_000))
        after = read_player(page)
        after_feature = provider.feature_state(after)
        after_t = provider.time_of(after)
        same_after = (
            page.url == before_url
            and provider.duration_of(after_feature or {}) == before_duration
        )
        playing_after = after_t is not None and during_t is not None and after_t > during_t
        restored_height = None
        if exited.get("after_page") and entered.get("before_page"):
            restored_height = abs(
                exited["after_page"]["innerHeight"] - entered["before_page"]["innerHeight"]
            )
        restored = bool(exited.get("exited")) and restored_height is not None \
            and restored_height <= F11_RESTORE_HEIGHT_TOLERANCE
        shot(page, "netflix_06_f11_exited")
        result.update({
            "during_t": during_t,
            "after_t": after_t,
            "same_player_during": same_during,
            "same_player_after": same_after,
            "playing_during": playing_during,
            "playing_after": playing_after,
            "restored_height_delta": restored_height,
            "restored": restored,
        })
        result["ok"] = bool(
            entered.get("entered") and playing_during and same_during
            and restored and playing_after and same_after
        )
        return result
    finally:
        if hwnd is not None:
            cleanup = exit_browser_f11(page, hwnd)
            result["cleanup"] = cleanup


def read_failure(player: dict | None) -> str:
    """采样为空时的原因：区分「没有 <video>」与「frame 读不到（context 被销毁）」。"""
    if player is None:
        return "no frame list"
    failures = player.get("frameErrors") or []
    if failures:
        return "frame read failed: " + ",".join(failures)
    return f"no <video> ({len(player.get('videos') or [])} seen)"


def hitl_wait(page: Page, provider: Provider, limit_seconds: int, stop: dict) -> float | None:
    """等人工登录、选片、点播放；检测到正片 currentTime 推进即返回。

    只读采样：期间不做任何页面操作，也不把「还没播放」当成失败 —— 人工流程本来就慢。
    Netflix 首页/浏览页可能一个 ``<video>`` 都没有，这属于正常状态而不是读失败。
    """
    started = time.monotonic()
    previous: float | None = None
    last_report = 0.0
    while not stop["stop"]:
        elapsed = time.monotonic() - started
        if elapsed >= limit_seconds:
            return None
        player = read_player(page)
        feature = provider.feature_state(player)
        position = provider.time_of(player)
        if position is not None:
            print(f"[HITL {elapsed:4.0f}s] {identify(player)} t={position}")
            if previous is not None and position > previous:
                print(f"[OK] feature playback detected: t {previous} -> {position}")
                return position
            previous = position
        elif elapsed - last_report >= 15:
            last_report = elapsed
            print(f"[HITL {elapsed:4.0f}s] no feature yet "
                  f"({identify(player)}, {read_failure(player)}, url={page.url[:80]})")
        _ = feature
        page.wait_for_timeout(3_000)
    return None


def press_space(page: Page, settle_ms: int = 1_500) -> None:
    """先移动指针再按 Space。

    Netflix 在指针静止几秒后收起控件，此时页面级 Space **不生效**（实测暂停失败：
    63.73 → 66.25 继续推进，deep_key 的合成事件也澜不过去）；先移动指针再按就生效。
    """
    hover_visible_player(page, settle_ms=0)
    page.keyboard.press("Space")
    page.wait_for_timeout(settle_ms)


def wait_paused(page: Page, provider: Provider, wanted: bool,
                timeout_seconds: float = 8.0) -> dict | None:
    """等到正片 paused 达到期望值；返回那一刻的播放器快照。"""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        player = read_player(page)
        feature = provider.feature_state(player)
        if feature is not None and bool(feature.get("paused")) is wanted:
            return player
        page.wait_for_timeout(500)
    return read_player(page)


def pause_via_space(page: Page, provider: Provider) -> tuple[bool, float | None, float | None]:
    """Space 暂停并证明冻结（判据：paused 为真且两次采样位置相同）。

    每次按压前先移动指针：指针静止后 Netflix 收起控件，页面级 Space 会被丢掉；
    最后一次兜底用 frame 内派发（对 Netflix 不可靠，但能区分「按键没到」与「控件没收」）。
    """
    for attempt in range(1, PAUSE_ATTEMPTS + 1):
        press_space(page, settle_ms=1_000)
        paused_player = wait_paused(page, provider, True, timeout_seconds=6.0)
        flag = bool((provider.feature_state(paused_player) or {}).get("paused"))
        first = sample_time(page)
        page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
        second = sample_time(page)
        print(f"[CHECK] pause attempt {attempt}: paused={flag} "
              f"frozen={first == second} ({first} -> {second})")
        if flag and first is not None and first == second:
            return True, first, second
    print("[RETRY] page-level Space never paused; dispatching keydown inside the player frame")
    deep_key(page)
    paused_player = wait_paused(page, provider, True, timeout_seconds=6.0)
    flag = bool((provider.feature_state(paused_player) or {}).get("paused"))
    first = sample_time(page)
    page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
    second = sample_time(page)
    return bool(flag and first is not None and first == second), first, second


def failed_commands(provider: Provider, player: dict | None) -> list[str]:
    """取 provider 判定的播放器错误；无错误返回空列表。"""
    error = provider.player_error(player)
    return [] if error is None else [error]


def verify_controls(page: Page, provider: Provider) -> dict:
    """暂停 / 恢复 / 回开头三项控制验证；只返回事实，不抛异常。"""
    outcome: dict = {"paused_ok": False, "resumed_ok": False, "seek_ok": False}

    print("[STEP 3] Space -> pause, verify frozen")
    paused_ok, paused_at, frozen_at = pause_via_space(page, provider)
    outcome["paused_ok"] = paused_ok
    print(f"[CHECK] paused & frozen: {paused_ok} ({paused_at} -> {frozen_at})")
    shot(page, "netflix_02_after_pause")

    print("[STEP 4] Space -> resume")
    press_space(page, settle_ms=1_000)
    resumed_player = wait_paused(page, provider, False)
    resumed_at = provider.time_of(resumed_player)
    page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
    resumed_to = sample_time(page)
    outcome["resumed_ok"] = bool(
        resumed_at is not None and resumed_to is not None and resumed_to > resumed_at
    )
    print(f"[CHECK] resumed & advancing: {outcome['resumed_ok']} ({resumed_at} -> {resumed_to})")
    shot(page, "netflix_03_after_resume")

    print("[STEP 5] seek back to the start through the provider mechanism")
    before_player = read_player(page)
    before = provider.time_of(before_player)
    before_duration = provider.duration_of(provider.feature_state(before_player) or {})
    outcome["position_before"] = before
    print(f"[INFO] controls: {json.dumps(chrome_evidence(before_player), ensure_ascii=False)}")
    outcome["seek_result"] = provider.seek_to_start(page, before_player)
    print(f"[INFO] seek result: {json.dumps(outcome['seek_result'], ensure_ascii=False, default=str)}")
    page.wait_for_timeout(round(SEEK_VERIFY_WAIT_SECONDS * 1000))
    after_player = read_player(page)
    landing = provider.time_of(after_player)
    same_player = provider.duration_of(provider.feature_state(after_player) or {}) == before_duration
    outcome["seek_landing"] = landing
    outcome["seek_ok"] = bool(
        outcome["seek_result"].get("ok") and same_player
        and landing is not None and landing <= AT_START_SECONDS
    )
    print(f"[CHECK] seek landed at the start: {outcome['seek_ok']} "
          f"(t {before} -> {landing} after {SEEK_VERIFY_WAIT_SECONDS}s, duration unchanged: {same_player})")
    shot(page, "netflix_04_seek_start")

    if outcome["seek_ok"]:
        # seek 后播放器可能自行暂停或正在重新缓冲，继续推进才算真的「从开头继续播」
        if bool((provider.feature_state(read_player(page)) or {}).get("paused")):
            print("[INFO] player paused itself after the seek; sending Space")
            press_space(page, settle_ms=1_000)
        page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
        settled = provider.time_of(read_player(page))
        page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
        later = sample_time(page)
        advancing = settled is not None and later is not None and later > settled
        outcome["seek_ok"] = bool(advancing)
        print(f"[CHECK] plays on from the start: {outcome['seek_ok']} ({settled} -> {later})")
    return outcome


def monitor(page: Page, provider: Provider, interval: float, stop: dict,
            limit_seconds: int = 0) -> dict:
    """心跳监控：只在 paused / 停滞 / 结束 / 内容错误时改变状态语义。"""
    started = time.monotonic()
    stats: dict = {"samples": 0, "last_position": None, "stall": 0, "status": "playing"}
    while not stop["stop"]:
        if limit_seconds and time.monotonic() - started >= limit_seconds:
            stats["status"] = "monitor_window_elapsed"
            print(f"[MON] monitor window of {limit_seconds}s elapsed")
            break
        player = read_player(page)
        stats["samples"] += 1
        if provider.snapshot_unreadable(player):
            stats["status"] = "page_navigating"
            print(f"[MON] #{stats['samples']} page navigating")
        else:
            feature = provider.feature_state(player)
            position = provider.time_of(player)
            errors = failed_commands(provider, player)
            content_error = provider.content_error(player)
            if errors:
                stats["status"] = "media_error"
                print(f"[MON] #{stats['samples']} MEDIA ERROR {errors} {identify(player)}")
                break
            if content_error:
                stats["status"] = "content_error"
                print(f"[MON] #{stats['samples']} content error: {content_error!r}")
                break
            if feature is None:
                stats["stall"] += 1
                stats["status"] = "feature_missing"
                print(f"[MON] #{stats['samples']} no feature player; {read_failure(player)}; "
                      f"videos={json.dumps((player or {}).get('videos') or [], ensure_ascii=False)}")
            elif feature.get("paused"):
                stats["stall"] = 0
                stats["status"] = "paused"
                print(f"[MON] #{stats['samples']} paused t={position}")
            elif position is not None and feature.get("duration") is not None \
                    and position >= provider.duration_of(feature) - 1:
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
    """主流程：预检 profile→HITL 等人工播放→确认推进→控制验证→可选 F11→监控循环。

    顶层捕获 PlaywrightError 并以退出码 3 结束，便于调用方区分浏览器层故障。
    """
    args = parse_args()
    provider = get_provider(PROVIDER_ID)
    target_profile = profile_dir(args.browser)
    print(f"[INFO] provider: {provider.id}  browser: {args.browser}")
    print(f"[INFO] entry: {args.url}")
    print(f"[INFO] profile: {target_profile}")
    print(f"[INFO] native F11 requested: {args.f11}")
    if not (target_profile / "Local State").exists():
        print(f"[ERROR] Local State missing: {target_profile}")
        return 2
    if not (target_profile / PROFILE_NAME / "Network/Cookies").exists():
        print(f"[ERROR] cookie store missing: {target_profile / PROFILE_NAME}")
        return 2
    for name, mark in drm_components(args.browser).items():
        print(f"[INFO] {name}: {mark}")

    result: dict = {"entry_url": args.url, "f11": {"requested": args.f11}}
    stop = {"stop": False}

    def request_stop(_signum: int, _frame: object) -> None:
        """SIGINT 处理器：只置停止标记，让主循环自己退出以便 finally 落盘 cookie。"""
        stop["stop"] = True

    previous_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, request_stop)
    try:
        with sync_playwright() as p:
            ctx = launch(p, browser=args.browser, native_window=True)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(5_000)
                shot(page, "netflix_00_landing")

                print("[STEP 1] waiting for you: sign in, pick a title, press play")
                print("[INFO] the script samples read-only and never clicks the player itself")
                started_at = hitl_wait(page, provider, args.wait, stop)
                if started_at is None:
                    result["hitl"] = "aborted" if stop["stop"] else "timeout"
                    print(f"[FAIL] no feature playback ({result['hitl']}); url={page.url}")
                    shot(page, "netflix_fail_no_playback")
                    return 4
                result["hitl"] = "playing"
                result["started_at"] = started_at

                print("[STEP 2] confirm playback advances")
                samples = []
                for _ in range(ADVANCE_ATTEMPTS):
                    page.wait_for_timeout(round(ADVANCE_POLL_SECONDS * 1000))
                    samples.append(sample_time(page))
                    if samples[-1] is None:
                        print(f"[WARN] sample {len(samples)} empty: {read_failure(read_player(page))}")
                advancing = all(x is not None for x in samples) and samples[-1] > samples[0] > 0
                print(f"[CHECK] advancing: {advancing} samples={samples}")
                result["advancing"] = advancing
                result["samples"] = samples

                result.update(verify_controls(page, provider))
                if args.f11:
                    print("[STEP 6] native F11 browser fullscreen")
                    result["f11"] = verify_browser_f11(page, provider)
                    print(f"[CHECK] F11: {result['f11'].get('ok')} "
                          f"{json.dumps(result['f11'], ensure_ascii=False, default=str)}")

                final_player = read_player(page)
                print("\n[RESULT]")
                print(f"  player        : {identify(final_player)}")
                print(f"  frames        : {(final_player or {}).get('frames')}")
                print(f"  advancing     : {advancing}")
                print(f"  pause_works   : {result['paused_ok']}")
                print(f"  resume_works  : {result['resumed_ok']}")
                print(f"  seek_to_start : {result['seek_ok']} "
                      f"(t {result.get('position_before')} -> {result.get('seek_landing')})")
                print(f"  browser_f11   : {result['f11'].get('ok') if args.f11 else 'not requested'}")
                print(f"  media_errors  : {failed_commands(provider, final_player)}")
                print(f"  content_error : {provider.content_error(final_player)}")
                print(f"  widevine      : {json.dumps(widevine_report(page), ensure_ascii=False)}")
                result.update({
                    "player": identify(final_player),
                    "media_errors": failed_commands(provider, final_player),
                    "content_error": provider.content_error(final_player),
                    "widevine": widevine_report(page),
                })

                if not args.no_monitor:
                    print(f"\n[STEP 7] monitoring every {args.interval}s; Ctrl-C to stop")
                    result["monitor"] = monitor(
                        page, provider, args.interval, stop, args.monitor_seconds)

                ok = (
                    advancing and result["paused_ok"] and result["resumed_ok"]
                    and result["seek_ok"] and (not args.f11 or result["f11"].get("ok"))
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
    try:
        sys.exit(main())
    except PlaywrightError as exc:  # 页面/上下文被销毁这类错误要能读出来
        print(f"[ERROR] playwright: {exc.__class__.__name__}: {exc}")
        sys.exit(3)
