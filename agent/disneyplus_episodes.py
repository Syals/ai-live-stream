"""Disney+ 连续单集：当前集身份、「下一集」控件与切集动作（站点页面知识全在这里）。

Netflix 有 ``[data-uia="control-next"]`` 这种稳定钩子，Prime 有季页集清单；Disney+ 两者都没有，
判据分两层，两层都有实机取证（2026-11，Chrome，剧集 ``Sherlock``，`shots/disney-next-advance2.log`）：

1. **集身份 = 播放页 URL 的 id 段**（``/[locale/]play/<uuid>``，旧形态 ``/video/<id>``）。
   实测点「下一集」后这里真的换了：``e3da4ea9-…`` → ``063d5f7d-…``。
2. **「下一集」控件**：实测是 **open shadow root 里的** ``button.play-next control``（32×32，
   位于控制栏右下、x=1412/y=695），**没有** ``data-testid``，文案是西语的 ``VER EL SIGUIENTE``；
   而且文案挂在包裹层上、真正可点的 ``button`` 自身文案为空 —— 所以扫描穿透 shadow root，
   并对「同矩形的包裹层标签」做一次标签转移。
3. **落地判据 = URL 的集 id 换了**（实测 ``evidence=content_id``）；另保留**换源**兜底：
   若 URL 不随集变化，``<video>.currentSrc`` 变成新的 blob 同样证明播放器换了内容。

边界与其它站点一致：不修改页面源码、不注入行为脚本，不调站点内部 API；
点击走原生鼠标（``page.mouse``），坐标来自实读矩形（实测点 (1428, 711)，落地后
``pause()`` 确认 ``paused=True``、位置 3.06 秒）。DRM 画面是黑帧，
所有判据只用 DOM 属性与 CDP 数值。

尚未实机取证：片尾自动连播（``seamless_autoplay`` 分支）、片尾 → 切集 → 下一次
``monitor/start`` 的完整生命周期、电影/季末的 ``no_next_episode`` 真实形态。
取证入口是 ``tools/probe_disney_next.py``（默认只读普查）。
"""

from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import urlsplit

from playback_errors import CommandError
from playback_recovery import safe_url
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

# 播放页路径段。``play`` 是实测形态（本机 profile history 里的 ``/es-es/play/<uuid>``），
# ``video`` 是同一站点的旧形态，两者都指「正在播的那一条内容」。
PLAY_SEGMENTS = ("play", "video")

# 控件被收回时重试几次；每次都会先做一次真实指针位移（与 Netflix 同构）
NEXT_CONTROL_ATTEMPTS = 3
# 切集落地预算：Netflix 实测点按钮后约 2 秒 URL 才变、约 5 秒正片才推进；
# Disney+ 的换源更慢（MSE 重新装载），预算取 60 秒。
NEXT_EPISODE_TIMEOUT_SECONDS = 60.0
LANDING_POLL_SECONDS = 1_000
# 落地兜底：换源后位置从这个值以下开始算「新内容从片头起播」
LANDING_START_MAX_SECONDS = 60.0

# 市场/语言前缀（es-es / es-419 / en-gb）：与 providers 的 URL 判据同一规则，
# 放在叶子模块里让两边共用一份（providers 从这里 import，反向 import 会成环）。
_LOCALE_SEGMENT = re.compile(r"^[a-z]{2}(?:-[a-z0-9]{1,4})?$")

# 「下一集」语义的文案（小写匹配，不做整句精确匹配：站点会拼上剧名/集号）。
# 只收录整词短语，避免 ``next`` 单独命中「next region」「next year」这类无关文案。
NEXT_STRONG_PHRASES = (
    "next episode", "play next", "watch next", "next up",
    "siguiente episodio", "proximo episodio", "próximo episódio", "episodio siguiente",
    "episódio seguinte", "capitulo siguiente", "capítulo siguiente",
    "siguiente capitulo", "siguiente capítulo", "reproducir siguiente",
    # 实测（2026-11，Chrome，`/es-es/play/<uuid>`）：控制栏那个「下一集」按钮的文案就是
    # `VER EL SIGUIENTE`，既没有 "episodio" 也没有 testid；而它旁边的兄弟元素里才带标签，
    # 可点的 `button` 自身文案为空 —— 所以还需要 ``ranked_candidates`` 的同矩形标签转移。
    "ver el siguiente", "ver siguiente", "ver el siguiente episodio",
    "prochain episode", "prochain épisode", "episode suivant", "épisode suivant",
    "nachste episode", "nächste episode", "nachste folge", "nächste folge",
    "volgende aflevering", "nastepny odcinek", "następny odcinek", "prossimo episodio",
)
# 片尾覆层文案（Disney+ 实测 UIA 弹出 ``A continuación``）。它没有「集」这个词，
# 但站点用它表示「接下来播放」，因此单独给较低权重。
NEXT_WEAK_PHRASES = (
    "a continuacion", "a continuación", "continuar con", "up next",
)
# 方向词 + 集名词的组合也算命中：覆盖没收录的语言/语法变化
DIRECTION_MARKERS = (
    "next", "siguiente", "proximo", "próximo", "seguinte", "suivant",
    "nachste", "nächste", "næste", "neste", "volgende", "nastepny", "następny",
    "prossimo", "seuraava", "další",
)
EPISODE_MARKERS = ("episod", "episód", "episódio", "capitulo", "capítulo", "chapter",
                   "folge", "aflevering", "odcinek", "afsnit", "jakso", "epizod")
# 预告/花絮/彩蛋类入口必须排除：点错会把正片换成预告（Prime 上同一类坑）
EXCLUDE_MARKERS = ("trailer", "tráiler", "avance", "teaser", "preview",
                   "bonus", "extras", "más información", "more info", "detalles",
                   "details", "compartir", "share", "favoritos", "watchlist")
# 明显不属于播放控制的元素（导航、卡片链接）
NON_CONTROL_TAGS = ("a",)

CONTROLS_JS = r"""() => {
  const norm = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  const CHROME_ATTRS = ['data-testid', 'data-gv2-element', 'data-automation-id', 'data-test-id'];
  const roots = [document];
  // Disney+ 的控件栏实测被 MAIN-APP-CONTROLS-OVERLAY 这类自定义元素包着，
  // 其中的元素可能落在 open shadow root 里；不穿透就会误报「没有下一集」。
  for (let index = 0; index < roots.length; index += 1) {
    for (const el of roots[index].querySelectorAll('*')) {
      if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
    }
  }
  const describe = (el, shadow) => {
    const rect = el.getBoundingClientRect();
    if (rect.width < 8 || rect.height < 8) return null;
    const style = getComputedStyle(el);
    if (style.visibility === 'hidden' || style.display === 'none'
        || Number(style.opacity) === 0) return null;
    const attrs = {};
    for (const name of CHROME_ATTRS) {
      const value = el.getAttribute(name);
      if (value) attrs[name] = norm(value).slice(0, 60);
    }
    const className = typeof el.className === 'string' ? el.className : '';
    return {
      tag: el.tagName.toLowerCase(),
      text: norm(el.innerText).slice(0, 60),
      aria: norm(el.getAttribute('aria-label')).slice(0, 60),
      title: norm(el.getAttribute('title')).slice(0, 60),
      role: norm(el.getAttribute('role')).slice(0, 20),
      cls: norm(className).slice(0, 100),
      id: norm(el.id).slice(0, 60),
      attrs,
      x: Math.round(rect.x), y: Math.round(rect.y),
      w: Math.round(rect.width), h: Math.round(rect.height),
      inShadow: shadow,
    };
  };
  const nodes = [];
  const seen = new Set();
  for (const root of roots) {
    const shadow = root !== document;
    for (const el of root.querySelectorAll(
        'button, a, [role=button], [data-testid], [data-gv2-element], [data-automation-id]')) {
      if (seen.has(el)) continue;
      seen.add(el);
      const item = describe(el, shadow);
      if (item) nodes.push(item);
    }
  }
  const videos = [];
  for (const root of roots) {
    for (const video of root.querySelectorAll('video')) {
      const rect = video.getBoundingClientRect();
      videos.push({
        size: `${video.clientWidth}x${video.clientHeight}`,
        x: Math.round(rect.x), y: Math.round(rect.y),
        w: Math.round(rect.width), h: Math.round(rect.height),
        paused: video.paused,
        t: Math.round(video.currentTime * 100) / 100,
        src: (video.currentSrc || video.src || '').slice(-64),
      });
    }
  }
  return {
    url: location.href,
    title: document.title,
    viewport: {w: window.innerWidth, h: window.innerHeight},
    videos,
    candidates: nodes.slice(0, 80),
  };
}"""


def content_segments(url: str | None) -> list[str]:
    """取 Disney+ 路径段；首段是市场/语言 locale（如 ``es-419``）时跳过它。"""
    if not isinstance(url, str) or not url:
        return []
    try:
        parts = [part for part in urlsplit(url).path.split("/") if part]
    except ValueError:
        return []
    if parts and _LOCALE_SEGMENT.match(parts[0]):
        return parts[1:]
    return parts


def play_id(url: str | None) -> str | None:
    """取播放页的集 id（``/play/<uuid>`` 或 ``/video/<id>``）；形状不符返回 None。"""
    parts = content_segments(url)
    if len(parts) != 2 or parts[0] not in PLAY_SEGMENTS:
        return None
    return parts[1] or None


def page_url(page: Page) -> str | None:
    """读当前页地址；页面正在导航时返回 None（Playwright 会抛错）。"""
    try:
        return safe_url(page.url)
    except PlaywrightError:
        return None


def page_title(page: Page) -> str | None:
    """读页面标题（Disney+ 没有稳定的集标题节点，标题串是唯一可读来源）；读不到 None。"""
    try:
        return page.title() or None
    except PlaywrightError:
        return None


def read_next_controls(page: Page) -> dict[str, Any]:
    """只读普查页面上的「下一集」候选（调用方负责先唤出控件栏）。"""
    empty = {"url": None, "title": None, "viewport": {}, "videos": [], "candidates": []}
    try:
        scan = page.evaluate(CONTROLS_JS)
    except PlaywrightError:
        return empty
    if not isinstance(scan, dict):
        return empty
    return {"url": scan.get("url"), "title": scan.get("title"),
            "viewport": scan.get("viewport") or {},
            "videos": scan.get("videos") or [],
            "candidates": scan.get("candidates") or []}


def candidate_label(candidate: dict[str, Any]) -> str:
    """候选的可读标签：文案 + aria-label + title（去重后空格拼接，小写）。"""
    parts: list[str] = []
    for key in ("text", "aria", "title"):
        value = str(candidate.get(key) or "").strip()
        if value and value not in parts:
            parts.append(value)
    return " ".join(parts).lower()


def candidate_blob(candidate: dict[str, Any]) -> str:
    """候选的控件命名（属性 + class/id，**不含文案**）：判「next 类命名」旁证用。

    不能把文案掺进来：西班牙语 ``Siguiente`` 本身就是方向词，把文案算进去等于
    给所有命中项都加同样的分，旁证就失效了。
    """
    attrs = candidate.get("attrs") or {}
    return " ".join([" ".join(str(value) for value in attrs.values()),
                     str(candidate.get("cls") or ""), str(candidate.get("id") or "")]).lower()


def candidate_score(candidate: dict[str, Any], viewport: dict[str, Any] | None) -> int:
    """给一个候选打分：0 = 不是「下一集」，分数越高越可能。

    分层的理由：单一判据都会误伤 —— 只按文案会在没收录的语言上失手；
    只按 ``next`` 命名会点到「next region」这类站点导航；只看位置会点到进度条周围的
    任意按钮。所以要求**至少一条语义命中**，位置只做加权。
    """
    label = candidate_label(candidate)
    chrome = candidate_blob(candidate)
    if any(marker in label or marker in chrome for marker in EXCLUDE_MARKERS):
        return 0
    score = 0
    if any(phrase in label for phrase in NEXT_STRONG_PHRASES):
        score = 60
    elif any(phrase in label for phrase in NEXT_WEAK_PHRASES):
        score = 30
    elif any(marker in label for marker in DIRECTION_MARKERS) \
            and any(marker in label for marker in EPISODE_MARKERS):
        # 未收录的语言/语法：方向词 + 集名词同时出现才算
        score = 45
    if not score:
        return 0
    # 控件命名带 next（testid/class/id），与文案互为旁证
    if any(marker in chrome for marker in DIRECTION_MARKERS):
        score += 12
    # 播放器控制栏在视口下半区：片尾覆层/控制栏都在这里，页面其余位置的同类文案
    # 更可能是推荐位（推荐位文案通常不带「下一集」）。
    height = float((viewport or {}).get("h") or 0)
    if height and float(candidate.get("y") or 0) >= height * 0.55:
        score += 8
    # 链接形态的「下一集」在 Disney+ 上不是播放控制（控制栏用 button）
    if str(candidate.get("tag")) in NON_CONTROL_TAGS:
        score -= 6
    return score


def ranked_candidates(scan: dict[str, Any]) -> list[dict[str, Any]]:
    """按分数降序返回带 ``score`` 的候选（只保留分数 > 0 的）。

    额外做一步**同矩形标签转移**：实测 Disney+ 控制栏里文案（`VER EL SIGUIENTE`）
    在包裹元素上，真正可点的 ``<button>`` 自身文案为空，两者矩形完全重合。
    不转移就只能二选一：点无标签的按钮（打分 0，选不中）或点包裹层（可能只是提示层）。
    条件卡得很死：矩形完全相等且另一个候选有语义命中，且目标必须是 button/a。
    """
    viewport = scan.get("viewport") or {}
    ranked: list[dict[str, Any]] = []
    for candidate in scan.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        score = candidate_score(candidate, viewport)
        if score <= 0:
            continue
        ranked.append({**candidate, "score": score, "label": candidate_label(candidate)})
    if ranked:
        by_rect = {(item.get("x"), item.get("y"), item.get("w"), item.get("h")): item
                   for item in ranked}
        for candidate in scan.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            if str(candidate.get("tag")) not in ("button", "a"):
                continue
            rect = (candidate.get("x"), candidate.get("y"),
                    candidate.get("w"), candidate.get("h"))
            source = by_rect.get(rect)
            if source is None or candidate in ranked:
                continue
            ranked.append({**candidate, "score": source["score"] - 1,
                           "label": source["label"], "label_from": source.get("tag")})
    # 同分时优先真正的 button：包裹层可能只是提示/tooltip，可点的是里面的按钮
    deduped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for item in ranked:
        key = (item.get("tag"), item.get("x"), item.get("y"), item.get("w"), item.get("h"))
        current = deduped.get(key)
        if current is None or item["score"] > current["score"]:
            deduped[key] = item
    ranked = list(deduped.values())
    ranked.sort(key=lambda item: (item["score"], item.get("tag") == "button",
                                 item.get("y") or 0,
                                 (item.get("w") or 0) * (item.get("h") or 0)),
                reverse=True)
    return ranked


def pick_next_control(scan: dict[str, Any]) -> dict[str, Any] | None:
    """从扫描结果里选最可信的一个「下一集」；没有命中返回 None。

    顶层是包裹层、而同一矩形上还有一个真正的 ``<button>`` 时（实测形态），
    选 button：包裹层可能只是覆盖在上面、不处理点击的提示层。
    """
    ranked = ranked_candidates(scan)
    if not ranked:
        return None
    best = ranked[0]
    if str(best.get("tag")) != "button":
        rect = (best.get("x"), best.get("y"), best.get("w"), best.get("h"))
        for item in ranked[1:]:
            if str(item.get("tag")) == "button" and \
                    (item.get("x"), item.get("y"), item.get("w"), item.get("h")) == rect:
                return item
    return best


def locate_next_control(page: Page, controls: Any) -> dict[str, Any]:
    """唤出控件栏后找「下一集」：返回 ``{button, scan, attempts, ranked}``。

    每次重试都做一次真实指针位移：站点在指针静止几秒后收回整条控制栏，
    不移动指针直接查会误报「没有下一集」（Netflix 实测同一现象）。
    """
    scan: dict[str, Any] = {}
    for attempt in range(1, NEXT_CONTROL_ATTEMPTS + 1):
        controls.reveal(page)
        scan = read_next_controls(page)
        button = pick_next_control(scan)
        if button is not None:
            return {"button": button, "scan": scan, "attempts": attempt,
                    "ranked": ranked_candidates(scan)[:5]}
        if attempt < NEXT_CONTROL_ATTEMPTS:
            page.wait_for_timeout(800)
    return {"button": None, "scan": scan, "attempts": NEXT_CONTROL_ATTEMPTS,
            "ranked": ranked_candidates(scan)[:5]}


def click_next_control(page: Page, button: dict[str, Any]) -> dict[str, Any]:
    """原生鼠标点「下一集」（不用页面内部状态机/站点 API）。"""
    x = float(button["x"]) + float(button["w"]) / 2
    y = float(button["y"]) + float(button["h"]) / 2
    page.mouse.move(x, y)
    page.wait_for_timeout(200)
    page.mouse.click(x, y)
    return {"clicked_at": {"x": round(x), "y": round(y)},
            "clicked": {key: button.get(key) for key in
                        ("tag", "label", "aria", "text", "cls", "score", "inShadow")},
            "hit": hit_chain(page, x, y)}


def hit_chain(page: Page, x: float, y: float) -> list[str]:
    """读 ``elementFromPoint`` 的命中链（只读），供人工复核点击点。

    注意：``document.elementFromPoint`` **不穿透 shadow DOM**。实测那个「下一集」按钮在
    open shadow root 里，因此即使点击确实成功了，命中也只会返回宿主链（实测
    ``["body|…", "html||"]``）。看到这种命中链不能当成“没点中”。
    """
    script = r"""([x, y]) => {
      const norm = (value) => String(value == null ? '' : value)
        .replace(/\s+/g, ' ').trim().slice(0, 40);
      const chain = [];
      let el = document.elementFromPoint(x, y);
      let steps = 0;
      while (el && steps < 5) {
        chain.push(`${el.tagName.toLowerCase()}|${norm(el.className)}|`
          + `${norm(el.getAttribute('data-testid'))}`);
        el = el.parentElement;
        steps += 1;
      }
      return chain;
    }"""
    try:
        result = page.evaluate(script, [x, y])
    except PlaywrightError:
        return []
    return [str(item) for item in (result or [])]


def media_signature(page: Page) -> dict[str, Any]:
    """读当前正在播的 ``<video>`` 源与位置（换源 = 播放器换了内容）。"""
    scan = read_next_controls(page)
    videos = [video for video in scan.get("videos") or []
              if isinstance(video, dict)
              and not str(video.get("size") or "0x0").startswith("0x")]
    if not videos:
        return {"src": None, "t": None, "size": None}
    videos.sort(key=lambda video: (video.get("w") or 0) * (video.get("h") or 0), reverse=True)
    best = videos[0]
    return {"src": best.get("src"), "t": best.get("t"), "size": best.get("size")}


def wait_for_new_episode(page: Page, controls: Any, *, previous_id: str,
                         baseline: dict[str, Any] | None = None) -> dict[str, Any]:
    """等播放器换到另一条内容，并确认新一集真的在推进。

    两条落地判据（任一成立即可）：
      - URL 的集 id 换了（首选，与 Netflix 同构）；
      - ``<video>`` 的源换了（兜底：播放页 URL 若不随集变化，换源仍然是
        「播放器换了内容」的播放侧证据）。
    """
    baseline = baseline or {}
    deadline = time.monotonic() + NEXT_EPISODE_TIMEOUT_SECONDS
    latest: dict[str, Any] = {}
    while time.monotonic() < deadline:
        page.wait_for_timeout(LANDING_POLL_SECONDS)
        landed = play_id(page_url(page))
        if landed is not None and landed != previous_id:
            controls.wait_advance(page)
            return {"detail_id": play_id(page_url(page)) or landed,
                    "evidence": "content_id"}
        latest = media_signature(page)
        if baseline.get("src") and latest.get("src") \
                and latest["src"] != baseline["src"] \
                and (latest.get("t") or 0) <= LANDING_START_MAX_SECONDS:
            controls.wait_advance(page)
            return {"detail_id": play_id(page_url(page)) or previous_id,
                    "evidence": "source_changed"}
    raise CommandError(
        "playback_did_not_advance",
        "The next episode did not start after the next-episode control.",
        {"previous_detail_id": previous_id, "landed_detail_id": play_id(page_url(page)),
         "baseline": baseline, "latest": latest},
    )


def advance_episode(
    page: Page,
    controls: Any,
    *,
    pause: bool,
    previous_id: str | None,
    season_url: str | None = None,
    detail_url: str | None = None,
    target_url: str | None = None,
    started_label: str | None = None,
    current_entry_url: str | None = None,
) -> dict[str, Any]:
    """切到下一集并（按需）暂停在起点，返回落地集身份。

    两条路径，由「当前播放页的集 id 是否已经换过」区分：

    1. **站点自己切了集**（autoplay 无缝连播 / 片尾覆层自动播放）：新一集已经在播，
       只等它读得到并推进，然后暂停在起点。``mechanism="seamless_autoplay"``。
    2. **未切**：唤出控件栏 → 找「下一集」→ 原生点击 → 等换内容。``mechanism="control_next"``。
       页面上没有任何「下一集」候选时报 ``no_next_episode``（不等于剧集完结；
       Disney+ 单部电影、季末最后一集都走这里）。

    3. **落地坐标（T/E）**：Disney+ 的季/集号只在播放器标题栏（``title-bug``）里，且随控件
       一起淡出（2026-11-22 实机，``shots/disney-vod.json``）。所以落地后调
       ``disneyplus_vod.read_vod(page, reveal=controls.reveal)``：零动作读不到就做一次真实
       指针位移再读，命中时写进 ``anchor.season/episode`` 与 ``media``
       （`next_episode_ready` 的 ``episode``/``media`` 由此带上 T/E）；读不到就不填，不猜。
       **可能是半坐标**：站点实测存在省略季号前缀的标题栏（``13: E11 El final feliz de
       Madison``，那行的裸数字 13 就是季号），此时只填集号；季号的 ``1`` 兜底只作录制
       文件命名标签，由 worker 在事件载荷里加。

    ``season_url`` / ``detail_url`` / ``target_url`` / ``started_label`` /
    ``current_entry_url`` 是 Prime 那套季页清单与入口锚点的入参，Disney+ 用不到
    （集身份就在播放页 URL 的 uuid 里）；保留形参只为统一 provider 钩子的签名，
    worker 总是传满全部关键字参数：缺一个就是 ``TypeError``，片尾切集永远起不来）。
    """
    current = play_id(page_url(page))
    if current is None:
        raise CommandError(
            "disneyplus_page_not_selected",
            "The page is no longer a Disney+ playback page.",
            {"url": page_url(page)},
        )
    clicked: dict[str, Any] | None = None
    landing: dict[str, Any] = {"detail_id": current, "evidence": None}
    if previous_id and previous_id != current:
        # 站点自己切了集：新一集已经是当前内容，不必再等一次身份变化，
        # 但要等它读得到并在推进（Disney+ 换源期间播放器要重新装载 MSE）。
        mechanism = "seamless_autoplay"
        controls.wait_advance(page)
        landing = {"detail_id": play_id(page_url(page)) or current,
                   "evidence": "content_id"}
    else:
        baseline = media_signature(page)
        located = locate_next_control(page, controls)
        button = located["button"]
        if button is None:
            # 电影 / 季末最后一集：页面确实不提供「下一集」。把集 id、页面标题与
            # 候选（含细分与命中链）带出去，人工一眼能复核停在哪一集。
            raise CommandError(
                "no_next_episode",
                "Disney+ exposes no next-episode control on this page.",
                {"detail_id": current, "title": located["scan"].get("title"),
                 "url": page_url(page), "attempts": located["attempts"],
                 "candidates": located["ranked"]},
            )
        clicked = click_next_control(page, button)
        mechanism = "control_next"
        landing = wait_for_new_episode(page, controls, previous_id=current,
                                       baseline=baseline)
    position = controls.pause(page) if pause else None
    # 落地坐标与媒体元数据：Disney+ 的季/集号只在播放器标题栏（title-bug）里，且那块
    # 随控件一起淡出（2026-11-22 实机，``shots/disney-vod.json``）。这里给一次动作预算：
    # 零动作读不到时唤出控件再读（一次真实位移，不点击不按键）。延迟导入：
    # disneyplus_vod 反向依赖本模块的 play_id/page_url，顶层互相 import 会成环。
    import disneyplus_vod

    vod = disneyplus_vod.read_vod(page, reveal=lambda: controls.reveal(page))
    anchor: dict[str, Any] = {"detail_id": landing["detail_id"], "entry_url": page_url(page)}
    media: dict[str, Any] = {"display_title": page_title(page),
                             "source": "disneyplus_play_page"}
    if vod.readable:
        # 两轴分开填：标题栏实测可能是「只有集号」的半坐标（``13: E11 …``，站点省略了
        # 季号的 ``T`` 前缀），那个集号照样能用；季号读不到就不填（不猜），事件载荷里
        # 由 worker 兜底 1 作命名标签（见 ``playback_worker._episode_payload``）。
        if vod.season is not None:
            anchor["season"] = vod.season
        if vod.episode is not None:
            anchor["episode"] = vod.episode
        media.update(content_id=landing["detail_id"], series_title=vod.series_title,
                     season=vod.season, episode=vod.episode,
                     episode_title=vod.episode_title,
                     source=f"disneyplus_{vod.source}")
    # 落地坐标的读数证据（审计用）：命中与否、唤出次数、被可见性否决的候选原文。
    # 之前只写进 media，读不到时日志里完全看不出是「标题栏没挂载」还是「解析不出
    # 季集」（D:/look 19 条 next_episode_ready 全是 null，就是这么造出来的）。
    # 这条审计是常开写盘的，所以只带与坐标相关的字段，不抄整份普查（键名清单等）。
    evidence = vod.evidence if isinstance(vod.evidence, dict) else {}
    player_api = evidence.get("player_api") if isinstance(evidence.get("player_api"), dict) else {}
    dom_title = (evidence.get("dom_video_title")
                 if isinstance(evidence.get("dom_video_title"), dict) else {})
    vod_evidence = {key: value for key, value in {
        "title_bug": evidence.get("title_bug"),
        "player_api_found": player_api.get("found"),
        "dom_video_title_hits": dom_title.get("hit_count"),
        "read_error": evidence.get("read_error"),
    }.items() if value is not None}
    return {
        "anchor": anchor,
        "position_seconds": position,
        "media": media,
        "mechanism": mechanism,
        "landing": landing,
        "vod": vod.to_payload(),
        "vod_evidence": vod_evidence,
        **({"clicked": clicked} if clicked else {}),
    }
