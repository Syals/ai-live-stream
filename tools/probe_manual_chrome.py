"""A/B 对照：手动启动 Chrome（不带 Playwright 默认参数）后探测 Widevine。

判读：
  - 手动启动时 Widevine 可用 -> 问题在 Playwright 的启动参数
  - 手动启动时同样不可用   -> 问题在 profile 里的 Widevine 组件状态

只读探测：仅访问 chrome://version、chrome://components 与真实站点，不修改任何数据。
手动启动的 Chrome 使用与自动化相同的 profile，结束后终止该进程。
"""

import http.client
import io
import json
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import PROFILE_DIR, PROFILE_NAME, widevine_report

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

CHROME = Path("C:/Program Files/Google/Chrome/Application/chrome.exe")
PORT = 9333
CDP_URL = f"http://127.0.0.1:{PORT}"
CMD_LINE_KEYS = ("命令行", "Command Line")
COMPONENT_KEYS = ("Widevine", "Media Foundation")


def cdp_ready() -> bool:
    """本地回环 HTTP 探测；用 http.client 避免 URL scheme 歧义。"""
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=2)
    try:
        conn.request("GET", "/json/version")
        resp = conn.getresponse()
        return resp.status == 200 and bool(resp.read())
    except OSError:
        return False
    finally:
        conn.close()


def wait_for_cdp(timeout_s: int = 45) -> bool:
    """轮询等手动启动的 Chrome CDP 端口就绪，超时返回 False。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if cdp_ready():
            return True
        time.sleep(1)
    return False


def lines_with(text: str, keys: tuple[str, ...], limit: int = 1400) -> list[str]:
    """按关键词（不区分大小写）从页面文本提取相关行并截断，与 probe_drm_env 同思路。"""
    return [
        line.strip()[:limit]
        for line in text.splitlines()
        if any(k.lower() in line.lower() for k in keys)
    ]


def main() -> int:
    """手动启动 Chrome（无 Playwright 参数）→ CDP 连接后依次打印命令行、组件状态与 Widevine 探测，
    结束后终止该进程。"""
    cmd = [
        str(CHROME),
        f"--user-data-dir={PROFILE_DIR}",
        f"--profile-directory={PROFILE_NAME}",
        f"--remote-debugging-port={PORT}",
        "--no-first-run",
        "--no-default-browser-check",
        "about:blank",
    ]
    print(f"[INFO] launching chrome manually: port={PORT} profile={PROFILE_DIR}")
    proc = subprocess.Popen(cmd)
    try:
        if not wait_for_cdp():
            print("[FAIL] CDP endpoint never came up")
            return 2
        print("[OK] CDP up")

        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(CDP_URL)
            ctx = browser.contexts[0]
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            page.goto("chrome://version", wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(1_500)
            print("\n[1] 手动启动的命令行（应不含 Playwright 参数）")
            for line in lines_with(page.evaluate("() => document.body.innerText"), CMD_LINE_KEYS):
                print(f"    {line}")

            page.goto("chrome://components", wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(2_500)
            print("\n[2] chrome://components")
            rows = lines_with(page.evaluate("() => document.body.innerText"), COMPONENT_KEYS, 160)
            for line in rows or ["(无 Widevine 条目)"]:
                print(f"    {line}")

            page.goto("https://www.primevideo.com/settings/", wait_until="domcontentloaded",
                      timeout=60_000)
            page.wait_for_timeout(4_000)
            print("\n[3] widevine probe (manual chrome)")
            print(f"    {json.dumps(widevine_report(page), ensure_ascii=False)}")

            browser.close()
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            print("[WARN] manual chrome did not exit in time")
            proc.kill()


if __name__ == "__main__":
    sys.exit(main())
