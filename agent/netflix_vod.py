"""Netflix 的 VOD 播放信息获取：三路只读来源合并成 ``VodInfo``（契约见 ``vod_info``）。

坐标来源的置信序（契约 ``VOD_SOURCES``）：

1. ``player_api``：``window.netflix.appContext.state.playerApp.getAPI().videoPlayer``
   → ``getAllPlayerSessionIds()``（会话 id 形如 ``watch-9c7192d0-…``，实机见过）→
   ``getVideoPlayerBySessionId(sid)``（同一链路已被 ``providers`` 的 seek 与
   ``tools/probe_netflix_player_seek.py`` 实测可用）。对 player 对象做**有界普查**
   （自身属性一层、函数只记名字、字符串截 120、数组截 8），找 season/episode/title
   元数据字段；``getMovieId()`` 顺带调用与 URL id 交叉验证——内容身份仍只认 URL
   （``netflix_episodes`` 模块头的既定规矩：站点内部接口不单独当判据）。player 对象
   上是否真有这些字段**待实机**（``tools/probe_netflix_vod.py`` 为此而设），所以键名
   白名单从严：不含任何带 id 的键（videoMetadata 里的 ``currentEpisode`` 是集的
   视频 id，不是集号）。
2. ``dom_video_title``：``[data-uia="video-title"]`` 的 innerText 多语言解析。实测样本
   （``tools/probe_netflix_next.py``，2026-11）：「降世神通：最後的氣宗第 7 集：支離破碎」
   = 剧名 + 第 N 集 + 集标题。注意**该元素不是常驻 DOM**：控件栏被收回时读不到
   （实测 walk 循环必须先唤出控件再读标题）——读不到不是错误，坐标降级到 URL 兜底。
3. ``url``：``/watch/<id>`` 的内容 id（复用 ``netflix_episodes.watch_id``，原生事实）。

边界：**不实现 ``read_vod_deep``**。剧集面板（``control-episodes``）的集清单要先把
面板打开才读得到，那是页面动作，超出零动作 ``read_vod`` 的边界（契约规则 1）；
且实测该面板里没有 ``a[href*="/watch/"]``，本模块不从这里推「下一集」。

duration：``document.querySelector('video')`` 的 duration，经 ``vod_info.duration_usable``
过滤占位值（HBO 360000 / MSE Infinity / NaN）。
"""

from __future__ import annotations

import math
import re
from typing import Any

from netflix_episodes import page_url, watch_id
from vod_info import VodInfo, duration_usable

# 标题读取：与 netflix_episodes.TITLE_JS 同一选择器，但截 120（契约规则 6 的证据
# 上限；TITLE_JS 截 80 是人工事件日志的口径，两处用途不同，不共用常数）。
TITLE_READ_JS = r"""() => {
  const el = document.querySelector('[data-uia="video-title"]');
  return el ? (el.innerText || '').replace(/\s+/g, ' ').trim().slice(0, 120) : null;
}"""

# duration 只读：Infinity/NaN 过不了 JSON 序列化，用字符串标记带回，Python 侧统一走
# duration_usable（占位值过滤只有一份实现，契约规则 4）。
DURATION_JS = r"""() => {
  const v = document.querySelector('video');
  if (!v) return {found: false, duration: null};
  const d = v.duration;
  return {found: true, duration: (typeof d === 'number' && isFinite(d)) ? d : String(d)};
}"""

# player 对象有界普查（只读；reason 命名沿用 providers 的 NETFLIX_PLAYER_SEEK_JS，
# 排查时两边日志可直接对照）。数组元素若还是对象/数组只记形状，避免整棵树回显。
PLAYER_CENSUS_JS = r"""() => {
  const out = {found: false, reason: null, session_ids: []};
  try {
    const app = window.netflix && window.netflix.appContext;
    if (!app) return {...out, reason: 'no_netflix_app_context'};
    const playerApp = app.state && app.state.playerApp;
    const api = playerApp && typeof playerApp.getAPI === 'function' ? playerApp.getAPI() : null;
    const videoPlayer = api && api.videoPlayer;
    if (!videoPlayer) return {...out, reason: 'no_video_player_api'};
    const ids = typeof videoPlayer.getAllPlayerSessionIds === 'function'
      ? videoPlayer.getAllPlayerSessionIds() : [];
    out.session_ids = ids.slice(0, 8);
    if (!ids.length) return {...out, reason: 'no_player_session'};
    const player = videoPlayer.getVideoPlayerBySessionId(ids[0]);
    if (!player) return {...out, reason: 'no_player_for_session'};
    out.found = true;
    out.session_used = String(ids[0]).slice(0, 60);
    const functions = [], strings = {}, scalars = {}, arrays = {}, objects = {};
    const room = (dict, limit) => Object.keys(dict).length < limit;
    let scanned = 0;
    for (const key of Object.keys(player)) {
      if (scanned++ >= 200) { out.scanned_truncated = true; break; }
      let value;
      try { value = player[key]; } catch (e) { continue; }
      const kind = typeof value;
      if (value === undefined || kind === 'symbol') continue;
      if (kind === 'function') { if (functions.length < 60) functions.push(key); }
      else if (kind === 'string' || kind === 'bigint') {
        if (room(strings, 12)) strings[key] = String(value).slice(0, 120);
      } else if (Array.isArray(value)) {
        if (room(arrays, 6)) arrays[key] = value.slice(0, 8).map((item) => {
          const k = typeof item;
          if (item === null || k === 'string' || k === 'number' || k === 'boolean') {
            return k === 'string' ? item.slice(0, 120) : item;
          }
          if (Array.isArray(item)) return 'array(' + item.length + ')';
          return 'object{' + Object.keys(item).slice(0, 8).join(',') + '}';
        });
      } else if (value !== null && kind === 'object') {
        if (room(objects, 8)) objects[key] = Object.keys(value).slice(0, 8).join(',');
      } else if (room(scalars, 20)) { scalars[key] = value; }
    }
    out.functions = functions;
    out.strings = strings;
    out.scalars = scalars;
    out.arrays = arrays;
    out.objects = objects;
    if (typeof player.getMovieId === 'function') {
      try { out.movie_id = String(player.getMovieId()); }
      catch (e) { out.movie_id_error = String(e && e.name).slice(0, 60); }
    }
    return out;
  } catch (e) {
    return {...out, reason: String((e && e.name) || e).slice(0, 120)};
  }
}"""

# 视频元数据提取（实机确认 2026-11-15，降世神通 T1）：元数据不在 player 对象上
# （普查只有 60 个函数、0 字符串/标量），而在 videoPlayer 模块：
# ``getVideoMetadata(<movieId>)`` 返回完整季×集树——``video.title``（剧名）、
# ``video.currentEpisode``（当前集 watch id）、``_seasons[]._season.seq``（季号）×
# ``_seasons[]._episodes[]._video.{id, seq, title, runtime}``（集 id/集号/集标题/
# 该集时长秒）。在树里按 currentEpisode 匹配即得精确 (季, 集) 坐标。
METADATA_JS = r"""() => {
  const out = {found: false, reason: null};
  try {
    const app = window.netflix && window.netflix.appContext;
    const playerApp = app && app.state && app.state.playerApp;
    const api = playerApp && typeof playerApp.getAPI === 'function' ? playerApp.getAPI() : null;
    const videoPlayer = api && api.videoPlayer;
    if (!videoPlayer) return {...out, reason: 'no_video_player_api'};
    if (typeof videoPlayer.getVideoMetadata !== 'function')
      return {...out, reason: 'no_getVideoMetadata'};
    const ids = typeof videoPlayer.getAllPlayerSessionIds === 'function'
      ? videoPlayer.getAllPlayerSessionIds() : [];
    if (!ids.length) return {...out, reason: 'no_player_session'};
    const player = videoPlayer.getVideoPlayerBySessionId(ids[0]);
    if (!player) return {...out, reason: 'no_player_for_session'};
    const movieId = typeof player.getMovieId === 'function'
      ? String(player.getMovieId()) : null;
    const meta = videoPlayer.getVideoMetadata(movieId);
    if (!meta) return {...out, reason: 'metadata_null', movie_id: movieId};
    const video = (meta._metadataObject && meta._metadataObject.video) || meta._video || {};
    const seasons = meta._seasons || [];
    const currentId = video.currentEpisode != null
      ? String(video.currentEpisode) : movieId;
    out.found = true;
    out.movie_id = movieId;
    out.series_title = typeof video.title === 'string' ? video.title.slice(0, 120) : null;
    out.show_id = video.id != null ? String(video.id) : null;
    out.video_type = typeof video.type === 'string' ? video.type : null;
    out.current_episode_id = currentId;
    let match = null;
    for (let s = 0; s < seasons.length && !match; s++) {
      const seasonObj = seasons[s] && seasons[s]._season;
      const episodes = (seasons[s] && seasons[s]._episodes) || [];
      for (let e = 0; e < episodes.length; e++) {
        const v = episodes[e] && episodes[e]._video;
        if (!v) continue;
        if (String(v.id) === currentId || String(v.episodeId) === currentId) {
          match = {
            season: seasonObj && typeof seasonObj.seq === 'number' ? seasonObj.seq : null,
            episode: typeof v.seq === 'number' ? v.seq : null,
            episode_title: typeof v.title === 'string' ? v.title.slice(0, 120) : null,
            episode_id: String(v.id),
            runtime_seconds: typeof v.runtime === 'number' ? v.runtime : null,
          };
          break;
        }
      }
    }
    out.matched_episode = match;
    out.tree = {
      season_count: seasons.length,
      episode_counts: seasons
        .map((s) => ((s && s._episodes) || []).length).slice(0, 12),
    };
    return out;
  } catch (e) {
    return {...out, reason: String((e && e.name) || e).slice(0, 120)};
  }
}"""

# 多语言集/季标记（契约规则 3：UI 实测繁中 + 西语，模式必须跨市场）。命中才给坐标；
# 一个都不命中 → 坐标 None 且 series_title None（电影标题与剧集标题在无标记文本里
# 无法区分，不猜，整段原文只进 evidence）。
_EPISODE_PATTERNS = (
    re.compile(r"第\s*(\d{1,4})\s*[集话話]"),                          # 繁/简「第 N 集」
    re.compile(r"\b(?:Episode|Ep\.?)\s*(\d{1,4})\b", re.IGNORECASE),   # en
    re.compile(r"\bCap[ií]tulo\s*(\d{1,4})\b", re.IGNORECASE),         # es
    re.compile(r"\bEpisodio\s*(\d{1,4})\b", re.IGNORECASE),            # es
)
_SEASON_PATTERNS = (
    re.compile(r"第\s*(\d{1,4})\s*季"),                                # 繁/简「第N季」
    re.compile(r"\bSeason\s*(\d{1,4})\b", re.IGNORECASE),              # en
    re.compile(r"\bTemporada\s*(\d{1,4})\b", re.IGNORECASE),           # es
)
# 缩写族（T1 E6 / T1E6 / S1:E6 / S1 E6 / S1E6）：季集同在一处，一条正则同时拿两轴。
_SEASON_EPISODE_PATTERNS = (
    re.compile(r"\bT\s*(\d{1,3})\s*E\s*(\d{1,4})\b", re.IGNORECASE),
    re.compile(r"\bS\s*(\d{1,3})\s*[:：]?\s*E\s*(\d{1,4})\b", re.IGNORECASE),
)

# 标记与正文之间的分隔符（集标题取标记之后、剥掉这些；剧名取标记之前、剥掉尾部）。
_SEPARATORS = " \t：:·|—–-,"

# 普查键名白名单（normalize 成小写去非字母后比较）。是否真有这些键待实机；从严是
# 为了不猜：数字键不接受 id 类命名（currentEpisode 在 videoMetadata 里是视频 id）。
_CENSUS_SEASON_KEYS = {"season", "seasonnum", "seasonnumber", "currentseason"}
_CENSUS_EPISODE_KEYS = {"episode", "episodenum", "episodenumber"}
_CENSUS_SERIES_KEYS = {"seriestitle", "showtitle"}
_CENSUS_EPISODE_TITLE_KEYS = {"episodetitle", "episodename"}
_AXIS_MIN, _AXIS_MAX = 1, 9999

_DURATION_MARKERS = {"Infinity": math.inf, "-Infinity": -math.inf, "NaN": math.nan}


def _axis(value: Any) -> int | None:
    """普查值 → 合法季/集号（整数、1..9999）；形状不对返回 None（不猜）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if not isinstance(value, int):
        return None
    return value if _AXIS_MIN <= value <= _AXIS_MAX else None


def parse_video_title(text: str | None) -> dict[str, Any]:
    """解析播放器标题 → {season, episode, series_title, episode_title, matched}。

    结构假设来自实测样本「降世神通：最後的氣宗第 7 集：支離破碎」：剧名在标记前
    （剧名自身可含「：」，所以不能先按冒号切）、集标题在标记后。任何标记都不命中
    → 四个字段全 None、matched 为空（电影标题无从区分，不猜）。
    """
    unknown = {"season": None, "episode": None, "series_title": None,
               "episode_title": None, "matched": []}
    if not isinstance(text, str) or not text.strip():
        return unknown
    cleaned = " ".join(text.split())
    spans: dict[tuple[int, int], None] = {}  # 有序去重的命中片段（进 evidence）
    season: int | None = None
    episode: int | None = None

    def collect(pattern: re.Pattern[str], group: int, axis: str) -> None:
        nonlocal season, episode
        for match in pattern.finditer(cleaned):
            value = _axis(int(match.group(group)))
            if value is None:
                continue
            spans[(match.start(), match.end())] = None
            if axis == "season" and season is None:
                season = value
            elif axis == "episode" and episode is None:
                episode = value

    for pattern in _SEASON_EPISODE_PATTERNS:
        collect(pattern, 1, "season")
        collect(pattern, 2, "episode")
    for pattern in _SEASON_PATTERNS:
        collect(pattern, 1, "season")
    for pattern in _EPISODE_PATTERNS:
        collect(pattern, 1, "episode")

    if season is None and episode is None:
        return unknown
    first_start = min(start for start, _ in spans)
    last_end = max(end for _, end in spans)
    series = cleaned[:first_start].rstrip(_SEPARATORS).strip()
    tail = cleaned[last_end:].lstrip(_SEPARATORS).strip()
    return {
        "season": season,
        "episode": episode,
        "series_title": series[:120] or None,
        "episode_title": tail[:120] or None,
        "matched": [cleaned[start:end][:40] for start, end in sorted(spans)][:8],
    }


def coords_from_census(census: Any) -> dict[str, Any]:
    """从 player 普查结果里找坐标（键名白名单 + 数值形状双闸）；找不到全 None。"""
    unknown = {"season": None, "episode": None, "series_title": None,
               "episode_title": None, "matched": []}
    if not isinstance(census, dict) or not census.get("found"):
        return unknown
    found: dict[str, Any] = {}
    matched: list[str] = []
    for section in ("scalars", "strings"):
        bucket = census.get(section)
        if not isinstance(bucket, dict):
            continue
        for key, value in bucket.items():
            normalized = re.sub(r"[^a-z]", "", str(key).lower())
            if normalized in _CENSUS_SEASON_KEYS and "season" not in found:
                number = _axis(value)
                if number is not None:
                    found["season"] = number
                    matched.append(f"{key}={value}")
            elif normalized in _CENSUS_EPISODE_KEYS and "episode" not in found:
                number = _axis(value)
                if number is not None:
                    found["episode"] = number
                    matched.append(f"{key}={value}")
            elif normalized in _CENSUS_SERIES_KEYS and "series_title" not in found:
                if isinstance(value, str) and value.strip():
                    found["series_title"] = value.strip()[:120]
                    matched.append(f"{key}={value.strip()[:40]}")
            elif normalized in _CENSUS_EPISODE_TITLE_KEYS and "episode_title" not in found:
                if isinstance(value, str) and value.strip():
                    found["episode_title"] = value.strip()[:120]
                    matched.append(f"{key}={value.strip()[:40]}")
    return {"season": found.get("season"), "episode": found.get("episode"),
            "series_title": found.get("series_title"),
            "episode_title": found.get("episode_title"),
            "matched": matched[:8]}


def coords_from_metadata(payload: Any) -> dict[str, Any]:
    """从 ``METADATA_JS`` 的返回里取坐标（实机确认的季×集树匹配结果）。

    坐标只认 ``matched_episode``（JS 侧已按 currentEpisode 匹配过）；季集号再过
    一次数值双闸。电影（video_type=movie，树里匹配不到）→ 坐标 None，剧名仍取
    ``video.title``。runtime 是该集元数据时长，与 video 元素时长互为交叉验证。
    """
    unknown = {"season": None, "episode": None, "series_title": None,
               "episode_title": None, "runtime_seconds": None, "matched": []}
    if not isinstance(payload, dict) or not payload.get("found"):
        return unknown
    series = payload.get("series_title")
    result = dict(unknown)
    result["series_title"] = series if isinstance(series, str) and series.strip() else None
    match = payload.get("matched_episode")
    if not isinstance(match, dict):
        return result
    matched: list[str] = []
    season = _axis(match.get("season"))
    episode = _axis(match.get("episode"))
    if season is not None:
        matched.append(f"season.seq={match.get('season')}")
    if episode is not None:
        matched.append(f"episode.seq={match.get('episode')}")
    if match.get("episode_id") is not None:
        matched.append(f"episode_id={match.get('episode_id')}")
    title = match.get("episode_title")
    runtime = match.get("runtime_seconds")
    return {"season": season, "episode": episode,
            "series_title": result["series_title"],
            "episode_title": title if isinstance(title, str) and title.strip() else None,
            "runtime_seconds": float(runtime) if isinstance(runtime, (int, float))
            and not isinstance(runtime, bool) else None,
            "matched": matched[:8]}


def _census_summary(census: Any) -> dict[str, Any]:
    """普查结果的证据摘要（契约规则 6：只留形状与命中，不带整棵对象树）。"""
    if not isinstance(census, dict):
        return {"found": False, "reason": "not_a_dict", "session_ids": []}
    ids = census.get("session_ids")
    summary: dict[str, Any] = {
        "found": bool(census.get("found")),
        "reason": census.get("reason"),
        "session_ids": [str(i)[:60] for i in ids][:8] if isinstance(ids, list) else [],
    }
    if census.get("found"):
        summary["prop_counts"] = {
            section: len(census.get(section) or {})
            for section in ("functions", "strings", "scalars", "arrays", "objects")
        }
    return summary


def _duration_seconds(raw: Any) -> float | None:
    """duration 原始值 → float（Infinity/NaN 标记还原成非有限数，交给 duration_usable）。"""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        return _DURATION_MARKERS.get(raw)
    return None


def read_vod(page: Any) -> VodInfo:
    """零动作读取当前播放信息（契约规则 1：只有 page.evaluate 与 page.url 属性读）。

    契约规则 5：evaluate 抛错（页面关闭/上下文销毁）→ ``readable=False``，但已读到
    的来源照常带出；「读到了但字段未知」是 ``readable=True`` + 字段 None。
    """
    evidence: dict[str, Any] = {}
    failures: list[str] = []

    url = page_url(page)
    content_id = watch_id(url)
    evidence["url"] = {"id": content_id, "url": url}

    parsed_title = parse_video_title(None)
    try:
        raw_title = page.evaluate(TITLE_READ_JS)
    except Exception as exc:  # 页面关闭/执行上下文销毁：本次读取失败
        failures.append("video_title")
        evidence["video_title"] = {"error": exc.__class__.__name__}
    else:
        raw = raw_title.strip() if isinstance(raw_title, str) else None
        parsed_title = parse_video_title(raw)
        evidence["video_title"] = {"raw": raw[:120] if raw else None,
                                   "matched": parsed_title["matched"]}

    api = coords_from_metadata(None)
    try:
        metadata = page.evaluate(METADATA_JS)
    except Exception as exc:
        failures.append("player_api")
        evidence["player_api"] = {"error": exc.__class__.__name__}
    else:
        api = coords_from_metadata(metadata)
        if isinstance(metadata, dict):
            summary = {"found": bool(metadata.get("found")),
                       "reason": metadata.get("reason"),
                       "movie_id": metadata.get("movie_id"),
                       "video_type": metadata.get("video_type"),
                       "tree": metadata.get("tree"),
                       "matched": api["matched"]}
            movie_id = metadata.get("movie_id")
            if movie_id:
                # 交叉验证：getMovieId() 应等于 URL id；内容身份本身仍只认 URL
                summary["movie_id_matches_url"] = (
                    str(movie_id) == content_id) if content_id else None
            if api["runtime_seconds"] is not None:
                summary["runtime_seconds"] = api["runtime_seconds"]
            evidence["player_api"] = summary
        else:
            evidence["player_api"] = {"found": False, "reason": "not_a_dict"}

    duration_raw: Any = None
    try:
        duration_payload = page.evaluate(DURATION_JS)
    except Exception as exc:
        failures.append("duration")
        evidence["duration"] = {"error": exc.__class__.__name__}
    else:
        if isinstance(duration_payload, dict):
            duration_raw = duration_payload.get("duration")
        evidence["duration"] = {"raw": duration_raw}
    duration_seconds = duration_usable(_duration_seconds(duration_raw))

    if api["season"] is not None or api["episode"] is not None:
        source = "player_api"
    elif parsed_title["season"] is not None or parsed_title["episode"] is not None:
        source = "dom_video_title"
    else:
        source = "url"
    return VodInfo(
        readable=not failures,
        source=source,
        content_id=content_id,
        series_title=api["series_title"] or parsed_title["series_title"],
        season=api["season"] if api["season"] is not None else parsed_title["season"],
        episode=api["episode"] if api["episode"] is not None else parsed_title["episode"],
        episode_title=api["episode_title"] or parsed_title["episode_title"],
        duration_seconds=duration_seconds,
        evidence=evidence,
    )
