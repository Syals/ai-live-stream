"""测量各站点页面从 goto 到「可操作」各阶段耗时。

存在的理由：HBO 是 SPA，`domcontentloaded` 之后还要几十秒才渲染出详情页控件。
Worker 目前只有 `wait_until="domcontentloaded"`（playback_worker.py:330），
对 HBO 会在页面还在转圈时就去读播放器，报出误导性的「没有播放器 / 没有播放入口」。

本探针把「加载完成」拆成可观测的阶段，给出每个阶段的真实耗时，作为
provider 侧等待预算的依据。判据与运行期一致：只看 DOM/CDP 事实，不看截图。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 每个阶段一个判据；返回 (名称, JS 表达式) 列表。全部只读。
STAGES = [
    ("title", "() => document.title.length > 0"),
    ("nav_menu", "() => !!document.querySelector('[data-testid=navigationMenu]')"),
    ("hero", "() => !!document.querySelector('[data-testid=details-hero-container]')"),
    (
        "cta",
        (
            "() => !!document.querySelector('[data-testid=play_button],"
            "[data-testid=restart_button]')"
        ),
    ),
    ("video", "() => document.querySelectorAll('video').length > 0"),
    ("feature", """() => {
      for (const v of document.querySelectorAll('video')) {
        if (v.duration > 300 && v.readyState >= 2) return true;
      }
      return false;
    }"""),
]

# 亚马逊详情页没有 HBO 那套 testid，用通用判据代替（只为对照，不追求等价）。
AWS_STAGES = [
    ("title", "() => document.title.length > 0"),
    ("video", "() => document.querySelectorAll('video').length > 0"),
    ("feature", """() => {
      for (const v of document.querySelectorAll('video')) {
        if (v.duration > 300 && v.readyState >= 2) return true;
      }
      return false;
    }"""),
]


def measure(ctx, url: str, stages: list, budget: float, poll_ms: int = 250) -> dict:
    """对单个 URL 测各阶段首次出现耗时：goto 后按 ``poll_ms`` 轮询各判据，记录各自到达时刻。

    evaluate 抛错（SPA 导航销毁 context）只记录并重试，不当成「阶段未出现」。
    """
    page = ctx.pages[0] if ctx.pages else ctx.new_page()
    started = time.monotonic()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=90_000)
    except Exception as exc:  # noqa: BLE001 - 诊断工具，失败原因要打出来
        return {"url": url, "error": f"{exc.__class__.__name__}: {exc}"[:200]}
    dcl = time.monotonic() - started

    reached: dict[str, float | None] = {name: None for name, _ in stages}
    errors: list[str] = []
    while time.monotonic() - started < budget:
        elapsed = time.monotonic() - started
        for name, script in stages:
            if reached[name] is not None:
                continue
            try:
                if page.evaluate(script):
                    reached[name] = round(elapsed, 2)
            except Exception as exc:  # noqa: BLE001 - 原因见下，不静默吞掉
                # 读不到 ≠ 没出现：SPA 切路由时 execution context 被销毁，evaluate 抛错。
                # 沿用 media_probe 的约定把原因带回结果，否则「页面在导航」会伪装成
                # 「控件没渲染」，正是本仓库反复踩的那个坑。
                note = f"{name}:{exc.__class__.__name__}"
                if note not in errors:
                    errors.append(note)
                    print(f"[WARN] read failed, retrying: {note}")
                continue
        if all(value is not None for value in reached.values()):
            break
        page.wait_for_timeout(poll_ms)

    return {
        "url": url,
        "domcontentloaded": round(dcl, 2),
        "stages": reached,
        "all_reached": all(value is not None for value in reached.values()),
        "read_errors": errors,
        "title": page.title()[:60],
        "final_url": page.url[:90],
    }


def main() -> int:
    """逐个 URL 测量并打印各阶段耗时汇总表（None = 预算内未出现）。"""
    parser = argparse.ArgumentParser(description="测量页面加载各阶段耗时")
    parser.add_argument("urls", nargs="+", help="要测量的 URL 列表")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--budget", type=float, default=90.0, help="单个 URL 的等待上限秒数")
    parser.add_argument("--aws", action="store_true", help="用亚马逊的通用判据（无 testid）")
    args = parser.parse_args()

    stages = AWS_STAGES if args.aws else STAGES
    results = []
    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser)
        try:
            for url in args.urls:
                print("=" * 70)
                print(f"[MEASURE] {url}")
                result = measure(ctx, url, stages, args.budget)
                results.append(result)
                print(json.dumps(result, ensure_ascii=False, indent=2))
        finally:
            ctx.close()

    print("=" * 70)
    print("[SUMMARY] 阶段耗时（秒），None = 预算内未出现")
    header = ["url", "dcl", *[name for name, _ in stages]]
    print("  " + "  ".join(f"{h:>12s}" for h in header))
    for item in results:
        if item.get("error"):
            print(f"  {item['url'][:40]:40s} ERROR {item['error']}")
            continue
        cells = [item["url"][-30:], str(item["domcontentloaded"])]
        cells += [str(item["stages"][name]) for name, _ in stages]
        print("  " + "  ".join(f"{c:>12s}" for c in cells))
    return 0


if __name__ == "__main__":
    sys.exit(main())
