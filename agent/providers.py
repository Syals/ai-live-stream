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
import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any
from urllib.parse import urlparse

from media_probe import feature_time as media_feature_time
from media_probe import feature_video, identify, read_player
from playwright.sync_api import Error as PlaywrightError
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


# 市场/语言前缀：两字母国家码，可选带地区码（es-419 / en-gb / pt-br）。
# 内容段（video/movies/series/browse）都不是这个形状，所以不会互相吃掉。
_LOCALE_SEGMENT = re.compile(r"^[a-z]{2}(?:-[a-z0-9]{1,4})?$")


def _disneyplus_segments(url: str) -> list[str]:
    """取 Disney+ 路径段；首段是市场/语言 locale（如 es-419）时跳过它。"""
    parts = [part for part in urlparse(url).path.split("/") if part]
    if parts and _LOCALE_SEGMENT.match(parts[0]):
        return parts[1:]
    return parts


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
    # 无参数监控是否先自动点播放入口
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
    # 未在播放且需人工介入时的错误码。aws 保持历史取值 play_trigger_not_found。
    # hbo 的 manual_selection_required 意为「等人工点播放」——不是「没有可点的入口」，
    # 详情页的 [data-testid=play_button] 实测可启动正片，只是 auto_play 未启用。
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
    # 做判据，误报会把监控真的停掉（见 AGENTS.md）。默认 15s 对四站一致。
    stall_window_seconds: float = 15.0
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
        return {"mechanism": "drag", "ok": False, "reason": "scrubber_not_found",
                "candidates": scrubber.get("candidates", [])}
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
# 位置降到该值以下才算「提交的 seek 真的应用了」（实测旧值 213 秒 → 落点 5.8 秒）
NETFLIX_APPLIED_SECONDS = 30.0
NETFLIX_APPLY_ATTEMPTS = 30
NETFLIX_RESUME_ATTEMPTS = 12
# ArrowLeft 后等落点变化：实测按完 400ms 读到的仍是旧值，连按 5 次位置一直停在 5.81 秒
NETFLIX_ARROW_WAIT_ATTEMPTS = 12
# 手柄查找重试：播放器缓冲时会收起底部控件（连 role=slider 一起从 DOM 里消失）
NETFLIX_SCRUBBER_ATTEMPTS = 3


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
    """Netflix：轨道内松手提交 seek → 等它真正应用 → 恢复播放 → ArrowLeft 收进开头。

    四步都不可省（实测）：Prime 式越界松手在 Netflix 上**不提交**，还把它当成
    点了播放器背景 → 暂停；轨道内松手提交后 currentTime 仍是旧值（实测 213.3 秒不变）
    且 paused=true，播放器在重新缓冲——只等 1-3 秒不够，必须等位置真降下来，
    否则会向调用方报「已回到开头」而实际停在原地。
    """
    from media_probe import sample_time
    from pv_seek import drag_to_start

    # 指针静止时 Netflix 会收回控件（含 role=slider 手柄），必须先原生移动唤出。
    # 不能用 pv_seek.reveal_controls：它按 video 底缘 hover，而 Netflix 的 video 实测
    # 1576x1086、比无 viewport 的窗口（innerHeight≈900）还高，底缘落在窗口之外，
    # 控件根本不出现（实测 chrome 只剩 player-view，seek 报 scrubber_not_found）。
    hover_visible_player(page)
    player = read_player(page)
    feature = feature_video(player)
    if feature is None:
        return {"mechanism": "none", "ok": False, "reason": "no_player_on_this_page"}
    baseline = feature.get("t")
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
# ``player.seek(ms)`` 的**必要**前置条件：readyState >= 2。
# 两次实测：ready=4 时 7/7 成功；ready=0 时 seek 返回 ok 但位置完全不动
# （interface 侧 baseline_ms=303236、30 次重试后 applied 仍是 303.24）。
# ready 在 Disney+ 上不是恒为 0/1 —— 大部分采样是 0/1、偶尔回到 4，所以要等它。
DISNEYPLUS_READY_MIN = 2
DISNEYPLUS_READY_ATTEMPTS = 40
# 换源窗口内那次 seek 是竞争，不是确定失败：重试一次（实测 7/7 成功都是 ready=4 + src 未变）
DISNEYPLUS_SEEK_ATTEMPTS = 2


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
    """位置读数优先级：播放器内部内容时间（毫秒）→ ``currentTime``。

    Disney+ 的 ``currentTime`` 是 MediaSource 相对时间、可能不等于内容时间
    （asbplayer PR #956），所以先用 ``timeline.info.playheadPositionMs``。
    """
    report = safe_probe(page)
    raw = (report or {}).get("positionMs")
    if report is not None and report.get("found") and isinstance(raw, (int, float)) \
            and not isinstance(raw, bool):
        return round(raw / 1000.0, 2)
    from media_probe import sample_time

    return sample_time(page)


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
    """
    if baseline is None:
        baseline = disneyplus_position(page)
    seconds: float | None = None
    for attempt in range(1, attempts + 1):
        page.wait_for_timeout(500)
        seconds = disneyplus_position(page)
        if seconds is None or seconds > at_start:
            continue
        if baseline is None or baseline <= at_start or seconds < baseline - 0.5:
            return {"ok": True, "seconds": seconds, "baseline": baseline, "attempts": attempt}
    return {"ok": False, "seconds": seconds, "baseline": baseline, "attempts": attempts}


def _disneyplus_seek_to_start(page: Any, snapshot: dict[str, Any] | None,
                              *, allow_player_api: bool = True) -> dict[str, Any]:
    """Disney+：先拖原生进度条，轨道被测到「盖住」或压根找不到时退回站点播放器 API。

    实测（``/es-es/play/<uuid>``，正片在播，见 ``tools/probe_disney_seek.py``）：
      - 进度条 **能**定位到（``div.progress-bar__total-duration progress-bar__time-bar``
        1432x4 @ y=681），但 ``elementFromPoint`` 命中的是 ``MAIN-APP-CONTROLS-OVERLAY``
        （整个播放器区域都被它盖住），于是原生拖动**完全不生效**：按住期间三次采样
        都是 56.98，松手后仍是 56.98，30 次重试都没变化。这与 HBO 的「信息浮层比真轨道更宽」
        同类，只是 Disney+ 盖得更彻底 —— 所以这里不能拿「找到了轨道」当可拖动的依据，
        要看候选自带的 ``hit`` 是否命中自身。
      - 因此真正可用的提交入口是站点播放器对象（同 context 里实测 ``hasSeekTo=false``，
        只有 ``player.seek(ms)``）。它算调用站点自己的接口，仍不改页面源码、不注入行为脚本，
        但返回值用 ``mechanism="player_api"`` 明示，不与原生拖动混淆。
    控件是悬停才出现，所以查找前先做一次真实鼠标位移；否则会把「控件未展开」误报成
    ``scrubber_not_found``。
    """
    from media_probe import find_scrubber_deep
    from pv_seek import drag_to_start

    player = _disneyplus_read_state(page)
    if (player or {}).get("_feature") is None:
        return {"mechanism": "none", "ok": False, "reason": "no_player_on_this_page",
                "player_api": {"ok": False, "reason": "no_player_on_this_page"}}
    hover_visible_player(page, settle_ms=400)
    scrubber = find_scrubber_deep(page, player)
    if scrubber["bar"] is None:
        # 再试一次悬停：控件收回/展开的时机不同，与 Netflix 的手柄重试同理
        hover_visible_player(page, settle_ms=600)
        scrubber = find_scrubber_deep(page, player)
    bar = scrubber["bar"]
    draggable = bar is not None and not str(bar.get("hit") or "").startswith("covered")
    if draggable and bar is not None:
        drag = drag_to_start(page, bar, sample=lambda: disneyplus_position(page))
        applied = _wait_for_disneyplus_position(page)
        return {"mechanism": "drag", "ok": applied["ok"],
                "reason": None if applied["ok"] else "did_not_reach_start",
                "drag": drag, "scrubber": scrubber["bar"],
                "baseline": applied["baseline"], "applied": applied["seconds"],
                "apply_attempts": applied["attempts"]}

    if not allow_player_api:
        return {"mechanism": "none", "ok": False, "reason": "scrubber_not_found",
                "candidates": scrubber.get("candidates", []),
                "player_api": {"ok": False, "reason": "player_api_disabled"}}
    result = _disneyplus_player_api_seek_to_start(page)
    if result.get("player_api") is None:
        result["player_api"] = {"ok": False, "reason": result.get("reason")}
    result["candidates"] = scrubber.get("candidates", [])
    if result["mechanism"] == "player_api":
        result.setdefault("drag_skipped", None if bar is None else "track_covered")
        result.setdefault("scrubber", bar)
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
        stall_window_seconds=15.0,
        monotonic_position=False,
        # 实测位置读数刷新空档最长 12s（1s 采样 45 次），15s 才不会被门控刷新误判成停滞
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
        }
        for provider in PROVIDERS.values()
    ]
