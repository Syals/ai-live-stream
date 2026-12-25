"""播放站点适配（provider）注册表：把站点差异收敛到一处。

`playback_worker.py` 原先硬编码 Prime Video：入口 URL、详情页 URL 判据、登录页标记、
播放器探针、播放入口匹配、进度条定位全部写死。这里改成按 provider 取值，调用方
（Worker / HTTP / CLI）只传 ``provider`` 与可选 ``url``。

新增站点时改这个文件，不要在各脚本里另写一套判据。

- ``aws``  = Prime Video（Chrome / Edge，app 或 web 窗口）；行为与改造前完全一致。
- ``hbo``  = HBO Max（Edge，web 窗口）。详情页有稳定的 ``[data-testid=play_button]``
  （实测点击可启动正片，页面切到 ``/video/watch/<id>``），自动播放可行；但人工选剧
  仍是当前默认流程，因此 ``auto_play`` 暂为 False（见 AGENTS.md）。
- ``netflix`` = Netflix（Edge，web 窗口）。打开 browse 后等待人工登录、选片并点播放；
  仅在 ``/watch/<id>`` 正片页确认与监控，不猜测播放入口。
- ``disneyplus`` = Disney+（Edge，web 窗口）。详情页 ``/[locale/]browse/entity-<uuid>``、
  播放页 ``/[locale/]play/<uuid>``（另有横幅给出的 ``movies|series/<slug>/<id>``、``video/<id>``），
  登录页 ``/identity/login``。与 HBO/Netflix 同构：人工登录、选片、点播放，脚本只做只读确认与后续控制。
  实测两条差异（见 AGENTS.md 的 Disney+ 一节）：正片 ``<video>`` 是 MSE 流、``duration`` 为
  ``Infinity``（靠 ``videoWidth`` 与文件内序位识别）；内容时间在
  ``timeline.info.playheadPositionMs``，与 ``currentTime`` 分离。
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import urlparse

from aws_vod import read_vod as aws_read_vod
from disneyplus_episodes import advance_episode as advance_disneyplus_episode
from disneyplus_episodes import content_segments as disneyplus_content_segments
from disneyplus_episodes import play_id as disneyplus_play_id
from disneyplus_vod import read_vod as disneyplus_read_vod
from media_probe import feature_time as media_feature_time
from media_probe import feature_video, identify, read_player
from netflix_episodes import advance_episode as advance_netflix_episode
from netflix_episodes import page_url as netflix_page_url
from netflix_episodes import resolve_selection as netflix_resolve_selection
from netflix_vod import read_vod as netflix_read_vod
from netflix_episodes import watch_id as netflix_watch_id
from playback_errors import CommandError
from playback_recovery import safe_url
from playwright.sync_api import Error as PlaywrightError
from win_fullscreen import focus_unique_chrome_window
from pv_episodes import advance_episode as advance_prime_episode
from pv_episodes import canonical_entry_url, confirm_swapped_episode
from pv_episodes import entry_detail_id as prime_entry_detail_id
from pv_episodes import read_inventory_for_hero as read_prime_inventory
from pv_episodes import resolve_selection as resolve_prime_selection
from pv_page import (
    dismiss_consent,
    feature_state,
    read_state,
    signed_out,
)
from pv_page import feature_time as prime_feature_time

PROVIDER_AWS = "aws"
PROVIDER_HBO = "hbo"
PROVIDER_NETFLIX = "netflix"
PROVIDER_DISNEYPLUS = "disneyplus"
DEFAULT_PROVIDER = PROVIDER_AWS


def _domain_matches(hostname: str, needed: tuple[str, ...]) -> bool:
    """子域匹配：``play.hbomax.com`` 命中 ``hbomax.com``，``evil-hbomax.com`` 不命中。"""
    return any(hostname == domain or hostname.endswith("." + domain) for domain in needed)


AWS_DOMAINS = ("primevideo.com",)
HBO_DOMAINS = ("hbomax.com", "max.com")
NETFLIX_DOMAINS = ("netflix.com",)
# Disney+ 的路径首段可能是市场/语言前缀（``es-es``、``es-419``、``en-gb``），判据先跳过
# locale 段再看内容段。``browse/entity-<uuid>`` 是已选定条目，``browse/page-<uuid>`` 是目录页。
DISNEYPLUS_DOMAINS = ("disneyplus.com",)
DISNEYPLUS_CONTENT_SEGMENTS = ("video", "movies", "series", "play")
DISNEYPLUS_SIGNED_OUT_PREFIXES = ("login", "signup", "identity")
# 详情页与播放页的路径前缀（实测来自 hbomax 首页链接普查）
HBO_CONTENT_PREFIXES = ("show", "movie", "video/watch", "topical", "mini-series")


def _aws_is_target_url(url: str) -> bool:
    """Prime Video 详情页判据：主机属于 primevideo.com 且路径含 ``/detail/``。"""
    parsed = urlparse(url)
    return _domain_matches((parsed.hostname or "").lower(), AWS_DOMAINS) and "/detail/" in parsed.path


def _hbo_is_target_url(url: str) -> bool:
    """HBO 详情/播放页判据。

    只查主机是不够的：``/home``、``/settings`` 也会被当成「已选定剧集」，
    调用方在首页误调 monitor/start 会报「没有播放器」（误导），而不是
    「请先选一个剧集」。实测首页上的详情页前缀有 ``show`` / ``movie`` /
    ``topical`` / ``mini-series``；播放页是 ``video/watch``。

    登录/注册类路径显式排除，它们同样落在同一主机上。
    """
    parsed = urlparse(url)
    if not _domain_matches((parsed.hostname or "").lower(), HBO_DOMAINS):
        return False
    path = parsed.path.rstrip("/")
    if any(part in path for part in ("login", "signup", "signin", "reset")):
        return False
    return any(path.startswith(f"/{prefix}/") for prefix in HBO_CONTENT_PREFIXES)


def _netflix_is_target_url(url: str) -> bool:
    """Netflix 目标页判据：netflix.com 下的 ``/watch/<id>`` 正片页。"""
    parsed = urlparse(url)
    return _domain_matches((parsed.hostname or "").lower(), NETFLIX_DOMAINS) \
        and parsed.path.startswith("/watch/")


# 市场/语言前缀（两字母国家码，可选带地区码 es-419 / en-gb / pt-br）的解析在
# ``disneyplus_episodes``：切集适配器也要解析播放页 URL，那边是叶子模块。


def _disneyplus_segments(url: str) -> list[str]:
    """取 Disney+ 路径段；首段是市场/语言 locale（如 es-419）时跳过它。

    实现放在叶子模块 ``disneyplus_episodes``：切集适配器也要解析播放页 URL，
    而它 import 本模块会成环。这里保留同名入口，调用方不必知道段解析搬到了哪。
    """
    return disneyplus_content_segments(url)


def _disneyplus_is_target_url(url: str) -> bool:
    """Disney+ 目标页判据：已选定条目的详情页或正片播放页。

    真实链接形态（本机 Edge profile 的 history 实测 + 公开抓取）：
    详情页 ``/browse/entity-<uuid>``、播放页 ``/play/<uuid>``，均带 ``es-es`` 一类市场前缀；
    横幅入口还会给出 ``/movies/<slug>/<id>``、``/series/<slug>/<id>``、``/video/<id>``。
    首页 ``/``、目录页 ``/browse/page-<uuid>``、登录页 ``/identity/login`` 都不算目标。
    """
    if not _domain_matches((urlparse(url).hostname or "").lower(), DISNEYPLUS_DOMAINS):
        return False
    parts = _disneyplus_segments(url)
    if not parts:
        return False
    head = parts[0]
    # 登录/注册类路径与内容页同主机，必须显式排除
    if head in DISNEYPLUS_SIGNED_OUT_PREFIXES:
        return False
    if head in DISNEYPLUS_CONTENT_SEGMENTS:
        return len(parts) >= 2
    if head == "browse":
        # entity- 是已选定条目，page- 是目录页
        return len(parts) >= 2 and parts[1].startswith("entity-")
    return False


def _disneyplus_is_signed_out(state: dict[str, Any]) -> bool:
    """Disney+ 登录页是 ``/identity/login/enter-email``；SPA 不返回可用的按钮文案。"""
    url = str((state or {}).get("url") or "")
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname.startswith(("auth.", "identity.")):
        return True
    parts = _disneyplus_segments(url)
    return bool(parts) and parts[0] in DISNEYPLUS_SIGNED_OUT_PREFIXES


def _aws_is_signed_out(state: dict[str, Any]) -> bool:
    """未登录判据：复用 pv_page 的按钮文案标记（与 HBO/Netflix 的路径判据不同）。"""
    return signed_out(state)


def _hbo_is_signed_out(state: dict[str, Any]) -> bool:
    """HBO 的 SPA 不返回亚马逊那套按钮标签，登录判据只能看主机与路径。"""
    url = str((state or {}).get("url") or "")
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    hostname = (parsed.hostname or "").lower()
    if hostname.startswith("auth."):
        return True
    return "/login" in parsed.path or "/signin" in parsed.path


def _netflix_is_signed_out(state: dict[str, Any]) -> bool:
    """Netflix 登录在独立路径；登录过程由用户完成，Worker 不填凭据。"""
    url = str((state or {}).get("url") or "")
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return _domain_matches((parsed.hostname or "").lower(), NETFLIX_DOMAINS) \
        and parsed.path.startswith("/login")


def _no_consent(page: Any) -> None:
    """人工模式不点 Cookie 或播放入口。"""


def _aws_feature_duration(feature: dict[str, Any]) -> float | None:
    """从 Prime 快照的正片字段取时长（Prime 用 ``dur`` 字段名）。"""
    return feature.get("dur")


def _media_feature_duration(feature: dict[str, Any]) -> float | None:
    """从 media 探针快照的正片字段取时长（media 探针用 ``duration`` 字段名）。"""
    return feature.get("duration")


def _aws_player_error(state: dict[str, Any] | None) -> str | None:
    """Prime 快照里的媒体元素错误（``video.error`` 的 code:message）。"""
    return (state or {}).get("error")


def _aws_content_error(state: dict[str, Any] | None) -> str | None:
    """Prime 快照里的页面级内容错误文案（如 'Vídeo no disponible'）。"""
    return (state or {}).get("playerMessage")


def _media_player_error(state: dict[str, Any] | None) -> str | None:
    """media 探针快照里的媒体错误：带 frame 序号，多 video 时取第一个报错的。"""
    for video in (state or {}).get("videos") or []:
        if video.get("error"):
            return f"frame{video['frame']} {video['error']}"
    return None


def _media_content_error(state: dict[str, Any] | None) -> str | None:
    """media 探针快照里的页面级错误文案（如 'no disponible' 类提示）。"""
    return (state or {}).get("contentError")


def _media_snapshot_unreadable(state: dict[str, Any] | None) -> bool:
    """所有 frame 都读不到时，这是「页面在切上下文」，不是「没有播放器」。"""
    if state is None:
        return True
    return bool(state.get("frameErrors")) and not state.get("videos")


def _never_unreadable(state: dict[str, Any] | None) -> bool:
    """AWS 的快照永远不标记为「不可读」（Prime 快照无 frameError 概念）。"""
    return state is None


@dataclass(frozen=True)
class EpisodeControls:
    """切集时站点模块可用的播放控制（实现在 worker）。

    分工：站点模块只决定「按哪里 / 点哪个按钮 / 导航到哪」，播放状态怎么切由 worker
    统一实现（它是唯一向 provider 钩子校验读数的地方，禁盲 toggle 的规则也只在那里）。
    """

    # 正在播的正片（未暂停、未静音、有画面且时长 > 300 秒）；没有则 None
    playing: Callable[[Any], dict[str, Any] | None]
    # 暂停正片并返回暂停位置（确认失败抛 CommandError）
    pause: Callable[[Any], float | None]
    # Escape 关播放器覆盖层（仅 Prime 有这种覆盖层）
    close_player: Callable[[Any], None]
    # 等正片推进（含「页面切换期空探针」的容忍）
    wait_advance: Callable[..., dict[str, Any]]
    # 真实移动指针唤出被站点收回的控件（Netflix 读「下一集」控件前必须做）
    reveal: Callable[[Any], None]
    # 是否已请求取消（宿主 stop/close 会置位）：站点模块在每步导航前检查，避免
    # 「拍内切集做了一半导航 → stop 让位 → stop 内补做从头再导一遍」的双重重载
    cancelled: Callable[[], bool] | None = None


@dataclass(frozen=True)
class EpisodeAdapter:
    """片尾切集的站点页面动作（一个站点一套）。

    ``advance`` 的签名统一为
    ``advance(page, controls, *, pause, previous_id, season_url, detail_url, target_url,
    started_label)``
    → ``{"anchor": {...}, "position_seconds": float|None, "mechanism": str,
    "media": {...}}``；``media`` 与 ``duration_seconds`` 可选（读不到就不给，worker 用锚点
    与落地时长兜底，最后经 ``media_metadata.normalize_media`` 归一化成固定形状）。
    失败一律抛 ``playback_errors.CommandError``（worker 翻译成人工事件与错误码）。
    拿不到下一集时报 ``no_next_episode``。

    **这个签名是契约**：worker 总是传满全部关键字参数，量个站点没用到也必须接收
    （实测2026-11-12：``started_label`` 只加到了 Prime 的适配器，Netflix 片尾切集
    直接报 ``TypeError: advance_episode() got an unexpected keyword argument
    'started_label'``，下一集永远起不来）。契约由
    ``tests/test_providers.py::EpisodeAdapterSignatureTest`` 守住。
    """

    advance: Callable[..., dict[str, Any]]
    # 确认「监控中换了内容」是否为站点连播到期望的下一集（只读；pv_episodes.
    # confirm_swapped_episode 的签名）。None = 该站点没有确认手段（netflix/
    # disneyplus 的身份在 URL、hbo 无切集流程），恢复路径只能交人工。
    confirm_swap: Callable[..., dict[str, Any]] | None = None


def _netflix_content_identity(state: dict[str, Any] | None) -> str | None:
    """Netflix 内容身份 = ``/watch/<id>`` 的 id；站点自己切集时它会变（实测无缝连播）。"""
    return netflix_watch_id(str((state or {}).get("url") or ""))


def _disneyplus_content_identity(state: dict[str, Any] | None) -> str | None:
    """Disney+ 内容身份 = 播放页 ``/[locale/]play/<uuid>`` 的 uuid。

    与 Netflix 同构：站点自己换集时 URL 会变，这就是切集的直接证据（比读播放器
    内容信息快一拍）。**不要按 ``contextId`` 排除**：实测点「下一集」与片尾拖动
    都会落到同一个新 uuid，区别只是 contextId 记录的是触发事件（infoblock 等）；
    那个 uuid 就是新一集的播放页，不是另一条内容。
    URL 若不随集变化（形态未实测），切集动作另有「换源」兜底判据
    （``disneyplus_episodes.wait_for_new_episode``）。
    """
    return disneyplus_play_id(str((state or {}).get("url") or ""))


_PRIME_EPISODES = EpisodeAdapter(advance=advance_prime_episode,
                               confirm_swap=confirm_swapped_episode)
_NETFLIX_EPISODES = EpisodeAdapter(advance=advance_netflix_episode)
_DISNEYPLUS_EPISODES = EpisodeAdapter(advance=advance_disneyplus_episode)


@dataclass(frozen=True)
class Provider:
    """一个站点的全部差异。``read_state``/``feature_state`` 决定后续监控判据。"""

    id: str
    label: str
    # 打开浏览器时加载的入口页
    home_url: str
    # 该 provider 认可的站点域名（用于阻拦把别的站点 URL 传错 provider）
    host_domains: tuple[str, ...]
    # 该 provider 允许的窗口模式；hbo 只走 web 窗口（人工登录需要地址栏与标签页）
    launch_modes: tuple[str, ...]
    # 该 provider 允许的浏览器渠道
    browsers: tuple[str, ...]
    # 页面无法识别时的兜底（仅 aws；hbo 靠 URL 判据，见 is_target_url）
    default_url: str | None
    is_target_url: Callable[[str], bool]
    is_signed_out: Callable[[dict[str, Any]], bool]
    dismiss_consent: Callable[[Any], None]
    # 打开页面后等待「可操作」的预算（秒）与 ready 判据。
    # HBO 是纯 SPA：实测 domcontentloaded 仅 0.07-2.15s，但控件要到 14.14-17.6s
    # 才出现（两次相差 3.5s），所以按 dcl 判断会让 Worker 对着空白壳读播放器，
    # 报出误导性的「没有播放入口」。这里改为轮询 ready 判据直到满足或超预算。
    # aws 同样不是秒开：实测 dcl=2.76s / video=14.47s / feature=23.08s。
    page_ready_timeout: float
    page_ready: Callable[[Any], bool]
    # 是否启用播放入口自动点击；暂停恢复与连续单集切集不由此字段控制。
    auto_play: bool
    # 是否支持「回到开头」。aws=拖进度条；hbo=优先原生 restart_button（落点实测 0.01s，
    # 比拖动的 0.02-0.5s 更准），无该按钮时回退拖动。两者都返回同一形状的 dict。
    seek: bool
    seek_to_start: Callable[[Any, dict[str, Any] | None], dict[str, Any]]
    # 页面快照函数与从快照取正片状态的函数（provider 各自一套）
    read_state: Callable[[Any], dict[str, Any] | None]
    feature_state: Callable[[dict[str, Any] | None], dict[str, Any] | None]
    time_of: Callable[[dict[str, Any] | None], float | None]
    identify: Callable[[dict[str, Any] | None], str]
    # 正片时长字段名不同：aws 用 dur，HBO 探针用 duration
    duration_of: Callable[[dict[str, Any]], float | None]
    # 媒体/内容错误的提取方式（两站快照结构不同）
    player_error: Callable[[dict[str, Any] | None], str | None]
    content_error: Callable[[dict[str, Any] | None], str | None]
    # 快照是否属于「页面在导航/上下文销毁」，不计入「没有播放器」
    snapshot_unreadable: Callable[[dict[str, Any] | None], bool]
    # 未确认到在推进的正片时的错误码。aws 保持历史取值 play_trigger_not_found。
    # HBO 播放入口实测可用但未启用自动点击；错误不证明页面没有入口。
    no_trigger_error: str
    # 页面选不中目标时的错误码
    selection_error: str
    # 「回到开头」后的收敛动作（worker 统一编排，四站各自装配）：
    #   set_playing_quiet    —— 先试站点自己的媒体接口（元素 play()/pause()，**零输入事件**，
    #                           因此不会唤出控件）；只做尝试与如实回报，不自己退回按键；
    #   ensure_paused        —— 先读 ``paused`` 再决定是否按 Space（禁盲 toggle），
    #                           读不到正片返回 None 且不按键；
    #   controls_visible     —— 纯 DOM 探针（**绝不移动指针**）：进度条在页面上即视为控件展开；
    #   wait_controls_hidden —— 轮询 ``controls_visible`` 等站点自动收回控件，超时返回 False；
    #   ensure_playing       —— 原生 Space 恢复播放（frame 内兜底派发）。
    ensure_paused: Callable[[Any], bool | None]
    controls_visible: Callable[[Any], bool]
    wait_controls_hidden: Callable[[Any], bool]
    ensure_playing: Callable[[Any], bool]
    # 必填（无默认值）：新增 Provider 漏装配会在 import 时就 TypeError，不会留到运行时才发现。
    set_playing_quiet: Callable[[Any, bool], dict[str, Any]]
    # 停滞判据的时间窗（秒）：位置读数在这个窗口内一直没变才算停滞。
    # 不能按「采样次数」算：位置读数的刷新粒度因站点而异，Disney+ 在 Chrome 上实测
    # 有数秒空档（门控刷新），按 3 次采样判就会误报，而 `monitor_tick` 的位置就是用它
    # 做判据，误报会把监控真的停掉（见 AGENTS.md）。默认 30s 对四站一致。
    stall_window_seconds: float = 30.0
    # 位置读数是否单调可信，决定「在推进」怎么判：
    #   True  — Prime/HBO/Netflix：``currentTime`` 就是内容时间且单调，
    #           用「严格递增 + ``readyState>=2``」判在播（原有语义，不变）；
    #   False — Disney+：位置是站点内部的内容时间，刷新是门控的、还会小幅倒退
    #           （Chrome 实测 227.04 → 223.03），所以改成「比见过的最好位置多走
    #           ``progress_min_seconds``」；另外 MSE 的 ``duration`` 为 null，
    #           `readyState` 也不能当单项判据。
    monotonic_position: bool = True
    # 非单调站点（Disney+）判定推进所需的最小前进量（秒）
    progress_min_seconds: float = 2.0
    # 片尾切集：站点侧页面动作（None = 只发 playback_ended，不自动切集）
    episodes: EpisodeAdapter | None = None
    # 内容身份（Netflix 的 ``/watch/<id>``）：用来发现「站点自己切了集」。
    # 不支持的站点为 None —— 那时片尾只能靠 ended / 位置到达时长，
    # 而 Netflix 实测会在片尾前约 25 秒自己切走，位置永远到不了末尾。
    content_identity: Callable[[dict[str, Any] | None], str | None] | None = None
    # VOD 播放信息读取器（第一步获取层，``vod_info`` 契约）：零动作、只读。
    # 基线在起播时建立，转移判定时重读；None = 该站无读取器（hbo 已废弃）。
    vod_reader: Callable[[Any], Any] | None = None
    # 窗口外换内容接管：新内容从片头起播时按切集接管（playback_ended →
    # 暂停在新内容起点 → next_episode_ready），而非判成 page_navigated 中断。
    # Disney+ 原由 monotonic_position=False 隐式获得该行为，这里显式化；
    # aws 关闭——它有季页清单确认链（语义更强）；netflix 打开（2026-11 实机：
    # 平台在正片 30 秒处自动切下一集被判成中断，恢复目标还指向旧集）。
    head_start_takeover: bool = False
    # 身份轴变化本身即换集（disneyplus）：播放页 URL 的 uuid 就是集身份。
    # 比位置/时长快一拍：站点换集时新内容可能还没挂上播放器（position/duration 都
    # 读不到），而 URL 在同一拍就变了。坐标证据（vod_reader）仍优先。
    identity_change_confirms_advance: bool = False
    # ``vod_reader`` 的 ``series_title`` 可当剧级身份判据（disneyplus）：
    # 季/集号只在播放器标题栏里且随控件淡出，换内容那一刻常读不到；
    # ``document.title`` 在同一拍就是新剧名，用它区分「同剧下一集」与「换了另一部剧」。
    # 2026-11-22 实机（D:/look）：The Beauty S1E11 播完，站点自动跳到
    # American Horror Story，旧逻辑当切集录了别的剧。aws/netflix 不装配：
    # aws 有季页清单确认链，netflix 的播放器标题原文含集号（不能整串比）。
    series_identity: bool = False
    # 落地剧名校验（第二道网）：切集落地后把 ``media.series_title`` 与刚播完那一集
    # 的剧名比对，不同就按 ``no_next_episode`` 收口（不发 ``next_episode_ready``）。
    # 与 ``series_identity`` 分开：它不参与转移判定，只决定「这次落地敢不敢宣告下一集」，
    # 所以可以单独给某个站点开。坐标邻接（同季 E+1 / 跨季首集）时不比较剧名，
    # 任一侧剧名读不到也放行（未知 ≠ 换剧）。
    # disneyplus / netflix 装配；aws 不装（季页清单 + 落地集 ID 复核已是精确身份）。
    landed_series_check: bool = False
    # 「在播的不是正片」门（2026-11-15 事故）：仅显式装配时长帽的站点启用。
    # 2026-11-22 重新取证：Disney+ 的元素 duration 是 MSE 分段，有限值不是预告，
    # 因此不再装配；门保留给未来站点。
    promo_max_duration_seconds: float | None = None
    # 站点页面自己的内容位置（秒）：元素时钟与画面脱节的站点才装配。
    # 用于「回到开头」落点判据与 start/换集时的事件真值；会真实位移唤出控件。
    # 返回形状固定 ``{found, mounted, seconds, max_seconds, text, attempts}``；
    # 读不到时 ``seconds=None``，调用方不得回退元素时钟当内容值。
    landing_position: Callable[[Any], dict[str, Any]] | None = None
    # 监控期的内容进度读取（**不**唤起控件）：站点进度条只在控件可见时挂载，
    # 逐拍 reveal 会把进度条反复唤到画面上（录制污染，2026-11-22 实机反馈）。
    # 读得到就更新内容值；读不到就退回元素读数做活性检测，start/换集仍用
    # landing_position（一次 reveal）。None = 没有单独的 no-reveal 读取。
    content_progress: Callable[[Any], dict[str, Any]] | None = None
    # 控件浮层视觉抑制（白名单：netflix / disneyplus / aws）：把站点自己的控件浮层设为透明
    # 或涂白，无任何 JS 行为注入；其他站为 None = 零动作。机制与选择器分列在
    # ``_netflix_set_overlay_hidden`` / ``_disneyplus_set_overlay_hidden`` /
    # ``_aws_set_overlay_hidden`` 的常量注释里。
    set_overlay_hidden: Callable[[Any, bool], dict[str, Any]] | None = None
    # 是否在人工选片阶段就隐藏控件。当前各站均从 monitor/start 才开始隐藏。
    suppress_overlay_from_open: bool = False
    # 监控期间重放浮层样式的间隔（秒）。None = 只在上面那些开/关点注入一次。
    # Disney+ 标题栏随控件从 DOM 卸下，shadow root 一起换掉，一次注入盖不住下次唤出。
    overlay_refresh_seconds: float | None = None
    # 播放器层全屏（仅 netflix）：F11 只把浏览器 UI 藏起来（``document.fullscreenElement``
    # 仍为 null），站点自己的全屏按钮才会把播放器切成 DOM 全屏。它需要**真实鼠标输入**
    # ——``requestFullscreen`` 要 transient user activation，CDP 派发的点击被站点拒
    # （实测 3/3 ``pageerror: not granted``）。None = 该站点没有这一层（零动作）。
    player_fullscreen: Callable[[Any, bool], dict[str, Any]] | None = None
    # 播放器壳是否已渲染（只读探针）：开窗时要**先**等它出现再按 F11，
    # 因为 requestFullscreen 的用户手势只活约 5 秒，等播放器的时间不能吃掉这段窗口。
    player_shell_ready: Callable[[Any], bool] | None = None
    # 启动前的「当前选择」确认（仅 aws 实现）：人工播放/或停在详情页时，从详情页
    # 主按钮 + 集清单解析出用户选的是哪一集；解析不出返回 None，调用方必须拒绝启动。
    identify_selection: Callable[[Any], dict[str, Any] | None] | None = None
    # 从已确认的集入口重播（不点 hero、不猜），并核对落地页仍是那一集。
    launch_selection: Callable[[Any, dict[str, Any]], dict[str, Any]] | None = None
    # 识别前是否要先用 Escape 关掉播放器回详情页：只有「详情页与播放器分离」的站点需要
    # （aws 的播放器是覆盖层）；Netflix 的 /watch/<id> 本身就是身份，关掉反而丢掉位置。
    close_before_identify: bool = False
    # URL → 页面/集身份，用于比对落地页与启动前识别的结果。
    page_identity: Callable[[str | None], str | None] | None = None
    # 正片消失时是否先走「片尾候选」（确认站点是否已进入预期下一集，确认不了才按停滞
    # 升级）。aws 实测会在两拍之间把正片收起（2026-11-13 T2 E2：最后一拍离结尾 5.3 秒
    # 仍在播，下一拍播放器已 0x0），旧逻辑只数拍就当 stalled，playback_ended 永不发出。
    end_candidate: bool = False
    # 时长轴换内容时，旧集达到此比例且新内容从片头起播，才可在固定片尾窗口外接管。
    end_tail_ratio: float | None = None


# 详情页主按钮/集清单是渐进注水的：实测 8s 仍空、15s 才齐，读不到就轮询。
SELECTION_POLLS = 10
SELECTION_POLL_MS = 1_500


def _prime_identify_selection(page: Any) -> dict[str, Any] | None:
    """AWS：识别详情页上的当前选择；读不到清单/主按钮时轮询，仍未知返回 None。"""
    for _attempt in range(SELECTION_POLLS):
        try:
            inventory = read_prime_inventory(page)
            url = safe_url(page.url)
            title = page.title()
        except PlaywrightError:
            # SPA 切路由/导航中：当作「还没注水」，继续轮询。
            inventory, url, title = {"hero": None, "entries": {}, "seasons": {}}, None, None
        selection = resolve_prime_selection(inventory, url=url, title=title)
        if selection is not None:
            return selection
        if _attempt == 0 and not inventory.get("entries") and "/detail/" not in (url or ""):
            # 搜索结果/首页：再等也不会长出集清单与主按钮，立即判未知（不让宿主白等 15s）。
            return None
        page.wait_for_timeout(SELECTION_POLL_MS)
    return None


def _netflix_identify_selection(page: Any) -> dict[str, Any] | None:
    """Netflix：``/watch/<id>`` 就是内容身份；播放页不是 watch 形态就返回 None。"""
    for _attempt in range(2):
        url = netflix_page_url(page)
        try:
            title = page.title()
        except PlaywrightError:
            title = None
        selection = netflix_resolve_selection(url, title)
        if selection is not None:
            return selection
        page.wait_for_timeout(1_000)
    return None


def _prime_launch_selection(page: Any, selection: dict[str, Any]) -> dict[str, Any]:
    """从已确认的集入口重播，并核对落地页仍是同一集（入口 ID 是唯一锚点）。"""
    entry_url = canonical_entry_url(selection.get("entry_url") or "")
    if entry_url is None:
        raise CommandError(
            "selection_entry_unavailable",
            "The selected episode has no playable entry URL on the detail page.",
            {"selection": selection},
        )
    page.goto(entry_url, wait_until="domcontentloaded", timeout=60_000)
    landed = prime_entry_detail_id(safe_url(page.url) or "")
    if landed != selection.get("detail_id"):
        raise CommandError(
            "selection_landing_mismatch",
            "The episode entry did not land on the episode identified on the detail page.",
            {"expected_detail_id": selection.get("detail_id"),
             "landed_detail_id": landed, "entry_url": safe_url(entry_url)},
        )
    return {
        "action": "launch_confirmed_selection",
        "label": f"T{selection.get('season')} E{selection.get('episode')}",
        "entry_url": safe_url(entry_url),
        "input": "goto episode entry",
    }


def _prime_seek_to_start(page: Any, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """AWS：拖页面级进度条到开头（带越界让 input 自己 clamp 到 min）。"""
    from media_probe import sample_time
    from pv_seek import drag_to_start, find_scrubber  # 局部 import 避免与 pv_seek 成环

    # 同 _media_seek_to_start：先确认页面上有正片。否则会拖到 hero 预告的
    # 90 秒进度条（详情页旁边就挂着静音预告），或首页的推荐位。
    # Prime 的 snapshot 形状是 pv_page.featurePlayer；不能用 media_probe.feature_video
    # （后者只识别 HBO 的 videos/frame 形状），否则会把正在播放的 Prime 正片误判为不存在。
    if feature_state(_prime_read_state(page)) is None:
        return {"mechanism": "none", "ok": False, "reason": "no_player_on_this_page"}
    scrubber = find_scrubber(page)
    if scrubber["bar"] is None:
        # candidates/player_bounds/dom 是现场唯一能区分「控件没渲染」与「候选被过滤」的证据，
        # 必须随错误带出（不得像旧版那样丢成空列表）。
        return {"mechanism": "drag", "ok": False, "reason": "scrubber_not_found",
                "candidates": scrubber.get("candidates", []),
                "player_bounds": scrubber.get("player_bounds"),
                "reveal_rounds": scrubber.get("reveal_rounds"),
                "dom": scrubber.get("dom")}
    drag = drag_to_start(page, scrubber["bar"], sample=lambda: sample_time(page))
    return {"mechanism": "drag", "ok": True, "drag": drag,
            "scrubber": scrubber["bar"]}


def _media_seek_to_start(page: Any, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """HBO：优先原生 ``restart_button``，否则回退拖进度条。

    实测依据（``tools/probe_hbo_restart.py``）：
      - ``restart_button`` 只存在于**详情页**（``/show/…``），且**仅在已有观看进度
        时出现**（未看过时详情页只有 ``Ver …``，看过并暂停一次后变为
        ``Reanudar …`` + ``Reiniciar …``）。点了 ``play_button`` 后标签页已切到
        ``/video/watch/…``，那里没有这个按钮。
      - 落点对比：restart_button=0.01s，拖进度条=0.02-0.5s。两者都远小于
        ``pv_seek.AT_START_SECONDS``（2.0s）。

    因此本函数**不自己导航**（导航是个有副作用的决定，应由调用方/宿主明确发起）：
    它在当前页面上找按钮；找不到就回退拖动，并把用了哪个机制写进返回值。
    """
    selector = '[data-testid="restart_button"]'
    try:
        element = page.query_selector(selector)
    except PlaywrightError:
        element = None
    if element is not None:
        box = element.bounding_box()
        if box is not None:
            x = box["x"] + box["width"] / 2
            y = box["y"] + box["height"] / 2
            page.mouse.move(x, y)
            page.mouse.click(x, y)
            return {"mechanism": "restart_button", "ok": True,
                    "clicked_at": {"x": round(x), "y": round(y)}}

    fallback = _drag_media_seek_to_start(page, snapshot)
    return {**fallback, "restart_button": False,
            "fallback_reason": "no_restart_button_on_this_page"}


def _drag_media_seek_to_start(page: Any, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """通用媒体站点（HBO 回退路径）：只在确认正片存在后原生拖动进度条。"""
    from media_probe import find_scrubber_deep, sample_time
    from pv_seek import drag_to_start

    player = read_player(page)
    if feature_video(player) is None:
        return {"mechanism": "none", "ok": False, "reason": "no_player_on_this_page"}
    scrubber = find_scrubber_deep(page, player)
    if scrubber["bar"] is None:
        return {"mechanism": "drag", "ok": False, "reason": "scrubber_not_found",
                "candidates": scrubber.get("candidates", [])}
    drag = drag_to_start(page, scrubber["bar"], sample=lambda: sample_time(page))
    return {"mechanism": "drag", "ok": True, "drag": drag, "scrubber": scrubber["bar"]}


# Netflix 的提交与落点（实测 tools/probe_netflix_seek.py，正片 4077.5 秒）：
# 松手点在轨道内才能提交；提交是**异步**的——位置要过几秒才从旧值跳到落点
# （实测 213.34 → 5.77），期间 paused=true、播放器在重新缓冲；ArrowLeft（-10 秒）
# 把落点 clamp 到 0，但按压后位置同样是过一会儿才变。
# 门槛取 0.5 秒（而不是 worker 的 2.0 秒），因为 worker 在机制返回后还要等 1.5 秒才读位置。
NETFLIX_TRACK_INSET = 2
NETFLIX_AT_START_SECONDS = 0.5
NETFLIX_MAX_ARROW_PRESSES = 4
# 站点播放器对象（win.netflix.appContext.state.playerApp → videoPlayer → seek）：
# 只读定位 + 调站点自己的方法，不改页面源码、不注入行为脚本（与 Disney+ 的 PLAYER_JS 同构）。
# 实测（tools/probe_netflix_player_seek.py）：``seek`` 存在且 ``seek.length=1``，单位是秒。
NETFLIX_PLAYER_SEEK_JS = r"""([seconds]) => {
  const out = {found: false, called: false, reason: null};
  try {
    const app = window.netflix && window.netflix.appContext;
    if (!app) return {...out, reason: 'no_netflix_app_context'};
    const playerApp = app.state && app.state.playerApp;
    const api = playerApp && typeof playerApp.getAPI === 'function' ? playerApp.getAPI() : null;
    const videoPlayer = api && api.videoPlayer;
    if (!videoPlayer) return {...out, reason: 'no_video_player_api'};
    const ids = typeof videoPlayer.getAllPlayerSessionIds === 'function'
      ? videoPlayer.getAllPlayerSessionIds() : [];
    out.sessionIds = ids;
    if (!ids.length) return {...out, reason: 'no_player_session'};
    const player = videoPlayer.getVideoPlayerBySessionId(ids[0]);
    if (!player || typeof player.seek !== 'function') {
      return {...out, reason: 'player_has_no_seek'};
    }
    out.found = true;
    out.seekLength = player.seek.length;
    player.seek(seconds);
    out.called = true;
  } catch (e) {
    out.reason = String((e && e.name) || e);
  }
  return out;
}"""

# 播放器对象上的 ``play()``：与 NETFLIX_PLAYER_SEEK_JS 同一对象、同一解析链。
# 用途：元素级 ``video.play()`` 不更新站点状态机、会被控制器压回暂停时
# （2026-11-17 实机两次 422，providers._netflix_player_play），走站点自己的状态机恢复。
NETFLIX_PLAYER_PLAY_JS = r"""() => {
  const out = {found: false, called: false, reason: null};
  try {
    const app = window.netflix && window.netflix.appContext;
    if (!app) return {...out, reason: 'no_netflix_app_context'};
    const playerApp = app.state && app.state.playerApp;
    const api = playerApp && typeof playerApp.getAPI === 'function' ? playerApp.getAPI() : null;
    const videoPlayer = api && api.videoPlayer;
    if (!videoPlayer) return {...out, reason: 'no_video_player_api'};
    const ids = typeof videoPlayer.getAllPlayerSessionIds === 'function'
      ? videoPlayer.getAllPlayerSessionIds() : [];
    out.sessionIds = ids;
    if (!ids.length) return {...out, reason: 'no_player_session'};
    const player = videoPlayer.getVideoPlayerBySessionId(ids[0]);
    if (!player || typeof player.play !== 'function') {
      return {...out, reason: 'player_has_no_play'};
    }
    out.found = true;
    player.play();
    out.called = true;
  } catch (e) {
    out.reason = String((e && e.name) || e);
  }
  return out;
}"""

# 首选路径：站点播放器对象上的 ``seek(0)``（实测存在、单位秒、落点 ≈0）。
# 轮询 500ms × 12 次 = 6 秒；实测跳变后位置要过几秒才变，调完立即读是旧值。
NETFLIX_PLAYER_SEEK_POLL_MS = 500
NETFLIX_PLAYER_SEEK_ATTEMPTS = 12
# “已经回到开头”的判据：比拖轨道路径的 0.5 秒宽一点，因为播放态调完 seek(0) 会立刻
# 继续推进，一次轮询就加 0.5 秒；worker 的落点容差是 15 秒 + 已耗时，2 秒稳在区间内。
NETFLIX_PLAYER_SEEK_LANDED_SECONDS = 2.0
# 落点在 2 —30 秒之间说明跳转生效但没到 0（实测拖动路径常见 5 秒）：再补一次 seek(0)
NETFLIX_PLAYER_SEEK_MAX_CALLS = 2
# 位置降到该值以下才算「提交的 seek 真的应用了」（实测旧值 213 秒 → 落点 5.8 秒）
NETFLIX_APPLIED_SECONDS = 30.0
NETFLIX_APPLY_ATTEMPTS = 30
# 元素 play() 恢复被站点控制器压回后，调播放器对象 play() 的确认预算：
# 与 QUIET_CONTROL_TIMEOUT_SECONDS 同粒度（成功案例元素路径 2.75s 贴线，
# 站点自己的接口不需要缓冲以外的时间）
NETFLIX_PLAYER_PLAY_CONFIRM_SECONDS = 3.0
NETFLIX_RESUME_ATTEMPTS = 12
# ArrowLeft 后等落点变化：实测按完 400ms 读到的仍是旧值，连按 5 次位置一直停在 5.81 秒
NETFLIX_ARROW_WAIT_ATTEMPTS = 12
# 手柄查找重试：播放器缓冲时会收起底部控件（连 role=slider 一起从 DOM 里消失）
NETFLIX_SCRUBBER_ATTEMPTS = 3

# 控件浮层视觉抑制（实机取证 tools/probe_netflix_overlay_hide.py，shots/netflix-overlay-hide2.json）：
# Netflix 把「暂停→播放」与位置跳变都渲染成底部控件浮层（~2.2s 自消，与输入方式无关，
# probe_netflix_silent_resume.py 矩阵），而 from_start 必然含位置跳变。唯一不破「不注入行为脚本」
# 边界的消除手段是把浮层设为透明：
#   - 仅 ``opacity:0`` —— 几何不消失（find_scrubber_deep / controls_visible 探针照常读到站点的
#     真实显示/收回状态，撤除时机有依据、无「弹回」竞态），命中测试不消失（实机验证
#     opacity:0 下 elementFromPoint 仍命中 timeline-knob，原生拖动/点击照常可用）；
#   - 选择器只点四个名（data-uia 是仓库长期依赖的稳定面）：底部控制栏 + 左上返回 + 右上举报；
#     字幕容器（text-player/timed-text）与片尾 SeamlessControls 均不在内（实机验证 opacity=1）。
# 站点逻辑完全不变（照样显示/收回，只是看不见）；撤除就是删掉这个 style 元素。
#
# ``watch-video--evidence-overlay-container`` 是暂停闲置约 10 秒后出现的全屏暂停信息层
# （rgba(0,0,0,0.5) 蒙版 + 剧名/季/集标题/简介/「暫停中」子节点 [data-uia=evidence-overlay]）。
# 2026-12-17 实机取证（shots/netflix-evidence-overlay*.json）：容器 computed opacity=0 隐藏后
# DOM 与矩形保留、pointer-events 仍为 auto（命中测试不变），撤除样式即恢复 1；
# 自然消除只需一次真实鼠标位移或恢复播放，但监控/录制期间无人操作，停留超 10 秒会留在画面里。
NETFLIX_OVERLAY_STYLE_ID = "pv-controls-transparent"
NETFLIX_OVERLAY_HIDE_CSS = (
    '.watch-video--evidence-overlay-container,'
    '[data-uia="controls-standard"],'
    '[data-uia="control-nav-back"],'
    '[data-uia="control-flag"] { opacity: 0 !important; }'
)

# Prime Video 控件浮层视觉抑制（实机 2026-12-07，Edge，Reacher T4 E8，
# 证据 ``shots/aws-overlay-reuse.json``，目视确认 ``tools/probe_aws_overlay_reuse.py``）。
# 播放器控件在 light DOM（整页 shadow root = 0），稳定容器是
# ``.atvwebplayersdk-player-container``：包住标题、关闭、进度条和走带按钮，
# **不包含**正片 ``<video>``（含视频的是旁边的 ``atvwebplayersdk-video-surface``）。
# 所以沿用 Netflix 的 ``document.head`` + ``opacity:0``，不用 Disney 的 shadow 穿入和涂白。
# 季集坐标来自详情页清单，不读这层标题，透明不会把 T/E 读丢。
# 进度条几何还在，``controls_visible`` / 拖动仍可用。样式写在 document.head，
# 容器类名稳定，不需要监控期重放。这一集没有挂上的字幕轨，字幕文字是否在该容器内未证。
AWS_OVERLAY_STYLE_ID = "pv-controls-transparent-aws"
AWS_OVERLAY_SELECTOR = ".atvwebplayersdk-player-container"
AWS_OVERLAY_HIDE_CSS = f"{AWS_OVERLAY_SELECTOR} {{ opacity: 0 !important; }}"


# Disney+ 控件浮层视觉抑制。与 Netflix 不同：蒙版、进度条、顶部栏、小窗按钮是分开的
# 节点，必须各写一条 ``opacity:0``。写进 document.head 的样式不穿透 shadow，所以每条
# 规则用「能 querySelector 到的元素」定位，样式写进命中的那棵树。
# 2026-12-07 实机（《¿Quieres casarte conmigo?》T1:E3，用户目视确认）：
#   - 灰色蒙版是 ``main-app-controls-overlay::before/::after`` 的上下渐变。只把这两道
#     伪元素 ``opacity:0``。禁止把宿主本身 ``opacity:0``（那会把整层控件一起合成掉）。
#   - 进度条是 ``.controls-footer``（在 overlay 的 shadow 里）。
#   - 顶部栏是 ``<title-bug>`` 这个元素。涂白只会抹掉文字，返回按钮的边框还留着灰块；
#     ``opacity:0`` 打在宿主上，文字和灰块一起不合成。样式写在它的父 shadow，不写进
#     title-bug 自己的 shadow。
#   - 右上角是 ``[data-qa=toggle-mini-player.button-container]``。
# 控件收回时 ``title-bug`` 会离开 DOM，样式若写在它自己的 shadow 上会一起被拆掉。
# 父 shadow 与 ``.controls-footer`` 留着，但标题栏要等它重新挂上才匹配得到，所以监控
# 期间按 ``DISNEYPLUS_OVERLAY_REFRESH_SECONDS`` 重放。重放仍是 opacity，没有行为脚本。
# 代价：``title-bug`` 祖先链 ``opacity:0`` 时，``disneyplus_vod`` 的 blocker 会把季集号
# 判成读不到。这是用户看过灰块之后选定的隐藏方式。
DISNEYPLUS_OVERLAY_REFRESH_SECONDS = 0.5
DISNEYPLUS_OVERLAY_STYLE_ID = "pv-controls-transparent-disneyplus"
DISNEYPLUS_OVERLAY_RULES: tuple[tuple[str, str], ...] = (
    # (定位元素, 机制)。mask = 只藏该元素的 ::before/::after，不动元素自己的 opacity。
    ("main-app-controls-overlay", "mask"),
    (".controls-footer", "opacity"),
    ("title-bug", "opacity"),
    ('[data-qa="toggle-mini-player.button-container"]', "opacity"),
)
# 涂白声明。`-webkit-text-fill-color` 是 Disney+ 设置文字颜色主用的属性；
# `fill`/`stroke` 覆盖 SVG 图标；`background*` 覆盖色块/渐变。全部 `!important`：
# 站点这些值都写在具体节点上。
OVERLAY_PAINT_DECL = (
    "color: transparent !important;"
    " -webkit-text-fill-color: transparent !important;"
    " text-shadow: none !important;"
    " background: transparent !important;"
    " background-color: transparent !important;"
    " background-image: none !important;"
    " border-color: transparent !important;"
    " box-shadow: none !important;"
    " filter: none !important;"
    " fill: transparent !important;"
    " stroke: transparent !important;"
)


def overlay_rule_css(selector: str, mode: str) -> str:
    """生成单条抑制规则（纯函数，离线单测用）。

    ``opacity``：把定位到的元素合成掉，嵌套 shadow 里的背景/边框一起不可见。
    ``mask``：只藏定位元素自己的 ``::before`` / ``::after``（灰色渐变蒙版），
    不改元素的 opacity。
    ``paint``：只改颜色和背景，保留 computed opacity。Disney+ 顶部栏已不用它——
    涂白会把边框留成灰块。
    """
    if mode == "opacity":
        return f"{selector} {{ opacity: 0 !important; }}"
    if mode == "mask":
        return (f"{selector}::before, {selector}::after "
                "{ opacity: 0 !important; }")
    if mode != "paint":
        raise ValueError(f"unknown overlay mode: {mode}")
    return (f"{selector}, {selector} *, {selector} *::before, {selector} *::after"
            f" {{ {OVERLAY_PAINT_DECL} }}")


def disneyplus_overlay_styles() -> list[dict[str, str]]:
    """Disney+ 抑制清单 → [{"selector", "css"}]（顺序稳定，便于单测与审计）。"""
    return [{"selector": selector, "css": overlay_rule_css(selector, mode)}
            for selector, mode in DISNEYPLUS_OVERLAY_RULES]


# 注入脚本：穿 shadow root 找命中位置，样式节点写进**命中的 root**（document 用 head）。
# 同一 root 可能被多条规则命中，样式内容累加而不是覆盖；重复调用幂等（固定 id + 重建内容）。
DISNEYPLUS_OVERLAY_JS = """([entries, prefix, on]) => {
  const roots = [document];
  for (let index = 0; index < roots.length; index += 1) {
    for (const el of roots[index].querySelectorAll('*')) {
      if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
    }
  }
  const holderOf = (root) => (root === document)
    ? (document.head || document.documentElement) : root;
  if (!on) {
    const removed = [];
    for (const root of roots) {
      const holder = holderOf(root);
      for (const node of [...holder.querySelectorAll('style')]) {
        if (node.id && node.id.indexOf(prefix + '-') === 0) { node.remove(); removed.push(node.id); }
      }
    }
    return {active: false, removed: removed};
  }
  // 先按 root 汇总再统一写：多条规则可能命中同一个 root（例如将来把某个按钮并进
  // 控件条所在的 root），逐条覆盖会只剩最后一条。
  const cssByRoot = new Map();
  const report = [];
  for (const entry of entries) {
    const hitRoots = [];
    let total = 0;
    roots.forEach((root, index) => {
      let matched = 0;
      try { matched = root.querySelectorAll(entry.selector).length; } catch (error) { matched = 0; }
      if (!matched) return;
      total += matched;
      hitRoots.push(index);
      if (!cssByRoot.has(index)) cssByRoot.set(index, []);
      cssByRoot.get(index).push(entry.css);
    });
    report.push({selector: entry.selector, matched: total, roots: hitRoots});
  }
  cssByRoot.forEach((cssList, index) => {
    const holder = holderOf(roots[index]);
    const id = prefix + '-' + index;
    let node = holder.querySelector('style#' + id);
    if (!node) {
      node = document.createElement('style');
      node.id = id;
      holder.appendChild(node);
    }
    node.textContent = cssList.join(' ');
  });
  return {active: true, rules: report};
}"""


def _disneyplus_set_overlay_hidden(page: Any, hidden: bool) -> dict[str, Any]:
    """注入/撤除 Disney+ 控件浮层抑制（按 shadow root 分别写入）。

    与 Netflix 那条的差别：
      - 清单里每条规则可能落在不同的 shadow root，样式节点 id 带 root 序号；
      - **按命中元素数判成功**：选择器随站点改版失效时 ``matched=0``，此时 ``ok=False``
        并给出 ``overlay_selector_miss``，让「抑制失效」在日志里可见，而不是静默成功
        （Netflix 那版只证明「style 元素已建」，不证明命中）。
      - 同一个 root 被多条规则命中时，样式内容**拼接**写入（逐条覆盖会只剩最后一条）；
        重复调用时同一 id 的节点被重写，因此幂等。

    失败只如实回报，不拖异常：视觉抑制是增强，不是判据。
    """
    result: dict[str, Any] = {"ok": False, "hidden": hidden, "reason": None}
    try:
        raw = page.evaluate(DISNEYPLUS_OVERLAY_JS,
                            [disneyplus_overlay_styles(), DISNEYPLUS_OVERLAY_STYLE_ID, hidden])
    except PlaywrightError as exc:
        result["reason"] = f"evaluate_failed:{exc.__class__.__name__}"
        return result
    payload = raw if isinstance(raw, dict) else {}
    result["active"] = bool(payload.get("active"))
    if not hidden:
        result["ok"] = True
        result["removed"] = payload.get("removed") or []
        return result
    rules = payload.get("rules") or []
    result["rules"] = rules
    missed = [str(row.get("selector")) for row in rules if not row.get("matched")]
    if not rules:
        result["reason"] = "overlay_no_rules"
        return result
    if missed:
        result["reason"] = "overlay_selector_miss:" + ",".join(missed)
        return result
    result["ok"] = True
    return result


def _netflix_set_overlay_hidden(page: Any, hidden: bool) -> dict[str, Any]:
    """注入/撤除 Netflix 控件浮层的透明样式（样式注入白名单之一，见常量注释）。

    幂等：重复开启只改写同一个 style 元素（固定 id），关闭时元素不存在也报 ok。
    失败只如实回报（reason），不拖异常 —— 视觉抑制是增强，不是判据。
    """
    result: dict[str, Any] = {"ok": False, "hidden": hidden, "reason": None}
    try:
        active = page.evaluate(
            "([css, id, on]) => {"
            "  let el = document.getElementById(id);"
            "  if (on) {"
            "    if (!el) { el = document.createElement('style'); el.id = id;"
            "      document.head.appendChild(el); }"
            "    el.textContent = css; return true;"
            "  }"
            "  if (el) { el.remove(); }"
            "  return false;"
            "}",
            [NETFLIX_OVERLAY_HIDE_CSS, NETFLIX_OVERLAY_STYLE_ID, hidden])
    except PlaywrightError as exc:
        result["reason"] = f"evaluate_failed:{exc.__class__.__name__}"
        return result
    result["ok"] = True
    result["active"] = bool(active)
    return result


def _aws_set_overlay_hidden(page: Any, hidden: bool) -> dict[str, Any]:
    """注入/撤除 Prime Video 播放器控件层的透明样式。

    与 Netflix 同一注入点（``document.head`` 里固定 id 的 ``<style>``），选择器换成
    实机取到的 ``.atvwebplayersdk-player-container``。重复开启只改写同一节点。
    开启时按命中元素数判成功：播放器还没挂上时 ``matched=0``，``ok=False`` 且
    ``reason=overlay_selector_miss:...``，样式仍留在 head 里，同一文档随后挂上的
    容器会被这条规则盖住。``page.goto`` 会清掉 head，调用方在导航之后要再注入一次
    （worker 在 ``monitor/start`` 的 seek 前和进监控前各写一次）。
    """
    result: dict[str, Any] = {"ok": False, "hidden": hidden, "reason": None}
    try:
        payload = page.evaluate(
            "([css, id, selector, on]) => {"
            "  const holder = document.head || document.documentElement;"
            "  let el = document.getElementById(id);"
            "  if (!on) { if (el) el.remove(); return {active: false, matched: 0}; }"
            "  if (!el) { el = document.createElement('style'); el.id = id;"
            "    holder.appendChild(el); }"
            "  el.textContent = css;"
            "  let matched = 0;"
            "  try { matched = document.querySelectorAll(selector).length; }"
            "  catch (error) { matched = 0; }"
            "  return {active: true, matched: matched};"
            "}",
            [AWS_OVERLAY_HIDE_CSS, AWS_OVERLAY_STYLE_ID, AWS_OVERLAY_SELECTOR, hidden])
    except PlaywrightError as exc:
        result["reason"] = f"evaluate_failed:{exc.__class__.__name__}"
        return result
    raw = payload if isinstance(payload, dict) else {}
    matched = int(raw.get("matched") or 0)
    result["active"] = bool(raw.get("active"))
    result["rules"] = [{"selector": AWS_OVERLAY_SELECTOR, "matched": matched}]
    if not hidden:
        result["ok"] = True
        return result
    if matched < 1:
        result["reason"] = "overlay_selector_miss:" + AWS_OVERLAY_SELECTOR
        return result
    result["ok"] = True
    return result


# 上一次 hover 落点：同一位置再移一次不算活动（Netflix 不把无位移的 mousemove 当活动）
_LAST_HOVER = [0.0, 0.0]


def hover_visible_player(page: Any, settle_ms: int = 400) -> None:
    """把指针移到窗口中心的可见正片区域，唤回被站点收回的播放控件。

    这既是拿得到 ``role=slider`` 手柄的前提，也是键盘能生效的前提：指针静止几秒后
    Netflix 收起控件，此时页面级 Space / ArrowLeft 都被丢掉（实测：不移动指针时
    Space 暂停失败、ArrowLeft 连按 5 次位置一动不动；先移动指针则两者都生效）。
    原生键盘事件仍然必要 —— ``deep_key`` 在 frame 内派发的是 untrusted 合成事件，
    Netflix 不认。

    只把**真实位移**当活动：指针已经停在该点时再移一次，控件不会回来（实测先 hover
    过、再在同一位置 hover，底部控件一直不存在，seek 报 ``scrubber_not_found``），
    所以这种情况下要先偏开几十像素。
    """
    try:
        metrics = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
    except PlaywrightError:
        metrics = {}
    raw_width, raw_height = metrics.get("w"), metrics.get("h")
    width = raw_width if isinstance(raw_width, (int, float)) else 1600
    height = raw_height if isinstance(raw_height, (int, float)) else 900
    x, y = width / 2, height / 2
    if abs(_LAST_HOVER[0] - x) < 1 and abs(_LAST_HOVER[1] - y) < 1:
        x += 24
    _LAST_HOVER[:] = [x, y]
    page.mouse.move(x, y)
    if settle_ms:
        page.wait_for_timeout(settle_ms)


# 播放器右下角全屏按钮的实机身份（tools/probe_netflix_fullscreen.py）：
#   ``button[data-uia=control-fullscreen-enter]`` ⇄ ``control-fullscreen-exit``，44x44；
#   aria 文案是本地化的（本机繁中「全螢幕」/「離開全螢幕」），只能认 data-uia。
# 点击后 DOM 全屏落在 ``div[data-uia=watch-video]``，**窗口矩形不变** —— 这层不隐藏
# 浏览器 UI（那是 F11 的职责），所以它是 F11 之上的叠加动作，不是替代品。
NETFLIX_FULLSCREEN_ENTER = "control-fullscreen-enter"
NETFLIX_FULLSCREEN_EXIT = "control-fullscreen-exit"
# 按钮随底部控制栅一起被收起：每次点击前都要真实位移唤出，唤出/渲染本身有延迟
NETFLIX_FULLSCREEN_ATTEMPTS = 3
NETFLIX_FULLSCREEN_SETTLE_MS = 800
# 等播放器壳（`div[data-uia=watch-video]`）出现的轮询粒度：只在“刚有过真实输入”的
# 那几秒里用（transient activation 约 5 秒），所以粒度和总预算都要小。
NETFLIX_FULLSCREEN_WAIT_POLL_MS = 400

# **优先走元素接口，不碰鼠标**（tools/probe_netflix_fullscreen_inject.py 实机）：
#   ``[data-uia=watch-video].requestFullscreen()`` 经 ``page.evaluate`` 调用就能生效；
#   被拒报 ``TypeError: not granted``。**根因不是 activation 过期而是窗口不在前台**
#   （2026-11-15 实机，tools/probe_netflix_first_inject.py）：宿主点自己 UI 触发
#   monitor/start 时焦点已切走 → 同一调用被拒；仅把窗口切回前台（SetForegroundWindow，
#   零键盘零鼠标）后同一调用立即成功，且当时 activation 已静置 45 秒仍有效
#   （旧验收 75 秒也成）。所以调接口前先 ``focus_unique_chrome_window``。
# ``exitFullscreen`` 不需要手势/前台，退出永远走元素接口。
NETFLIX_FULLSCREEN_REQUEST_JS = r"""(async () => {
  const shell = document.querySelector('[data-uia="watch-video"]');
  if (!shell) return {resolved: false, error: 'element_not_found'};
  try {
    await shell.requestFullscreen();
    return {resolved: true};
  } catch (error) {
    return {resolved: false, error: String((error && error.name) || error),
            message: String((error && error.message) || '').slice(0, 200)};
  }
})()"""

NETFLIX_FULLSCREEN_RELEASE_JS = r"""(async () => {
  if (!document.fullscreenElement) return {resolved: true, already: true};
  try {
    await document.exitFullscreen();
    return {resolved: true};
  } catch (error) {
    return {resolved: false, error: String((error && error.name) || error),
            message: String((error && error.message) || '').slice(0, 200)};
  }
})()"""

# 只读：目标按钮矩形 + 当前 DOM 全屏元素 + 可见 video 数（无播放器时不白点）
# ``opacity`` 一并读：控件浮层被 ``opacity:0`` 抑制时（见 ``_netflix_set_overlay_hidden``），
# 按钮几何仍在、命中测试也仍通，所以**抑制着照样点得到**（2026-11-14 实机：抑制先注入、
# 后点全屏，``ok=true``）；把透明度带回来只是让证据能证明“确实在抑制状态下点的”。
NETFLIX_FULLSCREEN_JS = r"""([name]) => {
  const rect = (el) => {
    const r = el.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y),
            w: Math.round(r.width), h: Math.round(r.height)};
  };
  const opacity = (el) => (el ? Number(getComputedStyle(el).opacity) : null);
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const buttons = Array.from(document.querySelectorAll('button[data-uia="' + name + '"]'))
    .filter(visible);
  const controls = document.querySelector('[data-uia="controls-standard"]');
  const shell = document.querySelector('[data-uia="watch-video"]');
  const el = document.fullscreenElement;
  return {
    fullscreen: el ? {tag: el.tagName.toLowerCase(),
                      data_uia: el.getAttribute('data-uia'), rect: rect(el)} : null,
    // 播放器壳：元素接口的目标就是它，而它比 <video> 早得多（实测 4s vs 20.6s）
    has_shell: !!shell,
    shell_rect: shell ? rect(shell) : null,
    button: buttons.length ? {data_uia: name, rect: rect(buttons[0]),
                              opacity: opacity(buttons[0])} : null,
    controls_opacity: opacity(controls),
    videos: Array.from(document.querySelectorAll('video'))
      .filter((v) => v.getBoundingClientRect().width > 0).length,
  };
}"""


def _netflix_fullscreen_state(page: Any, want: bool) -> dict[str, Any]:
    name = NETFLIX_FULLSCREEN_ENTER if want else NETFLIX_FULLSCREEN_EXIT
    return page.evaluate(NETFLIX_FULLSCREEN_JS, [name])


def _netflix_fullscreen_element(page: Any, want: bool) -> dict[str, Any]:
    """不碰鼠标的路线：进全屏调元素自己的 ``requestFullscreen``，退出调 ``exitFullscreen``。

    返回值只报事实（``resolved`` / ``error``），不抛异常；调用方报告失败，不使用鼠标兜底。
    """
    script = NETFLIX_FULLSCREEN_REQUEST_JS if want else NETFLIX_FULLSCREEN_RELEASE_JS
    try:
        return dict(page.evaluate(script) or {})
    except PlaywrightError as exc:
        return {"resolved": False, "error": f"evaluate_failed:{exc.__class__.__name__}"}


def _netflix_fullscreen_matches(page: Any, want: bool,
                               result: dict[str, Any]) -> bool:
    """settle 后读回状态，确认 ``document.fullscreenElement`` 与期望一致。"""
    try:
        after = _netflix_fullscreen_state(page, want)
    except PlaywrightError as exc:
        result["reason"] = f"evaluate_failed:{exc.__class__.__name__}"
        return False
    result["fullscreen"] = after.get("fullscreen")
    result["controls_opacity"] = after.get("controls_opacity")
    return (after.get("fullscreen") is not None) == want


NETFLIX_SHELL_JS = r"""() => !!document.querySelector('[data-uia="watch-video"]')"""


def _netflix_player_shell_ready(page: Any) -> bool:
    """播放器壳（`div[data-uia=watch-video]`）是否已渲染；读不到当作“还没好”。"""
    try:
        return bool(page.evaluate(NETFLIX_SHELL_JS))
    except PlaywrightError:
        return False


def _netflix_player_fullscreen(page: Any, want: bool, wait_ms: int = 0) -> dict[str, Any]:
    """Netflix 播放器层全屏（F11 之上的第二层）：只使用元素接口，不移动或点击鼠标。

    实测依据（``tools/probe_netflix_fullscreen_inject.py`` + ``probe_netflix_first_inject.py``）：
      - ``page.evaluate`` 调 ``[data-uia=watch-video].requestFullscreen()`` **能生效**
        （``resolved=true``，``document.fullscreenElement`` 变 ``div[data-uia=watch-video]``）
        ——屏幕上不会出现鼠标；
      - 被拒报 ``TypeError: not granted`` 的根因是**窗口不在前台**（宿主点自己的 UI
        触发 start 时焦点已切走），不是 activation 过期：实测静置 45 秒 activation
        仍有效，而前台被切走后同一调用立即被拒；仅把窗口切回前台（零键盘零鼠标）
        后同一调用立即成功。所以调接口前先 ``focus_unique_chrome_window``；
      - ``document.exitFullscreen()`` 不需要手势/前台；
      - 成功判据是 ``document.fullscreenElement`` 非空（叠加在 F11 上同样成立）；
      - 页面上没有可见 video（首页/目录页）时不动作，返回 ``skipped``。

    ``wait_ms``：等播放器壳出现的预算（开窗阶段用）。

    失败只如实回报（``ok=False`` + ``reason``），不抛异常：F11 已经铺满屏幕，
    这一步是叠加，不能把一轮录制判死。
    """
    deadline = time.monotonic() + max(0, wait_ms) / 1000.0
    result: dict[str, Any] = {"ok": False, "wanted": want, "attempts": 0,
                              "skipped": None, "reason": None, "clicks": [],
                              "element_calls": []}
    # 「等播放器壳」不消耗尝试额度：开窗阶段的预算全部花在播放器还没渲染的时段上，
    # 真正去调接口时往往只剩一次机会。
    attempt = 0
    while attempt < NETFLIX_FULLSCREEN_ATTEMPTS:
        attempt += 1
        result["attempts"] = attempt
        try:
            state = _netflix_fullscreen_state(page, want)
        except PlaywrightError as exc:
            result["reason"] = f"evaluate_failed:{exc.__class__.__name__}"
            continue
        in_fullscreen = state.get("fullscreen") is not None
        result["fullscreen"] = state.get("fullscreen")
        result["controls_opacity"] = state.get("controls_opacity")
        if in_fullscreen == want:
            result.update({"ok": True, "already": True, "reason": None})
            return result
        # 元素接口的目标是播放器**壳**（`div[data-uia=watch-video]`），不是 `<video>`：
        # 实测 `/watch/<id>` 刚 domcontentloaded 时壳已经在、`<video>` 还是 0x0
        # （`videos` 计数为 0），按 `<video>` 判就会白等满预算再 skipped。
        if not state.get("shell_rect"):
            if time.monotonic() < deadline:
                page.wait_for_timeout(NETFLIX_FULLSCREEN_WAIT_POLL_MS)
                result["waited_for_player"] = True
                # 纯等待不消耗“尝试交互”的额度（否则开窗预算是被等待吃掉的）
                attempt -= 1
                result["attempts"] = attempt
                continue
            result.update({"ok": False, "skipped": "no_player_on_page"})
            return result
        # 调接口前把浏览器窗口带回前台（SetForegroundWindow 窗口层操作，零键盘零鼠标）：
        # 事故根因（2026-11-15）就是宿主触发 start 时焦点在自己 UI 上，浏览器不在前台
        # → requestFullscreen 报 not granted。身份不唯一时 focus 返回 None，如实记下。
        try:
            prime = focus_unique_chrome_window(page.title())
        except (OSError, RuntimeError, PlaywrightError) as exc:
            prime = None
            result["foreground_note"] = f"prime_failed:{exc.__class__.__name__}"
        if prime is not None:
            result["foreground_prime"] = {"hwnd": prime.hwnd, "title": prime.title}
        elif "foreground_note" not in result:
            result["foreground_note"] = "window_identity"
        element = _netflix_fullscreen_element(page, want)
        element["wanted"] = want
        result["element_calls"].append(element)
        result["mechanism"] = "element_api"
        if not element.get("resolved"):
            result["reason"] = str(element.get("message") or element.get("error") or "element_api_failed")
            return result
        page.wait_for_timeout(NETFLIX_FULLSCREEN_SETTLE_MS)
        if _netflix_fullscreen_matches(page, want, result):
            result.update({"ok": True, "already": False, "reason": None})
            return result
        result["reason"] = result.get("reason") or "element_api_not_effective"
        return result
    return result


# 「回到开头」之后的收敛序列（worker 统一编排，四站共用）：
#   暂停 → 读落点 → 等进度栏自然消退 → 恢复播放。
# 顺序不可换：暂停态位置冻结，落点读数才等于真实落点；而指针不动时站点才会自动
# 收起进度栏（任何**真实位移**都会把隐藏计时重置）。因此暂停与恢复都先走
# ``set_playing_quiet``：走原生按键时「等消退」必然被下一次按键抹掉。
# 暂停/恢复各自的原生按键重试次数（每次间隔 1 秒，与实测的按键生效延迟同量级）
CONTROL_KEY_ATTEMPTS = 6
# 等控件自然收回的预算。实测（`tools/probe_controls_fade.py`，Disney+ Chrome，
# 暂停与播放两种状态各一次，带正负对照）消退耗时 3.34s / 3.38s，且两种状态一致
# （暂停不会常显）；轮询粒度 500ms，所以取埋 ~3 倍余量。
# 另：真实流程里 `_settle_after_seek` 在暂停后还要 settle 5 秒才轮询，已经超过
# 站点的隐藏时长，因此 `controls_fade_seconds` 常读到 0 —— 这是预期，不是假阴性。
CONTROLS_FADE_TIMEOUT_SECONDS = 10.0
CONTROLS_FADE_POLL_MS = 500
# 元素自己承认切换后，等 provider 读数跟上的预算（控制器不跟就算静默路径失败）
QUIET_CONTROL_POLL_MS = 250
QUIET_CONTROL_TIMEOUT_SECONDS = 3.0


def _media_feature_of(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """media 系（hbo/netflix/disneyplus）快照里的正片；与 provider.feature_state 同一取值。"""
    return (state or {}).get("_feature")


def _paused_of(page: Any, reader: Callable[[Any], dict[str, Any] | None],
               feature_of: Callable[[dict[str, Any] | None], dict[str, Any] | None],
               ) -> bool | None:
    """``True``/``False`` = 暂停/在播；``None`` = 读不到正片（导航或换源中）。"""
    feature = feature_of(reader(page))
    if feature is None:
        return None
    return bool(feature.get("paused"))


def _ensure_paused(page: Any, *, reader: Callable[[Any], dict[str, Any] | None],
                   feature_of: Callable[[dict[str, Any] | None], dict[str, Any] | None],
                   attempts: int = CONTROL_KEY_ATTEMPTS) -> bool | None:
    """把播放钉在暂停态。已暂停时**零动作**：禁止盲 toggle。

    stall（未 ``paused``、只是不推进）时按 Space 会把它暂停，所以每次按键前
    必须先读 ``paused``。读不到正片（页面导航/换源）返回 ``None`` 且不按键——
    那一下只会落到旧播放器上。
    """
    from media_probe import deep_key

    for _attempt in range(attempts):
        paused = _paused_of(page, reader, feature_of)
        if paused is None:
            return None
        if paused:
            return True
        hover_visible_player(page, settle_ms=0)
        page.keyboard.press("Space")
        page.wait_for_timeout(1_000)
    paused = _paused_of(page, reader, feature_of)
    if paused is not None and not paused:
        # 页面级 Space 全落空：在正片所在 frame 内兜底派发（与 HBO 的兜底同构）
        deep_key(page, " ", "Space")
        page.wait_for_timeout(1_500)
        return _paused_of(page, reader, feature_of)
    return paused


def _ensure_playing(page: Any, *, reader: Callable[[Any], dict[str, Any] | None],
                    feature_of: Callable[[dict[str, Any] | None], dict[str, Any] | None],
                    attempts: int = CONTROL_KEY_ATTEMPTS) -> bool:
    """恢复播放（与 ``_ensure_paused`` 同一套「先读后按」）。

    恢复必须伴随一次真实位移：指针静止几秒后站点收回控件，此时页面级 Space 被丢弃
    （实测不移动指针时 Space 暂停失败、ArrowLeft 连按 5 次无反应）。
    """
    from media_probe import deep_key

    for _attempt in range(attempts):
        paused = _paused_of(page, reader, feature_of)
        if paused is not None and not paused:
            return True
        hover_visible_player(page, settle_ms=0)
        page.keyboard.press("Space")
        page.wait_for_timeout(1_000)
    paused = _paused_of(page, reader, feature_of)
    if paused is not None and not paused:
        return True
    deep_key(page, " ", "Space")
    page.wait_for_timeout(1_500)
    paused = _paused_of(page, reader, feature_of)
    return paused is not None and not paused


def _set_playing_quiet(page: Any, want_playing: bool, *,
                       reader: Callable[[Any], dict[str, Any] | None],
                       feature_of: Callable[[dict[str, Any] | None], dict[str, Any] | None],
                       ) -> dict[str, Any]:
    """用站点自己的媒体接口切换播放/暂停：**零输入事件**，因此不会唤出控件。

    只尝试与如实回报，**不自己退回原生按键**（退回由 worker 编排，它要把走了哪条路写进证据）。
    验证走 provider 自己的读数：``play()`` 的 Promise 只代表元素开始播，而 Disney+ 上
    只有 ``paused`` 可信（``currentTime`` 被接管、内容时间门控刷新）。
    """
    from media_probe import set_media_playing

    feature = feature_of(reader(page))
    if feature is None:
        return {"ok": False, "mechanism": "none", "reason": "no_feature_player"}
    result = set_media_playing(page, feature, want_playing)
    if not result.get("applied"):
        return {"ok": False, "mechanism": "none", "reason": result.get("reason") or "not_applied",
                "element": result}
    waited = 0.0
    while True:
        paused = _paused_of(page, reader, feature_of)
        if paused is None:
            return {"ok": False, "mechanism": "media_element",
                    "reason": "feature_unreadable", "element": result}
        if paused is (not want_playing):
            return {"ok": True, "mechanism": "media_element",
                    "seconds": round(waited, 2), "identity": result.get("identity")}
        if waited >= QUIET_CONTROL_TIMEOUT_SECONDS:
            return {"ok": False, "mechanism": "media_element",
                    "reason": "provider_did_not_follow", "paused": paused, "element": result}
        page.wait_for_timeout(QUIET_CONTROL_POLL_MS)
        waited += QUIET_CONTROL_POLL_MS / 1000.0


def _wait_controls_hidden(page: Any, *, controls_visible: Callable[[Any], bool],
                          timeout: float = CONTROLS_FADE_TIMEOUT_SECONDS,
                          poll_ms: int = CONTROLS_FADE_POLL_MS) -> bool:
    """轮询等站点自动收回播放控件（进度栏）。

    **轮询必须零鼠标输入**：判据是纯 DOM 探针（``page.evaluate``），任何
    ``mouse.move`` 都会把站点的隐藏计时重置，于是永远等不到消退（实测）。
    超时不抛错，只返回 ``False`` 交调用方打 WARN——控件没消退不该把「已回到
    开头」变成失败，后面还有更准的判据。

    实测（``tools/probe_controls_fade.py``，Disney+ Chrome）：带着正负对照 ——
    原生位移唤出后探针必报可见，随后 3.34s（播放）/ 3.38s（暂停）自动收回，
    两种状态一致。
    """
    waited = 0.0
    while True:
        if not controls_visible(page):
            return True
        if waited >= timeout:
            return False
        page.wait_for_timeout(poll_ms)
        waited += poll_ms / 1000.0


def _prime_controls_visible(page: Any) -> bool:
    """Prime 的正片进度条是否在页面上（纯 DOM 扫描，不移动指针）。

    不能用 ``pv_seek.find_scrubber``：它内部会 hover 唤控件，正好把隐藏计时重置，
    等待消退就永远等不到。
    """
    from pv_seek import SCRUBBER_JS, safe_evaluate

    candidates = safe_evaluate(page, SCRUBBER_JS) or []
    return any(c.get("tag") == "input" and c.get("h", 0) <= 16 for c in candidates)


def _media_controls_visible(page: Any) -> bool:
    """media 系（hbo/netflix/disneyplus）的进度条是否在页面上（纯 DOM，零鼠标输入）。

    Netflix 的 ``role=slider`` 手柄与 HBO/Disney+ 的细轨道都由 ``find_scrubber_deep``
    覆盖；控件被收回时它连候选都读不到（实测缓冲/收回时 ``candidates: []``）。
    """
    from media_probe import find_scrubber_deep

    return find_scrubber_deep(page, read_player(page))["bar"] is not None


def _netflix_seek_to_start(page: Any, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Netflix 回开头：只调站点播放器自己的 ``seek(0)``，不回退拖动进度条。

    首选播放器对象（实测 ``tools/probe_netflix_player_seek.py``，证据
    ``shots/netflix-player-seek.json``）：``player.seek`` 存在（``seek.length=1``）、
    单位是**秒**，``seek(0)`` 落点读回 ≈0 后继续推进（after t=7.95）。比起拖轨道，
    它不依赖手柄位置、不需要唤出控件、也不需要 ``ArrowLeft`` 收尾——用户实际要求就是
    “回开头不要拖进度条”。

    它是站点内部 API，不是原生输入；失败时直接返回原因，不回退到拖轨道。
    """
    from media_probe import sample_time

    player = read_player(page)
    feature = feature_video(player)
    if feature is None:
        return {"mechanism": "none", "ok": False, "reason": "no_player_on_this_page"}
    baseline = feature.get("t")
    api = _netflix_player_seek_start(page, sample_time)
    if api["ok"]:
        return {"mechanism": "player_api", "ok": True, "reason": None,
                "player_seek": api, "baseline": baseline,
                "position": api.get("position"), "paused": _feature_paused(page)}
    return {"mechanism": "player_api", "ok": False, "reason": api.get("reason"),
            "player_seek": api, "baseline": baseline, "position": api.get("position")}


def _netflix_player_play(page: Any) -> dict[str, Any]:
    """调站点播放器对象自己的 ``play()`` 恢复播放，并轮询确认站点真的跟了。

    背景（2026-11-17 实机，Downloads/look 两次 422 ``start_from_beginning_failed``）：
    元素级 ``video.play()`` 不更新站点的播放器状态机，控制器会在几秒内把
    ``paused`` 重新压回元素（quiet 恢复报 ``provider_did_not_follow``），而暂停态下
    ``player.seek(0)`` 又不被处理，整个回开头就失败。播放器对象的 ``play()`` 走站点
    自己的状态机（该对象实测有 play/pause/seek，shots/netflix-player-seek.json），
    不引入任何原生输入。确认读数用 ``_feature_paused``，与 quiet 路径同一判据。
    """
    result: dict[str, Any] = {"ok": False, "mechanism": "player_api", "reason": None}
    try:
        call = page.main_frame.evaluate(NETFLIX_PLAYER_PLAY_JS)
    except (PlaywrightError, AttributeError) as exc:
        result["reason"] = f"evaluate_failed:{exc.__class__.__name__}"
        return result
    result["call"] = call
    if not call.get("called"):
        result["reason"] = str(call.get("reason") or "player_play_unavailable")
        return result
    waited = 0.0
    while True:
        paused = _feature_paused(page)
        if paused is None:
            result["reason"] = "feature_unreadable"
            return result
        if not paused:
            result.update({"ok": True, "seconds": round(waited, 2)})
            return result
        if waited >= NETFLIX_PLAYER_PLAY_CONFIRM_SECONDS:
            result["reason"] = "provider_did_not_follow"
            result["paused"] = paused
            return result
        page.wait_for_timeout(QUIET_CONTROL_POLL_MS)
        waited += QUIET_CONTROL_POLL_MS / 1000.0


def _netflix_player_seek_start(page: Any, sample_time: Any) -> dict[str, Any]:
    """调 ``player.seek(0)`` 并轮询落点；未到位时最多补一次调用、必要时先恢复播放。

    实测约束：跳变后播放器重新缓冲，位置要过几秒才变（调完立即读是旧值）；暂停态下
    站点可能根本不处理 seek——拖动路径就是靠恢复播放来确认应用的，这里沿用同一前提。
    落点落在 2-30 秒（跳转生效但没到 0）时补一次 ``seek(0)``，不必去拖轨道。
    """
    result: dict[str, Any] = {"ok": False, "reason": "player_seek_unavailable",
                              "position": None, "attempts": 0, "calls": 0}
    calls = 0
    for attempt in range(1, NETFLIX_PLAYER_SEEK_ATTEMPTS + 1):
        result["attempts"] = attempt
        if calls < NETFLIX_PLAYER_SEEK_MAX_CALLS:
            try:
                call = page.main_frame.evaluate(NETFLIX_PLAYER_SEEK_JS, [0])
            except (PlaywrightError, AttributeError) as exc:
                result["reason"] = f"evaluate_failed:{exc.__class__.__name__}"
                return result
            result["calls"] = calls = calls + 1
            result["call"] = call
            if not call.get("called"):
                result["reason"] = str(call.get("reason") or "player_seek_unavailable")
                return result
            result["reason"] = "player_seek_not_applied"
        position = sample_time(page)
        result["position"] = position
        if position is not None and position <= NETFLIX_PLAYER_SEEK_LANDED_SECONDS:
            result.update({"ok": True, "reason": None})
            return result
        if position is not None and position <= NETFLIX_APPLIED_SECONDS:
            continue  # 下一轮会补一次 seek(0)（额度用完则只等落点）
        if attempt == 1 and _feature_paused(page):
            control = _set_playing_quiet(page, True, reader=_media_read_state,
                                         feature_of=_media_feature_of)
            result["resume_state"] = control
            result["resumed"] = bool(control.get("ok"))
            if not control.get("ok"):
                # 元素 play() 被站点控制器压回（provider_did_not_follow）时，改调
                # 站点播放器对象自己的 play() —— 与 seek 同一状态机，仍然零原生输入；
                # 其他失败原因（读不到正片/导航中）维持快速失败。
                if control.get("reason") == "provider_did_not_follow":
                    play = _netflix_player_play(page)
                    result["resume_fallback"] = play
                    result["resumed"] = bool(play.get("ok"))
                if not result["resumed"]:
                    result["reason"] = "seek_resume_failed"
                    return result
            continue
        page.wait_for_timeout(NETFLIX_PLAYER_SEEK_POLL_MS)
    return result


def _netflix_drag_to_start(page: Any, sample_time: Any,
                           baseline: float | None) -> dict[str, Any]:
    """回退路径：轨道内松手提交 seek → 等它真正应用 → 恢复播放 → ArrowLeft 收进开头。

    四步都不可省（实测）：Prime 式越界松手在 Netflix 上**不提交**，还把它当成
    点了播放器背景 → 暂停；轨道内松手提交后 currentTime 仍是旧值（实测 213.3 秒不变）
    且 paused=true，播放器在重新缓冲——只等 1-3 秒不够，必须等位置真降下来，
    否则会向调用方报「已回到开头」而实际停在原地。
    """
    from pv_seek import drag_to_start

    # 指针静止时 Netflix 会收回控件（含 role=slider 手柄），必须先原生移动唤出。
    # 不能用 pv_seek.reveal_controls：它按 video 底缘 hover，而 Netflix 的 video 实测
    # 1576x1086、比无 viewport 的窗口（innerHeight≈900）还高，底缘落在窗口之外，
    # 控件根本不出现（实测 chrome 只剩 player-view，seek 报 scrubber_not_found）。
    hover_visible_player(page)
    bar, candidates = _find_netflix_scrubber(page)
    if bar is None:
        return {"mechanism": "drag", "ok": False, "reason": "scrubber_not_found",
                "candidates": candidates}
    track = bar.get("track")
    if not track:
        return {"mechanism": "drag", "ok": False, "reason": "track_not_found",
                "scrubber": bar, "candidates": candidates}

    drag = drag_to_start(page, bar, sample=lambda: sample_time(page),
                         from_fraction=0.5, release_x=track["x"] + NETFLIX_TRACK_INSET)
    applied = _wait_for_netflix_seek(page, sample_time, baseline)
    if applied["position"] is None:
        return {"mechanism": "drag_plus_keyboard", "ok": False, "reason": "seek_not_applied",
                "drag": drag, "scrubber": bar, "track": track, "baseline": baseline,
                "apply_attempts": applied["attempts"], "position": sample_time(page)}
    resumed = _wait_for_netflix_playback(page)
    arrow = _arrow_left_until_start(page, sample_time)
    position = arrow["position"]
    landed = position is not None and position <= NETFLIX_AT_START_SECONDS
    # 落定后不再等待：worker 在机制返回后还需 1.5 秒才读位置，而它的判据是 2.0 秒，
    # 多等一秒就会把「已回到开头」变成假失败（落点在 0 附近重新缓冲时位置是不动的）。
    return {"mechanism": "drag_plus_keyboard", "ok": landed,
            "reason": None if landed else "did_not_reach_start",
            "drag": drag, "scrubber": bar, "track": track, "baseline": baseline,
            "applied": applied["position"], "apply_attempts": applied["attempts"],
            "resumed": resumed, "arrow_left_presses": arrow["arrow_left_presses"],
            "position": position, "paused": _feature_paused(page)}


# Disney+ 把播放器对象挂在 <video> 上方的 React fiber 上（``seek(ms)``/``scrub``/``play``/
# ``pause``，真实内容时间在 ``timeline.info.playheadPositionMs``）。这是站点内部 API，
# 与仓库「不改页面、不注入行为脚本」的边界冲突，所以默认不启用：只在原生拖动拿不到
# 进度条（实测形态未知）时作为最后手段，且只读取事实 + 调用站点自己的方法。
DISNEYPLUS_PLAYER_JS = r"""() => {
  const isPlayer = (value) => value && typeof value === 'object'
    && typeof value.seek === 'function' && typeof value.scrub === 'function'
    && typeof value.play === 'function' && typeof value.pause === 'function';
  const fromObject = (value) => {
    if (!value || typeof value !== 'object') return undefined;
    let keys;
    try { keys = Object.keys(value); } catch (error) { return undefined; }
    for (const key of keys.slice(0, 60)) {
      let candidate;
      try { candidate = value[key]; } catch (error) { continue; }
      if (isPlayer(candidate)) return candidate;
    }
    return undefined;
  };
  const fiberOf = (element) => {
    let node = element;
    while (node) {
      const key = Object.keys(node).find(
        (item) => item.startsWith('__reactFiber$') || item.startsWith('__reactInternalInstance$'));
      if (key) return [node, node[key]];
      node = node.parentElement;
    }
    return [null, null];
  };
  const climb = (fiber, visit) => {
    let steps = 0;
    while (fiber && steps < 400) {
      steps++;
      const hit = visit(fiber);
      if (hit) return hit;
      fiber = fiber.return;
    }
    return null;
  };
  const playerInFiber = (fiber) => {
    let found = fromObject(fiber.memoizedProps);
    let hook = fiber.memoizedState;
    let hookSteps = 0;
    while (hook && hookSteps < 20 && !found) {
      found = fromObject(hook.memoizedState);
      hook = hook.next;
      hookSteps++;
    }
    if (!found && fiber.stateNode && typeof fiber.stateNode === 'object') {
      found = fromObject(fiber.stateNode);
    }
    return found;
  };
  let host = null;
  let player = null;
  for (const video of document.querySelectorAll('video')) {
    const [element, fiber] = fiberOf(video);
    host = element;
    player = climb(fiber, playerInFiber);
    if (player) break;
  }
  if (!player) return {found: false, videos: document.querySelectorAll('video').length};
  // 同一棵 fiber 上还有播放控制 context（含 seekTo），作为 seek 的兜底
  const [, hostFiber] = host ? fiberOf(host) : [null, null];
  const context = hostFiber ? fromObject(hostFiber.memoizedProps?.value) : undefined;
  let positionMs = null;
  try {
    const raw = player.timeline?.info?.playheadPositionMs;
    if (typeof raw === 'number' && isFinite(raw)) positionMs = raw;
  } catch (error) { positionMs = null; }
  return {found: true, positionMs, hasSeekTo: !!(context && typeof context.seekTo === 'function')};
}"""

DISNEYPLUS_SEEK_JS = r"""([targetMs, preferSeekTo]) => {
  const isPlayer = (value) => value && typeof value === 'object'
    && typeof value.seek === 'function' && typeof value.scrub === 'function'
    && typeof value.play === 'function' && typeof value.pause === 'function';
  const fromObject = (value) => {
    if (!value || typeof value !== 'object') return undefined;
    let keys;
    try { keys = Object.keys(value); } catch (error) { return undefined; }
    for (const key of keys.slice(0, 60)) {
      let candidate;
      try { candidate = value[key]; } catch (error) { continue; }
      if (isPlayer(candidate)) return candidate;
    }
    return undefined;
  };
  const fiberOf = (element) => {
    let node = element;
    while (node) {
      const key = Object.keys(node).find(
        (item) => item.startsWith('__reactFiber$') || item.startsWith('__reactInternalInstance$'));
      if (key) return [node, node[key]];
      node = node.parentElement;
    }
    return [null, null];
  };
  const climb = (fiber, visit) => {
    let steps = 0;
    while (fiber && steps < 400) {
      steps++;
      const hit = visit(fiber);
      if (hit) return hit;
      fiber = fiber.return;
    }
    return null;
  };
  const playerInFiber = (fiber) => {
    let found = fromObject(fiber.memoizedProps);
    let hook = fiber.memoizedState;
    let hookSteps = 0;
    while (hook && hookSteps < 20 && !found) {
      found = fromObject(hook.memoizedState);
      hook = hook.next;
      hookSteps++;
    }
    if (!found && fiber.stateNode && typeof fiber.stateNode === 'object') {
      found = fromObject(fiber.stateNode);
    }
    return found;
  };
  let host = null;
  let player = null;
  for (const video of document.querySelectorAll('video')) {
    const [element, fiber] = fiberOf(video);
    host = element;
    player = climb(fiber, playerInFiber);
    if (player) break;
  }
  if (!player) return {ok: false, reason: 'player_object_not_found'};
  if (preferSeekTo && host) {
    const [, hostFiber] = fiberOf(host);
    const context = hostFiber ? fromObject(hostFiber.memoizedProps?.value) : undefined;
    if (context && typeof context.seekTo === 'function') {
      context.seekTo(targetMs / 1000);
      return {ok: true, mechanism: 'seekTo'};
    }
  }
  player.seek(targetMs);
  return {ok: true, mechanism: 'seek'};
}"""

# 提交后位置仍停在旧值：实测 Netflix 要几秒才应用（213.34 → 5.77），Disney+ 实测 2-4 秒
DISNEYPLUS_APPLY_ATTEMPTS = 30
DISNEYPLUS_AT_START_SECONDS = 2.0
# 「在播的不是正片」判据已**撤销**（2026-11-22 D:/look）：Disney+ 的
# ``<video>.duration`` 是 MSE 当前分段（实测 25.06/28.01/…/68.05 秒、随分段追加
# 增长，有时为 null），不是整集时长；整集时长只在站点进度条的
# ``aria-valuemax``（实测 2287/2804/3169 秒）。拿有限时长当「预告」会把真正的
# 正片拒掉（真实事故：44 秒分段被 300 秒门拒成 content_not_feature）。
# ``player.seek(ms)`` 的**必要**前置条件：readyState >= 2。
# 两次实测：ready=4 时 7/7 成功；ready=0 时 seek 返回 ok 但位置完全不动
# （interface 侧 baseline_ms=303236、30 次重试后 applied 仍是 303.24）。
# ready 在 Disney+ 上不是恒为 0/1 —— 大部分采样是 0/1、偶尔回到 4，所以要等它。
DISNEYPLUS_READY_MIN = 2
DISNEYPLUS_READY_ATTEMPTS = 40
# 换源窗口内那次 seek 是竞争，不是确定失败：重试一次（实测 7/7 成功都是 ready=4 + src 未变）
DISNEYPLUS_SEEK_ATTEMPTS = 2
# 站点自己的内容位置：进度条的 ARIA 滑块（2026-11-22 实测）。
# 产物：``aria-valuenow``（内容秒）/ ``aria-valuemax``（正片时长）/ ``aria-valuetext``
# （``12:36 of 25:14``）。这是唯一与画面一致的读数——元素 ``currentTime`` 在 pbx 播放器上
# 是**每个 MSE 源自己的时钟**：实测站点在 0:01（进度条 0.15%）时元素读数 ≈24 秒，
# 站点在 12:36（50.08%）时也是 ≈24 秒（换源后从新的 buffered 起点重算）。
# 控件收回后这个元素不在 DOM 里，所以读之前要真实位移唤出（同 ``hover_visible_player``）。
DISNEYPLUS_PROGRESS_JS = r"""() => {
  const matches = [];
  const walk = (root) => {
    for (const el of root.querySelectorAll('[data-qa="progress-bar.seekableRange"], .progress-bar__seekable-range')) {
      matches.push(el);
    }
    for (const el of root.querySelectorAll('*')) if (el.shadowRoot) walk(el.shadowRoot);
  };
  walk(document);
  const el = matches[0];
  if (!el) return {found: false, mounted: false};
  const num = (name) => {
    const raw = el.getAttribute(name);
    const value = raw === null ? NaN : Number(raw);
    return Number.isFinite(value) ? value : null;
  };
  const r = el.getBoundingClientRect();
  return {
    found: true,
    mounted: r.width > 0 && r.height > 0,
    seconds: num('aria-valuenow'),
    max_seconds: num('aria-valuemax'),
    text: el.getAttribute('aria-valuetext'),
    rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
    label: el.getAttribute('aria-label'),
    dataQa: el.getAttribute('data-qa'),
  };
}"""


def _disneyplus_progress_report(page: Any) -> dict[str, Any]:
    """只读一次进度条的 ARIA 滑块；读不到页面时返回带 error 的标记。"""
    try:
        report = page.evaluate(DISNEYPLUS_PROGRESS_JS)
    except PlaywrightError as exc:
        return {"found": False, "mounted": False, "error": exc.__class__.__name__}
    return report if isinstance(report, dict) else {"found": False, "mounted": False,
                                                    "error": "unexpected_report"}


def disneyplus_site_position(page: Any, *, attempts: int = 4,
                              reveal: bool = True) -> dict[str, Any]:
    """站点自己的内容位置（秒）；控件被收回时先真实位移再重读。

    落点判据的唯一可信来源（见 ``DISNEYPLUS_PROGRESS_JS`` 的取证）。只读 + 一次位移，
    不改页面；``attempts`` 是「读不到就唤出再读」的轮数，控件渲染有几秒延迟。
    """
    last: dict[str, Any] = {"found": False, "mounted": False}
    for attempt in range(1, attempts + 1):
        last = _disneyplus_progress_report(page)
        if last.get("mounted"):
            return {**last, "attempts": attempt}
        if not reveal or attempt >= attempts:
            break
        hover_visible_player(page, settle_ms=300)
        page.wait_for_timeout(300)
    return {**last, "attempts": attempts}


def _disneyplus_feature_video(player: dict[str, Any] | None) -> dict[str, Any] | None:
    """Disney+ 正片 ``<video>``：MSE 流没有可用 ``duration``，不能用时长当判据。

    实测（``tools/probe_disney_detail.py`` 在 ``/es-es/play/<uuid>`` 上）：播放器同时挂着两个
    ``<video>`` —— 一个是 0x0、``duration=null`` 的空壳（音频/广告槽），另一个是 1600x900、
    正在播放、``src`` 为 ``blob:`` 的正片，两个的 ``duration`` 都是 ``null``：MSE 的
    ``duration`` 为 ``Infinity``，探针的 ``isFinite`` 过滤把它变成 ``null``。
    所以判据换成「有画面尺寸 + blob/MSE 源」，拿不到尺寸时才退回时长。
    """
    videos = (player or {}).get("videos") or []
    def pixels(video: dict[str, Any]) -> int:
        """从 '宽x高' 字符串解析像素面积；形状异常时记 0（视为无画面）。"""
        try:
            width_text, height_text = str(video.get("size") or "0x0").split("x", 1)
            return int(width_text) * int(height_text)
        except ValueError:
            return 0

    sized = [video for video in videos if pixels(video) > 0]
    pool = sized or [video for video in videos if (video.get("duration") or 0) > 0]
    if not pool:
        return None
    return max(pool, key=lambda video: (pixels(video), video.get("ready") or 0))


def _disneyplus_read_state(page: Any) -> dict[str, Any] | None:
    """Disney+ 快照：media 探针普查 + React fiber 探针，给正片补上内容时间 ``contentT``。"""
    snapshot = read_player(page)
    if snapshot is None:
        return None
    probe = safe_probe(page)
    feature = _disneyplus_feature_video(snapshot)
    if feature is not None and probe is not None and probe.get("found"):
        raw = probe.get("positionMs")
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
            # 正片身份确认打印要能看到两个时间：它们实测并不相等
            feature = {**feature, "contentT": round(raw / 1000.0, 2),
                       "playerApi": bool(probe.get("hasSeekTo"))}
    return {**snapshot, "_feature": feature}


def _disneyplus_time_of(state: dict[str, Any] | None) -> float | None:
    """内容时间优先用 ``playheadPositionMs``，读不到才退回 ``currentTime``。

    实测两者分离（同一次采样：``currentTime=20.03``、``playheadPositionMs=51362``）。
    监控的推进/停滞判据必须用内容时间，否则拖到开头后相对于 MSE 基准的 ``currentTime``
    会得出错误结论。
    """
    feature = (state or {}).get("_feature") or {}
    content_time = feature.get("contentT")
    return content_time if content_time is not None else feature.get("t")


def _disneyplus_duration_of(feature: dict[str, Any]) -> float | None:
    """Disney+ 时长：正片是 MSE 流，``duration`` 常为 null，读不到时退回内容时长字段。"""
    return feature.get("duration") or feature.get("contentDuration")


def _disneyplus_identify(state: dict[str, Any] | None) -> str:
    """正片身份打印：额外带 ``contentT``（站点内部内容时间），因为 Disney+ 的两个时间并不相等。"""
    feature = (state or {}).get("_feature")
    if feature is None:
        return "feature=<none>"
    return (
        f"feature=[frame{feature['frame']} {feature['size']} dur={feature['duration']} "
        f"t={feature['t']} contentT={feature.get('contentT')} "
        f"muted={feature['muted']} ready={feature['ready']} paused={feature['paused']} "
        f"err={feature['error']}]"
    )


def safe_probe(page: Any) -> dict[str, Any] | None:
    """React fiber 探针；页面在导航时返回 None（不是「没有播放器」）。"""
    try:
        return page.evaluate(DISNEYPLUS_PLAYER_JS)
    except PlaywrightError as exc:
        print(f"[WARN] Disney+ player probe failed: {exc.__class__.__name__}")
        return None


def disneyplus_position(page: Any) -> float | None:
    """内容位置（秒）：站点进度条的 ARIA 滑块优先，其次 fiber 的内容时间。

    **不回退元素 ``currentTime``**：实测它与画面脱节（站点 0:01 时读数 ≈24 秒；
    站点 12:36 时同样 ≈24 秒，换源后从 buffered 起点重算），拿它当落点只会误报。
    读不到就返回 ``None``（不把未知当成功）。
    """
    site = disneyplus_site_position(page, attempts=1, reveal=False)
    seconds = site.get("seconds") if site.get("mounted") else None
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
        return round(float(seconds), 2)
    report = safe_probe(page)
    raw = (report or {}).get("positionMs")
    if report is not None and report.get("found") and isinstance(raw, (int, float)) \
            and not isinstance(raw, bool):
        return round(raw / 1000.0, 2)
    return None


def _disneyplus_player_api_seek(page: Any) -> dict[str, Any]:
    """调站点播放器对象 seek(0)；返回带 baseline_ms 与 hasSeekTo 的结果。"""
    probe = safe_probe(page)
    if probe is None or not probe.get("found"):
        return {"ok": False, "reason": "player_object_not_found", "probe": probe}
    try:
        result = page.evaluate(DISNEYPLUS_SEEK_JS, [0, True])
    except PlaywrightError as exc:
        return {"ok": False, "reason": exc.__class__.__name__}
    return {**(result or {}), "baseline_ms": probe.get("positionMs"),
            "hasSeekTo": probe.get("hasSeekTo")}


def _disneyplus_source_signature(state: dict[str, Any] | None) -> str | None:
    """正片 ``src`` 的尾段。换源（新 blob）是 seek 失败的实测签名。"""
    src = ((state or {}).get("_feature") or {}).get("src")
    return str(src)[-24:] if src else None


def _disneyplus_wait_ready(page: Any, *, attempts: int = DISNEYPLUS_READY_ATTEMPTS) -> dict[str, Any]:
    """等正片 ``readyState >= 2`` 且内容时间可读，否则不发 seek。

    实测依据（``shots/disney-seek.log`` 的三组对照 + 接口侧 422）：
      - ``ready=4`` 时 ``player.seek(0)`` 7 次全成功（在播、暂停+ready4、暂停都成功，
        与 ``paused`` 无关）；
      - 两次失败都伴随 ``src`` 变成**新的 blob**、``readyState`` 掉到 0/1，之后再调 seek 也无反应；
      - 接口侧失败的探针日志：只隔 3 秒、且第一次探测的 ``contentT`` 还是 ``None`` 就发起了 seek
        —— 正好打在播放器换 MSE 源的窗口上，调用落到了换源前的旧 ``<video>`` 上。

    **就绪门是两个条件，都在 Chrome 上实测过**（Edge 的对应现象是它根本不真正播放，见 AGENTS.md）：
      - ``readyState >= 2`` 必须有：ready=4 时 ``player.seek(0)`` 生效
        （Chrome 实测 303.31 → 0.2）；在 Edge 上 ready=0 时调用会返回 ``ok`` 但位置
        **完全不动**（``baseline_ms=303236``、30 次重试后 ``applied`` 仍是 303.24，``src`` 未变）。
        所以要**等**它，而不是把 0 当成可用状态（`DISNEYPLUS_READY_ATTEMPTS` 给了 20 秒预算）。
      - ``src`` 在观察期内必须保持稳定：换源（新 blob）窗口里 seek 会落到旧 ``<video>`` 上，
        那种失败交给下面的重试处理。
    """
    state: dict[str, Any] = {}
    signature = None
    for attempt in range(1, attempts + 1):
        state = _disneyplus_read_state(page) or {}
        feature = state.get("_feature") or {}
        content_time = feature.get("contentT")
        ready = feature.get("ready") or 0
        mark = _disneyplus_source_signature(state)
        if signature is None:
            signature = mark
        stable = mark is not None and mark == signature
        if content_time is not None and ready >= DISNEYPLUS_READY_MIN and stable:
            return {"ok": True, "attempts": attempt, "ready": ready,
                    "contentT": content_time, "src": mark}
        if not stable:
            # 换了源：重置稳定基线，重新开始观察
            signature = mark
        page.wait_for_timeout(500)
    feature = state.get("_feature") or {}
    return {"ok": False, "reason": "player_not_ready", "attempts": attempts,
            "ready": feature.get("ready"), "contentT": feature.get("contentT")}

def _disneyplus_player_api_seek_to_start(page: Any) -> dict[str, Any]:
    """站点播放器对象 seek(0) → 回读确认；撞上换源竞争就重试一次。

    两个实测教训直接写进流程：① 先过就绪门（见 ``_disneyplus_wait_ready``），
    ② 换源窗口内那次 seek 必须重试，而不是拿着失败结果去回读 15 秒。
    """
    probe = safe_probe(page)
    if probe is None or not probe.get("found"):
        return {"mechanism": "none", "ok": False, "reason": "player_object_not_found",
                "player_api": {"ok": False, "reason": "player_object_not_found"}}
    last: dict[str, Any] = {}
    for attempt in range(1, DISNEYPLUS_SEEK_ATTEMPTS + 1):
        readiness = _disneyplus_wait_ready(page)
        if not readiness["ok"]:
            return {"mechanism": "none", "ok": False, "reason": "player_not_ready",
                    "readiness": readiness, "seek_attempts": attempt, "last": last}
        before = _disneyplus_read_state(page) or {}
        baseline = _disneyplus_time_of(before)
        note = _disneyplus_player_api_seek(page)
        if not note.get("ok"):
            return {"mechanism": "none", "ok": False, "reason": note.get("reason"),
                    "player_api": note, "readiness": readiness}
        applied = _wait_for_disneyplus_position(page, baseline=baseline)
        if applied["ok"]:
            return {"mechanism": "player_api", "ok": True, "reason": None,
                    "player_api": note, "api": note, "readiness": readiness,
                    "baseline": applied["baseline"], "applied": applied["seconds"],
                    "apply_attempts": applied["attempts"], "seek_attempts": attempt}
        reloaded = _disneyplus_source_signature(before) \
            != _disneyplus_source_signature(_disneyplus_read_state(page))
        last = {"player_api": note, "api": note, "baseline": applied["baseline"],
                "applied": applied["seconds"], "apply_attempts": applied["attempts"],
                "readiness": readiness, "source_reloaded": reloaded}
        if not reloaded:
            break
    return {"mechanism": "player_api", "ok": False,
            "reason": "source_reload_race" if last.get("source_reloaded") else "did_not_reach_start",
            "seek_attempts": DISNEYPLUS_SEEK_ATTEMPTS, "last": last, **last}


def _wait_for_disneyplus_position(page: Any, *, attempts: int = DISNEYPLUS_APPLY_ATTEMPTS,
                                 at_start: float = DISNEYPLUS_AT_START_SECONDS,
                                 baseline: float | None = None) -> dict[str, Any]:
    """等位置真的落到开头；读不到位置时 ``ok=False``（绝不把「未知」当成功）。

    ``baseline`` 必须由**发起 seek 之前**的读数传入：默认自己重读会把上一次提交后的位置
    当成基线，报出误导结论（接口侧那次实测报的 `348.15 → 362.81`、看起来「位置往上走」，
    实际那个基线是 seek 之前的值，而 seek 根本没生效）。

    读数来自站点进度条的 ARIA 滑块，控件收回后元素不在 DOM 里；连续几拍读不到就真实
    位移唤出一次（0.5 秒粒度，四拍一次），不靠元素 currentTime 代替。
    """
    if baseline is None:
        baseline = disneyplus_position(page)
    seconds: float | None = None
    unreadable = 0
    for attempt in range(1, attempts + 1):
        page.wait_for_timeout(500)
        seconds = disneyplus_position(page)
        if seconds is None:
            unreadable += 1
            if unreadable % 4 == 0:
                hover_visible_player(page, settle_ms=200)
            continue
        if seconds > at_start:
            continue
        if baseline is None or baseline <= at_start or seconds < baseline - 0.5:
            return {"ok": True, "seconds": seconds, "baseline": baseline, "attempts": attempt}
    return {"ok": False, "seconds": seconds, "baseline": baseline, "attempts": attempts}


def _disneyplus_seek_to_start(page: Any, snapshot: dict[str, Any] | None,
                              *, allow_player_api: bool = True) -> dict[str, Any]:
    """Disney+：原生拖动进度条（2026-11-22 实机取证，证据 ``shots/disney-overlay-cause.json``）。

    推翻旧结论（“命中链报 covered 就不可拖”）：
      - 控件浮层 ``main-app-controls-overlay`` 确实是所有按点的命中链顶端
        （``pointer-events:auto``、整屏 1584x771），所以 ``hit`` 恒报 covered；
      - 但按下照样生效：按住时站点在进度条旁弹出目标时间（85% → ``21:27``、
        已播放段右端 → ``1:03``、50% → ``12:37``、最左 → ``0:01``），松手后站点
        自己的已播放宽度随之落到 ``0.05-0.08%``（= 开头）。四个组合
        （85% / 已播放段右端 × 播放 / 暂停）全部生效；无输入对照只前进不回落。
      - 所以“covered”不是可拖动性的证据，旧的一票否决让拖动从未发生，
        fallback 的 ``player.seek`` 又随 pbx 换代消失（``D:/look`` 422 的直接原因）。

    落点判据用站点自己的 ARIA 滑块（``disneyplus_position``），**不用元素 currentTime**：
    实测站点在 0:01 时元素读数 ≈24 秒，在 12:36 时也是 ≈24 秒（MSE 换源后从
    新的 buffered 起点重算）。预暂停由 worker 在 seek 之前做，这里不按键盘。
    """
    from media_probe import find_scrubber_deep
    from pv_seek import drag_to_start

    state = _disneyplus_read_state(page)
    feature = (state or {}).get("_feature")
    if feature is None:
        return {"mechanism": "none", "ok": False, "reason": "no_player_on_this_page",
                "player_api": {"ok": False, "reason": "no_player_on_this_page"}}
    hover_visible_player(page, settle_ms=400)
    scrubber = find_scrubber_deep(page, state)
    if scrubber["bar"] is None:
        # 再试一次悬停：控件收回/展开的时机不同，与 Netflix 的手柄重试同理
        hover_visible_player(page, settle_ms=600)
        state = _disneyplus_read_state(page)
        scrubber = find_scrubber_deep(page, state)
    bar = scrubber["bar"]
    if bar is not None:
        baseline = disneyplus_position(page)
        drag = drag_to_start(page, bar, sample=lambda: disneyplus_position(page))
        applied = _wait_for_disneyplus_position(page, baseline=baseline)
        return {"mechanism": "drag", "ok": applied["ok"],
                "reason": None if applied["ok"] else "did_not_reach_start",
                "drag": drag, "scrubber": bar,
                "candidates": scrubber.get("candidates", []),
                "baseline": applied["baseline"], "applied": applied["seconds"],
                "apply_attempts": applied["attempts"],
                "position_source": "site_progress_bar" if applied["seconds"] is not None
                else "unreadable"}

    if not allow_player_api:
        return {"mechanism": "none", "ok": False, "reason": "scrubber_not_found",
                "candidates": scrubber.get("candidates", []),
                "player_api": {"ok": False, "reason": "player_api_disabled"}}
    result = _disneyplus_player_api_seek_to_start(page)
    if result.get("player_api") is None:
        result["player_api"] = {"ok": False, "reason": result.get("reason")}
    result["candidates"] = scrubber.get("candidates", [])
    return result


def _find_netflix_scrubber(page: Any) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """找进度条手柄；找不到就重试。

    Netflix 随手柄一起收起的是整个底部控件，而播放器缓冲（spinner）时也会没有它：
    实测同一段代码在同一天一次拿得到、一次 ``candidates: []``，差别就是那一刻
    位置冻在 30.61 秒的缓冲状态。所以这里必须重试，不能只查一次。
    """
    from media_probe import find_scrubber_deep

    candidates: list[dict[str, Any]] = []
    for attempt in range(NETFLIX_SCRUBBER_ATTEMPTS):
        if attempt:
            page.wait_for_timeout(800)
        hover_visible_player(page, settle_ms=300)
        player = read_player(page)
        if feature_video(player) is None:
            continue
        found = find_scrubber_deep(page, player)
        candidates = found.get("candidates", [])
        if found["bar"] is not None:
            return found["bar"], candidates
    return None, candidates


def _feature_paused(page: Any) -> bool | None:
    """读 media 正片的 paused；读不到正片返回 None。"""
    feature = feature_video(read_player(page))
    return None if feature is None else bool(feature.get("paused"))


def _wait_for_netflix_seek(page: Any, sample_time: Any, baseline: float | None) -> dict[str, Any]:
    """等提交的 seek 真正应用到 ``currentTime``；位置只降不升才返回。

    松手后播放器在重新缓冲，位置一直是旧值且 ``paused=true``；只在这一轮确实暂停时
    才推一次 Space（不能连按：连按会把已经恢复的播放又关掉），位置降到
    ``NETFLIX_APPLIED_SECONDS`` 以下才算应用。``position=None`` 表示超预算仍未应用。
    """
    for attempt in range(1, NETFLIX_APPLY_ATTEMPTS + 1):
        hover_visible_player(page, settle_ms=0)
        position = sample_time(page)
        if position is not None and position <= NETFLIX_APPLIED_SECONDS \
                and (baseline is None or position < baseline - 1):
            return {"position": position, "attempts": attempt}
        feature = feature_video(read_player(page))
        if feature is not None and feature.get("paused"):
            page.keyboard.press("Space")
            page.wait_for_timeout(1_500)
        else:
            page.wait_for_timeout(500)
    return {"position": None, "attempts": NETFLIX_APPLY_ATTEMPTS}


def _arrow_left_until_start(page: Any, sample_time: Any) -> dict[str, Any]:
    """按 ArrowLeft（Netflix = -10 秒）把落点收进开头。

    每次按压后必须等位置真的下降：按压后 400ms 读到的仍是旧值，这并不是「按键没生效」
    ——实测按完 400ms 读到的仍是 5.81 秒，而探针里等 800ms + 动一下指针就能得到 0.98 秒。

    收尾再按一次把落点砸到 0（ArrowLeft 的目标被 clamp 到 0）：这次 seek 会让播放器
    重新缓冲，位置在 worker 的 1.5 秒复核窗口里冻在 0 附近。不砸这一下时实测机制返回
    0.46 秒、1.5 秒后读到 1.98 秒 —— 只差 0.02 秒就撞上它的 ``AT_START_SECONDS``(2.0)。
    """
    presses = 0
    position = sample_time(page)
    while presses < NETFLIX_MAX_ARROW_PRESSES and (
        position is None or position > NETFLIX_AT_START_SECONDS
    ):
        hover_visible_player(page, settle_ms=0)
        page.keyboard.press("ArrowLeft")
        presses += 1
        position = _wait_for_position_drop(page, sample_time, position)
    if position is not None and position > 0:
        hover_visible_player(page, settle_ms=0)
        page.keyboard.press("ArrowLeft")
        presses += 1
    return {"arrow_left_presses": presses, "position": position}


def _wait_for_position_drop(page: Any, sample_time: Any, before: float | None,
                            attempts: int = NETFLIX_ARROW_WAIT_ATTEMPTS) -> float | None:
    """等位置低于 ``before``（异步 seek 的落定信号）；超预算时返回最后一次读到的值。"""
    position = before
    for _attempt in range(attempts):
        page.wait_for_timeout(500)
        hover_visible_player(page, settle_ms=0)
        position = sample_time(page)
        if position is not None and (before is None or position < before - 0.5):
            break
    return position


def _wait_for_netflix_playback(page: Any) -> bool:
    """等播放恢复（Netflix）：与 Provider.ensure_playing 同一实现，按键预算按实测取 12 次。"""
    return _ensure_playing(page, reader=_media_read_state, feature_of=_media_feature_of,
                           attempts=NETFLIX_RESUME_ATTEMPTS)


def _prime_read_state(page: Any) -> dict[str, Any] | None:
    """Prime 的快照读取直接复用 pv_page.read_state（页面级单文档探针）。"""
    return read_state(page)


def _media_read_state(page: Any) -> dict[str, Any] | None:
    """HBO 侧没有 ``featurePlayer`` 字段；给快照补上 ``_feature``，让 Worker 逻辑原样复用。"""
    snapshot = read_player(page)
    return None if snapshot is None else {**snapshot, "_feature": feature_video(snapshot)}


def _prime_page_ready(page: Any) -> bool:
    """AWS 详情页：正片播放器出现即可操作（不要求已开始播放）。"""
    state = read_state(page)
    return state is not None and feature_state(state) is not None


def _disneyplus_page_ready(page: Any) -> bool:
    """Disney+ 就绪判据：正片 ``<video>``（带画面尺寸）出现即可。

    不能用 HBO 那套 ``[data-testid=play_button]``（HBO 专属），也不能靠时长：
    Disney+ 正片是 MSE 流，``duration`` 为 ``Infinity``/``null``。
    """
    return _disneyplus_feature_video(read_player(page)) is not None


def _media_page_ready(page: Any) -> bool:
    """HBO：详情页的 ``play_button`` 或播放页的正片 ``<video>`` 任一出现即可。

    实测``/show``、``/movie``、``/topical``、``/mini-series`` 都是详情页，
    详情页本身通常没有 ``<video>``，所以不能拿「有 video」当唯一判据。
    """
    try:
        if page.query_selector('[data-testid="play_button"], [data-testid="restart_button"]'):
            return True
    except PlaywrightError:
        # SPA 切路由时 execution context 被销毁；当作「还没就绪」继续轮询。
        return False
    return feature_video(read_player(page)) is not None


PROVIDERS: dict[str, Provider] = {
    PROVIDER_AWS: Provider(
        id=PROVIDER_AWS,
        label="Prime Video",
        home_url="https://www.primevideo.com/",
        host_domains=AWS_DOMAINS,
        launch_modes=("app", "web"),
        browsers=("edge", "chrome"),
        default_url="https://www.primevideo.com/settings/",
        page_ready_timeout=45.0,
        page_ready=_prime_page_ready,
        is_target_url=_aws_is_target_url,
        is_signed_out=_aws_is_signed_out,
        dismiss_consent=dismiss_consent,
        auto_play=True,
        seek=True,
        seek_to_start=_prime_seek_to_start,
        read_state=_prime_read_state,
        feature_state=feature_state,
        time_of=prime_feature_time,
        identify=identify,
        duration_of=_aws_feature_duration,
        player_error=_aws_player_error,
        content_error=_aws_content_error,
        snapshot_unreadable=_never_unreadable,
        no_trigger_error="play_trigger_not_found",
        selection_error="selection_not_ready",
        ensure_paused=partial(_ensure_paused, reader=_prime_read_state, feature_of=feature_state),
        controls_visible=_prime_controls_visible,
        wait_controls_hidden=partial(_wait_controls_hidden, controls_visible=_prime_controls_visible),
        ensure_playing=partial(_ensure_playing, reader=_prime_read_state, feature_of=feature_state),
        set_playing_quiet=partial(_set_playing_quiet, reader=_prime_read_state,
                                 feature_of=feature_state),
        # 控件浮层：document.head 里把播放器容器设为透明。详情页选片时不注入
        # （容器还不在）；monitor/start 在 seek 前和进监控前各写一次。
        set_overlay_hidden=_aws_set_overlay_hidden,
        # 片尾切集：回季页读清单 → 集入口起播（Prime 的入口形状是 /detail/<id>?autoplay=1）
        episodes=_PRIME_EPISODES,
        # Prime 可能在元素时长结束前数分钟连播，集入口页的 hero 此时仍可能指旧集。
        end_tail_ratio=0.9,
        # 播放信息：清单体系收编到 vod_info 契约（hero 语义见 aws_vod 模块头）
        vod_reader=aws_read_vod,
        # 启动前身份确认：先认详情页上的当前选择，再从该集入口重播并核对落地 ID。
        # 实测缺口：旧逻辑把「有视频在推进」当唯一判据，手动播放后直接 already_playing，
        # 从搜索结果页起播时退回 /search 后更是没有任何身份可比。
        identify_selection=_prime_identify_selection,
        launch_selection=_prime_launch_selection,
        close_before_identify=True,
        page_identity=prime_entry_detail_id,
        end_candidate=True,
    ),
    PROVIDER_HBO: Provider(
        id=PROVIDER_HBO,
        label="HBO Max",
        home_url="https://play.hbomax.com/home",
        host_domains=HBO_DOMAINS,
        launch_modes=("web",),
        browsers=("edge",),
        default_url=None,
        page_ready_timeout=60.0,
        page_ready=_media_page_ready,
        is_target_url=_hbo_is_target_url,
        is_signed_out=_hbo_is_signed_out,
        dismiss_consent=_no_consent,
        auto_play=False,
        seek=True,
        seek_to_start=_media_seek_to_start,
        read_state=_media_read_state,
        feature_state=lambda state: (state or {}).get("_feature"),
        time_of=lambda state: media_feature_time(state),
        identify=identify,
        duration_of=_media_feature_duration,
        player_error=_media_player_error,
        content_error=_media_content_error,
        snapshot_unreadable=_media_snapshot_unreadable,
        no_trigger_error="manual_selection_required",
        selection_error="hbo_page_not_selected",
        ensure_paused=partial(_ensure_paused, reader=_media_read_state, feature_of=_media_feature_of),
        controls_visible=_media_controls_visible,
        wait_controls_hidden=partial(_wait_controls_hidden, controls_visible=_media_controls_visible),
        ensure_playing=partial(_ensure_playing, reader=_media_read_state, feature_of=_media_feature_of),
        set_playing_quiet=partial(_set_playing_quiet, reader=_media_read_state,
                                 feature_of=_media_feature_of),
    ),
    PROVIDER_NETFLIX: Provider(
        id=PROVIDER_NETFLIX,
        label="Netflix",
        home_url="https://www.netflix.com/browse",
        host_domains=NETFLIX_DOMAINS,
        launch_modes=("web",),
        browsers=("edge",),
        default_url=None,
        page_ready_timeout=60.0,
        page_ready=_media_page_ready,
        is_target_url=_netflix_is_target_url,
        is_signed_out=_netflix_is_signed_out,
        dismiss_consent=_no_consent,
        auto_play=False,
        seek=True,
        seek_to_start=_netflix_seek_to_start,
        read_state=_media_read_state,
        feature_state=lambda state: (state or {}).get("_feature"),
        time_of=lambda state: media_feature_time(state),
        identify=identify,
        duration_of=_media_feature_duration,
        player_error=_media_player_error,
        content_error=_media_content_error,
        snapshot_unreadable=_media_snapshot_unreadable,
        ensure_paused=partial(_ensure_paused, reader=_media_read_state, feature_of=_media_feature_of),
        controls_visible=_media_controls_visible,
        wait_controls_hidden=partial(_wait_controls_hidden, controls_visible=_media_controls_visible),
        # Netflix 的恢复实测要试很多次（控件收回时页面级 Space 被丢弃），预算沿用旧的 12 次
        ensure_playing=partial(_ensure_playing, reader=_media_read_state,
                               feature_of=_media_feature_of, attempts=NETFLIX_RESUME_ATTEMPTS),
        set_playing_quiet=partial(_set_playing_quiet, reader=_media_read_state,
                                 feature_of=_media_feature_of),
        no_trigger_error="manual_selection_required",
        selection_error="netflix_page_not_selected",
        # 片尾切集：站点自己切了集（无缝连播）就接管并暂停，否则点原生「下一集」控件。
        # 身份走 /watch/<id>：它与站点内部的 getMovieId() 一致，但不是内部接口。
        episodes=_NETFLIX_EPISODES,
        content_identity=_netflix_content_identity,
        vod_reader=netflix_read_vod,
        head_start_takeover=True,
        # 落地剧名校验（2026-11-22 实机取证）：剧名来自
        # ``tools/probe_netflix_series_title.py`` 验证过的元数据树 ``video.title``；
        # 同剧连续 3 集×4 种读数逐字一致，零动作 9/9 可读，DOM 前缀 8/8 相同。
        # 只开第二道网，转移判定（series_identity）仍不装：季末换剧的
        # 「中断→重试」语义需要一次真实季末样本再决定是否改。
        landed_series_check=True,
        # 控件浮层视觉抑制（样式注入白名单之一，见 ``_netflix_set_overlay_hidden``）。
        # 人工选片和 monitor/stop 之后保留原生控件，monitor/start 再隐藏。
        set_overlay_hidden=_netflix_set_overlay_hidden,
        # 播放器 DOM 全屏只走元素接口，避免鼠标悬停误触速率控件。
        player_fullscreen=_netflix_player_fullscreen,
        player_shell_ready=_netflix_player_shell_ready,
        # 启动身份：/watch/<id> 即内容；不是 watch 页就拒绝启动（与 aws 同一道门）。
        # 不设 launch_selection：播放页本身就是目标，重载只会丢掉当前进度。
        identify_selection=_netflix_identify_selection,
        page_identity=netflix_watch_id,
    ),
    PROVIDER_DISNEYPLUS: Provider(
        id=PROVIDER_DISNEYPLUS,
        label="Disney+",
        home_url="https://www.disneyplus.com/home",
        host_domains=DISNEYPLUS_DOMAINS,
        launch_modes=("web",),
        # 用户实机结论：Edge 上 Disney+ 表现为「切片请求成功但画面不播」，
        # 换成 Chrome 就没这个问题。Chrome 排在前 = 默认首选；保留 edge 不破坏已有调用方。
        # 两个浏览器各自需要一次人工登录（cookie 无法搬运）。
        browsers=("chrome", "edge"),
        default_url=None,
        # SPA：实测三站的可操作控件都比 domcontentloaded 晚十几秒，预算沿用 media 站点的 60s。
        # Disney+ 自己的就绪耗时尚未实测，见 docs/PLAYBACK_AGENT_PROTOCOL.md 的未验证清单。
        page_ready_timeout=60.0,
        page_ready=_disneyplus_page_ready,
        is_target_url=_disneyplus_is_target_url,
        is_signed_out=_disneyplus_is_signed_out,
        dismiss_consent=_no_consent,
        # 与 HBO/Netflix 同构：登录、选片、点播放交给人工，脚本只做只读确认与后续控制。
        auto_play=False,
        seek=True,
        seek_to_start=_disneyplus_seek_to_start,
        read_state=_disneyplus_read_state,
        feature_state=lambda state: (state or {}).get("_feature"),
        time_of=_disneyplus_time_of,
        identify=_disneyplus_identify,
        duration_of=_disneyplus_duration_of,
        player_error=_media_player_error,
        content_error=_media_content_error,
        snapshot_unreadable=_media_snapshot_unreadable,
        no_trigger_error="manual_selection_required",
        selection_error="disneyplus_page_not_selected",
        ensure_paused=partial(_ensure_paused, reader=_disneyplus_read_state,
                              feature_of=_media_feature_of),
        controls_visible=_media_controls_visible,
        wait_controls_hidden=partial(_wait_controls_hidden, controls_visible=_media_controls_visible),
        ensure_playing=partial(_ensure_playing, reader=_disneyplus_read_state,
                               feature_of=_media_feature_of),
        set_playing_quiet=partial(_set_playing_quiet, reader=_disneyplus_read_state,
                                 feature_of=_media_feature_of),
        # 位置是站点内部的内容时间，门控刷新 + 小幅倒退，不能按严格递增判推进
        stall_window_seconds=30.0,
        monotonic_position=False,
        # 实测位置读数刷新空档最长 12s（1s 采样 45 次）。窗口取 30s：盖住空档，
        # 并给手动拖动后进度条属性晚几秒才跟上留余量。
        # 片尾切集：站点自己换集就接管并暂停，否则找「下一集」控件原生点击（见 AGENTS.md）
        episodes=_DISNEYPLUS_EPISODES,
        content_identity=_disneyplus_content_identity,
        vod_reader=disneyplus_read_vod,
        head_start_takeover=True,
        identity_change_confirms_advance=True,
        # 剧级身份：`document.title` 剥后缀就是剧名（实测 ``The Beauty | Disney+`` /
        # ``American Horror Story | Disney+``）。季集号读不到时靠它识别换剧。
        series_identity=True,
        landed_series_check=True,
        # 元素 currentTime/duration 是分段级的（2026-11-22 实测）：内容时长/位置只能读
        # 站点进度条（aria-valuemax/aria-valuenow）。不再装配 promo 时长帽——
        # 有限分段时长不是预告，拒它会误伤真正片。
        # 监控用 no-reveal 读取（不唤出控件条）；start/换集落点用 landing_position
        # （一次 reveal，事件里的位置/时长需要真值）。
        landing_position=disneyplus_site_position,
        content_progress=partial(disneyplus_site_position, attempts=1, reveal=False),
        # 控件浮层：蒙版 / 进度条 / title-bug / 小窗按钮各一条 opacity:0，
        # 按命中的 shadow root 写入。见 ``_disneyplus_set_overlay_hidden``。
        # 标题栏随控件卸载，监控期间按 DISNEYPLUS_OVERLAY_REFRESH_SECONDS 重放。
        set_overlay_hidden=_disneyplus_set_overlay_hidden,
        overlay_refresh_seconds=DISNEYPLUS_OVERLAY_REFRESH_SECONDS,
    ),
}

PROVIDER_CHOICES = tuple(PROVIDERS)


def get_provider(provider_id: str | None) -> Provider:
    """取 provider；未知取值抛 ``KeyError``，由调用方翻译成协议错误。"""
    return PROVIDERS[provider_id or DEFAULT_PROVIDER]


def host_belongs_to(provider: Provider, url: str) -> bool:
    """URL 的主机是否属于该 provider。用于拦住跨站点传参，不做路径校验。"""
    hostname = (urlparse(url).hostname or "").lower()
    return bool(hostname) and _domain_matches(hostname, provider.host_domains)


def browsers_for_mode(provider: Provider, launch_mode: str) -> tuple[str, ...]:
    """Return supported browsers in default-first order for a supported mode."""
    if launch_mode not in provider.launch_modes:
        return ()
    if launch_mode == "app":
        return tuple(browser for browser in provider.browsers if browser == "edge")
    return provider.browsers


def provider_capabilities() -> dict[str, Any]:
    """Static capabilities, independent of the worker command queue."""
    return {"version": 1, "providers": [
        {"id": provider.id, "label": provider.label, "modes": [
            {"id": mode, "browsers": list(browsers_for_mode(provider, mode))}
            for mode in provider.launch_modes
        ]}
        for provider in PROVIDERS.values()
    ]}


def provider_public_fields() -> list[dict[str, Any]]:
    """给 health 用的 provider 清单，调用方可据此决定传哪些参数。"""
    return [
        {
            "id": provider.id,
            "label": provider.label,
            "home_url": provider.home_url,
            "launch_modes": list(provider.launch_modes),
            "browsers": list(provider.browsers),
            "auto_play": provider.auto_play,
            "seek": provider.seek,
            # 片尾是否会自动切下一集（内部后台逻辑；调用方据此决定 stop/start 循环）
            "episodes": provider.episodes is not None,
            # 播放器层全屏是否自动点（目前仅 netflix）：F11 之外还会点站点自己的全屏按钮
            "player_fullscreen": provider.player_fullscreen is not None,
        }
        for provider in PROVIDERS.values()
    ]
