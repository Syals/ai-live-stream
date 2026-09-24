"""Prime Video 进度条（scrubber）探查与「拖到开头」的唯一实现。

test_playback.py 与 probe_seek.py 都从这里取定位与拖动动作，不各自复制一份
JS 与坐标算法。

实证（Edge --app / Chrome 网页窗口，1600x900，正片 2786 秒）：
- scrubber 是 ``<input>``，矩形约 (109,788) 1381x4，``value`` 范围 0-100 百分比，
  ``elementFromPoint`` 命中自身，所以原生鼠标事件能直接作用在它上面；
- 拖动**只在松手时生效**：按住期间 currentTime 按 1.00x 正常播放（实测墙钟
  0.48s→1.79s 期间 13.94→15.25），没有实时 scrub 预览；
- 落点必须**越出左边缘**：停在左边缘只等于 ~0.1% 时长（实测 2-4 秒），越界让
  input 自己 clamp 到 min 才真的回到开头（实测 0.25 / 0.28 秒）；
- 键盘 Home 未绑定；ArrowLeft 生效并同样 clamp 到开头。
"""

from collections.abc import Callable
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

# 「回到开头」的判据阈值：实测落点为 0.25-0.28 秒
AT_START_SECONDS = 2.0
SEEK_HINT = r"scrub|progress|seek|timeline|slider|playbar|duration"
PLAYER_BOUNDS_JS = """() => {
  const video = [...document.querySelectorAll('video')]
    .filter(v => (v.duration || 0) > 300 && !v.muted)
    .sort((a, b) => (b.duration || 0) - (a.duration || 0))[0];
  if (!video) return null;
  const r = video.getBoundingClientRect();
  return r.width > 0 && r.height > 0 ? {x: r.x, y: r.y, w: r.width, h: r.height} : null;
}"""

# 进度条候选：长条、可见、名字里带 seek/scrub/progress 类关键词。
SCRUBBER_JS = """() => {
  const sig = (el) => [
    el.tagName.toLowerCase(),
    el.getAttribute('role') || '',
    el.getAttribute('data-testid') || '',
    el.getAttribute('aria-label') || '',
    String(el.className || ''),
  ].join(' ').replace(/\\s+/g, ' ').trim();
  const found = [];
  for (const el of document.querySelectorAll('div,span,input,button,[role],[data-testid]')) {
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) continue;
    if (el.offsetParent === null && el.getClientRects().length === 0) continue;
    if (r.width < 150 || r.height > 60 || r.width / Math.max(r.height, 1) < 4) continue;
    const isTrackInput = el.tagName === 'INPUT' && r.height <= 16;
    if (!isTrackInput && !new RegExp(String.raw`%HINT%`, 'i').test(sig(el))) continue;
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
    found.push({
      tag: el.tagName.toLowerCase(),
      type: el.getAttribute('type'),
      sig: sig(el).slice(0, 180),
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
      now: el.getAttribute('aria-valuenow'),
      max: el.getAttribute('aria-valuemax'),
      hit: !top ? null : (top === el || el.contains(top) ? 'self' : 'covered: ' + sig(top).slice(0, 80)),
    });
  }
  const seen = new Set();
  return found
    .filter(f => !seen.has(`${f.x},${f.y},${f.w},${f.h}`) && seen.add(`${f.x},${f.y},${f.w},${f.h}`))
    .sort((a, b) => b.w - a.w)
    .slice(0, 12);
}""".replace("%HINT%", SEEK_HINT)

# 按下/拖动点下面究竟是谁，含 5 层祖先链；拖动失败时用来区分「拖不动」与「没点到」。
ELEMENT_AT_JS = """([x, y]) => {
  const sig = (el) => [
    el.tagName.toLowerCase(),
    el.getAttribute('role') || '',
    el.getAttribute('data-testid') || '',
    el.getAttribute('aria-label') || '',
    String(el.className || ''),
  ].join(' ').replace(/\\s+/g, ' ').trim();
  const el = document.elementFromPoint(x, y);
  if (!el) return null;
  const chain = [];
  let node = el;
  for (let i = 0; i < 5 && node; i++) {
    const cr = node.getBoundingClientRect();
    chain.push(`${sig(node).slice(0, 90)} ${Math.round(cr.width)}x${Math.round(cr.height)}`);
    node = node.parentElement;
  }
  return chain;
}"""


def safe_evaluate(page: Page, script: str, arg: Any = None) -> Any:
    """页面正在导航时返回 None，而不是让调用方崩掉。"""
    try:
        return page.evaluate(script, arg) if arg is not None else page.evaluate(script)
    except PlaywrightError as exc:
        print(f"[WARN] evaluate failed: {exc.__class__.__name__}")
        return None


def at_start(position: float | None) -> bool:
    """位置读数是否达到「已回到开头」判据（<= AT_START_SECONDS 秒）。"""
    return position is not None and position <= AT_START_SECONDS


def _viewport(page: Page) -> tuple[float, float]:
    """取视口尺寸；no_viewport 模式下退回 window.innerWidth/Height（再退 1600x900）。"""
    size = page.viewport_size
    if size:
        return size["width"], size["height"]
    metrics = safe_evaluate(page, "() => ({w: window.innerWidth, h: window.innerHeight})") or {}
    return metrics.get("w", 1600), metrics.get("h", 900)


def reveal_controls(page: Page) -> None:
    """在已识别的正片底缘 hover，不能用窗口比例误唤详情页 hero 控件。"""
    bounds = safe_evaluate(page, PLAYER_BOUNDS_JS)
    if bounds:
        page.mouse.move(bounds["x"] + bounds["w"] / 2, bounds["y"] + bounds["h"] - 12)
    else:
        width, height = _viewport(page)
        page.mouse.move(width / 2, height * 0.9)
    page.wait_for_timeout(800)


def find_scrubber(page: Page) -> dict:
    """返回 ``{"bar": 选中矩形或 None, "candidates": [...], "attempt": ...}``。

    先按属性扫一遍；一个候选都没有时把指针移到正片下缘再扫一遍。
    """
    for attempt in ("hover-center", "hover-bottom"):
        reveal_controls(page)
        candidates = safe_evaluate(page, SCRUBBER_JS) or []
        bounds = safe_evaluate(page, PLAYER_BOUNDS_JS)
        usable = [c for c in candidates if not str(c.get("hit") or "").startswith("covered")]
        if bounds:
            usable = [c for c in usable if c["x"] + c["w"] > bounds["x"]
                      and c["x"] < bounds["x"] + bounds["w"]
                      and bounds["y"] <= c["y"] <= bounds["y"] + bounds["h"]]
        # 正片轨道是细的百分比 input；详情 hero 的 progress-bar 虽也含 progress，
        # 却更高且会把视频仍在播放的拖动伪装成成功。
        tracks = [c for c in usable if c.get("tag") == "input" and c.get("h", 0) <= 16]
        if tracks:
            return {"bar": max(tracks, key=lambda c: c["w"]), "candidates": candidates, "attempt": attempt}
        # 没找到正片 input 就安全失败；绝不回退去拖 hero / 剧集卡片的 span 进度条。
        if attempt == "hover-center":
            width, height = _viewport(page)
            page.mouse.move(width / 2, height * 0.9)
    return {"bar": None, "candidates": [], "attempt": "exhausted"}


def drag_to_start(
    page: Page,
    rect: dict,
    *,
    sample: Callable[[], float | None] | None = None,
    from_fraction: float = 0.85,
    steps: int = 20,
    overshoot: int = 40,
    release_x: float | None = None,
) -> dict:
    """原生鼠标：在进度条 ``from_fraction`` 处按下，分步拖到左端之外再松开。

    终点故意越出左边缘，让百分比 input 自己 clamp 到 min=0（见模块 docstring）。
    ``sample`` 传入时会在 25/50/75/100% 四个点各读一次位置，用于说明按住期间
    是否真的跟随拖动。``release_x`` 覆盖越界终点：Netflix 是 ``role=slider`` 手柄，
    松手点落在轨道外时它不提交 seek（实测手柄 aria-valuenow 已到 0，但
    ``currentTime`` 不变且播放暂停），需要停在轨道内。
    """
    x0 = rect["x"] + rect["w"] * from_fraction
    x1 = max(rect["x"] - overshoot, 2.0) if release_x is None else release_x
    y = rect["y"] + rect["h"] / 2
    hit = safe_evaluate(page, ELEMENT_AT_JS, [round(x0), round(y)])
    print(f"[INFO] press point ({round(x0)},{round(y)}) hit chain: {hit}")
    page.mouse.move(x0, y)
    page.wait_for_timeout(250)
    page.mouse.down()
    checkpoints = {max(1, round(steps * fraction)) for fraction in (0.25, 0.5, 0.75, 1.0)}
    samples: list[dict] = []
    for index in range(1, steps + 1):
        x = x0 + (x1 - x0) * index / steps
        page.mouse.move(x, y)
        page.wait_for_timeout(20)
        if index in checkpoints and sample is not None:
            samples.append({"x": round(x), "t": sample()})
    page.wait_for_timeout(300)
    hold_t = sample() if sample is not None else None
    page.mouse.up()
    return {
        "press": {"x": round(x0), "y": round(y)},
        "release": {"x": round(x1), "y": round(y)},
        "steps": steps,
        "hold_t": hold_t,
        "scrub_samples": samples,
        "hit_chain": hit,
    }
