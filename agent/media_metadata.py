"""播放元数据（事件里的 ``media`` 对象）：四站同一个形状，未知字段为 ``null``。

为什么单独一个模块：``next_episode_ready`` 的 ``episode`` 只放**内容身份**（季/集号读不到
就省略，见 ``episode_continuity``），而标题、时长这类**描述性**字段各站来源不同 ——
Prime 是季页集卡片的 ``h3``（``3. Capítulo 3: …``）、Netflix 是播放器 ``[data-uia=video-title]``
（剧名+集号+集名拼成一个串）、Disney+ 是播放器标题栏的 ``T1:E4 集标题``（季集号+集标题）。
站点模块只负责把读到的原文放进
raw dict（页面知识留在站点模块），这里负责归一化成对外契约，宿主不必按 provider 分支。

契约（``docs/CONTINUOUS_EPISODE_MONITORING.md`` §4.1）：

- 固定 9 个键，**永远全部出现**；读不到就是 ``null`` —— ``null`` 表示「该站点读不到」，
  既不是 0 也不是空串，不能当判据；
- ``kind`` 只有 ``episode`` / ``movie`` / ``unknown``：**季/集号读不到不等于电影**，
  那种情况是 ``unknown``（Disney+ 的标题栏读不到季集号时、Netflix 的元数据树不可用时）；
- ``episode_title`` / ``display_title`` 是**站点原文**（Disney+ 的集标题是标题栏里季集标记
  **之后**那段），可能带「3. Capítulo 3:」这类前缀，
  也可能随市场语言变化 —— 与仓库「文案随语言变、不当判据」的规矩一致，这里不做解析；
- ``content_id`` 与事件里的 ``episode.detail_id`` **恒同值**（身份以状态机锚点为准，
  页面读数不得推翻）；
- ``source`` 记录这组值的读数来源（``aws_inventory`` / ``netflix_player_title`` /
  ``disneyplus_play_page`` / ``episode_anchor``），事后能判断某个字段为什么是 ``null``。

``season`` 的录制命名兜底（读不到写 1）**不在这里做**：那是事件载荷的命名标签
（宿主按 `<名>_T%d_E%d` 拼文件名，没有“未知”表示），由
``playback_worker._episode_payload`` 在调用前填好；本模块对任何未知字段仍写 ``null``。
"""

from __future__ import annotations

import math
from typing import Any

# 对外键顺序：既是契约也是 host 侧 struct 的顺序，改动会体现在 openapi/docs
MEDIA_KEYS = ("kind", "content_id", "series_title", "season", "episode",
              "episode_title", "display_title", "duration_seconds", "source")

KINDS = ("episode", "movie", "unknown")


def _text(value: Any) -> str | None:
    """规整为单行文本；非字符串/空白返回 None（不把数字和空串当标题）。"""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text or None


def _count(value: Any) -> int | None:
    """季/集号：只接受整数或整值浮点；bool 是 int 的子类，必须排除。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    return None


def _seconds(value: Any) -> float | None:
    """时长（秒）：有限数才收；``Infinity``/``NaN``/bool 一律 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return round(number, 3)


def _first(primary: Any, fallback: Any, *, cast: Any) -> Any:
    """取第一个可用的读数；不用 ``or`` 串联，避免把 0 当缺值。"""
    value = cast(primary)
    return value if value is not None else cast(fallback)


def normalize_media(
    raw: dict[str, Any] | None = None,
    *,
    content_id: str | None = None,
    season: int | None = None,
    episode: int | None = None,
    duration_seconds: float | None = None,
    source: str = "unknown",
) -> dict[str, Any]:
    """把站点模块读到的原文归一化成事件载荷里的 ``media``。

    优先级按字段性质分两类（不是统一规则）：

    - **身份**（``season``/``episode``/``content_id``）以 worker 传入的状态机锚点为准：
      它们必须与 ``episode`` 对象逐字一致，页面读数不能推翻（否则宿主会拿到两个不同的
      集身份）。锚点读不到时才用站点原文（给将来能读季集号的站点留位）。
    - **描述字段**（标题、时长）以站点原文为准：页面读数比 worker 的副本更新；
      worker 只负责兜底（时长从落地后读到的正片时长补）。
    全部读不到时仍然是完整的 9 键对象。
    """
    raw = raw if isinstance(raw, dict) else {}
    number = _first(season, raw.get("season"), cast=_count)
    episode_number = _first(episode, raw.get("episode"), cast=_count)
    kind = _text(raw.get("kind"))
    if kind not in KINDS:
        # 集号读不到就不猜「电影」：unknown 才是「不知道」的诚实取值
        kind = "episode" if number is not None and episode_number is not None else "unknown"
    return {
        "kind": kind,
        "content_id": _first(content_id, raw.get("content_id"), cast=_text),
        "series_title": _text(raw.get("series_title")),
        "season": number,
        "episode": episode_number,
        "episode_title": _text(raw.get("episode_title")),
        "display_title": _text(raw.get("display_title")),
        "duration_seconds": _first(raw.get("duration_seconds"), duration_seconds,
                                  cast=_seconds),
        "source": _first(raw.get("source"), source, cast=_text) or "unknown",
    }
