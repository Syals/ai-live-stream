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
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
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
DEFAULT_PROVIDER = PROVIDER_AWS


def _domain_matches(hostname: str, needed: tuple[str, ...]) -> bool:
    """子域匹配：``play.hbomax.com`` 命中 ``hbomax.com``，``evil-hbomax.com`` 不命中。"""
    return any(hostname == domain or hostname.endswith("." + domain) for domain in needed)


AWS_DOMAINS = ("primevideo.com",)
HBO_DOMAINS = ("hbomax.com", "max.com")
NETFLIX_DOMAINS = ("netflix.com",)
# 详情页与播放页的路径前缀（实测来自 hbomax 首页链接普查）
HBO_CONTENT_PREFIXES = ("show", "movie", "video/watch", "topical", "mini-series")


def _aws_is_target_url(url: str) -> bool:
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
    parsed = urlparse(url)
    return _domain_matches((parsed.hostname or "").lower(), NETFLIX_DOMAINS) \
        and parsed.path.startswith("/watch/")


def _aws_is_signed_out(state: dict[str, Any]) -> bool:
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
    return feature.get("dur")


def _media_feature_duration(feature: dict[str, Any]) -> float | None:
    return feature.get("duration")


def _aws_player_error(state: dict[str, Any] | None) -> str | None:
    return (state or {}).get("error")


def _aws_content_error(state: dict[str, Any] | None) -> str | None:
    return (state or {}).get("playerMessage")


def _media_player_error(state: dict[str, Any] | None) -> str | None:
    for video in (state or {}).get("videos") or []:
        if video.get("error"):
            return f"frame{video['frame']} {video['error']}"
    return None


def _media_content_error(state: dict[str, Any] | None) -> str | None:
    return (state or {}).get("contentError")


def _media_snapshot_unreadable(state: dict[str, Any] | None) -> bool:
    """所有 frame 都读不到时，这是「页面在切上下文」，不是「没有播放器」。"""
    if state is None:
        return True
    return bool(state.get("frameErrors")) and not state.get("videos")


def _never_unreadable(state: dict[str, Any] | None) -> bool:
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
    """等播放恢复：页面级 Space 最多试 ``NETFLIX_RESUME_ATTEMPTS`` 次，
    落空时在正片所在 frame 内派发（与 HBO 的兜底同构）。"""
    from media_probe import deep_key

    for _attempt in range(NETFLIX_RESUME_ATTEMPTS):
        feature = feature_video(read_player(page))
        if feature is not None and not feature.get("paused"):
            return True
        hover_visible_player(page, settle_ms=0)
        page.keyboard.press("Space")
        page.wait_for_timeout(1_000)
    feature = feature_video(read_player(page))
    if feature is not None and not feature.get("paused"):
        return True
    deep_key(page, " ", "Space")
    page.wait_for_timeout(1_500)
    feature = feature_video(read_player(page))
    return bool(feature is not None and not feature.get("paused"))


def _prime_read_state(page: Any) -> dict[str, Any] | None:
    return read_state(page)


def _media_read_state(page: Any) -> dict[str, Any] | None:
    """HBO 侧没有 ``featurePlayer`` 字段；给快照补上 ``_feature``，让 Worker 逻辑原样复用。"""
    snapshot = read_player(page)
    return None if snapshot is None else {**snapshot, "_feature": feature_video(snapshot)}


def _prime_page_ready(page: Any) -> bool:
    """AWS 详情页：正片播放器出现即可操作（不要求已开始播放）。"""
    state = read_state(page)
    return state is not None and feature_state(state) is not None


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
        no_trigger_error="manual_selection_required",
        selection_error="netflix_page_not_selected",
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
