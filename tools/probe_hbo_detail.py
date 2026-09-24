"""诊断：HBO 详情页是否存在可匹配的播放入口（只读，不点击）。

背景：`auto_play=false` 一直建立在「HBO 没有可预判详情页形态」这个**未被验证**的
前提上。实测已确认 `/show/<uuid>` 与 `/video/watch/<uuid>` 都是详情页形态；本探针
只回答一个问题——这些页面上有没有像亚马逊 `Reproducir`/`Reanudar` 那样可用的 CTA。

判定说明：HBO 是 SPA，且按钮文案可能是西语/英语混排，因此这里不猜文案，而是把
所有可见的 button / [role=button] / a 及其文本、尺寸、位置原样打印出来，由人判断。
这也是本仓库的既有规则：先打印观测对象的身份，再据其下结论。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 打印所有可见的候选控件：文案 + 几何 + 标签，不做关键词过滤。
INSPECT_JS = r"""
() => {
  const out = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('button, [role=button], a, [data-testid]')) {
    const box = el.getBoundingClientRect();
    if (box.width < 1 || box.height < 1) continue;
    const style = getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') continue;
    const label = (el.getAttribute('aria-label') || el.innerText || '').replace(/\s+/g, ' ').trim();
    const testid = el.getAttribute('data-testid') || '';
    const key = `${label}|${testid}|${el.tagName}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push({
      tag: el.tagName.toLowerCase(),
      label: label.slice(0, 90),
      testid,
      x: Math.round(box.x), y: Math.round(box.y),
      w: Math.round(box.width), h: Math.round(box.height),
    });
  }
  out.sort((a, b) => (a.y - b.y) || (a.x - b.x));
  return {url: location.href, title: document.title, count: out.length, controls: out};
}
"""


def main() -> int:
    """打开 HBO 详情页，原样列出所有可见候选控件与视频状态，截图供人工判断播放入口。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("url", help="HBO 详情页，例如 https://play.hbomax.com/show/<uuid>")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--settle", type=int, default=12, help="等待 SPA 渲染的秒数")
    args = parser.parse_args()

    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
        page.wait_for_timeout(args.settle * 1000)

        info = page.evaluate(INSPECT_JS)
        print(f"[INFO] url={info['url']}")
        print(f"[INFO] title={info['title']!r}")
        print(f"[INFO] frames={len(page.frames)}  visible_controls={info['count']}")
        for item in info["controls"]:
            print(f"  {item['tag']:8s} y={item['y']:4d} x={item['x']:4d} "
                  f"{item['w']:4d}x{item['h']:3d} testid={item['testid'][:34]:34s} {item['label']!r}")

        # 视频/进度条事实：有无 <video>，时长是否收敛
        summary = page.evaluate(r"""
        () => {
          const vids = [...document.querySelectorAll('video')].map(v => ({
            dur: v.duration, t: v.currentTime, paused: v.paused, ready: v.readyState,
          }));
          return {videos: vids};
        }
        """)
        print(f"[INFO] videos={json.dumps(summary['videos'], ensure_ascii=False)}")

        page.screenshot(path=str(Path(__file__).resolve().parents[1] / "shots" / "hbo_detail.png"))
        ctx.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
