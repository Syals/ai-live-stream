"""Prime Video 进度条（scrubber）探查与「拖到开头」的唯一实现。

test_playback.py 与 probe_seek.py 都从这里取定位与拖动动作，不各自复制一份
JS 与坐标算法。

实证（Edge --app / Chrome 网页窗口，1600x900，正片 2786 秒）：
- scrubber 是 ``<input>``，矩形约 (109,788) 1381x4，``value`` 范围 0-100 百分比，
  ``elementFromPoint`` 通常命中自身，所以原生鼠标事件能直接作用在它上面；
  但也可能被 Prime 自己的悬停指示层盖住（见 find_scrubber：被盖不算不可拖）；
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
  const unique = found
    .filter(f => !seen.has(`${f.x},${f.y},${f.w},${f.h}`) && seen.add(`${f.x},${f.y},${f.w},${f.h}`));
  // input 轨道永远留在返回里：详情页剧集卡片的 span 进度条会随「看过的集数」增长，
  // 按宽度取前 12 条会把唯一能拖的 input 挤出证据（14:33 实机：12 条 426px span 占满）。
  const tracks = unique.filter(f => f.tag === 'input' && f.h <= 16).sort((a, b) => b.w - a.w);
  const rest = unique.filter(f => !(f.tag === 'input' && f.h <= 16)).sort((a, b) => b.w - a.w);
  return [...tracks, ...rest.slice(0, 12)];
}""".replace("%HINT%", SEEK_HINT)

# 失败现场的播放器 DOM 快照（只读）：input 全量（含过小/被隐藏的）+ 正片祖先链。
# 没有它就只能看被截断的候选，分不清「input 不在页面上」与「input 在但被过滤」。
PLAYER_DOM_JS = r"""() => {
  const sig = (el) => [
    el.tagName.toLowerCase(),
    el.getAttribute('role') || '',
    el.getAttribute('data-testid') || '',
    el.getAttribute('aria-label') || '',
    String(el.className || ''),
  ].join(' ').replace(/\\s+/g, ' ').trim();
  const feat = [...document.querySelectorAll('video')]
    .filter(v => (v.duration || 0) > 300 && !v.muted)
    .sort((a, b) => (b.duration || 0) - (a.duration || 0))[0] || null;
  const chain = [];
  let node = feat;
  for (let i = 0; i < 8 && node; i++) {
    const r = node.getBoundingClientRect();
    chain.push(`${sig(node).slice(0, 120)} ${Math.round(r.x)},${Math.round(r.y)} `
      + `${Math.round(r.width)}x${Math.round(r.height)}`);
    node = node.parentElement;
  }
  return {
    video_chain: chain,
    inputs: [...document.querySelectorAll('input')].slice(0, 20).map(el => {
      const r = el.getBoundingClientRect();
      return {sig: sig(el).slice(0, 120), x: Math.round(r.x), y: Math.round(r.y),
              w: Math.round(r.width), h: Math.round(r.height),
              shown: el.offsetParent !== null || el.getClientRects().length > 0};
    }),
    visibility: document.visibilityState,
    hasFocus: document.hasFocus(),
    viewport: {w: window.innerWidth, h: window.innerHeight},
    scroll: {x: window.scrollX, y: window.scrollY},
  };
}"""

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


# 唤出控件的落点（正片内的相对坐标）：中部、左中、右中、上中、底缘。
# 旧实现的两个 attempt 最后都 hover 到同一条底缘（只差 96px），站点不把它当
# 「新的指针活动」，于是重试等于原地重试——Netflix 侧已实测同一位置再移不算活动
# （providers.hover_visible_player），Prime 的 14:33 事故是同一形态：控件条整条
# 没挂载，6 次扫描只覆盖了两个相邻点。每次唤出必须换点。
REVEAL_FRACTIONS = ((0.5, 0.5), (0.25, 0.5), (0.75, 0.5), (0.5, 0.2), (0.5, 0.97))
REVEAL_SETTLE_MS = 800


def reveal_controls(page: Page, fraction: tuple[float, float] = (0.5, 0.97),
                    ) -> dict | None:
    """在正片内按相对坐标 hover 唤出控件；返回当次读到的正片矩形。

    坐标取自正片自身矩形，不用窗口比例：详情页 hero 也占满宽度，用窗口比例会
    唤到 hero 的控件上。
    """
    bounds = safe_evaluate(page, PLAYER_BOUNDS_JS)
    if bounds:
        x = bounds["x"] + bounds["w"] * fraction[0]
        y = bounds["y"] + bounds["h"] * fraction[1]
    else:
        width, height = _viewport(page)
        x, y = width * fraction[0], height * fraction[1]
    page.mouse.move(x, y)
    page.wait_for_timeout(REVEAL_SETTLE_MS)
    return bounds


# 唤出预算：每次唤出后先纯轮询（不再移动指针，免得把站点的隐藏计时重置），整轮
# 落空才换点再来一轮。起播初期播放器可能还在挂载/缓冲，Prime 在该窗口内不渲染
# 底部控件（实测），3 轮 × (0.8s 唤出 + 4×0.4s 轮询) + 2×1.5s 轮间 ≈ 10 秒。
# 首扫命中时零额外等待：快路径只付一次 ``REVEAL_SETTLE_MS``。
SCRUBBER_RETRY_ROUNDS = 3
SCRUBBER_POLLS_PER_ROUND = 4
SCRUBBER_POLL_MS = 400
SCRUBBER_RETRY_WAIT_MS = 1500


def find_scrubber(page: Page) -> dict:
    """返回 ``{"bar": 选中矩形或 None, "candidates": [...], "attempt": ...}``。

    每轮唤出控件（**换一个落点**，保证是新的指针活动），然后在不再移动指针的
    前提下轮询若干次；整轮落空才等 ``SCRUBBER_RETRY_WAIT_MS`` 换点重来，最多
    ``SCRUBBER_RETRY_ROUNDS`` 轮（预算见常量注释）。

    失败时必须带回**最后一轮的原始候选**、正片矩形与播放器 DOM 现场
    （``candidates`` / ``player_bounds`` / ``dom``）：``SCRUBBER_JS`` 的候选带
    截断，光看它分不清「input 不在页面上」与「input 在但被过滤」。
    """
    candidates: list = []
    player_bounds: dict | None = None
    for index in range(SCRUBBER_RETRY_ROUNDS):
        fraction = REVEAL_FRACTIONS[index % len(REVEAL_FRACTIONS)]
        bounds = reveal_controls(page, fraction)
        if bounds:
            player_bounds = bounds
        for poll in range(SCRUBBER_POLLS_PER_ROUND + 1):
            if poll:
                page.wait_for_timeout(SCRUBBER_POLL_MS)
            candidates = safe_evaluate(page, SCRUBBER_JS) or []
            within = candidates
            if bounds:
                within = [c for c in within if c["x"] + c["w"] > bounds["x"]
                          and c["x"] < bounds["x"] + bounds["w"]
                          and bounds["y"] <= c["y"] <= bounds["y"] + bounds["h"]]
            # 正片轨道是细的百分比 input；详情 hero 的 progress-bar 虽也含 progress，
            # 却更高且会把视频仍在播放的拖动伪装成成功。
            tracks = [c for c in within if c.get("tag") == "input" and c.get("h", 0) <= 16]
            if tracks:
                # 「covered」不再一票否决 input 轨道：盖住它的常是 Prime 自己的悬停
                # 指示层（渲染在指针 x 上；实测 Win11 1584 宽布局下轨道中心 791.5
                # 恰好撞上指针停靠点 792，可拖的轨道被误报 scrubber_not_found）。
                # 实际按下点在轨道 85% 处、不在该层上；落点另有位置读数兑底，
                # 所以被盖的 input 也可拖，只是未覆盖的优先。非 input 候选
                # （hero/剧集卡片进度条）维持原拒绝，不得拖它们。
                tracks.sort(key=lambda c: (str(c.get("hit") or "").startswith("covered"),
                                           -c.get("w", 0)))
                return {"bar": tracks[0], "candidates": candidates,
                        "attempt": f"reveal-{index + 1}", "reveal_rounds": index + 1,
                        "player_bounds": bounds}
        if index + 1 < SCRUBBER_RETRY_ROUNDS:
            page.wait_for_timeout(SCRUBBER_RETRY_WAIT_MS)
    return {"bar": None, "candidates": candidates, "attempt": "exhausted",
            "reveal_rounds": SCRUBBER_RETRY_ROUNDS, "player_bounds": player_bounds,
            "dom": safe_evaluate(page, PLAYER_DOM_JS)}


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
