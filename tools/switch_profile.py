"""切换到测试观看档案（角色）。

账号下有多个观看档案；自动化播放会写进"继续观看"与观看记录，用测试档案可避免
污染线上观看进度。脚本只负责打开 Prime Video 界面并识别切换是否完成。

识别方式：轮询 CDP 取到的 cookie（Chrome 返回的是解密后的值），对比 av-profile
等 primevideo cookie 是否变化。不点击任何按钮、不代替输入、不注入脚本。

用法：运行后在弹出的窗口里切换到测试档案；检测到变化即截图并优雅关闭。
未检测到变化也会截图退出，便于人工确认。
"""

import argparse
import io
import sys
import time
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import BROWSER_CHOICES, SHOTS_DIR, launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

HOME_URL = "https://www.primevideo.com/"
WATCH_TIMEOUT_S = 240
POLL_S = 5
PROFILE_COOKIE = "av-profile"


def pv_cookies(ctx: BrowserContext) -> dict[str, str]:
    return {
        (c.get("name") or ""): (c.get("value") or "")
        for c in ctx.cookies()
        if "primevideo" in (c.get("domain") or "")
    }


def fingerprint(jar: dict[str, str]) -> str:
    key = jar.get(PROFILE_COOKIE)
    if key is None:
        return f"<{PROFILE_COOKIE} absent>"
    return f"{PROFILE_COOKIE} len={len(key)} prefix={key[:8]!r}"


def page_state(page: Page) -> str:
    buttons = page.eval_on_selector_all(
        "button[aria-label],a[aria-label]",
        "els => els.map(e => e.getAttribute('aria-label')).filter(t => t && t.length < 40)",
    )
    return f"title={page.title()!r} labels={sorted(set(buttons))[:12]}"


def main() -> int:
    parser = argparse.ArgumentParser(description="切换到测试观看档案")
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="chrome")
    parser.add_argument("--timeout", type=int, default=WATCH_TIMEOUT_S)
    args = parser.parse_args()
    print(f"[INFO] browser: {args.browser}")
    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(6_000)
            before = pv_cookies(ctx)
            print(f"[BASELINE] {fingerprint(before)} cookies={sorted(before)}")
            print("[INFO] switch to the test viewing profile in this window")

            started = time.monotonic()
            changed = False
            while time.monotonic() - started < args.timeout:
                page.wait_for_timeout(POLL_S * 1_000)
                now = pv_cookies(ctx)
                if now.get(PROFILE_COOKIE) != before.get(PROFILE_COOKIE):
                    changed = True
                    print(f"[DETECTED] profile cookie changed after "
                          f"{int(time.monotonic() - started)}s")
                    break
            if not changed:
                print(f"[TIMEOUT] no profile change within {args.timeout}s")

            page.wait_for_timeout(3_000)
            after = pv_cookies(ctx)
            print(f"[AFTER] {fingerprint(after)}")
            print(f"[PAGE] {page_state(page)}")

            SHOTS_DIR.mkdir(exist_ok=True)
            shot = SHOTS_DIR / f"{int(time.time())}_profile_switch.png"
            page.screenshot(path=str(shot))
            print(f"[SHOT] {shot.name}")
            return 0 if changed else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
