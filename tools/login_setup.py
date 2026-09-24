"""一次性登录：在自动化 profile 内建立可持久保存的登录态。

背景：App-Bound 加密的 cookie 无法随 profile 复制带走 —— Chrome 在复制目录里
打不开原 profile 的 App-Bound 密钥，会把读不出的 cookie 全部删除（实测 5021 -> 15）。
但本 profile 内新写入的 cookie 走 DPAPI 后备密钥（v10），已验证能跨重启读回，
因此在自动化 profile 里登录一次即可长期复用。

脚本只做三件事：打开登录入口、只读当前 URL 判断是否登录成功、优雅关闭以落盘。
不注入脚本、不代替任何输入、不读取凭据。
"""

import argparse
import io
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import BROWSER_CHOICES, SHOTS_DIR, launch, profile_dir

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# /settings/ 是需登录路由：未登录会被送到 amazon.es 的 SSO 登录页
ENTRY_URL = "https://www.primevideo.com/settings/"
LOGIN_TIMEOUT_S = 780
POLL_INTERVAL_S = 5

PROBE_JS = """() => ({
  url: location.href,
  title: document.title,
  links: [...document.querySelectorAll('a')]
    .map(a => (a.innerText || '').replace(/\\s+/g, ' ').trim())
    .filter(t => t && t.length < 40).slice(0, 40),
})"""


def login_done(page: Page) -> bool:
    """回到 primevideo.com 且不在登录路径上，即认为登录流程已走完。"""
    url = page.url
    return "signin" not in url and "primevideo.com" in url


def main() -> int:
    """打开登录入口并轮询等待人工完成登录，落盘后按是否仍显示登出标记返回退出码。"""
    parser = argparse.ArgumentParser(description="在自动化 profile 内一次性登录")
    parser.add_argument("--browser", choices=BROWSER_CHOICES, default="chrome")
    args = parser.parse_args()
    target_dir = profile_dir(args.browser)
    print(f"[INFO] browser: {args.browser}")
    print(f"[INFO] profile: {target_dir}")
    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(ENTRY_URL, wait_until="domcontentloaded", timeout=60_000)
            print(f"[INFO] opened: {page.url}")
            print("[INFO] now sign in inside this window (profile picker may appear too)")

            started = time.monotonic()
            while time.monotonic() - started < LOGIN_TIMEOUT_S:
                if login_done(page):
                    break
                page.wait_for_timeout(POLL_INTERVAL_S * 1_000)
            waited = int(time.monotonic() - started)
            print(f"[INFO] waited {waited}s, url={page.url}")

            page.wait_for_timeout(3_000)
            state = page.evaluate(PROBE_JS)
            markers = ["创建您的亚马逊账户", "登录", "Sign in", "Iniciar sesión"]
            haystack = " ".join([state["title"], *state["links"]])
            signed_out = any(m in haystack for m in markers)
            print(f"[PROBE] title={state['title']!r}")
            print(f"[PROBE] url={state['url']}")
            print(f"[PROBE] signed_out_markers={signed_out}")

            SHOTS_DIR.mkdir(exist_ok=True)
            shot = SHOTS_DIR / f"{int(time.time())}_login_result.png"
            page.screenshot(path=str(shot))
            print(f"[SHOT] {shot.name}")
            return 1 if signed_out else 0
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
