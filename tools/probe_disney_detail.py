"""诊断：Disney+ 页面的真实形态（只读，不点击、不修改页面）。

为什么必须先跑这个：Disney+ 的适配有两条**只有实机才能回答**的问题，
靠猜会把「形态不同」误报成「功能不可用」：

  1. 详情页/播放页的真实 `data-testid` 与播放入口文案是什么？
     （HBO 是靠实测拿到 `[data-testid=play_button]` 才把 `auto_play` 判断改对的。）
  2. 进度条到底是 Prime 那种百分比 `<input>`、Netflix 那种 `role=slider` 手柄，
     还是别的形态？`providers._disneyplus_seek_to_start` 先走通用 `find_scrubber_deep`，
     定位不到才退回站点内部播放器 API，所以这里同时打印：
       - 通用探针的候选（含 rect / aria 值 / `elementFromPoint` 命中链）；
       - React fiber 上的播放器对象是否存在、`timeline.info.playheadPositionMs` 读数、
         以及同 fiber 的 context 是否暴露 `seekTo`。

判据仍然是 CDP 数值（currentTime / paused / readyState / duration），不是像素。

用法：
    python tools/probe_disney_detail.py                       # 只开首页，列出可见控件
    python tools/probe_disney_detail.py "<detail url>"        # 指定详情页/播放页
    python tools/probe_disney_detail.py "<detail url>" --settle 25
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import identify, read_player
from providers import get_provider, safe_probe
from pv_browser import launch
from pv_page import shot
from pv_seek import find_scrubber

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

INSPECT_JS = r"""
() => {
  const seen = new Set();
  const controls = [];
  for (const el of document.querySelectorAll('button, [role=button], a, [data-testid], input[type=range]')) {
    const box = el.getBoundingClientRect();
    if (box.width < 1 || box.height < 1) continue;
    const style = getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') continue;
    const label = (el.getAttribute('aria-label') || el.innerText || '').replace(/\s+/g, ' ').trim();
    const testid = el.getAttribute('data-testid') || '';
    const key = `${label}|${testid}|${el.tagName}`;
    if (seen.has(key)) continue;
    seen.add(key);
    controls.push({
      tag: el.tagName.toLowerCase(),
      label: label.slice(0, 80),
      testid,
      role: el.getAttribute('role') || '',
      valuenow: el.getAttribute('aria-valuenow'),
      x: Math.round(box.x), y: Math.round(box.y),
      w: Math.round(box.width), h: Math.round(box.height),
    });
  }
  controls.sort((a, b) => (a.y - b.y) || (a.x - b.x));
  return {
    url: location.href,
    title: document.title,
    frameCount: window.frames.length,
    controls: controls.slice(0, 60),
  };
}
"""


def main() -> int:
    """只读普查 Disney+ 页面：可见控件、正片身份、进度条形态与站点内部播放器 API 是否可用。"""
    parser = argparse.ArgumentParser(description="Disney+ 页面形态只读普查")
    parser.add_argument("url", nargs="?", default=None, help="详情页/播放页；省略则开站点首页")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--settle", type=int, default=20, help="等 SPA 渲染的秒数")
    args = parser.parse_args()

    provider = get_provider("disneyplus")
    target = args.url or provider.home_url
    if not provider.is_target_url(target):
        print(f"[INFO] {target} 不是 provider 认可的目标页（首页/目录页/登录页），只做只读普查")

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(target, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(args.settle * 1000)

            info = page.evaluate(INSPECT_JS)
            print(f"[INFO] url={info['url']}")
            print(f"[INFO] title={info['title']!r}")
            print(f"[INFO] frames={len(page.frames)} iframes={info['frameCount']} "
                  f"visible_controls={len(info['controls'])}")
            # provider 判据是后续所有步骤的入口，先确认它认不认当前页面
            print(f"[INFO] is_target_url={provider.is_target_url(page.url)} "
                  f"is_signed_out={provider.is_signed_out({'url': page.url})}")
            for item in info["controls"]:
                print(f"  {item['tag']:9s} y={item['y']:4d} x={item['x']:4d} "
                      f"{item['w']:4d}x{item['h']:3d} role={item['role'][:10]:10s} "
                      f"now={str(item['valuenow'])[:12]:12s} testid={item['testid'][:30]:30s} "
                      f"{item['label']!r}")

            # 正片事实：身份判别属性必须先打印，否则无法确认观测对象是不是正片
            player = read_player(page)
            print(f"[INFO] media identity: {identify(player)}")
            print(f"[INFO] videos={json.dumps((player or {}).get('videos', []), ensure_ascii=False)}")
            print(f"[INFO] content_error={ (player or {}).get('contentError')!r} "
                  f"frameErrors={(player or {}).get('frameErrors')}")

            # 通用进度条探针（Prime 风格）：既回答「进度条是什么形态」，也验证 provider 的定位路径
            scrubber = find_scrubber(page)
            print(f"[INFO] find_scrubber: attempt={scrubber['attempt']} "
                  f"bar={'yes' if scrubber['bar'] else 'no'}")
            for candidate in scrubber["candidates"][:8]:
                print(f"    candidate {candidate}")

            # Disney+ 会把播放器对象挂在 <video> 上方的 React fiber 上（站点内部 API）
            probe = safe_probe(page)
            print(f"[INFO] player_api_probe={json.dumps(probe, ensure_ascii=False)}")
            if probe and probe.get("found"):
                print("[INFO] 站点内部播放器对象存在：seek 机制可在拿不到轨道时退回它"
                      "（真实内容时间 = timeline.info.playheadPositionMs）")
            else:
                print("[WARN] 探针没找到播放器对象：此时 seek 只能依赖原生进度条定位")

            shot(page, "disney_probe")
            print(f"[INFO] screenshot -> {Path(__file__).resolve().parents[1] / 'shots' / 'disney_probe.png'}")
        finally:
            ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
