"""provider 中立的播放器探针：穿透 frame 与 shadow DOM 找 <video>。

Prime Video 的探针（``pv_page.PROBE_JS``）只扫主文档，并且把亚马逊的按钮文案
（Reproducir/Reanudar）当作入口线索；HBO Max 一类站点的控件在 shadow DOM 里、
播放入口由人工点击，需要一份不依赖站点文案的探针。这里只做只读查询与键盘输入，
不修改页面、不注入行为脚本。

判据仍是 CDP 数值（``currentTime`` / ``paused`` / ``readyState`` / ``error``）：
DRM 正片截图恒为黑帧，像素比对证明不了「在播」。选观测主体前先把每个候选的判别
属性（frame、尺寸、时长、静音、readyState）打印出来（项目规则 F-identity-a）。
"""

from __future__ import annotations

from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Page

# 正片门槛：预告/花絮不会超过这个时长（与 pv_page 的判据一致）
FEATURE_MIN_SECONDS = 300.0

# 进度条轨道的高度上限：高于它的宽元素是轨道上方的浮层/工具提示，不是可拖动的轨道
TRACK_MAX_HEIGHT = 16

# 单帧只读普查：穿透 open shadow root 收集媒体元素，并附上播放器控件线索
VIDEO_JS = r"""() => {
  const root = document;
  const videos = [];
  const visited = new Set();
  const walk = (node) => {
    for (const v of node.querySelectorAll('video, audio')) {
      if (!videos.includes(v)) videos.push(v);
    }
    for (const el of node.querySelectorAll('*')) {
      if (el.shadowRoot && !visited.has(el.shadowRoot)) {
        visited.add(el.shadowRoot);
        walk(el.shadowRoot);
      }
    }
  };
  walk(root);
  const describe = (v) => ({
    tag: v.tagName.toLowerCase(),
    size: `${v.clientWidth}x${v.clientHeight}`,
    duration: v.duration && isFinite(v.duration) ? Math.round(v.duration * 100) / 100 : null,
    t: Math.round(v.currentTime * 100) / 100,
    paused: v.paused,
    ended: v.ended,
    muted: v.muted,
    ready: v.readyState,
    volume: Math.round((v.volume || 0) * 100) / 100,
    inShadow: !root.contains(v),
    src: (v.currentSrc || v.src || '').slice(0, 60),
    error: v.error ? `${v.error.code}:${v.error.message || ''}` : null,
  });
  const TOKENS = /player|playback|control|scrub|seek|progress|timeline|slider|transport|duration|video-js|vjs|shaka/i;
  const seen = new Set();
  const chrome = [];
  for (const el of root.querySelectorAll('[class],[data-testid],[role],[aria-label]')) {
    const desc = `${el.className} ${el.getAttribute('role') || ''} `
      + `${el.getAttribute('aria-label') || ''} ${el.getAttribute('data-testid') || ''}`;
    if (!TOKENS.test(desc)) continue;
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) continue;
    const sig = `${el.tagName.toLowerCase()}|${el.getAttribute('role') || ''}|`
      + `${el.getAttribute('aria-label') || el.getAttribute('data-testid') || ''}|`
      + `${String(el.className || '').replace(/\s+/g, ' ').slice(0, 60)}`;
    if (seen.has(sig)) continue;
    seen.add(sig);
    chrome.push({
      sig: sig.slice(0, 140),
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
      now: el.getAttribute('aria-valuenow'), max: el.getAttribute('aria-valuemax'),
    });
  }
  chrome.sort((a, b) => b.w - a.w);
  const errorNode = [...root.querySelectorAll('h1,h2,h3,p,span,div,[role=alert]')]
    .filter(e => e.children.length === 0
      && /no disponible|not available|try again|algo sali|problem|unavailable/i.test(e.textContent || ''))
    .find(e => (e.textContent || '').trim().length < 160);
  return {
    url: location.href,
    title: document.title,
    videos: videos.map(describe),
    shadowHosts: visited.size,
    chrome: chrome.slice(0, 30),
    errorText: errorNode ? errorNode.textContent.trim().slice(0, 160) : null,
    activeElement: document.activeElement
      ? `${document.activeElement.tagName}${document.activeElement.id ? '#' + document.activeElement.id : ''}`
      : null,
  };
}"""

# 键盘兜底：某些站点的按键处理绑在 shadow DOM 内部的焦点元素上，页面级按键可能落空
DEEP_KEY_JS = r"""([key, code]) => {
  const active = document.activeElement;
  const el = active && active !== document.body && active !== document.documentElement
    ? active
    : (document.body || document.documentElement);
  const keyCode = code === 'Space' ? 32 : 0;
  const init = {key, code, keyCode, which: keyCode, bubbles: true, cancelable: true};
  el.dispatchEvent(new KeyboardEvent('keydown', init));
  el.dispatchEvent(new KeyboardEvent('keyup', init));
  return el.tagName || 'unknown';
}"""

# 进度条候选：长条、可见、名字里带 seek/scrub/progress 类关键词，穿透 shadow root。
# ``role=slider`` 元素不受长条尺寸约束：Netflix 的进度条是 15x15 的滑块手柄
# （``aria-valuenow`` 为毫秒），按长条过滤会被整条丢弃，于是 seek 报 scrubber_not_found。
# 每个候选还带上「最近的宽且薄祖先」作为 ``track``：Netflix 只在**轨道内**松手时
# 才提交 seek，越界松手（Prime 需要的那种 overshoot）它不提交且会暂停。
SCRUBBER_DEEP_JS = r"""() => {
  const seen = new Set();
  const found = [];
  const collect = (node) => {
    for (const el of node.querySelectorAll('div,span,input,button,[role],[data-testid],[class]')) {
      const r = el.getBoundingClientRect();
      if (!(r.width > 0 && r.height > 0)) continue;
      const isSliderHandle = el.getAttribute('role') === 'slider';
      if (!isSliderHandle && (r.width < 150 || r.height > 60 || r.width / Math.max(r.height, 1) < 4)) continue;
      const desc = `${el.getAttribute('role') || ''} ${el.getAttribute('aria-label') || ''} `
        + `${el.getAttribute('data-testid') || ''} ${String(el.className || '')}`;
      if (!isSliderHandle && !/scrub|progress|seek|timeline|slider|playbar|duration/i.test(desc)) continue;
      let track = null;
      let ancestor = el.parentElement;
      while (ancestor) {
        const tr = ancestor.getBoundingClientRect();
        if (tr.width >= 150 && tr.height <= TRACK_MAX_HEIGHT) {
          track = {x: tr.x, y: tr.y, w: tr.width, h: tr.height};
          break;
        }
        ancestor = ancestor.parentElement;
      }
      const key = `${Math.round(r.x)},${Math.round(r.y)},${Math.round(r.width)},${Math.round(r.height)}`;
      if (seen.has(key)) continue;
      seen.add(key);
      const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
      found.push({
        sig: `${el.tagName.toLowerCase()}|${desc.replace(/\s+/g, ' ').trim().slice(0, 100)}`,
        x: Math.round(r.x), y: Math.round(r.y),
        w: Math.round(r.width), h: Math.round(r.height),
        now: el.getAttribute('aria-valuenow'), max: el.getAttribute('aria-valuemax'),
        track,
        hit: !top ? null
          : (top === el || el.contains(top) ? 'self'
            : 'covered: ' + String(top.className || top.tagName).slice(0, 60)),
      });
    }
    for (const el of node.querySelectorAll('*')) {
      if (el.shadowRoot) collect(el.shadowRoot);
    }
  };
  collect(document);
  return found.sort((a, b) => b.w - a.w).slice(0, 12);
}""".replace("TRACK_MAX_HEIGHT", str(TRACK_MAX_HEIGHT))
# ↑ 必须把 Python 常量插进去：JS 里出现裸的 TRACK_MAX_HEIGHT 会让 evaluate 抛
# ReferenceError，而调用方只看到「没有候选」（实测踩过：seek 一直报 scrubber_not_found）。


def _frame_report(frame: Frame, index: int) -> dict[str, Any]:
    """只读普查一帧。evaluate 失败时返回带 ``error`` 的标记，不静默丢弃。

    SPA 播放器切路由时 execution context 会被销毁，``frame.evaluate`` 抛
    PlaywrightError。把失败原因带回来，调用方才分得清「没有播放器」与「读不到页面」。
    """
    try:
        report = frame.evaluate(VIDEO_JS)
    except PlaywrightError as exc:
        return {"index": index, "error": exc.__class__.__name__}
    if not isinstance(report, dict):
        return {"index": index, "error": "unexpected_report_type"}
    return {"index": index, **report}


def _page_meta(page: Page) -> tuple[str, str]:
    """兜底取页面 (url, title)；frame 报告全不可用时用。"""
    try:
        return page.url, page.title()
    except PlaywrightError:
        return "", ""


def read_player(page: Page) -> dict[str, Any] | None:
    """跨 frame 只读普查一次；只有取不到 frame 列表时才返回 None。

    每个候选都带上 frame 序号与 frame URL —— 同一个页面里广告、预览、正片可能同时
    存在多个 <video>，不标出来源就无法复核选中的是不是正片。
    """
    try:
        frames = page.frames
    except PlaywrightError:
        return None
    if not frames:
        return None
    results = [_frame_report(frame, index) for index, frame in enumerate(frames)]
    reports = [r for r in results if "error" not in r]
    failures = [r for r in results if "error" in r]
    videos: list[dict[str, Any]] = []
    chrome: list[dict[str, Any]] = []
    errors: list[str] = []
    active: list[str] = []
    for report in reports:
        for video in report["videos"]:
            videos.append({**video, "frame": report["index"], "frameUrl": report["url"][:80]})
        for item in report["chrome"]:
            chrome.append({**item, "frame": report["index"]})
        if report["errorText"]:
            errors.append(report["errorText"])
        if report["activeElement"]:
            active.append(f"frame{report['index']}:{report['activeElement']}")
    main = next((r for r in reports if r["index"] == 0), reports[0] if reports else None)
    url, title = (main["url"], main["title"]) if main else _page_meta(page)
    return {
        "url": url,
        "title": title,
        "frames": len(frames),
        "videos": videos,
        "shadowHosts": sum(r["shadowHosts"] for r in reports),
        "chrome": chrome[:30],
        "contentError": errors[0] if errors else None,
        "activeElement": active,
        "frameErrors": [f"frame{r['index']}:{r['error']}" for r in failures],
    }


def feature_video(player: dict[str, Any] | None) -> dict[str, Any] | None:
    """正片播放器：优先时长 > 300 秒的最长者；否则退回「未静音且有时长」的最长者。

    详情页会在正片旁边挂静音预告/预览，取错主体会把「键盘控制无效」当成真实故障。
    """
    videos = (player or {}).get("videos") or []
    long = [v for v in videos if (v.get("duration") or 0) > FEATURE_MIN_SECONDS]
    pool = long or [v for v in videos if not v.get("muted") and (v.get("duration") or 0) > 0]
    if not pool:
        return None
    return max(pool, key=lambda v: v.get("duration") or 0)


def feature_time(player: dict[str, Any] | None) -> float | None:
    """从快照取正片当前播放位置（秒）；无正片时返回 None。"""
    feature = feature_video(player)
    return feature.get("t") if feature else None


def sample_time(page: Page) -> float | None:
    """页面级便捷采样。只接受 ``page`` —— 已有快照时请用 ``feature_time(player)``。"""
    return feature_time(read_player(page))


def identify(player: dict[str, Any] | None) -> str:
    """打印用的判别属性：不打印这些就无法确认观测对象是正片。"""
    feature = feature_video(player)
    if feature is None:
        return "feature=<none>"
    return (
        f"feature=[frame{feature['frame']} {feature['size']} dur={feature['duration']} "
        f"muted={feature['muted']} ready={feature['ready']} paused={feature['paused']} "
        f"inShadow={feature['inShadow']} err={feature['error']}]"
    )


def deep_key(page: Page, key: str = " ", code: str = "Space") -> str | None:
    """在正片所在的 frame 内派发键盘事件（页面级按键落空时的兜底）。"""
    player = read_player(page)
    feature = feature_video(player)
    if feature is None:
        return None
    try:
        frames = page.frames
    except PlaywrightError:
        return None
    if feature["frame"] >= len(frames):
        return None
    try:
        return frames[feature["frame"]].evaluate(DEEP_KEY_JS, [key, code])
    except PlaywrightError:
        return None


# 静默切换播放/暂停：调元素自己的 play()/pause()，**不产生任何输入事件**。
# 控件的隐藏计时只被真实输入重置，所以这条路不会把进度条唤出来（原生 hover+Space
# 一定会，见 AGENTS.md「消退等待又被恢复播放抹掉」）。
MEDIA_SET_JS = r"""async ([want, minSeconds, size]) => {
  // 遍历必须与 VIDEO_JS 同源（document + open shadow root），否则正片判据会对不上
  const list = [];
  const seenRoots = new Set();
  const walk = (node) => {
    for (const v of node.querySelectorAll('video, audio')) {
      if (!list.includes(v)) list.push(v);
    }
    for (const el of node.querySelectorAll('*')) {
      if (el.shadowRoot && !seenRoots.has(el.shadowRoot)) {
        seenRoots.add(el.shadowRoot);
        walk(el.shadowRoot);
      }
    }
  };
  walk(document);
  const dur = (v) => (v.duration && isFinite(v.duration) ? v.duration : 0);
  let pool = list.filter((v) => dur(v) > minSeconds);
  if (!pool.length) pool = list.filter((v) => !v.muted && dur(v) > 0);
  if (size) {
    // MSE 流（Disney+）的 duration 是 Infinity，时长池全空：按画面尺寸钉住正片
    const exact = list.filter((v) => `${v.clientWidth}x${v.clientHeight}` === size);
    if (exact.length) pool = exact;
  }
  if (!pool.length) return {found: 0, applied: false, reason: 'no_media_element'};
  const target = pool.reduce((a, b) => (dur(b) > dur(a) ? b : a));
  const identity = `${target.clientWidth}x${target.clientHeight} dur=${dur(target)} `
    + `muted=${target.muted} paused=${target.paused} ready=${target.readyState}`;
  let error = null;
  try {
    if (want) {
      // **不能 await play()**：Playwright 的 frame.evaluate 没有执行超时，而站点控制器
      // 在 DRM/缓冲期间可以让这个 Promise 悬着几十秒以上，整个 worker 线程就被拖死
      // （实测表现：monitor/start 一路卡到 operation_timeout，之后的命令全部排队超时，
      // 调试日志里什么都没有——线程正卡在这个 await 里）。这里只发起播放；是否真的
      // 播起来由调用方用自己的读数（paused）在 QUIET_CONTROL_TIMEOUT 内复核。
      const pending = target.play();
      if (pending && typeof pending.then === 'function') pending.then(() => {}, () => {});
    } else {
      target.pause();
    }
  } catch (e) { error = String((e && e.name) || e); }
  return {found: pool.length, applied: error === null && target.paused === !want,
          paused: target.paused, error: error, identity: identity};
}"""


def set_media_playing(page: Page, feature: dict[str, Any], want_playing: bool,
                      min_seconds: float = FEATURE_MIN_SECONDS) -> dict[str, Any]:
    """对已判定的正片元素调 play()/pause()（零输入事件）；只如实回报，不兜底。

    元素自己承认（``paused`` 变成目标值）才算 ``applied=True``；站点控制器是否跟随，
    由调用方用 provider 自己的读数复核（Disney+ 只能信 ``paused``，Netflix 还要重新缓冲）。

    ``play()`` 只**发起不等 Promise**：``page.evaluate`` 没有执行超时，站点控制器在
    DRM/缓冲期间能让它悬着，等下去会把 worker 线程拖死（见 ``MEDIA_SET_JS`` 注释）。
    """
    try:
        frames = page.frames
    except PlaywrightError as exc:
        return {"applied": False, "reason": f"frames_unreadable:{exc.__class__.__name__}"}
    index = feature.get("frame")
    if not isinstance(index, int) or not 0 <= index < len(frames):
        # Prime 的正片探针只扫主文档（pv_page.PROBE_JS），所以它没有 frame 字段
        index = 0
    try:
        result = frames[index].evaluate(
            MEDIA_SET_JS, [want_playing, min_seconds, feature.get("size")])
    except PlaywrightError as exc:
        return {"applied": False, "reason": f"evaluate_failed:{exc.__class__.__name__}",
                "frame": index}
    if not isinstance(result, dict):
        return {"applied": False, "reason": "unexpected_result_type", "frame": index}
    return {**result, "frame": index}


def find_scrubber_deep(page: Page, player: dict[str, Any] | None = None) -> dict[str, Any]:
    """穿透 shadow root 找进度条，返回主页面坐标下的候选。

    ``page.mouse`` 用的是主页面的视口坐标；若进度条在 iframe 内，必须加上该 frame
    的页面偏移，否则原生拖动会点到别处。
    """
    feature = feature_video(player)
    frame_index = feature["frame"] if feature else 0
    try:
        frames = page.frames
    except PlaywrightError:
        return {"candidates": [], "bar": None, "frame": frame_index}
    if frame_index >= len(frames):
        frame_index = 0
    frame = frames[frame_index]
    try:
        candidates = frame.evaluate(SCRUBBER_DEEP_JS) or []
    except PlaywrightError:
        return {"candidates": [], "bar": None, "frame": frame_index}
    offset_x = offset_y = 0.0
    if frame != page.main_frame:
        try:
            box = frame.frame_element().bounding_box()
        except PlaywrightError:
            box = None
        if box:
            offset_x, offset_y = box["x"], box["y"]
    for candidate in candidates:
        candidate["x"] += offset_x
        candidate["y"] += offset_y
        candidate["frame"] = frame_index
    usable = [c for c in candidates if not str(c.get("hit") or "").startswith("covered")]
    return {"candidates": candidates, "bar": pick_scrubber(usable or candidates), "frame": frame_index}


def pick_scrubber(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """在候选中选真正的进度条轨道。

    不能只按「最宽」取：HBO Max 在轨道上方叠了一个同名前缀的信息浮层
    （实测 ``ScrubberTopInfo`` 1480x52 盖住 ``ScrubberContainer`` 1480x4），
    按最宽取会点到浮层上，拖动完全无效（实测 t 41.22 -> 43.85，没有 seek）。
    真正的轨道是那条细长条，因此优先在 ``TRACK_MAX_HEIGHT`` 以内的候选里取最宽的。
    """
    if not candidates:
        return None
    thin = [c for c in candidates if c["h"] <= TRACK_MAX_HEIGHT]
    return max(thin, key=lambda c: c["w"]) if thin else max(candidates, key=lambda c: c["w"])


def chrome_evidence(player: dict[str, Any] | None, limit: int = 8) -> list[dict[str, Any]]:
    """播放器控件线索：进度条 DOM 探明前，先用它区分「控件没出现」与「定位逻辑不对」。"""
    items = [item for item in ((player or {}).get("chrome") or []) if item["w"] >= 150]
    return items[:limit]
