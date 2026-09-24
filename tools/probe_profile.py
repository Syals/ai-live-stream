"""诊断：自动化实际使用哪个 profile，以及 Chrome 能读出哪些 cookie。

两段：
  A. 静态：profile 目录、各 profile 的 cookie 数、Local State 的 last_used
  B. 实时：用与 test_playback 完全相同的启动参数起 Chrome，统计 CDP 可见的
     cookie 总量与 primevideo 认证 cookie，并复查启动后的 last_used

用来判定两类故障：
  - 启动到了空壳 profile（磁盘 cookie 数远大于浏览器可见数）
  - cookie 在库里但 Chrome 读不出（App-Bound 解密失败）

只读：不修改页面、不写业务数据，只在退出后关闭浏览器。
"""

import io
import json
import sqlite3
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import (
    PROFILE_DIR,
    PROFILE_NAME,
    drm_components,
    launch,
    viewing_profile,
    widevine_report,
)

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

AUTH_NAMES = ("at-main-av", "x-main-av", "sess-at-main-av", "av-profile", "session-token")


def read_state() -> dict:
    """读自动化 profile 的 Local State；读不出时打印原因并返回空 dict（诊断不能因此中断）。"""
    path = PROFILE_DIR / "Local State"
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError) as exc:
        print(f"  [ERR] Local State unreadable: {exc}")
        return {}


def profile_summary(state: dict) -> None:
    """打印 Local State 里的 last_used、活跃 profile、profile 清单与 os_crypt 密钥类型。"""
    prof = state.get("profile", {})
    print(f"  last_used={prof.get('last_used')!r} "
          f"last_active={prof.get('last_active_profiles')!r}")
    print(f"  info_cache={sorted(prof.get('info_cache', {}).keys())}")
    print(f"  os_crypt={sorted(state.get('os_crypt', {}).keys())}")


def disk_cookies() -> None:
    """遍历 profile 目录下各 profile 的 Cookies 库，只读统计总数与 primevideo/amazon.es cookie 数。"""
    print(f"\n[A2] cookie stores on disk under {PROFILE_DIR}")
    for child in sorted(PROFILE_DIR.iterdir()):
        db = child / "Network/Cookies"
        if not child.is_dir() or not db.exists():
            continue
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            total = con.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
            prime = con.execute(
                "SELECT COUNT(*) FROM cookies WHERE host_key LIKE '%primevideo%' "
                "OR host_key LIKE '%amazon.es%'"
            ).fetchone()[0]
            con.close()
        except sqlite3.Error as exc:
            print(f"  {child.name:12s} [ERR] {exc}")
            continue
        marker = "  <- 自动化目标" if child.name == PROFILE_NAME else ""
        print(f"  {child.name:12s} cookies={total:6d} primevideo+amazon.es={prime:5d}{marker}")


def browser_census() -> None:
    """用与 test_playback 相同的启动路径开浏览器，统计 CDP 可见 cookie 并核对认证 cookie 是否可读。"""
    print("\n[B] browser-side view (same launch path as test_playback)")
    with sync_playwright() as p:
        ctx = launch(p)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.primevideo.com/", wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(5_000)
            jars = ctx.cookies()
            pv = [c for c in jars if "primevideo" in (c.get("domain") or "")
                  or "amazon.es" in (c.get("domain") or "")]
            print(f"  cdp_total_cookies={len(jars)} cdp_primevideo_or_amazon_es={len(pv)}")
            print(f"  landed_url={page.url}")
            print(f"  page_title={page.title()!r}")
            print(f"  viewing_profile={viewing_profile(ctx)}")
            print(f"  drm_components={drm_components()}")
            print(f"  widevine={json.dumps(widevine_report(page), ensure_ascii=False)}")
            for name in AUTH_NAMES:
                hit = [c for c in jars if c.get("name") == name]
                if hit:
                    val = hit[0].get("value") or ""
                    print(f"    auth {name:16s} domain={hit[0].get('domain'):16s} "
                          f"len={len(val):4d} prefix={val[:3]!r}")
                else:
                    print(f"    auth {name:16s} MISSING from browser view")
        finally:
            ctx.close()


def main() -> int:
    """依次执行启动前 Local State 检查、磁盘 cookie 普查、浏览器侧普查与启动后复查。"""
    print("[A1] Local State before launch")
    profile_summary(read_state())
    disk_cookies()
    browser_census()
    print("\n[A3] Local State after launch")
    profile_summary(read_state())
    return 0


if __name__ == "__main__":
    sys.exit(main())
