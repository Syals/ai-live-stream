"""Prime Video 详情页共享页面操作：只读状态采集与原生播放入口控制。

Worker（agent/playback_worker.py）、CLI 回归（tests/test_playback.py）与
scrubber 探针（tools/probe_seek.py）共用这一份实现，不各自复制 JS 与
入口匹配规则。观测只读；输入全部走 Playwright 原生事件。
"""

from __future__ import annotations

import json
import time

from playwright.sync_api import ElementHandle, Page
from playwright.sync_api import Error as PlaywrightError
from pv_browser import SHOTS_DIR

# 页面实际语言取决于浏览器 Accept-Language，中文与西语都要能命中
CONSENT_LABELS = ("接受", "Aceptar", "Accept")
SIGNED_OUT_MARKERS = ["创建您的亚马逊账户", "Sign in", "Iniciar sesión", "登录"]

TRAILER_MARKERS = ("tráiler", "trailer", "avance", "预告")
PLAY_KEYWORDS = (
    "reproducir",
    "reanudar",
    "continuar",
    "seguir viendo",
    "ver ahora",
    "empezar",
    "播放",
    "继续观看",
    "play",
    "resume",
    "start",
    "watch",
)

# 只读观测：返回与播放状态有关的事实，不做任何修改
PROBE_JS = """() => {
  const all = [...document.querySelectorAll('video')];
  const shown = all.filter(x => x.clientWidth * x.clientHeight > 100000);
  // 详情页同时挂着 hero 预告与正片播放器，且预告会先播。只在可见元素里挑，
  // 再取时长最长的（实测预告 90s vs 正片 2359s），避免把静音预告当播放器。
  const v = (shown.length ? shown : all)
    .slice()
    .sort((a, b) => (b.duration || 0) - (a.duration || 0))[0];
  // 正片播放器：优先时长 > 300 秒的（预告与花絮不会这么长）；
  // 若都是短视频，退回"未静音且有时长"的最长者（hero 预告是静音的）。
  const long = all.filter(x => (x.duration || 0) > 300);
  const feature = (long.length ? long : all.filter(x => !x.muted && (x.duration || 0) > 0))
    .slice()
    .sort((a, b) => (b.duration || 0) - (a.duration || 0))[0];
  const visible = (el) => el.offsetParent !== null || el.getClientRects().length > 0;
  const buttons = [...document.querySelectorAll('button,[role=button],a')]
    .filter(visible)
    .map(b => (b.getAttribute('aria-label') || b.innerText || '').replace(/\\s+/g, ' ').trim())
    .filter(Boolean);
  return {
    url: location.href,
    title: document.title,
    hasVideo: !!v,
    videos: all.map(x => ({
      size: `${x.clientWidth}x${x.clientHeight}`,
      dur: x.duration && isFinite(x.duration) ? Math.round(x.duration) : null,
      paused: x.paused,
      ended: x.ended,
      t: Math.round(x.currentTime * 100) / 100,
      ready: x.readyState,
      network: x.networkState,
      muted: x.muted,
      src: (x.currentSrc || '').slice(0, 50),
    })),
    featurePlayer: feature ? {
      dur: Math.round(feature.duration),
      t: Math.round(feature.currentTime * 100) / 100,
      paused: feature.paused,
      ended: feature.ended,
      ready: feature.readyState,
      network: feature.networkState,
      size: `${feature.clientWidth}x${feature.clientHeight}`,
      muted: feature.muted,
    } : null,
    paused: v ? v.paused : null,
    t: v ? Math.round(v.currentTime * 100) / 100 : null,
    duration: v && isFinite(v.duration) ? Math.round(v.duration) : null,
    readyState: v ? v.readyState : null,
    error: v && v.error ? `${v.error.code}:${v.error.message}` : null,
    playerMessage: (() => {
      const el = [...document.querySelectorAll('h1,h2,span,p,div')].find(
        e => e.children.length === 0 && /no disponible|not available/i.test(e.textContent || ''));
      return el ? el.textContent.trim().slice(0, 140) : null;
    })(),
    buttons: [...new Set(buttons)].slice(0, 60),
    activeElement: document.activeElement
      ? `${document.activeElement.tagName}#${document.activeElement.id}`
      : null,
    playerRoots: document.querySelectorAll(
      '[class*=webPlayerSDK],[data-testid*=player],[id*=webPlayer]').length,
  };
}"""


def shot(page: Page, name: str) -> None:
    """截屏存入 shots/（文件名带时间戳）；失败只打 WARN，不中断调用方。"""
    try:
        SHOTS_DIR.mkdir(exist_ok=True)
        path = SHOTS_DIR / f"{int(time.time())}_{name}.png"
        page.screenshot(path=str(path))
    except (OSError, PlaywrightError) as exc:
        print(f"[WARN] screenshot skipped: {exc.__class__.__name__}")
        return
    print(f"[SHOT] {path.name}")


def read_state(page: Page) -> dict | None:
    """读一次状态；页面正在导航（执行上下文被销毁）时返回 None。"""
    try:
        return page.evaluate(PROBE_JS)
    except PlaywrightError:
        return None


def probe(page: Page, label: str, attempts: int = 6) -> dict:
    """亚马逊的登录/播放跳转是多段重定向，读太早会撞上导航。"""
    for attempt in range(attempts):
        state = read_state(page)
        if state is not None:
            print(f"[PROBE {label}] {json.dumps(state, ensure_ascii=False)}")
            return state
        print(f"[RETRY {attempt + 1}/{attempts}] page still navigating")
        page.wait_for_timeout(2_500)
    raise RuntimeError(f"probe {label}: page never settled")


def dismiss_consent(page: Page) -> None:
    """Amazon 的 Cookie 偏好浮层会遮住整个页面；同意一次后记在 profile 里。"""
    for label in CONSENT_LABELS:
        loc = page.get_by_role("button", name=label, exact=True)
        if loc.count() and loc.first.is_visible():
            loc.first.click(timeout=5_000)
            print(f"[INFO] dismissed consent via {label!r}")
            page.wait_for_timeout(2_000)
            return


def find_play_trigger(page: Page) -> tuple[ElementHandle | None, str]:
    """定位正片播放入口。

    详情页有两类元素都带"Reproducir"字样：顶部的正片 CTA 按钮，以及每集卡片。
    卡片的 bbox 中心落在缩略图上，点它启动的是 hero 预告（实测得到 90 秒预览片），
    所以优先选 button 且位置最靠上的那个；预告片入口直接排除。
    """
    candidates: list[tuple[float, str, ElementHandle]] = []
    seen: list[str] = []
    for handle in page.query_selector_all("button, [role=button], a"):
        try:
            label = " ".join(
                (handle.get_attribute("aria-label") or handle.inner_text() or "").split()
            )
            visible = handle.is_visible()
            tag = handle.evaluate("el => el.tagName.toLowerCase()")
            box = handle.bounding_box()
        except PlaywrightError:
            continue
        if not label or not visible:
            continue
        if label not in seen:
            seen.append(label)
        low = label.lower()
        if not any(k in low for k in PLAY_KEYWORDS):
            continue
        if any(t in low for t in TRAILER_MARKERS):
            continue
        y = box["y"] if box else 1e9
        candidates.append((y if tag == "button" else y + 10_000, label, handle))

    if not candidates:
        print(f"[INFO] no play trigger found; visible labels: {seen[:30]}")
        return None, ""
    candidates.sort(key=lambda c: c[0])
    for _, label, _h in candidates[:5]:
        print(f"[INFO] candidate: {label!r}")
    return candidates[0][2], candidates[0][1]


def click_trigger(page: Page, handle: ElementHandle) -> str:
    """按坐标发原生鼠标点击。

    不用 handle.click()：它带可操作性等待，卡片中心被遮挡时会直接超时
    （实测 'Reproducir episodio 3' 就是这种情况）。
    """
    try:
        handle.scroll_into_view_if_needed(timeout=5_000)
    except PlaywrightError as exc:
        print(f"[WARN] scroll_into_view failed: {exc.__class__.__name__}")
    box = handle.bounding_box()
    if not box:
        handle.evaluate("el => el.click()")
        return "dom-click (no bounding box)"
    page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    return f"native-mouse ({box['x']:.0f},{box['y']:.0f})"


def feature_state(state: dict | None) -> dict | None:
    """正片播放器状态（hero 预告不计）。"""
    return (state or {}).get("featurePlayer")


def feature_time(state: dict | None) -> float | None:
    """从快照取正片当前播放位置（秒）；无正片时返回 None。"""
    fp = feature_state(state)
    return fp["t"] if fp else None


def wait_for_playback(page: Page, attempts: int = 8) -> bool:
    """等正片（非预告）真正开始推进。"""
    for _ in range(attempts):
        page.wait_for_timeout(3_000)
        fp = feature_state(read_state(page))
        if fp and fp["ready"] >= 2 and fp["t"] > 0:
            return True
    return False


def signed_out(state: dict) -> bool:
    """未登录判据：URL 含 signin，或标题/按钮文案里出现任一登录标记（中/英/西语）。"""
    if "signin" in state["url"]:
        return True
    haystack = " ".join([state["title"], *state["buttons"]])
    return any(m in haystack for m in SIGNED_OUT_MARKERS)
