"""确认 Widevine 不可用的真实原因。

三问：
  1. Playwright 实际给 Chrome 传了什么命令行（chrome://version）
  2. Chrome 认为 Widevine 组件状态如何（chrome://components）
  3. 在真实站点上下文里再问一次媒体密钥系统能力（primevideo.com）

只读：仅访问 chrome://version、chrome://components 读取文本，不修改任何东西。
"""

import io
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import launch, widevine_report

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WANTED_VERSION_ROWS = (
    "Google Chrome",
    "Command Line",
    "命令行",
    "Executable Path",
    "可执行文件路径",
    "Profile Path",
    "配置文件路径",
)
WANTED_COMPONENT_ROWS = ("Widevine", "Media Foundation", "OpenH264")


def pick(text: str, keys: tuple[str, ...], limit: int = 200) -> list[str]:
    """从页面文本里按关键词（不区分大小写）捞出相关行并截断到 ``limit`` 字符。"""
    return [
        line.strip()[:limit]
        for line in text.splitlines()
        if any(k.lower() in line.lower() for k in keys)
    ]


def main() -> int:
    """依次访问 chrome://version、chrome://components 与 primevideo.com，打印三处 Widevine 证据。"""
    with sync_playwright() as p:
        ctx = launch(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            print("[1] chrome://version")
            page.goto("chrome://version", wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(1_500)
            text = page.evaluate("() => document.body.innerText")
            for line in pick(text, WANTED_VERSION_ROWS, 1400):
                print(f"    {line}")

            print("\n[2] chrome://components")
            page.goto("chrome://components", wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(2_500)
            rows = pick(page.evaluate("() => document.body.innerText"), WANTED_COMPONENT_ROWS, 160)
            for line in rows or ["(无 Widevine 条目)"]:
                print(f"    {line}")

            print("\n[3] primevideo.com widevine probe")
            page.goto("https://www.primevideo.com/settings/", wait_until="domcontentloaded",
                      timeout=60_000)
            page.wait_for_timeout(4_000)
            print(f"    {json.dumps(widevine_report(page), ensure_ascii=False)}")
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
