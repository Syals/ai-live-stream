"""确认 Prime Video 的播放机制：媒体元素到底在哪个 frame / shadow DOM 里。

背景：点击 Reproducir 后 URL 不变、截图里播放器已打开，但 document.querySelector('video')
拿到的元素 readyState=0 / duration=null。怀疑播放器位于 iframe 或 shadow DOM，
普通查询看不到它 —— 若是，则此前的"播放未推进"判定是探针盲区，而非真没播。

只读：只查询 DOM 结构与媒体元素属性，不修改页面、不注入行为脚本。
输出压缩为计数与关键标识，避免刷屏。
"""

import io
import json
import sys
import time

from playwright.sync_api import Frame, sync_playwright
from pv_browser import SHOTS_DIR, launch, viewing_profile

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

URL = "https://www.primevideo.com/detail/0QYW7PZS87HQG6LRN4XMD1AJIH"
PLAY_LABELS = ["Reproducir", "播放", "Continuar viendo", "Play"]

# 穿透 open shadow root 找媒体元素；记录每个 video 的关键状态
DEEP_JS = """() => {
  const found = [];
  const visited = new Set();
  const walk = (root, path) => {
    for (const v of root.querySelectorAll('video')) {
      found.push({
        path,
        src: (v.currentSrc || v.src || '').slice(0, 70),
        readyState: v.readyState,
        networkState: v.networkState,
        paused: v.paused,
        t: Math.round(v.currentTime * 100) / 100,
        duration: v.duration && isFinite(v.duration) ? Math.round(v.duration) : null,
        size: `${v.clientWidth}x${v.clientHeight}`,
        error: v.error ? `${v.error.code}:${v.error.message}` : null,
      });
    }
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot && !visited.has(el.shadowRoot)) {
        visited.add(el.shadowRoot);
        walk(el.shadowRoot, path + '>' + el.tagName.toLowerCase());
      }
    }
  };
  walk(document, 'doc');
  const tags = [...new Set([...document.querySelectorAll('*')].map(e => e.tagName.toLowerCase()))];
  return {
    videos: found,
    iframes: [...document.querySelectorAll('iframe')].map(f => (f.src || '').slice(0, 80)),
    playerTags: tags.filter(t => t.includes('atv') || t.includes('player') || t.includes('drm')).slice(0, 20),
    shadowHosts: visited.size,
    bodyText: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').slice(0, 200),
  };
}"""


def frame_report(frame: Frame, index: int) -> dict | None:
    """只读普查一个 frame；求值失败（跨进程/导航中）时打印原因并返回 None。"""
    try:
        return frame.evaluate(DEEP_JS)
    except Exception as exc:  # noqa: BLE001 - 跨进程 frame 求值失败只能降级为无报告
        print(f"  frame[{index}] eval failed: {exc.__class__.__name__}")
        return None


def main() -> int:
    """打开 Prime Video 详情页并点播放入口，逐 frame 打印媒体元素结构。

    流程：goto 详情页 → 依次尝试 PLAY_LABELS 点播放入口 → 等待加载 →
    列出全部 frame 并对每个 frame 执行 DEEP_JS 普查 → 截图存档。
    返回 0；浏览器上下文在 finally 中关闭。
    """
    with sync_playwright() as p:
        ctx = launch(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(6_000)
            print(f"[INFO] viewing_profile={viewing_profile(ctx)}")
            print(f"[INFO] url={page.url}")

            for label in PLAY_LABELS:
                loc = page.get_by_role("button", name=label, exact=True)
                if loc.count() and loc.first.is_visible():
                    loc.first.click(timeout=5_000)
                    print(f"[INFO] clicked '{label}'")
                    break
            page.wait_for_timeout(15_000)

            frames = page.frames
            print(f"\n[FRAMES] count={len(frames)}  main={page.main_frame.url[:90]}")
            for i, fr in enumerate(frames):
                tag = " <main>" if fr == page.main_frame else ""
                print(f"  frame[{i}] {fr.url[:90]}{tag}")

            for i, fr in enumerate(frames):
                rep = frame_report(fr, i)
                if rep is None:
                    continue
                print(f"\n[FRAME {i}] videos={len(rep['videos'])} shadowHosts={rep['shadowHosts']} "
                      f"iframes={len(rep['iframes'])} playerTags={rep['playerTags']}")
                for v in rep["videos"]:
                    print(f"    video path={v['path']} size={v['size']} ready={v['readyState']} "
                          f"paused={v['paused']} t={v['t']} dur={v['duration']} err={v['error']}")
                    print(f"      src={v['src']}")
                print(f"    bodyText={rep['bodyText'][:160]!r}")

            SHOTS_DIR.mkdir(exist_ok=True)
            shot = SHOTS_DIR / f"{int(time.time())}_player_structure.png"
            page.screenshot(path=str(shot))
            print(f"\n[SHOT] {shot.name}")
            print(f"[JSON] {json.dumps({'frames': len(frames)}, ensure_ascii=False)}")
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
