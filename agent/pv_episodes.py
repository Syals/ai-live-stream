"""Prime Video 剧集页：只读清单读取、集身份识别、下一集推导与切集动作。

单集连续监控（首次选集识别与下一集推导）的页面知识来源；清单与季选择器全部是只读
``page.evaluate``，不注入监听、不改 DOM。实测依据（Reacher，2026-11）：

- 人工在季页点集后 URL 不变，但顶部主按钮跟随「最近观看」变为
  ``Reanudar T1 E6`` —— 首次选集身份由此读取（E4 已有进度时点 E6，
  主按钮仍正确指 E6）；
- 剧集列表 ``a[data-testid=episodes-playbutton]`` 的 ``aria-label`` **不是稳定身份**：
  只有部分集带 ``T1 E5``（``Reanudar``/``Reproducir T1 E5``），正在播的那一集与多数
  集只写 ``Se incluye con Prime, Ver de nuevo``（实测 2026-11-14，一条 24 集清单里
  只有 3 条带集号）。每张卡都有的集号在 ``li[data-testid=episode-list-item] h3``
  的标题里（``25. Capítulo 25: …``），所以清单同时带 label 与 title，
  ``parse_inventory`` 优先用 label（含季号）、缺失时用 title + 当前季号。
  ``a.href`` 是该集 ``/detail/<id>`` 入口（每集按钮成对出现，需去重；
  ``getAttribute('href')`` 在部分状态下是 null，必须读属性 ``a.href``）；
- 季选择器 ``[data-testid=dp-season-selector]`` 折叠状态即可读全部季链接；
- 长季的集清单按 24 集分段渲染：``label[for=av-droplist-pagination-droplist]`` 打开
  ``a[aria-label="Episodios 25-48"]`` 这类区间项，未选中的段里的集卡片**不在 DOM**。
  实测（2026-11-13，70 集一季）：页面固定停在 ``1-24``，正片播到 T5 E46 时 E47 永远读不到，
  旧逻辑因此把「本季还有下一集」误判成季末、去翻下一季，最终报 ``no_next_episode``。
- 主按钮/入口的 ``t`` 查询参数与暂停位置对不上（实测 t=0 vs 暂停 4.43s），
  不得用它对账。

``advance_episode`` 是片尾切集的**页面动作部分**（暂停、``Escape`` 关播放器、回季页、
从集入口起播），由 ``prepare_next_target``（回季页推导并**冻结**下一集目标与元数据）与
``launch_next_target``（只按冻结目标从集入口起播）组合而成；播放控制通过
``providers.EpisodeControls`` 从 worker 借入，状态机与事件仍由 worker 负责。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from playback_errors import CommandError, OperationCancelled
from playback_recovery import safe_url
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

EPISODE_INVENTORY_JS = r"""() => {
  const hero = document.querySelector('[data-testid="dp-atf-play-button"]')
    || document.querySelector('[data-testid="dp-atf-play-button-spinner"]');
  const heroLabel = hero
    ? ((hero.getAttribute('aria-label') || hero.innerText || '').replace(/\s+/g, ' ').trim())
    : null;
  const entries = [];
  const seen = new Set();
  // 集号有两个来源：播放 anchor 的 aria-label（带状态，只有部分集有「T3 E25」）
  // 与卡片 h3 标题（`25. Capítulo 25: ...`，每张卡都有）。实测 2026-11-14：
  // 正在播的那一集卡片 aria-label 是「Ver de nuevo」（无集号），只读 aria 会把
  // 下一集的入口整个丢掉。两个来源都带出，由 parse_inventory 决定用哪个。
  const pushEntry = (a, title) => {
    const label = (a.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    const href = a.href || '';
    if (!href.includes('/detail/')) return;
    const key = label + '|' + href.split('?')[0];
    if (seen.has(key)) return;
    seen.add(key);
    entries.push({label: label.slice(0, 80),
                  title: (title || '').replace(/\s+/g, ' ').trim().slice(0, 140), href});
  };
  for (const li of document.querySelectorAll('li[data-testid="episode-list-item"]')) {
    const a = li.querySelector('a[data-testid="episodes-playbutton"]');
    if (!a) continue;
    const h3 = li.querySelector('h3');
    pushEntry(a, h3 ? (h3.textContent || '') : '');
  }
  for (const a of document.querySelectorAll('a[data-testid="episodes-playbutton"]')) {
    if (!a.closest('li[data-testid="episode-list-item"]')) pushEntry(a, '');
  }
  const seasons = [];
  const selector = document.querySelector('[data-testid="dp-season-selector"]');
  if (selector) {
    for (const a of selector.querySelectorAll('a')) {
      const text = (a.innerText || '').replace(/\s+/g, ' ').trim();
      const href = a.href || '';
      if (text && href) seasons.push({label: text.slice(0, 40), href});
    }
  }
  // 长季的区间下拉：段项是 <a aria-label="Episodios 25-48">，触发点是同 id 的 <label>
  const ranges = [];
  for (const a of document.querySelectorAll('a[aria-label]')) {
    const label = (a.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim();
    if (/^(?:Episodios?|Episodes?)\s+\d+\s*[-\u2013]\s*\d+$/i.test(label)) ranges.push(label);
  }
  const rangeInput = [...document.querySelectorAll('input[aria-haspopup="listbox"]')]
    .find((el) => /\d+\s*[-\u2013]\s*\d+/.test(el.getAttribute('aria-label') || '')) || null;
  // 当前季只能从季下拉的 aria-label 读（可见 label 的文案是「下一季」，实测跳过）
  const seasonInput = [...document.querySelectorAll('input')]
    .find((el) => /temporada|season/i.test(el.getAttribute('aria-label') || '')) || null;
  // 集卡片与入口锚点的**原始条数**：entries 为空时用它区分「页面上没有集清单」
  // （电影/单片）与「清单在、入口 href 还没注水」（实测 8s 空、15s 齐）。
  const cards = document.querySelectorAll('li[data-testid="episode-list-item"]').length;
  const anchors = document.querySelectorAll('a[data-testid="episodes-playbutton"]').length;
  return {heroLabel, entries, seasons, ranges, cards, anchors,
          documentTimeOrigin: performance.timeOrigin,
          documentRoute: location.origin + location.pathname,
          rangeInputId: rangeInput ? (rangeInput.id || null) : null,
          rangeInputLabel: rangeInput
            ? (rangeInput.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim()
            : null,
          seasonInputLabel: seasonInput
            ? (seasonInput.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim()
            : null};
}"""

# 集身份：西语区实测为「T1 E6」；兼容「Temporada 1, Episodio 6」与英文形态。
# 集数必须容三位：长季实测有 120 集（2026-11-25 Downloads/11-25-aws-3，T10 E100），
# 旧的 `\d{1,2}` 让 `E100` 在 `\b` 上匹配失败 → 主按钮认不出 → selection_identity_unknown，
# 监控在 E99 之后再也无法 start。
_EPISODE_RE = re.compile(
    r"\bT\s?(\d{1,2})\s?[\u00b7\-]?\s?E\s?(\d{1,3})\b"
    r"|Temporada\s+(\d{1,2}).*?Episodio\s+(\d{1,3})"
    r"|Season\s+(\d{1,2}).*?Episode\s+(\d{1,3})",
    re.IGNORECASE,
)
_SEASON_RE = re.compile(
    r"Temporada\s+(\d{1,2})|(\d{1,2})[.\u00ba\u00aa]{0,2}\w*\s+Temporada|Season\s+(\d{1,2})",
    re.IGNORECASE,
)


# 单集形态（实测 El Joven Sherlock）：aria-label 只有「episodio N / episode N」，
# 不带 Reacher 实测的「T1 E5」格式。季选择器缺席或只有一个季时按 T1 处理，
# 多季时歧义跳过（不猜）。
_EPISODE_ONLY_RE = re.compile(r"\bepisodio\s+(\d{1,3})\b|\bepisode\s+(\d{1,3})\b",
                             re.IGNORECASE)

# 卡片标题形态（实测 2026-11-14）：`25. Capítulo 25: Érase una traición` /
# `29. Érase un regalo de boda`；也有 `Capítulo 25: ...`、`Episode 5: ...`。
# 集号是**本季内**编号，需要当前季号来组成 (季, 集) 键。
_TITLE_EPISODE_RE = re.compile(
    r"^\s*(?:Episodio|Cap[i\u00ed]tulo|Episode|Chapter)\s+(\d{1,3})\b"
    r"|^\s*(\d{1,3})\.\s",
    re.IGNORECASE,
)

# 清单锚点的 href 是渐进注入的（实测 8s 仍空、15s 才齐）；读不到就轮询，
# 上限对齐实测的 15s 再留一倍余量。
EPISODE_INVENTORY_POLLS = 30
EPISODE_INVENTORY_POLL_MS = 1_000

# 片尾切集只等「真的读到集入口」：主按钮随首屏 HTML 就绪，集卡片 href 才是渐进注入的
# （实测 8-15s），所以取 20s（命中即退出）。不能再大：宿主 stop 时切集会在
# stop_monitor 内补做，而那条 HTTP 预算只有 75s（playback_http_service 的 monitor/stop）。
ADVANCE_INVENTORY_POLLS = 20

# 监控拍内的「换内容确认」是只读快查，不能把一拍拖成几十秒：5s 封顶。
CONFIRM_INVENTORY_POLLS = 5

# 切段没生效而重载季页时，注水只给 8s：重载+重试整块只加在原本注定失败的路径上，
# 而该路径可能跑在 stop_monitor 的补做里（宿主 StopMonitor 读超时 60s）。
RELOAD_INVENTORY_POLLS = 8

# 长季的集清单按 24 集分段渲染（实测 70 集一季 → 1-24 / 25-48 / 49-70），
# 未选中的段里的集卡片根本不在 DOM；点开区间下拉是切段的唯一手段。
RANGE_LABEL_RE = re.compile(
    r"^(?:Episodios?|Episodes?)\s+(\d+)\s*[-\u2013]\s*(\d+)$", re.IGNORECASE)
RANGE_SELECTED_RE = re.compile(r"(\d+)\s*[-\u2013]\s*(\d+)\s*$")
# 切段后注水耗时实测 2.1-5.1s（两次实机）：段扫描与只读确认链用 15s。
RANGE_POLLS = 15
# 片尾切集等目标集入口放宽到 30s：实机观察到的注水时间经常超过 2.1-5.1s，而
# 2026-11-24 20:51 那次 15s 里始终没等到入口。片尾切集的宿主预算够（stop 120s /
# start 180s）；段扫描仍用 RANGE_POLLS，避免多段扫描时预算相乘。
RANGE_TARGET_POLLS = 30
RANGE_POLL_MS = 1_000
# 切段是「点两下 + 等重渲染」，必须验证选中段真的换了；实测一次成功（0.85-2.5s），
# 也实测过点了但段没换（2026-11-14 11:21 每次失败都如此）。收起浮层后重试。
RANGE_SELECT_ATTEMPTS = 3
RANGE_OPTION_SETTLE_MS = 350
RANGE_SELECTED_TIMEOUT_MS = 3_000
RANGE_SELECTED_POLL_MS = 250
RANGE_CLICK_TIMEOUT_MS = 5_000


_SEASON_SUFFIX_RE = re.compile(
    r"\s*[-\u2013|]\s*(?:Temporada|Season)\s+\d+\s*$", re.IGNORECASE)

# 片尾详情页的终态主按钮（无集号）：只用于确认「本集已结束」，不参与下一集身份。
_REPLAY_HERO_RE = re.compile(
    r"(?:^|[,\s])(?:ver de nuevo|volver a ver|watch again|regarder \u00e0 nouveau|"
    r"guarda di nuovo|noch einmal ansehen)\s*[.!]?\s*$", re.IGNORECASE)


def _is_replay_hero_label(label: str | None) -> bool:
    """主按钮是否已变成「重看」终态（Ver de nuevo / Watch again 等）。"""
    return bool(_REPLAY_HERO_RE.search(_norm(label)))


def _norm(text: str | None) -> str:
    """页面上取来的文案统一压空白（比对区间标签用）。"""
    return " ".join((text or "").split())


def _count(value: Any) -> int:
    """页面计数（卡片/锚点条数）：非整数一律 0，读不到就不当证据。"""
    return value if isinstance(value, int) and value > 0 else 0


def _single_season_key(label: str | None, season_count: int) -> tuple[int, int] | None:
    """「episodio N」无季号标签 → 单季页按 ``(1, N)``；多季歧义返回 None。"""
    match = _EPISODE_ONLY_RE.search(label or "")
    if match is None:
        return None
    if season_count > 1:
        return None
    number = next(group for group in match.groups() if group is not None)
    episode = int(number)
    return (1, episode) if episode >= 1 else None


def _title_key(title: str | None, season: int | None) -> tuple[int, int] | None:
    """卡片标题里的本季集号 → ``(季, 集)``；没有季号（多季页读不到）就不猜。"""
    if season is None:
        return None
    match = _TITLE_EPISODE_RE.match(title or "")
    if match is None:
        return None
    number = next((group for group in match.groups() if group is not None), None)
    if number is None:
        return None
    episode = int(number)
    return (season, episode) if episode >= 1 else None


def parse_episode_label(label: str | None) -> tuple[int, int] | None:
    """从按钮文案解析 ``(季, 集)``；解析不出返回 None（不猜）。"""
    if not label:
        return None
    match = _EPISODE_RE.search(label)
    if match is None:
        return None
    groups = [group for group in match.groups() if group is not None]
    season, episode = int(groups[0]), int(groups[1])
    if season < 1 or episode < 1:
        return None
    return season, episode


def parse_season_label(label: str | None) -> int | None:
    """从季选择器文案解析季号；解析不出返回 None。"""
    if not label:
        return None
    match = _SEASON_RE.search(label)
    if match is None:
        return None
    number = next(group for group in match.groups() if group is not None)
    season = int(number)
    return season if season >= 1 else None


def parse_inventory(raw: dict[str, Any] | None) -> dict[str, Any]:
    """把页面 evaluate 结果规整为 ``hero / entries / seasons / ranges``。

    ``entries`` 键是 ``(季, 集)``，值是该集入口 URL（保留 query，调用方按需
    重写 autoplay）；同集多个入口以先出现者为准。重复键（异常数据）跳过。
    ``ranges`` 是本季声明的集区间（长季才有，实测 24 集一段）：它描述的是**整季**
    的编号，所以「区间覆盖 E+1 但没读到入口」只能解释成清单不完整，不能当季末。
    """
    raw = raw or {}
    seasons: dict[int, str] = {}
    for item in raw.get("seasons") or []:
        season = parse_season_label(item.get("label"))
        href = item.get("href")
        if season is None or not isinstance(href, str) or season in seasons:
            continue
        seasons[season] = href
    hero = parse_episode_label(raw.get("heroLabel"))
    if hero is None:
        hero = _single_season_key(raw.get("heroLabel"), len(seasons))
    page_season = parse_season_label(raw.get("seasonInputLabel"))
    if page_season is None and len(seasons) <= 1:
        # 单季页可能连季选择器都没有：卡片标题的集号按 T1 解释（与 aria-label 的
        # 「episodio N」同一规矩）。多季页没有当前季号就不猜。
        page_season = 1
    entries: dict[tuple[int, int], str] = {}
    titles: dict[tuple[int, int], str] = {}
    for item in raw.get("entries") or []:
        key = parse_episode_label(item.get("label"))
        if key is None:
            key = _single_season_key(item.get("label"), len(seasons))
        if key is None:
            key = _title_key(item.get("title"), page_season)
        href = item.get("href")
        if key is None or not isinstance(href, str) or key in entries:
            continue
        entries[key] = href
        # 卡片标题是集标题的唯一页面来源（`3. Capítulo 3: …`）：只读原文，不在这里
        # 剥前缀/解析语言 —— 它随市场语言变，绝不能当身份判据。
        title = _norm(item.get("title"))
        if title:
            titles[key] = title
    range_labels: dict[tuple[int, int], str] = {}
    for label in raw.get("ranges") or []:
        match = RANGE_LABEL_RE.match(_norm(label))
        if match is None:
            continue
        span = (int(match.group(1)), int(match.group(2)))
        if span[1] < span[0] or span in range_labels:
            continue
        range_labels[span] = _norm(label)
    selected_match = RANGE_SELECTED_RE.search(_norm(raw.get("rangeInputLabel")))
    selected = (int(selected_match.group(1)), int(selected_match.group(2))) \
        if selected_match else None
    return {"hero": hero, "hero_label": _norm(raw.get("heroLabel")) or None,
            "entries": entries, "titles": titles, "seasons": seasons,
            "ranges": sorted(range_labels), "range_labels": range_labels,
            "range_selected": selected, "range_input_id": raw.get("rangeInputId"),
            "cards": _count(raw.get("cards")), "anchors": _count(raw.get("anchors")),
            "season": page_season}


def read_inventory(page: Any) -> dict[str, Any]:
    """读取当前详情页的剧集清单（只读 evaluate，失败由调用方处理）。"""
    raw = page.evaluate(EPISODE_INVENTORY_JS)
    inventory = parse_inventory(raw)
    origin = (raw or {}).get("documentTimeOrigin")
    if isinstance(origin, (int, float)):
        inventory["document_time_origin"] = origin
    route = (raw or {}).get("documentRoute")
    if isinstance(route, str):
        inventory["document_route"] = route
    return inventory


def inventory_has_entries(inventory: dict[str, Any]) -> bool:
    """这份清单是否真的读到了集入口（``entries`` 非空）。

    **主按钮不能代替它**：``hero`` 随首屏 HTML 就绪，而集卡入口的 ``href`` 是渐进注入的。
    2026-11-14 实机（Downloads/failed-log）：片尾切集在导航后 5.1 秒就判「页面没有下一集」，
    而同一页面 5 秒前刚能读到 E2 入口、同一快照的按钮列表里还列着 ``Reproducir episodio 2``
    … ``6`` —— 判据把「还没注水」当成了「没有下一集」。
    """
    return bool(inventory.get("entries"))


def wait_for_inventory_entries(
    page: Any, inventory: dict[str, Any] | None = None, *, polls: int = ADVANCE_INVENTORY_POLLS,
    poll_ms: int = EPISODE_INVENTORY_POLL_MS, check: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """轮询到清单真的读到集入口（或预算用尽）；返回 ``(清单, 注水证据)``。

    ``check`` 是每轮之前的取消检查（宿主 stop 时立刻让位，不让 stop 超时）。
    计数（``cards``/``anchors``）一起带走：证据里能分辨「页面上没有集清单」与
    「有卡片但入口还没注水」，这两个结论对上层意义完全不同。
    """
    inv = inventory if inventory is not None else read_inventory(page)
    attempts = 0
    while not inventory_has_entries(inv) and attempts < polls:
        if check is not None:
            check()
        page.wait_for_timeout(poll_ms)
        attempts += 1
        inv = read_inventory(page)
    return inv, {"polls": attempts, "waited_ms": attempts * poll_ms,
                 "hydrated": inventory_has_entries(inv),
                 "entries": len(inv.get("entries") or {}),
                 "cards": inv.get("cards") or 0, "anchors": inv.get("anchors") or 0}


def range_covering(ranges: list[tuple[int, int]], episode: int) -> tuple[int, int] | None:
    """本季哪个集区间覆盖该集号；没有区间（短季）返回 None。"""
    for low, high in ranges:
        if low <= episode <= high:
            return (low, high)
    return None


def entries_in_span(inventory: dict[str, Any], span: tuple[int, int]) -> bool:
    """当前渲染的集卡片是否全部落在 ``span`` 内（切段是否真的生效）。

    集号来自卡片自身的 ``aria-label``（``T3 E27``）或 ``h3`` 标题（``27. Capítulo 27``），
    所以这是纯页面读数，不靠截图也不靠控件文案。
    """
    entries = inventory.get("entries") or {}
    if not entries:
        return False
    return all(span[0] <= episode <= span[1] for (_season, episode) in entries)


def entries_span(inventory: dict[str, Any]) -> list[int] | None:
    """证据用：当前卡片实际覆盖的集号区间（读不到给 None）。"""
    episodes = [episode for (_season, episode) in (inventory.get("entries") or {})]
    return [min(episodes), max(episodes)] if episodes else None


def _as_span_list(span: tuple[int, int] | None) -> list[int] | None:
    """区间转成 JSON 友好的证据形状（``range_selected`` 是 tuple）。"""
    return list(span) if span else None


def _range_reading(inventory: dict[str, Any], *,
                   target: tuple[int, int] | None = None) -> dict[str, Any]:
    """只记清单摘要，不把入口 URL 写进切段审计。"""
    entries = inventory.get("entries") or {}
    reading = {"selected": _as_span_list(inventory.get("range_selected")),
               "span": entries_span(inventory), "entries": len(entries)}
    if target is not None:
        reading.update(target_present=target in entries,
                       document_time_origin=inventory.get("document_time_origin"))
    return reading


def _range_budget_ms(deadline: float | None, limit_ms: int) -> int:
    if deadline is None:
        return limit_ms
    return max(0, min(limit_ms, int((deadline - time.monotonic()) * 1000)))


def _range_guard(page: Page, route: str | None, deadline: float | None,
                 check: Callable[[], None] | None,
                 inventory: dict[str, Any] | None = None) -> str | None:
    if check is not None:
        check()
    if route is not None and (safe_url(page.url) != route
                              or (inventory or {}).get("document_route", route) != route):
        return "page_changed"
    if not _range_budget_ms(deadline, 1):
        return "range_budget_exhausted"
    return None


def _wait_range_applied(page: Page, span: tuple[int, int], *,
                        target: tuple[int, int] | None = None,
                        deadline: float | None = None,
                        check: Callable[[], None] | None = None,
                        route: str | None = None,
                        ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """等「控件选中 span **且** 卡片换成该段」：点击成功/控件变化都不等于生效。

    2026-11-18 19:46 实机（Downloads/1，70 集一季）：控件读数曾变成 [25,48]，
    而卡片 15 秒里一直是 E1-E24，最后控件又退回 [1,24]。旧判据只看控件值，
    于是判成功，后 15 秒全在旧段里找 E41，报成 ``inventory_incomplete``。

    ``target`` 存在时，目标集已出现在清单里也算生效——卡片没完全换掉但目标已在
    （DOM 新旧混杂）不应该被当成失败。同拍返回清单，避免下一步只能重新读页面。
    """
    local_deadline = time.monotonic() + RANGE_SELECTED_TIMEOUT_MS / 1000.0
    if deadline is not None:
        local_deadline = min(local_deadline, deadline)
    while True:
        reason = _range_guard(page, route, deadline, check)
        if reason:
            return {"reason": reason}, None
        inventory = read_inventory(page)
        reason = _range_guard(page, route, deadline, check, inventory)
        if reason:
            return {"reason": reason}, None
        present = target is not None and target in inventory["entries"]
        evidence = {"selected": _as_span_list(inventory.get("range_selected")),
                    "widget": inventory.get("range_selected") == span,
                    "cards": entries_in_span(inventory, span) or present,
                    "entries_span": entries_span(inventory),
                    "target_present": present,
                    "document_time_origin": inventory.get("document_time_origin")}
        # 片尾要的是这个已确认页面上的精确入口，控件回退不否决同拍读到的入口。
        if (evidence["widget"] and evidence["cards"]) or (route is not None and present):
            return evidence, inventory
        wait_ms = _range_budget_ms(local_deadline, RANGE_SELECTED_POLL_MS)
        if not wait_ms:
            return evidence, None
        page.wait_for_timeout(wait_ms)


def _dismiss_range_listbox(page: Page) -> None:
    """收起可能仍展开着的区间下拉（Escape 只作用于浮层，不影响页脚）。"""
    try:
        page.keyboard.press("Escape")
    except PlaywrightError:
        return
    page.wait_for_timeout(250)


def _range_option_visible(page: Page, option: str) -> bool:
    """区间下拉是否处于展开态：段项有非零矩形才算（收起时 rect 为 0x0）。"""
    try:
        return page.locator(option).first.is_visible()
    except PlaywrightError:
        return False


def select_episode_range(page: Page, inventory: dict[str, Any],
                         span: tuple[int, int], *,
                         attempts: int = RANGE_SELECT_ATTEMPTS,
                         target: tuple[int, int] | None = None) -> dict[str, Any]:
    """点选集区间，仅返回可公开的操作证据，不带集入口清单。"""
    result, _inventory = _select_episode_range(page, inventory, span, attempts=attempts,
                                               target=target)
    return result


def _select_episode_range(page: Page, inventory: dict[str, Any],
                          span: tuple[int, int], *,
                          attempts: int = RANGE_SELECT_ATTEMPTS,
                          target: tuple[int, int] | None = None,
                          deadline: float | None = None,
                          check: Callable[[], None] | None = None,
                          route: str | None = None,
                          ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """原生点击区间下拉并选中 ``span``（长季的集卡片只在选中段里渲染）。

    实测（2026-11-13，Edge 网页窗口）：可见触发点是
    ``label[for=<区间 input 的 id>]``（Playwright 自带滚入视口），段项是
    ``a[aria-label="Episodios 25-48"]``；两下都是真实鼠标，不注入行为脚本。

    **必须先判开/关，再验证选中段真的换了**：
    - 触发点是开/关切换。上一次被取消的切集会把浮层留在展开态，此时再点一次
      触发点只会把它关掉，后面的段项点击必然超时（实机 2026-11-14 复现：
      浮层开启、段项可见、再次点触发点后三次重试全部 TimeoutError）；
    - 点击成功不等于切段成功：11:21 那次两次点击都成功返回，``range_selected``
      却仍是 [1,24]，后 15s 全在旧段里找 E26，报成 ``inventory_incomplete``。
    所以每轮先看段项是否已可见（可见就直接点，不碰触发点），点后轮询选中段**与卡片**；
    全轮未生效时按证据分两种：控件从来没换过报 ``range_not_switched``，
    控件换了但卡片没跟着换（或随后退回）报 ``range_cards_stale``。
    """
    label = (inventory.get("range_labels") or {}).get(span)
    input_id = inventory.get("range_input_id")
    result: dict[str, Any] = {"clicked": False, "range": list(span),
                             "option_label": label, "range_input_id": input_id,
                             "attempts": []}
    if label is None or not input_id:
        result["reason"] = "range_control_missing"
        return result, None
    trigger = f'label[for="{input_id}"]'
    option = f'a[aria-label="{label}"]'
    result["trigger"] = trigger
    reason = _range_guard(page, route, deadline, check, inventory)
    if reason:
        return {**result, "reason": reason}, None
    if inventory.get("range_selected") == span and (
            entries_in_span(inventory, span)
            or (target is not None and target in inventory["entries"])):
        result.update(clicked=True, reused=True)
        return result, inventory
    for attempt in range(1, attempts + 1):
        try:
            if not _range_option_visible(page, option):
                reason = _range_guard(page, route, deadline, check)
                if reason:
                    return {**result, "reason": reason}, None
                page.locator(trigger).first.click(timeout=max(1, _range_budget_ms(
                    deadline, RANGE_CLICK_TIMEOUT_MS)))
                settle_ms = _range_budget_ms(deadline, RANGE_OPTION_SETTLE_MS)
                if settle_ms:
                    page.wait_for_timeout(settle_ms)
            visible = _range_option_visible(page, option)
            reason = _range_guard(page, route, deadline, check)
            if reason:
                return {**result, "reason": reason}, None
            if not visible:
                result["attempts"].append({"attempt": attempt, "opened": False})
                continue
            page.locator(option).first.click(timeout=max(1, _range_budget_ms(
                deadline, RANGE_CLICK_TIMEOUT_MS)))
        except PlaywrightError as exc:
            result["attempts"].append({"attempt": attempt,
                                       "error": exc.__class__.__name__})
            reason = _range_guard(page, route, deadline, check)
            if reason:
                return {**result, "reason": reason}, None
            if deadline is None:
                _dismiss_range_listbox(page)
            continue
        applied, snapshot = _wait_range_applied(page, span, target=target, deadline=deadline,
                                                check=check, route=route)
        result["attempts"].append({"attempt": attempt, **applied})
        if applied.get("reason"):
            return {**result, "reason": applied["reason"]}, None
        if snapshot is not None:
            result.update(clicked=True, widget=applied["widget"], cards=applied["cards"])
            return result, snapshot
    result["reason"] = ("range_cards_stale"
                        if any(item.get("widget") for item in result["attempts"])
                        else "range_not_switched")
    if deadline is None:
        result["selected"] = _as_span_list(read_inventory(page).get("range_selected"))
    return result, None


def _reload_season_page(page: Page, season_url: str | None) -> None:
    """重载季页并给它 3 秒注水窗口（切段没生效时用来复位 SPA 分页状态）。"""
    if not season_url:
        return
    page.goto(season_url, wait_until="domcontentloaded", timeout=60_000)
    page.wait_for_timeout(3000)


def _reload_and_reselect(page: Page, span: tuple[int, int], first: dict[str, Any],
                         reload: Any,
                         target: tuple[int, int] | None = None,
                         check: Callable[[], None] | None = None,
                         route: str | None = None,
                         ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """切段没生效时重载季页再试一轮（SPA 分页状态只在重载后才复位）。

    有界：重载由调用方给（dcl + 3s 固定等待），注水最多 ``RELOAD_INVENTORY_POLLS``
    秒，重试只给 1 轮（每轮上限 ``RANGE_SELECTED_TIMEOUT_MS``）。
    """
    note: dict[str, Any] = {
        "reloaded": True,
        "first": {"reason": first.get("reason"), "attempts": first.get("attempts")},
    }
    if check is not None:
        check()
    try:
        reload()
    except PlaywrightError as exc:
        note["error"] = exc.__class__.__name__
        return {"clicked": False, "reason": "range_reload_failed", **note}, None
    inventory, hydration = wait_for_inventory_entries(
        page, read_inventory(page), polls=RELOAD_INVENTORY_POLLS, check=check)
    note["hydration"] = hydration
    second, snapshot = _select_episode_range(page, inventory, span, attempts=1, target=target,
                                              check=check, route=route)
    note["second"] = {"reason": second.get("reason"),
                     "attempts": second.get("attempts")}
    if second.get("clicked"):
        return {**second, **note, "clicked": True}, snapshot
    return {"clicked": False,
            "reason": second.get("reason") or "range_not_switched", **note}, None


def ensure_episode_listed(page: Page, season: int, episode: int, *,
                          inventory: dict[str, Any] | None = None,
                          reload: Any = None,
                          polls: int = RANGE_POLLS,
                          route: str | None = None,
                          check: Callable[[], None] | None = None,
                          ) -> tuple[dict[str, Any], dict[str, Any]]:
    """确保 ``(season, episode)`` 的集入口出现在清单里（必要时先切到它的区间段）。

    未切段的清单只描述**当前渲染的那一段**集卡片，所以「读不到 E+1」并不可靠；
    返回 ``(inventory, note)``，``note.switched`` 说明是否动过区间控件。

    ``reload`` 是可选的「重载季页」回调：只在切段没生效时调用，且只重试一轮。
    只给片尾切集传（``advance_episode``）；只读确认链（``confirm_swapped_episode`` /
    启动时取集入口）保持不传，重载页面会改变那些路径的语义。

    ``polls`` 是切段成功后等目标集入口的轮询拍数。片尾切集传 ``RANGE_TARGET_POLLS``
    （30s）；其余路径沿用 ``RANGE_POLLS``（15s），免得监控拍内的只读确认长时间占线程。
    ``route`` 仅用于片尾备集，由调用方在读清单前固定：同拍读到入口就交给调用方
    冻结；未读到入口且控件和卡片一起退回时，只在该详情页、原轮询预算内重选一次。
    """
    target = (season, episode)
    inv = inventory if inventory is not None else read_inventory(page)
    if route is not None and _range_guard(page, route, None, check, inv):
        raise CommandError("inventory_unreadable", "The season page changed while reading episodes.",
                           {"reason": "page_changed"})
    if target in inv["entries"]:
        return inv, {"switched": False, "range": _as_span_list(inv.get("range_selected"))}
    span = range_covering(inv["ranges"], episode)
    if span is None:
        return inv, {"switched": False, "reason": "not_in_any_range"}
    if inv.get("range_selected") == span and entries_in_span(inv, span):
        click: dict[str, Any] = {"clicked": True, "reused": True}
        snapshot = inv
    else:
        click, snapshot = _select_episode_range(page, inv, span, target=target, check=check,
                                                route=route)
        # 只有「控件换了但卡片没跟着换」才值得重载：控件从来没动过说明点击/浮层
        # 本身有问题，重载只会多花 3 秒（实测签名见 _wait_range_applied 注释）。
        if not click.get("clicked") and reload is not None \
                and click.get("reason") == "range_cards_stale":
            click, snapshot = _reload_and_reselect(page, span, click, reload, target=target,
                                                   check=check, route=route)
        if not click.get("clicked"):
            note = {"switched": False, "range": list(span),
                    "click": click.get("reason"),
                    "range_selected": (list(click["selected"])
                                       if click.get("selected") else _as_span_list(
                                           inv.get("range_selected"))),
                    "attempts": click.get("attempts")}
            if click.get("reloaded"):
                note["reload"] = {key: click.get(key) for key in
                                  ("reloaded", "first", "hydration", "second", "error")
                                  if click.get(key) is not None}
            return inv, note
    note = {"switched": True, "range": list(span),
            "click": click.get("reason") or click.get("option_label"),
            "attempts": click.get("attempts")}
    if route is not None and snapshot is not None:
        note["applied_snapshot"] = _range_reading(snapshot, target=target)
        reason = _range_guard(page, route, None, check, snapshot)
        if reason:
            note["reason"] = reason
        else:
            inv = snapshot
    elif click.get("reloaded"):
        inv = read_inventory(page)

    audit_target = target if route is not None else None
    samples = [{"poll": 0, **_range_reading(inv, target=audit_target)}]
    waited = 0
    deadline = time.monotonic() + polls * RANGE_POLL_MS / 1000 if route is not None else None
    while target not in inv["entries"] and waited < polls and not note.get("reason"):
        reason = _range_guard(page, route, deadline, check)
        if reason:
            note["reason"] = reason
            break
        wait_ms = _range_budget_ms(deadline, RANGE_POLL_MS)
        if not wait_ms:
            break
        page.wait_for_timeout(wait_ms)
        reason = _range_guard(page, route, deadline, check)
        if reason:
            note["reason"] = reason
            break
        observed = read_inventory(page)
        reason = _range_guard(page, route, deadline, check, observed)
        if reason:
            note["reason"] = reason
            break
        inv = observed
        waited += 1
        reading = _range_reading(inv, target=audit_target)
        if route is not None and waited == 1:
            note["first_reread"] = reading
        if reading["selected"] != samples[-1]["selected"] \
                or reading["span"] != samples[-1]["span"]:
            samples.append({"poll": waited, **reading})
        selected = inv.get("range_selected")
        if (route is not None and target not in inv["entries"] and selected in inv["ranges"]
                and selected != span and entries_in_span(inv, selected)):
            if "reselect" in note or waited >= polls:
                break
            retry, retry_snapshot = _select_episode_range(
                page, inv, span, attempts=1, target=target, deadline=deadline, check=check,
                route=route)
            note["reselect"] = {"after_poll": waited, "clicked": retry["clicked"],
                                "reason": retry.get("reason"), "attempts": retry["attempts"]}
            if retry_snapshot is None:
                break
            reason = _range_guard(page, route, deadline, check, retry_snapshot)
            if reason:
                note["reason"] = reason
                break
            inv = retry_snapshot
            reading = _range_reading(inv, target=target)
            note["reselect"]["applied_snapshot"] = reading
            samples.append({"poll": waited, "after_reselect": True, **reading})
    note.update(listed=target in inv["entries"], polls=waited, samples=samples[-10:])
    if click.get("reloaded"):
        note["reload"] = {key: click.get(key) for key in
                           ("reloaded", "first", "hydration", "second", "error")
                           if click.get(key) is not None}
    return inv, note


def read_inventory_for_hero(page: Page) -> dict[str, Any]:
    """读清单；主按钮指的集不在当前渲染段时先切段（长季启动时取集入口用）。"""
    inventory = read_inventory(page)
    hero = inventory.get("hero")
    if hero is None or hero in inventory["entries"]:
        return inventory
    inventory, _note = ensure_episode_listed(page, hero[0], hero[1], inventory=inventory)
    return inventory


def entry_detail_id(entry_url: str) -> str | None:
    """取入口 URL 的集 ID（``/detail/<id>`` 尾段）；形状不符返回 None。"""
    path = urlsplit(entry_url).path.rstrip("/")
    segments = [part for part in path.split("/") if part]
    if len(segments) >= 2 and segments[-2] == "detail":
        return segments[-1]
    return None


def canonical_entry_url(entry_url: str) -> str | None:
    """入口地址去掉原 query 并挂 ``?autoplay=1``（程序自起播的唯一形态）。"""
    if not isinstance(entry_url, str) or not entry_url.startswith(("http://", "https://")):
        return None
    split = urlsplit(entry_url)
    if split.scheme and split.netloc:
        return f"{split.scheme}://{split.netloc}{split.path}?autoplay=1"
    return None


def resolve_selection(
    inventory: dict[str, Any], *, url: str | None, title: str | None
) -> dict[str, Any] | None:
    """把详情页观测解析成「用户当前选中」的内容身份；无法唯一确定时返回 None。

    有集清单（剧集页）时只认「主按钮季集 → 清单里唯一入口」这一条：主按钮跟随最近观看，
    季集号必须在清单里能找到对应入口才成立，找不到就报未知，不猜。
    没有集清单（电影/单片页）时用页面自己的 ``/detail/<id>`` 作为内容锚点。

    实测（Reacher T1E6，2026-11）：从季页点集播放 → ``Escape`` 回季页 → 主按钮
    ``Reanudar T1 E6`` → 清单 S1E6 入口 ID 唯一；从搜索结果页直接起播则退回 /search，
    既无主按钮也无清单，这里必须返回 None（那时任何放行都是猜）。
    """
    entries = inventory.get("entries") or {}
    page_id = entry_detail_id(url or "")
    if entries:
        hero = inventory.get("hero")
        if hero is None:
            return None
        href = entries.get(hero)
        if href is None:
            return None
        detail_id = entry_detail_id(href)
        if detail_id is None:
            return None
        return {
            "season": hero[0],
            "episode": hero[1],
            "detail_id": detail_id,
            "entry_url": href,
            "show_title": title,
            "detail_url": url,
            "source": "hero_inventory",
        }
    if page_id is None:
        return None
    return {
        "season": None,
        "episode": None,
        "detail_id": page_id,
        "entry_url": None,
        "show_title": title,
        "detail_url": url,
        "source": "detail_page",
    }


def compute_next(
    current: tuple[int, int],
    entries: dict[tuple[int, int], str],
    seasons: dict[int, str],
    *, ranges: list[tuple[int, int]] | None = None,
) -> dict[str, Any] | None:
    """推导下一集：同季 ``E+1`` 优先；否则下一季的 ``E1``（返回季页链接）。

    返回 ``{"entry": (season, episode, url)}``、``{"season_link": url}``、
    ``{"incomplete": (low, high)}`` 或 None（无下一季）。
    **None 只代表「页面没提供下一集」，不等价于全剧完结**（实测详情页无任何完结标记）。

    ``ranges`` 是本季声明的集区间（长季每 24 集一段）。区间覆盖 E+1 却读不到入口，
    只能是清单不完整（段未选中 / href 未注水），**绝不能当季末去翻下一季**：
    实测 2026-11-13 就是这样跳完一季、最终报 ``no_next_episode``。
    """
    season, episode = current
    same_season_next = (season, episode + 1)
    if same_season_next in entries:
        return {"entry": (season, episode + 1, entries[same_season_next])}
    span = range_covering(ranges or [], episode + 1)
    if span is not None:
        return {"incomplete": span}
    if season + 1 in seasons:
        return {"season_link": seasons[season + 1]}
    return None


def identify_episode(
    inventory: dict[str, Any], *detail_urls: str | None,
    started_label: str | None = None,
    hero_fallback: bool = True,
) -> tuple[int, int] | None:
    """刚播完的是哪一集：集 ID 反查 → 本轮起播入口标签 → 顶部主按钮；都读不到返回 None。

    ``detail_urls`` 按优先级给出（监控开始时记下的详情页/播放页地址）。
    ``started_label`` 是本轮起播时程序自己点过的入口文案（如 ``Reanudar episodio 4``）：
    片尾时站点常已把下一集挂出来，hero 随之翻到下一集（实测 El Joven Sherlock：
    播的是 E4、hero 已是 E5，直接用 hero 会跳过 E5），所以 hero 只能当最后回退。
    ``hero_fallback=False`` 用于「播放器已换了内容」的恢复场景：那时 hero 指的是
    **新**集，拿它认「刚播完的」必错（见 confirm_swapped_episode），必须禁用。
    返回 None 时调用方必须发 ``manual_intervention_required``（``no_next_episode`` 时单发
    ``next_episode_missing``），不得猜。
    """
    entries = inventory.get("entries") or {}
    for url in detail_urls:
        detail_id = entry_detail_id(url or "")
        if detail_id is None:
            continue
        for key, href in entries.items():
            if entry_detail_id(href) == detail_id:
                return key
    if started_label:
        key = parse_episode_label(started_label) \
            or _single_season_key(started_label, len(inventory.get("seasons") or {}))
        if key is not None:
            return key
    return inventory.get("hero") if hero_fallback else None


def _key_payload(key: tuple[int, int] | None) -> dict[str, int] | None:
    """把 (季, 集) 键规整成事件载荷形状；None 原样透传（不猜）。"""
    if key is None:
        return None
    return {"season": key[0], "episode": key[1]}


def confirm_swapped_episode(
    page: Page, *, season_url: str | None, detail_url: str | None,
    target_url: str | None, started_label: str | None, allow_range_switch: bool = True,
    current_entry_url: str | None = None,
) -> dict[str, Any]:
    """确认「播放器换了内容」是否为站点连播到期望的下一集。

    只读清单与 hero；唯一可能的页面动作是**切集区间段**（长季的集卡片只在选中段
    里渲染，见 ``ensure_episode_listed``），不点播放、不导航。

    供监控中「时长变了 + 上一拍不在片尾窗口」的恢复路径使用（2026-11-12 实测：
    位置被外力推到离片尾 175 秒处后 Prime 自动切集，既不在片尾窗口内、又不是
    人工暂停，全部既有判据够不着）。判据链与 advance_episode 同源：

    1. 页面还在本剧的 detail 页（aws 播放是季页覆盖层，URL 不随集变）；
       已知 ID 可能不止一个：``detail_url`` 是剧集页（``/detail/<季 id>``），
       而播放中的页面是集入口（``/detail/<集 id>``），``target_url``/``season_url``
       就属于后者。实测 2026-11-13：``detail_url=/detail/0FD2RK…``、播放页
       与 ``target_url`` 同为 ``/detail/0MFWS…``；只拿 ``detail_url`` 当基线会把
       合法的连播判成 ``page_left_detail``，``playback_ended`` 永远发不出去。
       所以基线取三个已知 ID 的集合，落在集合内即同一部剧；
    2. 刚录的集 = 正在播的集入口 / 播放页 ID 反查 → started_label（**禁用 hero 兜底**，
       此时 hero 已可能指向新集或只是「Ver de nuevo」；``detail_url`` 可能是季页且
       与某一集入口同 ID，只能排在 ``current_entry_url`` / ``target_url`` 之后）；
    3. 期望下一集 = compute_next(刚录的集, 清单)；集号超出当前渲染段时先切段再算；
    4. 现在在播的集 = 清单 hero（「最近观看」指针，新集播过之后指向新集）；
       hero == 期望下一集才确认。

    返回 ``{"confirmed": bool, "reason": str, "expected": …, "current": …, …}``；
    confirmed=False 时 reason ∈ page_left_detail / recorded_identity_unknown /
    next_not_listed / inventory_incomplete / inventory_unreadable / hero_mismatch，
    调用方发人工事件。
    """
    current_page_id = entry_detail_id(safe_url(page.url) or "")
    baseline_id = entry_detail_id(detail_url or "") \
        or entry_detail_id(target_url or "")
    known_ids = {
        detail_id
        for detail_id in (entry_detail_id(url or "")
                          for url in (detail_url, target_url, season_url))
        if detail_id is not None
    }
    if current_page_id is None or (known_ids and current_page_id not in known_ids):
        return {"confirmed": False, "reason": "page_left_detail",
                "page_detail_id": current_page_id,
                "baseline_detail_id": baseline_id,
                "known_detail_ids": sorted(known_ids),
                "expected": None, "current": None}
    inventory, hydration = wait_for_inventory_entries(
        page, read_inventory(page), polls=CONFIRM_INVENTORY_POLLS)
    hero_label = inventory.get("hero_label")
    hero_replay = _is_replay_hero_label(hero_label)
    if not (inventory["entries"] or inventory["hero"] or hero_label):
        return {"confirmed": False, "reason": "inventory_unreadable",
                "hydration": hydration, "expected": None, "current": None,
                "hero_label": hero_label, "hero_replay": False,
                "episode_complete": False, "next_started": False, "next_available": False}
    recorded = identify_episode(inventory, current_entry_url, target_url, detail_url,
                               started_label=started_label, hero_fallback=False)
    if recorded is None:
        return {"confirmed": False, "reason": "recorded_identity_unknown",
                "expected": None, "current": _key_payload(inventory.get("hero")),
                "hero_label": hero_label, "hero_replay": hero_replay,
                "episode_complete": False, "next_started": False, "next_available": False}
    if allow_range_switch:
        inventory, _range_note = ensure_episode_listed(page, recorded[0], recorded[1] + 1,
                                                       inventory=inventory)
    nxt = compute_next(recorded, inventory["entries"], inventory["seasons"],
                       ranges=inventory["ranges"])
    if nxt is not None and "incomplete" in nxt:
        # 本季区间里明明有这一集却没读到：清单不完整，不属于「已连播到下一集」，
        # 但「本集已结束」由终态页面独立成立，不因下一集清单暂缺而丢失。
        return {"confirmed": False, "reason": "inventory_incomplete",
                "recorded": _key_payload(recorded),
                "expected": None, "current": _key_payload(inventory.get("hero")),
                "range": list(nxt["incomplete"]),
                "hero_label": hero_label, "hero_replay": hero_replay,
                "episode_complete": bool(hero_replay and recorded is not None),
                "next_started": False, "next_available": False}
    if nxt is None or "entry" not in nxt:
        # 下一季要先跳季页才能确认（season_link）、或页面没提供下一集：
        # 都不属于「已连播到下一集」，交人工。**没注水的清单不算「没提供」**：
        # entries 空时两件事完全一样（都读到 0 条），交给上层按不同信号分流。
        return {"confirmed": False,
                "reason": "inventory_incomplete" if not hydration["hydrated"]
                else "next_not_listed",
                "hydration": hydration,
                "recorded": _key_payload(recorded),
                "expected": None, "current": _key_payload(inventory.get("hero")),
                "hero_label": hero_label, "hero_replay": hero_replay,
                "episode_complete": bool(hero_replay and recorded is not None),
                "next_started": False, "next_available": False}
    expected_key = (nxt["entry"][0], nxt["entry"][1])
    current = inventory.get("hero")
    confirmed = current is not None and current == expected_key
    return {"confirmed": confirmed,
            "reason": "confirmed" if confirmed else "hero_mismatch",
            "recorded": _key_payload(recorded),
            "expected": _key_payload(expected_key),
            "current": _key_payload(current),
            "hero_label": hero_label, "hero_replay": hero_replay,
            "episode_complete": bool(confirmed or (hero_replay and recorded is not None)),
            "next_started": confirmed,
            "next_available": bool(expected_key != recorded)}


def _launch_entry(
    page: Page, controls: Any, entry_url: str, *, pause: bool
) -> dict[str, Any]:
    """从集入口自起播，按需暂停在起点，返回集 ID 与位置。

    身份锚点 = 「程序自己导航到哪个入口」+ 落地 URL 集ID 复核，
    不依赖播放器内部文本（实测该文本时有时无）。
    """
    expected_id = entry_detail_id(entry_url)
    page.goto(entry_url, wait_until="domcontentloaded", timeout=60_000)
    try:
        controls.wait_advance(page)
        position = controls.pause(page) if pause else None
    except CommandError as exc:
        # 入口地址要跟着错误一起带出去：这里是「点了这一集的入口」才失败的地方
        raise CommandError(exc.code, str(exc),
                           {**exc.details, "entry_url": safe_url(entry_url)}) from None
    landed_id = entry_detail_id(safe_url(page.url) or "")
    if expected_id is None or landed_id != expected_id:
        raise CommandError(
            "episode_landing_mismatch",
            "The episode entry did not land on its own detail page.",
            {"expected_detail_id": expected_id, "landed_detail_id": landed_id},
        )
    return {"detail_id": landed_id, "position_seconds": position}


def series_title_from_display(display: str | None) -> str | None:
    """从页面标题里剥出剧名（best effort，读不出就 None）。

    按 Prime 详情页的标题格式（``Prime Video: <剧名> - Temporada <N>``）只剥两处**固定格式**：
    站点前缀与季后缀。剥不掉就把整串当剧名返回（原文始终另有 ``display_title`` 可对账），
    **绝不从卡标题推剧名**。
    """
    text = _norm(display)
    if not text:
        return None
    text = re.sub(r"^\s*(?:Amazon\s+)?Prime\s+Video\s*:\s*", "", text, flags=re.IGNORECASE)
    text = _SEASON_SUFFIX_RE.sub("", text).strip()
    return text or None


def _page_title(page: Page) -> str | None:
    """读页面标题；导航中 Playwright 会抛错，读不到返回 None。"""
    try:
        return page.title() or None
    except PlaywrightError:
        return None


def _media_payload(display: str | None, *, season: int, episode: int,
                   inventory: dict[str, Any]) -> dict[str, Any]:
    """落地集的描述性元数据（归一化在 ``media_metadata.normalize_media``）。

    ``episode_title`` 取清单里该集的卡片标题原文；``series_title`` 从切换前的页面标题里
    剥站点前缀/季后缀（在起播前读：那时页面还是季页，剧名最可能在其中）。
    两路都读不到就是少键，由归一化补成 null。
    """
    return {
        "series_title": series_title_from_display(display),
        "episode_title": (inventory.get("titles") or {}).get((season, episode)),
        "display_title": display,
        "source": "aws_inventory",
    }


def _check_cancelled(controls: Any) -> None:
    """宿主已请求 stop/close 时立刻让位（在每步导航之前检查）。

    没有这些检查点的话，拍内切集会先把页面导到一半，stop 到达后才让位，
    stop 内的补做又从头再导一遍——宿主看到的就是「回详情页刷了好几次」
    （实测 2026-11：两遍 advance 各重载一次季页）。
    """
    cancelled = getattr(controls, "cancelled", None)
    if cancelled is not None and cancelled():
        raise OperationCancelled()


def _locate_current_by_entry(
    page: Page, inventory: dict[str, Any], *detail_urls: str | None,
    check: Callable[[], None] | None = None,
) -> tuple[dict[str, Any], tuple[int, int] | None]:
    """起播锚点不在当前渲染段时，逐段扫描找回它在清单里的位置（长季）。

    实测 2026-11-13：默认段是 1-24，正在播的 E46 的集入口根本不在 DOM，
    ``identify_episode`` 只能靠 ``started_label``；人工点播路径（``already_playing``）
    拿不到 label，那时起播锚点是唯一线索，所以扫段是必要的最后一道。
    读不到返回 ``(inventory, None)``，调用方报 ``episode_identity_unknown``。
    """
    known_ids = {entry_detail_id(url or "") for url in detail_urls} - {None}
    if not known_ids:
        return inventory, None
    for span in inventory["ranges"]:
        if check is not None:
            check()
        if span == inventory.get("range_selected"):
            continue
        clicked = select_episode_range(page, inventory, span)
        if not clicked.get("clicked"):
            continue
        for _ in range(RANGE_POLLS):
            if check is not None:
                check()
            page.wait_for_timeout(RANGE_POLL_MS)
            inventory = read_inventory(page)
            current = identify_episode(inventory, *detail_urls, hero_fallback=False)
            if current is not None:
                return inventory, current
    return inventory, None


def prepare_next_target(
    page: Page,
    controls: Any,
    *,
    previous_id: str | None = None,
    season_url: str | None = None,
    detail_url: str | None = None,
    target_url: str | None = None,
    started_label: str | None = None,
    current_entry_url: str | None = None,
) -> dict[str, Any]:
    """回季页推导下一集并**冻结目标**（身份与元数据），不导航去集入口。

    季内无 E+1 时跳下一季（下一季 E1）；季选择器也没有下一季 → ``no_next_episode``。
    注意 None 只代表「页面未提供」，不等价全剧完结（详情页无完结标记，实测）。
    失败一律抛 ``CommandError``，由 worker 发人工事件并挡住下一次 ``monitor/start``。

    长季（实测 70 集一季、清单按 24 集一段）必须**先切段再算 E+1**：默认段里
    只有 1-24，正片播到 E46 时 E47 永远读不到；旧逻辑因此把「本季还有」误判成
    季末、去翻下一季（2026-11-13 一周目：E46 播完 → 翻下一季 → ``no_next_episode``）。
    切段后仍读不到报 ``inventory_incomplete``，**不再跨季**。

    ``current_entry_url`` 是起播时 hero 反查出来的集入口地址（worker 在
    ``monitor/start`` 就拿到了）。它必须在**片尾之前**取值：Prime 在片尾前就把
    「最近观看」翻到下一集（实测 2026-11-13：正片还在 E2，hero 已变
    ``Reproducir T2 E3``），片尾再读 hero 会把刚播完的集认成下一集、再推一集。
    所以这里把三个通道按可靠性排序：起播锚点 → ``started_label``，**不再回退 hero**
    （``hero_fallback=False``）：都解析不出就报 ``episode_identity_unknown`` 转人工，
    而不是靠已经翻转的指针猜一集然后跳集。

    返回冻结的下一集目标：``season`` / ``episode`` / ``detail_id`` / ``entry_url``
    加随目标一起冻结的元数据（``media`` / ``range`` / ``range_note`` / ``inventory``）。
    ``detail_id`` 由**将要导航的入口地址**推导，与 ``_launch_entry`` 的落地复核同源；
    ``launch_next_target`` 只消费这些冻结字段，绝不重读清单、不重算下一集。
    ``previous_id`` 仅为适配器签名对齐而保留（worker 总是传满，见 providers 契约）。
    """
    # 片尾自动连播可能已把别的节目放出来：先停住再回详情页。
    # best_effort：片尾站点会重挂 MSE 源（dur 变回 null），那一刻读不到正片并不等于
    # 没停下来（实测 2026-11-18 18:48:57：paused=true 仍被判 pause_not_confirmed）。
    if controls.playing(page) is not None:
        controls.pause(page, best_effort=True)
    controls.close_player(page)
    _check_cancelled(controls)
    route = safe_url(season_url or page.url)
    try:
        # 页面已经在季页时不再 goto 重载：播放器只是覆盖层，清单就在底下，
        # 注水轮询会等它就绪；重载正是宿主看到的「回详情页又刷一次」的来源。
        reloaded = False
        if season_url and safe_url(page.url) != season_url:
            page.goto(season_url, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(3000)
            reloaded = True
        # 只有真的读到集入口才算清单可用：主按钮随首屏就绪、集卡 href 才是渐进注入的
        # （实测 8s 空、15s 齐）。旧写法用「entries or hero」当就绪门，于是片尾切集在
        # 导航后 5.1 秒就拿着 entries 空清单去算下一集，把「还没注水」报成
        # no_next_episode（2026-11-14 实机，Downloads/failed-log）。
        inventory, hydration = wait_for_inventory_entries(
            page, read_inventory(page), check=lambda: _check_cancelled(controls))
        if not (inventory["entries"] or inventory["hero"]) and season_url and not reloaded:
            # SPA 状态异常时兜底：重载一次季页再等一轮（实测重载后注水更快）
            _check_cancelled(controls)
            page.goto(season_url, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(3000)
            inventory, hydration = wait_for_inventory_entries(
                page, read_inventory(page),
                polls=max(1, ADVANCE_INVENTORY_POLLS - hydration["polls"]),
                check=lambda: _check_cancelled(controls))
    except PlaywrightError as exc:
        raise CommandError(
            "inventory_unreadable",
            "Could not read the episode inventory on the detail page.",
            {"error": exc.__class__.__name__},
        ) from None
    if route is None or _range_guard(page, route, None, None, inventory):
        raise CommandError("inventory_unreadable", "The season page changed while reading episodes.",
                           {"reason": "page_changed"})
    current = identify_episode(inventory, current_entry_url, target_url, detail_url,
                              started_label=started_label, hero_fallback=False)
    if current is None:
        # 起播锚点不在当前渲染段（长季）：逐段扫描找回集号，再判未知。
        inventory, current = _locate_current_by_entry(
            page, inventory, current_entry_url, target_url, detail_url,
            check=lambda: _check_cancelled(controls))
    if current is None:
        raise CommandError(
            "episode_identity_unknown",
            "Could not identify the episode that just ended.",
            {"hero": inventory.get("hero"),
             "current_entry_url": safe_url(current_entry_url) or current_entry_url,
             "ranges": [list(span) for span in inventory["ranges"]],
             "entries": sorted(f"T{season}E{episode}"
                               for season, episode in inventory["entries"])},
        )
    inventory, range_note = ensure_episode_listed(
        page, current[0], current[1] + 1, inventory=inventory,
        reload=(lambda: _reload_season_page(page, season_url)) if season_url else None,
        polls=RANGE_TARGET_POLLS, route=route, check=lambda: _check_cancelled(controls))
    _check_cancelled(controls)
    nxt = compute_next(current, inventory["entries"], inventory["seasons"],
                       ranges=inventory["ranges"])
    if nxt is not None and "incomplete" in nxt:
        raise CommandError(
            "inventory_incomplete",
            "The next episode is inside a declared episode range but had no entry.",
            {"current": {"season": current[0], "episode": current[1]},
             "range": list(nxt["incomplete"]),
             "range_selected": list(inventory["range_selected"])
             if inventory.get("range_selected") else None,
             "range_note": range_note,
             "entries": sorted(f"T{season}E{episode}"
                               for season, episode in inventory["entries"])},
        )
    if nxt is not None and "season_link" in nxt:
        try:
            page.goto(nxt["season_link"], wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(3000)
            # 新季页也要等注水：跨季时 E1 入口仍在集卡上，不能重蹈「还没注水就当没下一集」。
            # 集标题也从**新季**的清单读：旧清单里没有这一集的卡片。
            inventory, hydration = wait_for_inventory_entries(
                page, read_inventory(page), check=lambda: _check_cancelled(controls))
        except PlaywrightError as exc:
            raise CommandError(
                "inventory_unreadable",
                "Could not read the next season inventory.",
                {"error": exc.__class__.__name__},
            ) from None
        first = inventory["entries"].get((current[0] + 1, 1))
        nxt = {"entry": (current[0] + 1, 1, first)} if first else None
    if nxt is None:
        # 清单里连一条集入口都没有（entries 空）时，「没下一集」与「没注水」在数据上
        # 完全同形，绝不能报成同一个结局：真不可播 → inventory_incomplete 交上层重试。
        evidence = {"current": {"season": current[0], "episode": current[1]},
                    "hydration": hydration,
                    "hero": inventory.get("hero"),
                    "seasons": sorted(inventory["seasons"]),
                    "ranges": [list(span) for span in inventory["ranges"]],
                    "entries": sorted(f"T{season}E{episode}"
                                      for season, episode in inventory["entries"])}
        if not hydration["hydrated"]:
            raise CommandError(
                "inventory_incomplete",
                "The episode list never showed a playable entry, so the next episode is unverified.",
                {**evidence, "reason": "list_not_hydrated"},
            )
        raise CommandError("no_next_episode",
                           "No next episode entry is available on the detail page.",
                           evidence)
    season, episode, href = nxt["entry"]
    _check_cancelled(controls)
    entry_url = canonical_entry_url(href)
    if entry_url is None:
        raise CommandError(
            "invalid_entry_url",
            "The next episode entry URL is not usable.",
            {"href": safe_url(href)},
        )
    # 目标身份在此冻结：detail_id 由将要导航的入口地址推导（与 _launch_entry 的
    # 落地复核同源），launch 阶段不再重读页面清单、不重算下一集。
    detail_id = entry_detail_id(entry_url)
    # 剧名在导航前读：此时页面还是季页，标题里才有「剧名 + 季号」
    display = _page_title(page)
    return {
        "season": season,
        "episode": episode,
        "detail_id": detail_id,
        "entry_url": entry_url,
        "media": _media_payload(display, season=season, episode=episode,
                                inventory=inventory),
        "range": range_note.get("range"),
        "range_note": range_note,
        "inventory": hydration,
    }


def launch_next_target(
    page: Page,
    controls: Any,
    target: dict[str, Any],
    *,
    pause: bool,
) -> dict[str, Any]:
    """按 ``prepare_next_target`` 冻结的目标从集入口起播，返回落地集身份。

    只消费 ``target`` 里的冻结字段（入口地址与集 ID 已在 prepare 定死）：不重读
    清单、不重算下一集；落地复核沿用 ``_launch_entry``（导航 → 等待 → 按需暂停
    → 落地集 ID 与入口一致，不一致报 ``episode_landing_mismatch``），取消检查在
    导航前做一次。返回形状与旧 ``advance_episode`` 的落地字典一致：
    ``{"anchor": {…}, "position_seconds": …, "media": {…}, "mechanism": "entry_url",
    "range": …, "range_note": …, "inventory": …}``。
    """
    _check_cancelled(controls)
    landed = _launch_entry(page, controls, target["entry_url"], pause=pause)
    return {
        "anchor": {"season": target["season"], "episode": target["episode"],
                   "detail_id": landed["detail_id"], "entry_url": target["entry_url"]},
        "position_seconds": landed["position_seconds"],
        "media": target["media"],
        "mechanism": "entry_url",
        "range": target.get("range"),
        "range_note": target.get("range_note"),
        "inventory": target.get("inventory"),
    }


def advance_episode(
    page: Page,
    controls: Any,
    *,
    pause: bool,
    previous_id: str | None = None,
    season_url: str | None = None,
    detail_url: str | None = None,
    target_url: str | None = None,
    started_label: str | None = None,
    current_entry_url: str | None = None,
) -> dict[str, Any]:
    """片尾切集整链（向后兼容的组合入口，行为不变）：先 prepare 再 launch。

    ``prepare_next_target`` 推导并冻结下一集（身份 + 元数据），
    ``launch_next_target`` 只按冻结目标从集入口起播并（按需）暂停在起点。
    签名是 worker 适配器的契约（``providers.EpisodeAdapter``）：worker 总是传满
    全部关键字参数，没用到也必须接收。失败一律抛 ``CommandError``，由 worker
    发人工事件并挡住下一次 ``monitor/start``。
    """
    target = prepare_next_target(
        page, controls, previous_id=previous_id, season_url=season_url,
        detail_url=detail_url, target_url=target_url, started_label=started_label,
        current_entry_url=current_entry_url)
    return launch_next_target(page, controls, target, pause=pause)
