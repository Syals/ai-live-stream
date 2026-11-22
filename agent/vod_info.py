"""VOD 播放信息获取层的统一契约：结构化坐标（剧/季/集）先于状态机。

背景（2026-11 定序）：连续单集的转移判定要用 (剧, 季, 集) 坐标做身份比对
（aws 的 ``pv_episodes`` 清单体系已实测可行：identify_episode → compute_next →
hero 比对），而不是位置/时长启发式。本模块只定义契约与载荷形状，三站实现
在各自模块里：

- ``aws_vod.read_vod``        包装 pv_episodes 既有清单/hero/identify（已实测）
- ``netflix_vod.read_vod``    video-title 解析 + appContext 播放器元数据（已实机）
- ``disneyplus_vod.read_vod`` 播放器标题栏 ``title-bug`` + DOM 文本 + URL（已实机，
  季集号只在唤出控件后能看到 → 调用方可传一次 ``reveal``；默认仍零动作）

实现必须遵守的规则（状态机重构只依赖这些保证，不再看站点内部）：

1. ``read_vod`` 是**零动作**读取：不点击、不导航、不展开面板、不按键、不注入
   样式。需要页面动作才读得到的来源（如剧集面板）放到 ``read_vod_deep``，
   且只允许在起播基线/转移确认这类本就有动作预算的场合调用。
2. 未知即 ``None``，绝不猜：季/集号只能来自结构化字段，或**命中了已知语言
   模式**的文本解析，且解析证据（原文片段）进 ``evidence``。
3. UI 语言实测为繁中 + 西语（账号市场 es、界面 zh-Hant），解析模式必须覆盖
   ``第 7 集``（繁/简）、``Episode 7``、``Capítulo 7``、``Temporada 3, Episodio 1``、
   ``T1 E6`` / ``T1E6`` / ``S1:E6`` / ``S1 E6`` 家族；一个都不命中 → 坐标为 None。
   文案随市场语言变，永远不能单独当身份判据（与 ``pv_episodes`` 对卡片标题
   的既定规矩一致）。
4. ``duration_seconds`` 剔除占位值：HBO 起播瞬间 360000、MSE ``Infinity``
   （Disney+ 实测恒为 null）都归 None，与 ``media_probe`` 的 isFinite 过滤同规矩。
5. ``readable=False`` 只表示「本次读取本身失败」（页面关闭/执行上下文销毁/
   evaluate 抛错）；「读到了但字段未知」是 readable=True + 字段 None，两者
   严格区分——状态机对前者进确认态，对后者走字段缺失路径。
6. ``evidence`` 体积有界：每条来源只留命中片段/关键原文（每字符串截 ~120
   字符），不放整棵对象树。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

# 季/集坐标的合法来源（source 字段取值；新增来源在这里登记，状态机按来源分置信级）
VOD_SOURCES = (
    "player_api",       # 站点内部播放器对象（netflix.appContext / disney fiber）
    "dom_video_title",  # 播放器标题文本解析（多语言模式命中）
    "inventory",        # 站点清单/hero（aws 季页集入口体系）
    "url",              # 播放页 URL 的内容 id（身份兜底，无坐标）
)

# duration 的已知占位值（秒）：HBO 起播瞬间的 100 小时元数据
DURATION_PLACEHOLDER_SECONDS = {360000.0}


def duration_usable(seconds: float | None) -> float | None:
    """时长归一：None/非有限/占位值一律 None（调用方不重复判）。"""
    if seconds is None or not math.isfinite(seconds):
        return None
    if any(abs(seconds - placeholder) < 1e-6 for placeholder in DURATION_PLACEHOLDER_SECONDS):
        return None
    return seconds


@dataclass(frozen=True)
class VodInfo:
    """一次读取得到的结构化播放信息。

    ``source`` 是**坐标（season/episode）的主来源**；坐标未知时降级为
    ``content_id`` 的来源。其余字段的来源逐项记在 ``evidence`` 里。
    """

    readable: bool
    source: str
    content_id: str | None = None
    series_title: str | None = None
    season: int | None = None
    episode: int | None = None
    episode_title: str | None = None
    duration_seconds: float | None = None
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def coordinates(self) -> tuple[int | None, int | None]:
        """(季, 集) 坐标；任一为 None 即不能参与坐标比对。"""
        return (self.season, self.episode)

    def coordinates_known(self) -> bool:
        """坐标是否完整（两轴都有值）。"""
        return self.season is not None and self.episode is not None

    def to_payload(self) -> dict[str, Any]:
        """事件/调试载荷形状（与 normalize_media 的输入字段名对齐）。"""
        return {
            "readable": self.readable,
            "source": self.source,
            "content_id": self.content_id,
            "series_title": self.series_title,
            "season": self.season,
            "episode": self.episode,
            "episode_title": self.episode_title,
            "duration_seconds": self.duration_seconds,
        }
