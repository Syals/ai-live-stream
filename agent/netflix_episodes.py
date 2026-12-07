"""Netflix 连续单集：当前集身份、「下一集」控件与切集动作（站点页面知识全在这里）。

实测依据（``tools/probe_netflix_next.py``，Edge web 窗口，正片 4077.5 / 4011.25 秒，
2026-11）：

- **身份就在 URL 里**：``/watch/81023598`` → 切集后 ``/watch/81692377``。播放器内部的
  ``getMovieId()`` 给出同一个 id，但那是站点内部接口，所以判据只走 URL（原生事实）。
- **播放中常驻** ``[data-uia="control-next"]``（44x44，文案「下一集」，实测 t=1.7 秒就在）。
  原生鼠标点它即切到下一集并自动开始播放（实测落地 ``/watch/81692377``、约 5 秒后正片推进）。
- 片尾另有覆盖层按钮 ``[data-uia^="next-episode-seamless-button"]``（带 ``-draining`` 后缀时
  是自动连播倒计时）。两者任一存在都表示「页面提供了下一集」。
- **站点会自己切集**：autoplay 开着时实测在片尾前约 25 秒就自动切走，切换期间
  ``read_player`` 读不到正片 1-3 秒。所以「位置到达时长」不能当唯一的片尾判据
  （``playback_worker.monitor_tick`` 另按内容身份变化识别，见 ``Provider.content_identity``）。
- **控件栏会被整条收回**：指针静止几秒后 ``control-next`` 从 DOM 消失，裸读会误报
  「没有下一集」。读之前必须真实移动指针（``EpisodeControls.reveal``，worker 用
  ``providers.hover_visible_player``）。
- 剧集面板（``control-episodes``）里**没有** ``a[href*="/watch/"]``（实测 0 条），所以
  「下一集是哪一集」只能由站点自己的控件给出，不能像 Prime 那样读集清单推导。
- **季末没有控件（已实测）**：某剧第 2 季共 7 集（剧集页 ``[data-uia="episode-selector"]``
  列出 1..7）。从第 2 集连续点 ``control-next`` 一路点到第 7 集：第 2-6 集都有控件且点得过去，
  **第 7 集（「支離破碎」）三次带真实指针位移重试后仍然没有** → 「唤出控件后仍无按钮」
  这个 ``no_next_episode`` 判据成立。季末播完后站点会进 postplay 并自动播一个约 65 秒的
  推荐预览（``feature_video`` 的「非静音兜底」会把它当正片），所以人工事件可能比片尾晚一分钟左右。
- **片尾 postplay 屏是第三种形态，前两种选择器在那里都不在（实测 2026-11-12）**：
  正片播到 ``t == duration``（``ended=true``，账户没开自动连播、站点也没自己切）时，
  监控快照的控件普查里只剩 ``SeamlessControls--background-artwork``、
  ``button.touchable PlayerControls--control-element``（文案「返回瀏覽」）与左上角返回箭头，
  **整条播放器控制栏（含 ``control-next``）已从 DOM 里消失**。只按 ``data-uia`` 查就会
  报 ``no_next_episode`` 而实际上站点把「下一集」挂在那块 postplay 卡片上。
  所以定位分三层：``control-next`` → ``next-episode-seamless-button`` → **postplay 语义候选**
  （``data-uia`` 含 ``next-episode`` 或文案命中「播放下一集/下一集/Next Episode/…」，
  排除「返回/瀏覽/預告/分享/推薦」）。第三层仍属原生鼠标点击；点不到时把整页候选
  （``candidates``）带进 ``no_next_episode.details``，下一次失败本身就能当普查报告用。
"""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

from playback_errors import CommandError
from playback_recovery import safe_url
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

NEXT_CONTROL = '[data-uia="control-next"]'
SEAMLESS_CONTROL = '[data-uia^="next-episode-seamless-button"]'
# 控件被收回时重试几次；每次都会先做一次真实指针位移
NEXT_CONTROL_ATTEMPTS = 3
# postplay 语义候选：强命中文案（小写比较）。不靠单一语言：账户语言可能变。
NEXT_LABELS = (
    "下一集", "下一部", "播放下一", "下一集：",
    "next episode", "play next", "next:", "next up",
    "ver el siguiente", "siguiente episodio", "reproducir siguiente",
    "episode suivant", "prochaine episode", "prochaine épisode",
    "nachste folge", "nächste folge", "prossimo episodio",
)
# 反向词：postplay 屏上这些元素与它相邻，误点会离开播放页或吊起预告
REJECT_LABELS = (
    "返回", "瀏覽", "浏览", "back", "browse", "trailer", "预告", "預告",
    "share", "分享", "more info", "更多信息", "episode list", "我的片单", "评分",
)
# 语义候选的最低分：必须有一条强命中（要么 data-uia 带 next-episode，要么文案命中
# NEXT_LABELS），单词 “next” 自己不够——站点导航里也有 next。
POSTPLAY_MIN_SCORE = 40
# 切集落地预算：实测点按钮后约 2 秒 URL 才变、约 5 秒正片才推进；同一会话不重建播放器
NEXT_EPISODE_TIMEOUT_SECONDS = 60.0
# 落地后等新一集推进的采样间隔（内部还要走 provider 读数，1 秒足够）
LANDING_POLL_SECONDS = 1_000
# 落地后读 VOD 集号的重试预算（Downloads/netflix，Rehén E3 / 81733907，2026-11-30）：
# seamless 切集后立刻 read_vod 时 player_api/标题都还没有集号 → next_episode_ready
# 缺 episode → 宿主录成 T1_E0；约 5 秒后的 monitor_started 已能读到 E3。只重试到
# 读到集号（季号可缺，worker 命名兜底 1）；超时仍发事件，不把「读慢」升级成失败。
VOD_LANDING_TIMEOUT_SECONDS = 5.0
VOD_LANDING_POLL_MS = 500

CONTROLS_JS = r"""() => {
  const box = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    if (!(r.width > 0 && r.height > 0)) return null;
    return {
      uia: el.getAttribute('data-uia'),
      text: (el.innerText || el.getAttribute('aria-label') || '')
        .replace(/\s+/g, ' ').trim().slice(0, 40),
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
    };
  };
  return {
    control_next: box(document.querySelector('[data-uia="control-next"]')),
    seamless: box(document.querySelector('[data-uia^="next-episode-seamless-button"]')),
  };
}"""

# 播放器标题（含集号，如「降世神通：最後的氣宗第 7 集：支離破碎」）：只用于人工事件的上下文，
# 不做任何判据（文案随语言变）。季末实测那一集确实没有「下一集」控件，标题能让人看出
# 「停在哪一集」，不必回放录像才知道。
TITLE_JS = r"""() => {
  const el = document.querySelector('[data-uia="video-title"]');
  return el ? (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 80) : null;
}"""

# 片尾 postplay 屏的候选普查（只读）。只收「能点、可见、在视口内」的元素，并把
# data-uia / aria-label / 文案 / class / 矩形 一并带出：没有它们，失败现场就只能靠猜。
CENSUS_JS = r"""() => {
  const label = (el) => (el.innerText || el.getAttribute('aria-label')
    || el.getAttribute('title') || '').replace(/\s+/g, ' ').trim().slice(0, 60);
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)};
  };
  const viewport = {w: window.innerWidth, h: window.innerHeight};
  const items = [];
  const seen = new Set();
  for (const el of document.querySelectorAll(
         'button,a,[role=button],[data-uia],[class*="next" i],[id*="next" i]')) {
    const b = box(el);
    if (!(b.w > 0 && b.h > 0)) continue;
    if (b.x + b.w < 0 || b.y + b.h < 0 || b.x > viewport.w || b.y > viewport.h) continue;
    const item = {
      tag: el.tagName.toLowerCase(),
      uia: el.getAttribute('data-uia'),
      aria: el.getAttribute('aria-label'),
      text: label(el),
      cls: String(el.className || '').replace(/\s+/g, ' ').slice(0, 80),
      href: el.getAttribute('href'),
      ...b,
    };
    const sig = `${item.tag}|${item.uia}|${item.text}|${item.x},${item.y},${item.w},${item.h}`;
    if (seen.has(sig)) continue;
    seen.add(sig);
    items.push(item);
  }
  return {url: location.href, viewport, items: items.slice(0, 120)};
}"""


def watch_id(url: str | None) -> str | None:
    """取 ``/watch/<id>`` 的 id 段；形状不符返回 None（不猜）。"""
    if not isinstance(url, str) or not url:
        return None
    try:
        segments = [part for part in urlsplit(url).path.split("/") if part]
    except ValueError:
        return None
    if len(segments) >= 2 and segments[-2] == "watch":
        return segments[-1]
    return None


def resolve_selection(url: str | None, title: str | None) -> dict | None:
    """识别「当前在看什么」：``/watch/<id>`` 就是内容身份（Netflix 没有独立详情页）。

    与 Prime 不同，这里不需要关播放器再读详情页：播放页本身就是身份的权威来源。
    ``/browse``、``/login``、搜索结果页一律返回 None（调用方必须拒绝启动，不猜）。
    """
    content_id = watch_id(url)
    if content_id is None:
        return None
    return {
        "season": None,
        "episode": None,
        "detail_id": content_id,
        "entry_url": None,
        "show_title": title,
        "detail_url": url,
        "source": "watch_url",
    }


def page_url(page: Page) -> str | None:
    """读当前页地址；页面正在导航时返回 None（Playwright 会抛错）。"""
    try:
        return safe_url(page.url)
    except PlaywrightError:
        return None


def read_controls(page: Page) -> dict[str, Any]:
    """读「下一集」两个控件的位置（只读；调用方负责先唤出控件栏）。"""
    try:
        return page.evaluate(CONTROLS_JS)
    except PlaywrightError:
        return {"control_next": None, "seamless": None}


def episode_title(page: Page) -> str | None:
    """读播放器标题（含集号）；读不到返回 None。只用于人工事件上下文。"""
    try:
        return page.evaluate(TITLE_JS)
    except PlaywrightError:
        return None


def read_census(page: Page) -> dict[str, Any]:
    """只读普查主文档里能点且可见的元素（片尾定位与失败取证共用）。"""
    try:
        census = page.evaluate(CENSUS_JS)
    except PlaywrightError:
        return {"items": [], "viewport": None, "url": None, "error": "evaluate_failed"}
    return census if isinstance(census, dict) else {"items": [], "viewport": None, "url": None}


def _candidate_label(candidate: dict[str, Any]) -> str:
    """候选的全部可读文本（小写）：data-uia / aria / 文案 / class 一起看。"""
    parts = (candidate.get("uia"), candidate.get("aria"), candidate.get("text"), candidate.get("cls"))
    return " ".join(str(part) for part in parts if part).lower()


def candidate_score(candidate: dict[str, Any], viewport: dict[str, Any] | None) -> int:
    """给 postplay 候选打分：0 = 不是「下一集」，分数越高越可能。

    要求**至少一条强命中**（``data-uia`` 带 ``next-episode``，或文案命中 ``NEXT_LABELS``）：
    只按 ``next`` 这个词会点到站点导航；只看位置会点到与它同屏的知识/推荐卡。
    反向词（返回/瀏覽/預告/分享）直接判 0——实测那片屏上它们就挂在「下一集」旁边。
    """
    label = _candidate_label(candidate)
    if not label:
        return 0
    if any(bad in label for bad in REJECT_LABELS):
        return 0
    score = 0
    if "next-episode" in (candidate.get("uia") or "").lower():
        score += 40
    if any(phrase in label for phrase in NEXT_LABELS):
        score += 45
    if score == 0:
        return 0
    if candidate.get("tag") == "button" or candidate.get("role") == "button":
        score += 5
    if viewport and (candidate.get("y") or 0) >= (viewport.get("h") or 0) * 0.5:
        score += 8
    if candidate.get("href"):
        # postplay 的「下一集」是个按钮；带 href 的更像“推荐到别的剧/别的集”的链接
        score -= 10
    return max(score, 0)


def ranked_candidates(census: dict[str, Any]) -> list[dict[str, Any]]:
    """按分数降序返回带 ``score`` 的 postplay 候选（只保留达标的）。"""
    viewport = census.get("viewport")
    ranked: list[dict[str, Any]] = []
    for candidate in census.get("items") or []:
        score = candidate_score(candidate, viewport)
        if score < POSTPLAY_MIN_SCORE:
            continue
        ranked.append({**candidate, "score": score})
    ranked.sort(key=lambda item: item["score"], reverse=True)
    return ranked


def locate_next_control(page: Page, controls: Any) -> dict[str, Any]:
    """唤出控件后定位「下一集」，三层依次降级 —— 返回定位证据，不只返回按钮。

    1. ``control-next``（播放中常驻，实测点即切集）；
    2. ``next-episode-seamless-button``（片尾倒计时覆盖层）；
    3. **postplay 语义候选**（片尾停住后控制栏整条不在时唯一可行的路径）。

    每次重试都做一次真实指针位移：Netflix 在指针静止几秒后把控件栏从 DOM 收回。
    ``candidates`` 与 ``census`` 是为失败取证准备的：下一轮报 ``no_next_episode`` 时
    它同时就是一份页面普查报告。
    """
    census: dict[str, Any] = {"items": [], "viewport": None, "url": None}
    for attempt in range(NEXT_CONTROL_ATTEMPTS):
        controls.reveal(page)
        found = read_controls(page)
        for which in ("control_next", "seamless"):
            if found.get(which):
                return {"button": {"which": which, **found[which]},
                        "mechanism": which, "attempts": attempt + 1,
                        "candidates": [], "census": census}
        census = read_census(page)
        ranked = ranked_candidates(census)
        if ranked:
            return {"button": {**ranked[0], "which": "postplay"},
                    "mechanism": "postplay_button", "attempts": attempt + 1,
                    "candidates": ranked[:5], "census": census}
        if attempt + 1 < NEXT_CONTROL_ATTEMPTS:
            page.wait_for_timeout(800)
    return {"button": None, "mechanism": None, "attempts": NEXT_CONTROL_ATTEMPTS,
            "candidates": [], "census": census}


def find_next_control(page: Page, controls: Any) -> dict[str, Any] | None:
    """定位「下一集」并只返回按钮（兼容旧调用方/探针）；细节走 ``locate_next_control``。"""
    return locate_next_control(page, controls)["button"]


def click_next_control(page: Page, button: dict[str, Any]) -> dict[str, Any]:
    """原生鼠标点「下一集」按钮（不用 ``playNextEpisode`` 之类的站点内部接口）。"""
    x = button["x"] + button["w"] / 2
    y = button["y"] + button["h"] / 2
    page.mouse.move(x, y)
    page.wait_for_timeout(200)
    page.mouse.click(x, y)
    return {"which": button.get("which") or button.get("uia") or "postplay",
            "score": button.get("score"),
            "clicked_at": {"x": round(x), "y": round(y)}}


def wait_for_new_episode(page: Page, controls: Any, *, previous_id: str) -> str:
    """等 URL 上的集 ID 换成另一集，并确认新一集真的在推进；返回新集 ID。"""
    deadline = time.monotonic() + NEXT_EPISODE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        page.wait_for_timeout(LANDING_POLL_SECONDS)
        landed = watch_id(page_url(page))
        if landed is None or landed == previous_id:
            continue
        controls.wait_advance(page)
        return watch_id(page_url(page)) or landed
    raise CommandError(
        "playback_did_not_advance",
        "The next episode did not start after the next-episode control.",
        {"previous_detail_id": previous_id, "landed_detail_id": watch_id(page_url(page))},
    )


def _vod_reading_summary(vod: Any) -> dict[str, Any]:
    """单次落地 VOD 读数的有界摘要（进审计，不带整份 evidence 树）。"""
    return {
        "readable": bool(getattr(vod, "readable", False)),
        "source": getattr(vod, "source", None),
        "season": getattr(vod, "season", None),
        "episode": getattr(vod, "episode", None),
        "series_title": getattr(vod, "series_title", None),
    }


def _read_vod_for_landing(page: Page, read_vod: Any) -> tuple[Any, dict[str, Any]]:
    """落地后读 VOD：缺集号就短重试，预算用尽仍返回最后一次读数。

    退出条件是 ``episode is not None``（不是双轴齐全）：季号可缺（worker 命名兜底
    1），集号缺了宿主会写成 E0。首读已有集号则零等待。
    """
    deadline = time.monotonic() + VOD_LANDING_TIMEOUT_SECONDS
    readings: list[dict[str, Any]] = []
    vod = read_vod(page)
    readings.append(_vod_reading_summary(vod))
    while vod.episode is None and time.monotonic() < deadline:
        page.wait_for_timeout(VOD_LANDING_POLL_MS)
        vod = read_vod(page)
        readings.append(_vod_reading_summary(vod))
    return vod, {
        "attempts": len(readings),
        "episode_ready": vod.episode is not None,
        # 只留首尾，避免预算拉满时把每拍都写进常开审计
        "first": readings[0],
        "last": readings[-1],
    }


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

    两条路径，由「当前 URL 的集 ID 是否已换过」区分：

    1. **站点自己切了集**（autoplay 无缝连播，实测片尾前约 25 秒）：新一集已经在播，
       只等它读得到并推进，然后暂停在起点。``mechanism="seamless_autoplay"``。
    2. **未切**：先停住残留播放态，再定位并原生点「下一集」。机制随命中层次变化：
       ``control_next`` / ``seamless`` / **``postplay_button``**（片尾停住、控制栏已收回时
       唯一可行的路径）。三层都命中不到时报 ``no_next_episode``（不等于剧集完结），
       ``details`` 带 ``candidates``（带分数）与 ``census``（整页可见候选），下一次失败
       本身就能当普查报告用。

    ``season_url`` / ``detail_url`` / ``target_url`` / ``started_label`` 是 Prime 那套
    季页清单与入口文案的入参，Netflix 用不到（保留形参只为统一 provider 钩子的签名，
    worker 总是传满全部关键字参数：缺一个就是 ``TypeError``，片尾切集永远起不来）。
    """
    current = watch_id(page_url(page))
    if current is None:
        raise CommandError(
            "netflix_page_not_selected",
            "The page is no longer a Netflix watch page.",
            {"url": page_url(page)},
        )
    clicked: dict[str, Any] | None = None
    if previous_id and previous_id != current:
        # 站点自己切了集：新一集已经是当前内容，不必再等一次身份变化，
        # 但要等它读得到并在推进（切换期间 read_player 读不到正片 1-3 秒，实测）。
        mechanism = "seamless_autoplay"
        controls.wait_advance(page)
        landed_id = watch_id(page_url(page)) or current
    else:
        if controls.playing(page) is not None:
            # best_effort：片尾站点会重挂 MSE 源，那一刻读不到正片不等于没停下来
            # （aws 同因实测 2026-11-18 18:48:57：paused=true 仍被判 pause_not_confirmed）。
            controls.pause(page, best_effort=True)
        located = locate_next_control(page, controls)
        button = located["button"]
        if button is None:
            # 季末实测（第 2 季共 7 集）：最后一集真的没有控件；把标题带出去让人工
            # 一眼看出停在哪一集，而不是只看到一串数字。candidates/census 是片尾
            # postplay 屏的只读普查，下一次失败不必再另跑探针。
            raise CommandError(
                "no_next_episode",
                "Netflix exposes no next-episode control on this episode.",
                {"detail_id": current, "selector": NEXT_CONTROL,
                 "title": episode_title(page), "attempts": located["attempts"],
                 "candidates": located["candidates"],
                 "census": located["census"]},
            )
        clicked = click_next_control(page, button)
        mechanism = located["mechanism"] or "control_next"
        landed_id = wait_for_new_episode(page, controls, previous_id=current)
    position = controls.pause(page) if pause else None
    # 落地坐标与媒体元数据：优先元数据树（实机确认 2026-11-15，getVideoMetadata
    # 季×集树按 currentEpisode 匹配，含剧名/季/集/集标题/该集时长）；读不到时回退
    # video-title 文本（无季号）。延迟导入：netflix_vod 反向依赖本模块的
    # watch_id/page_url，顶层互相 import 会成环。
    # 集号是宿主录制文件名的硬依赖（缺了写 E0），换集瞬间 API 偶发未就绪 →
    # 短重试后再放弃（证据见 VOD_LANDING_TIMEOUT_SECONDS）。
    import netflix_vod

    vod, vod_evidence = _read_vod_for_landing(page, netflix_vod.read_vod)
    anchor: dict[str, Any] = {"detail_id": landed_id, "entry_url": page_url(page)}
    # 两轴分开填（与 disneyplus 同规矩）：标题文本常只有集号没有季号，集号照样
    # 进 anchor，否则 next_episode_ready.episode 会丢键、宿主录成 E0。
    if vod.season is not None:
        anchor["season"] = vod.season
    if vod.episode is not None:
        anchor["episode"] = vod.episode
    media: dict[str, Any]
    if vod.readable and (vod.series_title or vod.episode is not None or vod.season is not None):
        media = {"content_id": landed_id,
                 "series_title": vod.series_title,
                 "season": vod.season,
                 "episode": vod.episode,
                 "episode_title": vod.episode_title,
                 "display_title": episode_title(page) or vod.series_title,
                 "duration_seconds": vod.duration_seconds,
                 "source": f"netflix_{vod.source}"}
    else:
        media = {"display_title": episode_title(page),
                 "source": "netflix_player_title"}
    return {
        "anchor": anchor,
        "position_seconds": position,
        "media": media,
        "mechanism": mechanism,
        "clicked": clicked,
        "vod": vod.to_payload(),
        "vod_evidence": vod_evidence,
    }
