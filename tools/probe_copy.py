"""判定：干净复制能否让 v20/App-Bound cookie 存活。

对照实验（不触碰用户数据，只读复制）：
  源：用户真实 User Data 下当前空闲的 Default profile
  目标：pv-copytest（用与 test_playback 完全相同的启动参数打开）

判读：
  - v20 cookie 存活 -> 原始失败源于"Chrome 运行中复制"的不一致快照，
    干净复制就能带走登录态，不必重新登录
  - v20 cookie 被 Chrome 删除 -> App-Bound 密钥与 profile 位置绑定，
    复制必然丢失登录态，必须在自动化 profile 内登录一次
"""

import io
import sqlite3
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

TEST_DIR = Path.home() / "pv-copytest"
DB = TEST_DIR / "Default/Network/Cookies"


def census(tag: str) -> tuple[int, int]:
    """只读统计测试复制库里 total/v20/v10/primevideo cookie 数，返回 (total, v20) 供前后对比。"""
    try:
        con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
        total = con.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
        v20 = con.execute(
            "SELECT COUNT(*) FROM cookies WHERE hex(substr(encrypted_value,1,3))='763230'"
        ).fetchone()[0]
        v10 = con.execute(
            "SELECT COUNT(*) FROM cookies WHERE hex(substr(encrypted_value,1,3))='763130'"
        ).fetchone()[0]
        prime = con.execute(
            "SELECT COUNT(*) FROM cookies WHERE host_key LIKE '%primevideo%' OR "
            "host_key LIKE '%amazon.es%'"
        ).fetchone()[0]
        con.close()
    except sqlite3.Error as exc:
        print(f"[{tag}] DB error: {exc}")
        return (-1, -1)
    print(f"[{tag}] total={total:5d} v20/AppBound={v20:5d} v10/DPAPI={v10:4d} "
          f"primevideo+amazon.es={prime:4d}")
    return (total, v20)


def main() -> int:
    """启动前后各统计一次 v20 cookie 数，并用浏览器实际打开站点，据此判定复制能否带走登录态。"""
    if not DB.exists():
        print(f"[ERROR] test copy missing: {TEST_DIR}")
        return 2
    before_total, before_v20 = census("before")

    with sync_playwright() as p:
        ctx = launch(p, profile_dir=TEST_DIR)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.primevideo.com/", wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(6_000)
            print(f"  landed={page.url}")
            print(f"  title={page.title()!r}")
            print(f"  cdp_cookies={len(ctx.cookies())}")
        finally:
            ctx.close()

    after_total, after_v20 = census("after")

    print("\n[VERDICT]")
    if before_v20 and after_v20 >= before_v20 * 0.9:
        print("  -> v20 cookie 存活：干净复制可带走登录态，无需重新登录")
    elif before_v20:
        print(f"  -> v20 cookie 被删 ({before_v20} -> {after_v20})："
              "复制无法带走 App-Bound 登录态，必须在自动化 profile 内登录一次")
    else:
        print("  -> 源 profile 没有 v20 cookie，实验无效")
    print(f"  totals: {before_total} -> {after_total}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
