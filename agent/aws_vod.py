"""Prime Video 的统一 VodInfo 实现：把 ``pv_episodes`` 清单体系收编进契约。

两个已实测的页面事实决定这里的形状（详见 ``pv_episodes`` 模块头）：

- **播放页 URL 不随集变**：站点连播/换集时地址停在起播那一集的 ``/detail/<集 id>``
  （季页则停在 ``/detail/<季 id>``），所以监控拍内没有坐标可读，坐标只在两个时刻
  获取——**起播**（``vod_from_selection``：身份门 ``resolve_selection`` 的 selection
  就是基线坐标）与**转移判定**（``read_vod``：回季页重读清单，用 hero 对账）。
- **hero 是「最近观看」指针，不是「正在播」真值**：Prime 在片尾前就把它翻到下一集
  （实测正片还在 E2、按钮已是 ``Reproducir T2 E3``）。认「刚播完的集」必须走
  ``identify_episode`` 的顺序（集 ID → 起播标签 → hero），换集确认场景禁 hero；
  ``read_vod`` 只把它当「当前最近观看」坐标上报，语义由本模块 docstring 固定。

本模块不复制 ``pv_episodes`` 的任何解析逻辑，只 import 复用（``read_inventory`` /
``entry_detail_id`` / ``series_title_from_display``）；行为等价性由 ``pv_episodes``
自己的测试保证。
"""

from __future__ import annotations

from typing import Any

from playwright.sync_api import Error as PlaywrightError

from pv_episodes import entry_detail_id, read_inventory, series_title_from_display
from vod_info import VodInfo, duration_usable

# 契约规则 6：evidence 每条字符串截 ~120 字符，不放整棵对象树
_EVIDENCE_TEXT_LIMIT = 120


def _clip(value: Any) -> Any:
    """字符串证据截断（非字符串原样，数字/None 不是证据文本）。"""
    if isinstance(value, str):
        return value[:_EVIDENCE_TEXT_LIMIT]
    return value


def _page_title(page: Any) -> str | None:
    """读页面标题（剧名来源）；导航中 Playwright 抛错就 None，不影响 readable。"""
    try:
        return page.title() or None
    except PlaywrightError:
        return None


def read_vod(page: Any) -> VodInfo:
    """零动作读取当前 Prime Video 页面的结构化播放信息（契约见 ``vod_info``）。

    只做两件只读的事：``read_inventory(page)``（单次 evaluate，不点击/不导航/
    不切区间段）+ ``entry_detail_id(page.url)``。**坐标的取值时刻只有转移判定
    （回季页重读清单）**：播放中的页面 URL 不随集变、清单 hero 也不保证是正片，
    监控拍内调用它得到的只是「最近观看」坐标，不是「正在播」真值。

    字段推导（全部来自清单，不猜）：

    - ``(season, episode)`` = 清单 hero（「最近观看」指针，片尾前会提前翻到下一集，
      实测见 ``pv_episodes.identify_episode``；换集确认认「刚播完的集」禁用它）；
    - ``content_id`` 优先取 hero 那一集入口的集 ID（``entries.get(hero)`` →
      ``entry_detail_id``）；hero 不在清单（长季未切段，E47 类场景）或 hero 未知时
      退回当前页自己的 ``/detail/<id>``——播放页停在起播那一集的入口，季页则是
      季 ID，都至少是「这部剧」的身份兜底（``source="url"``）；
    - ``episode_title`` = 清单 ``titles`` 里该集的卡片标题原文（站点原文，不剥前缀）；
    - ``series_title`` = ``series_title_from_display(页面标题)``（只剥站点前缀/季后缀，
      剥不出形状就整串，读不到就 None）。

    页面不在 ``/detail/`` 形态（页 ID 为 None 且清单为空，如 /search）→ ``readable=True``
    且字段全 None（「读到了但未知」，契约规则 5，不是读取失败），``source="url"``。
    evaluate 抛 ``PlaywrightError``（页面关闭/上下文销毁）→ ``readable=False``。

    ``duration_seconds`` 恒 None：季页清单里没有时长，aws 的时长来自播放器快照
    （``media_probe`` 的 feature 读取），不在 ``read_vod`` 职责内；起播基线时长走
    ``vod_from_selection`` 的 ``duration_before``。
    """
    try:
        inventory = read_inventory(page)
        url = page.url
    except PlaywrightError as exc:
        return VodInfo(readable=False, source="inventory",
                       evidence={"error": "PlaywrightError",
                                 "message": _clip(str(exc))})
    entries: dict[tuple[int, int], str] = inventory.get("entries") or {}
    titles: dict[tuple[int, int], str] = inventory.get("titles") or {}
    hero: tuple[int, int] | None = inventory.get("hero")
    page_id = entry_detail_id(url or "")
    if hero is None and page_id is None and not entries:
        # 不在 /detail/ 形态且读不到任何清单：readable=True + 全 None（读到了但未知）
        return VodInfo(readable=True, source="url",
                       evidence={"page_detail_id": None, "entries": 0})
    season, episode = hero if hero is not None else (None, None)
    entry_url = entries.get(hero) if hero is not None else None
    entry_id = entry_detail_id(entry_url or "")
    display = _page_title(page)
    source = "inventory" if season is not None and episode is not None else "url"
    return VodInfo(
        readable=True,
        source=source,
        content_id=entry_id or page_id,
        series_title=series_title_from_display(display),
        season=season,
        episode=episode,
        episode_title=titles.get(hero) if hero is not None else None,
        duration_seconds=None,  # aws 时长来自播放器快照，清单里没有（见 docstring）
        evidence={
            "hero": {"season": season, "episode": episode},
            "entry_detail_id": entry_id,
            "page_detail_id": page_id,
            "page_title": _clip(display),
            "entries": len(entries),
            "seasons": sorted((inventory.get("seasons") or {}).keys()),
        },
    )


def vod_from_selection(selection: dict[str, Any] | None) -> VodInfo:
    """把起播身份门的 selection（``resolve_selection`` + 落地复核的产物）映射成 VodInfo。

    这是**起播基线坐标**的唯一入口：selection 在起播那一刻就固定了
    ``(season, episode, detail_id)``，之后播放页 URL 不随集变、hero 又会提前翻转，
    拍内读不出更权威的坐标——转移判定时才回季页 ``read_vod`` 重读清单对账。
    selection 的 hero 来自「最近观看」指针，但在起播时刻它就是用户点的那一集
    （实测 ``Reanudar T1 E6`` 随点集立刻跟随），此后不再可信。

    字段映射（None 原样 None，不猜）：``season``/``episode`` 直传；
    ``content_id`` ← ``detail_id``；``series_title`` ← ``show_title`` 过
    ``series_title_from_display``（它就是详情页标题）；``duration_seconds`` ←
    ``duration_before`` 过 ``duration_usable``（详情页 0x0 元素预挂的正片时长，
    实测与正片一致；占位值/非有限归 None）。selection 里没有集标题，
    ``episode_title`` 恒 None。``source``：坐标完整时 ``inventory``（selection 由
    清单/hero 体系产出）；坐标缺失（单片 ``detail_page`` 形态）按契约降级为
    ``url``——``source`` 是坐标主来源，坐标未知时记录 content_id 的来源。

    ``selection=None``（身份门没能唯一确定）→ ``readable=True`` 且字段全 None：
    门本身读到了页面，只是没有可认的身份，不算读取失败（契约规则 5）。
    """
    selection = selection if isinstance(selection, dict) else {}
    season = selection.get("season")
    episode = selection.get("episode")
    source = "inventory" if season is not None and episode is not None else "url"
    return VodInfo(
        readable=True,
        source=source,
        content_id=selection.get("detail_id"),
        series_title=series_title_from_display(selection.get("show_title")),
        season=season,
        episode=episode,
        episode_title=None,  # selection 里没有集标题（清单 titles 只在 read_vod 侧）
        duration_seconds=duration_usable(selection.get("duration_before")),
        evidence={
            "entry_url": _clip(selection.get("entry_url")),
            "detail_url": _clip(selection.get("detail_url")),
            "landed_detail_id": selection.get("landed_detail_id"),
            "duration_after": selection.get("duration_after"),
            "selection_source": selection.get("source"),
        },
    )
