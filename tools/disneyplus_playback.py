"""Disney+ 播放控制与监控（人工模式：人工登录 / 选片 / 点播放，脚本确认四项控制）。

分工与 `tools/hbo_playback.py`、`tools/netflix_playback.py` 一致：登录、选片、点播放
全部由人工在窗口内完成，脚本只做只读确认与后续控制（URL 判据与 seek 机制都取自
`agent/providers.py` 的 disneyplus provider，与 HTTP API 用的是同一段代码）。

流程：
  1. Edge 普通网页窗口打开入口（默认首页；也可直接传详情页/播放页 URL）
  2. HITL：等人工登录 / 选片 / 点播放；脚本每 3 秒只读采样，检测到「正片推进」即继续
  3. Space 暂停 -> currentTime 冻结；Space 恢复 -> 继续递增
  4. 回开头：走 `provider.seek_to_start`（原生拖进度条，拿不到轨道时退回站点播放器 API），
     并按 Worker 的口径复核（机制返回 1.5 秒后位置仍 ≤ `AT_START_SECONDS`）
  5. 可选 --f11：原生 Windows F11，验证几何变化、同一正片推进、退出后几何恢复并继续推进
  6. 监控循环：每 --interval 秒采样，输出 heartbeat / paused / stalled / ended / content_error

**本脚本是 Disney+ 适配的实机取证入口**：provider 的 URL 判据、登录判据、seek 机制与
`auto_play` 开关都还缺 Disney+ 自己的实测数据（见 AGENTS.md 的未验证清单），跑完这一轮
就能把结论写回去。判据全部走 CDP 数值（DRM 画面是黑帧，不做截图比对）；不修改页面源码、
不注入行为脚本；按键与拖动走原生输入。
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

from netflix_playback import (
    enter_browser_f11,
    exit_browser_f11,
)
from providers import Provider, get_provider, hover_visible_player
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
from pv_seek import AT_START_SECONDS

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

PROVIDER_ID = "disneyplus"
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
F11_RESTORE_HEIGHT_TOLERANCE = 40


def parse_args() -> argparse.Namespace:
    """解析入口 URL、浏览器、监控间隔与 F11/监控时长等参数。"""
    parser = argparse.ArgumentParser(description="Disney+ 播放控制与监控（人工模式）")
    parser.add_argument("url", nargs="?", default=None, help="入口 URL；省略则打开 provider 首页")
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="edge")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_SECONDS,
                        help=f"监控采样间隔秒（默认 {DEFAULT_INTERVAL_SECONDS}）")
    parser.add_argument("--wait", type=int, default=HUMAN_WAIT_SECONDS,
                        help="等待人工登录/选片/点播放的上限秒数")
    parser.add_argument("--no-monitor", action="store_true", help="四项验证结束后不进入监控循环")
    parser.add_argument("--f11", action="store_true",
                        help="原生 Windows F11 浏览器全屏验收；验证进入/退出几何和正片持续推进")
    parser.add_argument("--monitor-seconds", type=int, default=0,
                        help="监控循环的最长秒数；0 表示直到 Ctrl-C（非交互调用建议给值）")
    return parser.parse_args()


def read_player(page: Page, provider: Provider) -> dict | None:
    """provider 快照（含 ``_feature``）；判据与 Worker 的 monitor_tick 同源。"""
    return provider.read_state(page)


def read_failure(player: dict | None) -> str:
    """采样为空时的原因：区分「没有 <video>」与「frame 读不到（context 被销毁）」。"""
    if player is None:
        return "no frame list"
    failures = player.get("frameErrors") or []
    if failures:
        return "frame read failed: " + ",".join(failures)
    return f"no <video> ({len(player.get('videos') or [])} seen)"


def sample_time(page: Page, provider: Provider) -> float | None:
    """位置采样：Disney+ 优先读播放器内部内容时间，读不到才退回 ``currentTime``。"""
    if PROVIDER_ID == "disneyplus":
        from providers import disneyplus_position

        position = disneyplus_position(page)
        if position is not None:
            return position
    return provider.time_of(read_player(page, provider))


def hitl_wait(page: Page, provider: Provider, limit_seconds: int, stop: dict) -> float | None:
    """等人工登录、选片、点播放；检测到正片 currentTime 推进即返回。

    只读采样：期间不做任何页面操作，也不把「还没播放」当成失败。Disney+ 首页/详情页
    可能一个 ``<video>`` 都没有（实测 HBO 同理），这属于正常状态而不是读失败。
    """
    started = time.monotonic()
    previous: float | None = None
    last_report = 0.0
    while not stop["stop"]:
        elapsed = time.monotonic() - started
        if elapsed >= limit_seconds:
            return None
        player = read_player(page, provider)
        position = provider.time_of(player)
        if position is not None and position > 0:
            print(f"[HITL {elapsed:4.0f}s] {provider.identify(player)} t={position}")
            if previous is not None and position > previous:
                print(f"[OK] feature playback detected: t {previous} -> {position}")
                return position
            previous = position
        elif elapsed - last_report >= 15:
            last_report = elapsed
            print(f"[HITL {elapsed:4.0f}s] no feature yet "
                  f"({provider.identify(player)}, {read_failure(player)}, url={page.url[:90]})")
        page.wait_for_timeout(3_000)
    return None


def press_space(page: Page, settle_ms: int = 1_500) -> None:
    """先移动指针（真实位移）再按 Space，最后兜底在正片 frame 内派发。

    Netflix 实测：指针静止几秒后控件被收回，页面级 Space 会被丢掉。Disney+ 是否同样
    如此**尚未实测**，所以这里沿用同一顺序，并把兜底路径的成败打进输出，便于区分
    「控件被收回」与「按键没到」。
    """
    hover_visible_player(page, settle_ms=0)
    page.keyboard.press("Space")
    page.wait_for_timeout(settle_ms)


def wait_paused(page: Page, provider: Provider, wanted: bool,
                timeout_seconds: float = 8.0) -> dict | None:
    """等到正片 paused 达到期望值；超时则返回最后一次快照（调用方需自行核对 paused）。"""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        player = read_player(page, provider)
        feature = provider.feature_state(player)
        if feature is not None and bool(feature.get("paused")) is wanted:
            return player
        page.wait_for_timeout(500)
    return read_player(page, provider)


def pause_via_space(page: Page, provider: Provider) -> tuple[bool, float | None, float | None]:
    """Space 暂停并证明冻结（判据：paused 为真且两次采样位置相同）。"""
    for attempt in range(1, PAUSE_ATTEMPTS + 1):
        press_space(page, settle_ms=1_000)
        paused_player = wait_paused(page, provider, True, timeout_seconds=6.0)
        flag = bool((provider.feature_state(paused_player) or {}).get("paused"))
        first = sample_time(page, provider)
        page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
        second = sample_time(page, provider)
        print(f"[CHECK] pause attempt {attempt}: paused={flag} "
              f"frozen={first == second} ({first} -> {second})")
        if flag and first is not None and first == second:
            return True, first, second
    print("[RETRY] page-level Space never paused; dispatching keydown inside the player frame")
    from media_probe import deep_key

    deep_key(page)
    paused_player = wait_paused(page, provider, True, timeout_seconds=6.0)
    flag = bool((provider.feature_state(paused_player) or {}).get("paused"))
    first = sample_time(page, provider)
    page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
    second = sample_time(page, provider)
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
    shot(page, "disney_02_after_pause")

    print("[STEP 4] Space -> resume")
    press_space(page, settle_ms=1_000)
    resumed_player = wait_paused(page, provider, False)
    resumed_at = provider.time_of(resumed_player)
    page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
    resumed_to = sample_time(page, provider)
    outcome["resumed_ok"] = bool(
        resumed_at is not None and resumed_to is not None and resumed_to > resumed_at
    )
    print(f"[CHECK] resumed & advancing: {outcome['resumed_ok']} ({resumed_at} -> {resumed_to})")
    shot(page, "disney_03_after_resume")

    print("[STEP 5] seek back to the start through the provider mechanism")
    before_player = read_player(page, provider)
    before = provider.time_of(before_player)
    before_duration = provider.duration_of(provider.feature_state(before_player) or {})
    outcome["position_before"] = before
    outcome["seek_result"] = provider.seek_to_start(page, before_player)
    print(f"[INFO] seek result: {json.dumps(outcome['seek_result'], ensure_ascii=False, default=str)}")
    page.wait_for_timeout(round(SEEK_VERIFY_WAIT_SECONDS * 1000))
    after_player = read_player(page, provider)
    landing = sample_time(page, provider)
    same_player = provider.duration_of(provider.feature_state(after_player) or {}) == before_duration
    outcome["seek_landing"] = landing
    outcome["seek_ok"] = bool(
        outcome["seek_result"].get("ok") and same_player
        and landing is not None and landing <= AT_START_SECONDS
    )
    print(f"[CHECK] seek landed at the start: {outcome['seek_ok']} "
          f"(t {before} -> {landing} after {SEEK_VERIFY_WAIT_SECONDS}s, duration unchanged: {same_player})")
    shot(page, "disney_04_seek_start")

    if outcome["seek_ok"]:
        if bool((provider.feature_state(read_player(page, provider)) or {}).get("paused")):
            print("[INFO] player paused itself after the seek; sending Space")
            press_space(page, settle_ms=1_000)
        page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
        settled = sample_time(page, provider)
        page.wait_for_timeout(round(CONTROL_WAIT_SECONDS * 1000))
        later = sample_time(page, provider)
        advancing = settled is not None and later is not None and later > settled
        outcome["seek_ok"] = bool(advancing)
        print(f"[CHECK] plays on from the start: {outcome['seek_ok']} ({settled} -> {later})")
    return outcome


def verify_browser_f11(page: Page, provider: Provider) -> dict:
    """真实 F11 验收：同一正片推进，退出后窗口几何恢复且仍推进。"""
    before_player = read_player(page, provider)
    before_t = provider.time_of(before_player)
    before_duration = provider.duration_of(provider.feature_state(before_player) or {})
    before_url = page.url
    if before_t is None or before_duration is None:
        return {"ok": False, "reason": "player_not_advancing_before_f11"}

    hwnd, entered = enter_browser_f11(page)
    result: dict = {"entered": entered, "before_t": before_t,
                    "before_duration": before_duration, "before_url": before_url}
    if hwnd is None or not entered.get("entered"):
        result["ok"] = False
        return result
    try:
        page.wait_for_timeout(round(F11_SETTLE_SECONDS * 1_000))
        during_t = sample_time(page, provider)
        shot(page, "disney_05_f11_entered")
        exited = exit_browser_f11(page, hwnd)
        result["exited"] = exited
        if exited.get("exited"):
            hwnd = None
        page.wait_for_timeout(round(F11_SETTLE_SECONDS * 1_000))
        after_t = sample_time(page, provider)
        shot(page, "disney_06_f11_exited")
        restored_height = None
        if exited.get("after_page") and entered.get("before_page"):
            restored_height = abs(
                exited["after_page"]["innerHeight"] - entered["before_page"]["innerHeight"]
            )
        restored = bool(exited.get("exited")) and restored_height is not None \
            and restored_height <= F11_RESTORE_HEIGHT_TOLERANCE
        result.update({
            "during_t": during_t,
            "after_t": after_t,
            "same_player": page.url == before_url and (
                provider.duration_of(provider.feature_state(read_player(page, provider)) or {})
                == before_duration
            ),
            "playing_during": during_t is not None and during_t > before_t,
            "playing_after": after_t is not None and during_t is not None and after_t > during_t,
            "restored_height_delta": restored_height,
            "restored": restored,
        })
        result["ok"] = bool(
            entered.get("entered") and result["playing_during"] and result["same_player"]
            and restored and result["playing_after"]
        )
        return result
    finally:
        if hwnd is not None:
            result["cleanup"] = exit_browser_f11(page, hwnd)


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
        player = read_player(page, provider)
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
                print(f"[MON] #{stats['samples']} MEDIA ERROR {errors} {provider.identify(player)}")
                break
            if content_error:
                stats["status"] = "content_error"
                print(f"[MON] #{stats['samples']} content error: {content_error!r} {provider.identify(player)}")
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
            elif position is not None and provider.duration_of(feature) is not None \
                    and position >= (provider.duration_of(feature) or 0) - 1:
                stats["status"] = "ended"
                print(f"[MON] #{stats['samples']} ended t={position}")
                break
            elif position is not None and (
                stats["last_position"] is None or position > stats["last_position"]
            ):
                stats["last_position"] = position
                stats["stall"] = 0
                stats["status"] = "playing"
                print(f"[MON] #{stats['samples']} playing t={position} {provider.identify(player)}")
            else:
                stats["stall"] += 1
                stats["status"] = "stalled"
                print(f"[MON] #{stats['samples']} not advancing t={position} "
                      f"stall={stats['stall']} {provider.identify(player)}")
            if stats["stall"] >= STALL_LIMIT:
                print(f"[MON] stalled for {STALL_LIMIT} samples; keeping the browser open")
                break
        page.wait_for_timeout(round(interval * 1000))
    return stats


def main() -> int:
    """主流程：预检 profile→HITL 等人工播放→确认推进→三项控制验证→可选 F11→监控循环。

    finally 里打印 RESULT-JSON 并优雅关闭浏览器（cookie 落盘）；SIGINT 只置标记不硬中断。
    """
    args = parse_args()
    provider = get_provider(PROVIDER_ID)
    entry = args.url or provider.home_url
    target_profile = profile_dir(args.browser)
    print(f"[INFO] provider: {provider.id}  browser: {args.browser}")
    print(f"[INFO] entry: {entry}")
    print(f"[INFO] profile: {target_profile}")
    if not (target_profile / "Local State").exists():
        print(f"[ERROR] Local State missing: {target_profile}")
        return 2
    if not (target_profile / PROFILE_NAME / "Network/Cookies").exists():
        print(f"[ERROR] cookie store missing: {target_profile / PROFILE_NAME}")
        return 2
    for name, mark in drm_components(args.browser).items():
        print(f"[INFO] {name}: {mark}")

    result: dict = {"entry_url": entry, "f11": {"requested": args.f11}}
    stop = {"stop": False}

    def request_stop(_signum: int, _object: object) -> None:
        """SIGINT 处理器：只置停止标记，让主循环自己退出以便 finally 落盘 cookie。"""
        stop["stop"] = True

    previous_handler = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, request_stop)
    try:
        with sync_playwright() as p:
            ctx = launch(p, browser=args.browser, native_window=True)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(entry, wait_until="domcontentloaded", timeout=60_000)
                page.wait_for_timeout(5_000)
                shot(page, "disney_00_landing")
                print(f"[INFO] is_target_url={provider.is_target_url(page.url)} "
                      f"is_signed_out={provider.is_signed_out({'url': page.url})}")

                print("[STEP 1] waiting for you: sign in, pick a title, press play")
                print("[INFO] the script samples read-only and never clicks the player itself")
                started_at = hitl_wait(page, provider, args.wait, stop)
                if started_at is None:
                    result["hitl"] = "aborted" if stop["stop"] else "timeout"
                    print(f"[FAIL] no feature playback ({result['hitl']}); url={page.url}")
                    shot(page, "disney_fail_no_playback")
                    return 4
                result["hitl"] = "playing"
                result["started_at"] = started_at
                result["landed_url"] = page.url

                print("[STEP 2] confirm playback advances")
                samples = []
                for _ in range(ADVANCE_ATTEMPTS):
                    page.wait_for_timeout(round(ADVANCE_POLL_SECONDS * 1000))
                    samples.append(sample_time(page, provider))
                    if samples[-1] is None:
                        print(f"[WARN] sample {len(samples)} empty: "
                              f"{read_failure(read_player(page, provider))}")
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

                final_player = read_player(page, provider)
                print("\n[RESULT]")
                print(f"  player        : {provider.identify(final_player)}")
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
                    "player": provider.identify(final_player),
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
    except PlaywrightError as exc:
        print(f"[ERROR] playwright: {exc.__class__.__name__}: {exc}")
        sys.exit(3)
