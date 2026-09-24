"""Prime Video「拖到开头」可行性探针（app 窗口路径）。

验证在 Edge --app 窗口（等同 Worker 的 launch_mode=app）里，用原生鼠标把正片
进度条（scrubber）拖到最左端时，正片 ``currentTime`` 是否回到 ~0，以及恢复
后能否从 0 继续推进。

不做的事：不修改页面源码、不注入行为脚本、**不写 ``video.currentTime``**。
直接赋值 currentTime 只能证明 CDP 能改播放器状态，不能证明「拖动进度条」这条
自愈路径可用；观测全部只读，输入全部走 Playwright 原生鼠标/键盘事件。

判据（四项都成立才 exit 0）：
  1. 拖动前正片 ``currentTime`` > 10s（否则「回到开头」不可证）；
  2. 原生拖动后 ``currentTime`` <= 2s —— **由拖动本身达成**，键盘兜底成功不算；
     （进度条是百分比 input，落点要越出左边缘让 input clamp 到 0）
  3. 播放器身份不变（``dur`` / 尺寸）且无 ``media_error`` / ``playerMessage``；
  4. 必要时 Space 恢复后 ``currentTime`` 继续递增。

退出码：0 通过 / 1 判据失败 / 2 profile 预检失败 / 3 未登录 / 4 播放未启动。

进度条定位与拖动实现见 `pv_seek.py`（与 `test_playback.py` 共用，不另写一套）。
"""

import argparse
import io
import json
import re
import sys
from itertools import pairwise
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import (
    BROWSER_CHOICES,
    PROFILE_NAME,
    SHOTS_DIR,
    launch,
    profile_dir,
    viewing_profile,
)
from pv_page import (
    click_trigger,
    dismiss_consent,
    feature_state,
    feature_time,
    find_play_trigger,
    probe,
    read_state,
    shot,
    signed_out,
    wait_for_playback,
)
from pv_seek import (
    AT_START_SECONDS,
    drag_to_start,
    find_scrubber,
    safe_evaluate,
)

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://www.primevideo.com/detail/0K16R3PLUFGC2JUE457C26O4OD/ref=atv_plr_landingpage_play"
MIN_BEFORE_SECONDS = 10.0

# 找不到候选时的兜底诊断：在正片区域网格取样，看鼠标下方究竟是谁（含祖先链）。
GRID_JS = """() => {
  const sig = (el) => [
    el.tagName.toLowerCase(),
    el.getAttribute('role') || '',
    el.getAttribute('data-testid') || '',
    el.getAttribute('aria-label') || '',
    String(el.className || ''),
  ].join(' ').replace(/\\s+/g, ' ').trim();
  const videos = [...document.querySelectorAll('video')]
    .filter(v => v.clientWidth * v.clientHeight > 100000)
    .sort((a, b) => (b.duration || 0) - (a.duration || 0));
  const v = videos[0];
  if (!v) return null;
  const r = v.getBoundingClientRect();
  const samples = [];
  for (const fy of [0.5, 0.75, 0.9, 0.97]) {
    for (const fx of [0.1, 0.4, 0.7, 0.95]) {
      const x = r.x + r.width * fx, y = r.y + r.height * fy;
      const el = document.elementFromPoint(x, y);
      if (!el) continue;
      const chain = [];
      let node = el;
      for (let i = 0; i < 5 && node; i++) {
        const cr = node.getBoundingClientRect();
        chain.push(`${sig(node).slice(0, 90)} ${Math.round(cr.width)}x${Math.round(cr.height)}`);
        node = node.parentElement;
      }
      samples.push({fx, fy, x: Math.round(x), y: Math.round(y), chain});
    }
  }
  return {
    video_rect: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width), h: Math.round(r.height)},
    samples,
  };
}"""

WINDOW_JS = """() => ({
  innerWidth: window.innerWidth,
  innerHeight: window.innerHeight,
  displayMode: matchMedia('(display-mode: standalone)').matches,
})"""

def keyboard_fallback(page: Page, position: float | None) -> dict:
    """拖动失败时的对照：Home 与左箭头。用来区分「拖不动」和「进度条不存在」。"""
    attempts: list[dict] = []
    for key in ("Home", "ArrowLeft"):
        try:
            presses = min(int(position // 10) + 1, 12) if key == "ArrowLeft" and position else 1
        except (TypeError, ValueError):
            presses = 1
        for _ in range(presses):
            page.keyboard.press(key)
        page.wait_for_timeout(2_000)
        state = read_state(page)
        fp = feature_state(state)
        attempts.append({
            "key": key,
            "presses": presses,
            "t": feature_time(state),
            "paused": (fp or {}).get("paused"),
        })
        if fp and (fp.get("t") or 1e9) <= AT_START_SECONDS:
            break
    return {"attempts": attempts}


def parse_args() -> argparse.Namespace:
    """解析入口 URL 与窗口模式参数（默认 Edge --app 应用窗口）。"""
    parser = argparse.ArgumentParser(description="Prime Video 进度条拖到开头探针")
    parser.add_argument("url", nargs="?", default=DEFAULT_URL, help="Prime Video 详情页 URL")
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="edge")
    parser.add_argument("--web", action="store_true",
                        help="用普通网页窗口而不是 --app 应用窗口")
    return parser.parse_args()


def main() -> int:
    """全流程探针：预检 profile→起播→等过最小位置→拖进度条到开头→键盘对照→验证身份/错误/续播。"""
    args = parse_args()
    browser = args.browser
    target_profile = profile_dir(browser)
    launch_mode = "web" if args.web else "app"
    print(f"[INFO] browser: {browser}  launch_mode: {launch_mode}")
    print(f"[INFO] target: {args.url}")
    print(f"[INFO] profile: {target_profile}")
    if not (target_profile / "Local State").exists():
        print(f"[ERROR] Local State missing: {target_profile}")
        return 2
    if not (target_profile / PROFILE_NAME / "Network/Cookies").exists():
        print(f"[ERROR] cookie store missing: {target_profile / PROFILE_NAME}")
        return 2

    with sync_playwright() as p:
        ctx = launch(p, browser=browser, app_url=None if args.web else args.url)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            print(f"[INFO] viewing profile: {viewing_profile(ctx)}")
            print("[STEP 0] open detail page in the app window")
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(5_000)
            dismiss_consent(page)
            landing = probe(page, "00_landing")
            shot(page, "00_landing")
            if signed_out(landing):
                print("[FAIL] not signed in - profile has no usable Prime Video session")
                return 3
            metrics = safe_evaluate(page, WINDOW_JS)
            print(f"[INFO] pages={len(ctx.pages)} window={json.dumps(metrics, ensure_ascii=False)}")

            print("[STEP 1] start playback")
            trigger, label = find_play_trigger(page)
            if trigger is not None:
                print(f"[INFO] play trigger: {label!r}")
                print(f"[INFO] clicked via {click_trigger(page, trigger)}")
            else:
                print("[INFO] no trigger found; clicking player area")
                page.mouse.click(800, 450)
            started = wait_for_playback(page)
            if not started and trigger is not None:
                print("[RETRY] clicking trigger via DOM")
                trigger.evaluate("el => el.click()")
                started = wait_for_playback(page)
            print(f"[CHECK] playback started: {started}")
            probe(page, "01_after_play")
            shot(page, "01_after_play")
            if not started:
                print("[FAIL] feature playback never started; nothing to seek")
                return 4

            print(f"[STEP 2] let the feature play past {MIN_BEFORE_SECONDS:.0f}s")
            before = feature_state(read_state(page))
            for _ in range(8):
                if before and (before.get("t") or 0) >= MIN_BEFORE_SECONDS:
                    break
                page.wait_for_timeout(3_000)
                before = feature_state(read_state(page))
            print(f"[INFO] before drag: {json.dumps(before, ensure_ascii=False)}")
            if not before or (before.get("t") or 0) < MIN_BEFORE_SECONDS:
                print("[FAIL] feature did not reach the minimum position; seek would be unprovable")
                return 4

            print("[STEP 3] locate the scrubber and drag it to the far left")
            scrubber = find_scrubber(page)
            rect = scrubber["bar"]
            print(f"[INFO] seekbar candidates: "
                  f"{json.dumps(scrubber['candidates'], ensure_ascii=False)}")
            print(f"[INFO] chosen bar: {json.dumps(rect, ensure_ascii=False)}")
            if rect is None:
                grid = safe_evaluate(page, GRID_JS)
                print(f"[FAIL] no usable scrubber candidate; grid hit-test: "
                      f"{json.dumps(grid, ensure_ascii=False)}")
                drag = {"skipped": "no candidate"}
                landing = None
            else:
                drag = drag_to_start(page, rect, sample=lambda: feature_time(read_state(page)))
                print(f"[INFO] drag: {json.dumps(drag, ensure_ascii=False)}")
                samples = drag.get("scrub_samples") or []
                positions = [s.get("t") for s in samples if s.get("t") is not None]
                continuous = len(positions) >= 2 and all(
                    later < earlier for earlier, later in pairwise(positions)
                )
                print(f"[INFO] held-scrub samples: {json.dumps(samples, ensure_ascii=False)}")
                print(f"[CHECK] currentTime follows the drag while held: {continuous} "
                      f"(samples {positions})")
                page.wait_for_timeout(400)
                landing = feature_time(read_state(page))
                print(f"[CHECK] position right after release: {landing} "
                      f"(held at {drag.get('hold_t')}; before drag {before.get('t')})")
            page.wait_for_timeout(2_000)
            after_state = probe(page, "02_after_drag")
            shot(page, "02_after_drag")
            after = feature_state(after_state)
            drag_at_start = bool(landing is not None and landing <= AT_START_SECONDS)
            print(f"[CHECK] drag landed at start: {drag_at_start} "
                  f"(t {before.get('t')} -> {landing}, paused={(after or {}).get('paused')})")

            fallback: dict = {"used": False}
            if not drag_at_start:
                print("[STEP 3b] drag did not reach the start; testing keyboard fallback for comparison")
                fallback = {"used": True, **keyboard_fallback(page, feature_time(after_state))}
                after_state = read_state(page)
                after = feature_state(after_state)
                print(f"[CHECK] keyboard fallback: {json.dumps(fallback, ensure_ascii=False)}")
                shot(page, "03_after_keyboard_fallback")

            identity_same = bool(
                before and after and before.get("dur") == after.get("dur")
                and before.get("size") == after.get("size")
            )
            message = (after_state or {}).get("playerMessage")
            # 「Subtítulos no disponibles」是拖动后出现的字幕提示，不是播放失败；
            # 但共享 PROBE_JS 的 playerMessage 正则会把两者一起命中，Worker 的
            # monitor_tick 由此会误报 content_or_player_error。此处分开记录。
            subtitle_toast = bool(message and re.search(r"subt", message, re.IGNORECASE))
            clean = not (after_state or {}).get("error") and (not message or subtitle_toast)
            print(f"[CHECK] player identity unchanged: {identity_same} "
                  f"(dur {before.get('dur')} -> {(after or {}).get('dur')}, "
                  f"size {before.get('size')} -> {(after or {}).get('size')})")
            print(f"[CHECK] no media_error / player_message: {clean} "
                  f"(error={(after_state or {}).get('error')}, message={message!r})")
            if subtitle_toast:
                print("[WARN] playerMessage is the subtitle toast, not a playback failure; "
                      "Worker's monitor_tick would escalate content_or_player_error on it")
            print(f"[INFO] visible labels after seek: "
                  f"{json.dumps((after_state or {}).get('buttons', [])[:20], ensure_ascii=False)}")

            print("[STEP 4] resume from 0 and confirm it advances")
            if (after or {}).get("paused"):
                print("[INFO] player is paused after the seek; sending Space")
                page.keyboard.press("Space")
                page.wait_for_timeout(4_000)
            resume_from = feature_time(read_state(page))
            page.wait_for_timeout(4_000)
            resumed_to = feature_time(read_state(page))
            resumed = (
                resume_from is not None and resumed_to is not None
                and (after is None or resume_from <= AT_START_SECONDS + 4)
                and resumed_to > resume_from
            )
            print(f"[CHECK] resumed and advancing from the start: {resumed} "
                  f"({resume_from} -> {resumed_to})")
            shot(page, "04_after_resume")

            passed = drag_at_start and identity_same and clean and resumed
            print("\n[RESULT]")
            print(f"  launch_mode     : {launch_mode}")
            print(f"  viewing_profile : {viewing_profile(ctx)}")
            print(f"  duration_s      : {before.get('dur')}")
            print(f"  t_before        : {before.get('t')}")
            print(f"  t_hold          : {drag.get('hold_t')}")
            print(f"  t_after_release : {landing}")
            print(f"  t_after_drag    : {(after or {}).get('t')}")
            print(f"  scrubber        : {json.dumps(rect, ensure_ascii=False)}")
            print(f"  drag            : {json.dumps(drag, ensure_ascii=False)}")
            print(f"  drag_to_start   : {drag_at_start}")
            print(f"  keyboard_fallback: {json.dumps(fallback, ensure_ascii=False)}")
            print(f"  identity_same   : {identity_same}")
            print(f"  clean_state     : {clean}")
            print(f"  resume_works    : {resumed} ({resume_from} -> {resumed_to})")
            print(f"  shots_dir       : {SHOTS_DIR}")
            return 0 if passed else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
