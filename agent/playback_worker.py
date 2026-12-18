"""流媒体播放自动化 Worker 的本机 JSON Lines 接口。

C++ 宿主通过 stdin 发送一行一条 JSON 命令，Worker 只通过 stdout 输出 JSON
结果或事件。浏览器与 Playwright 只能由这个进程的主线程访问；stdin 读取线程
只负责把命令放入队列，避免 Windows pipe 无法 select 时阻塞播放监控。

站点差异（入口 URL、详情页判据、登录标记、播放入口、是否自动点播放）集中在
``providers.py``；本文件只处理会话、监控与协议。``provider`` 支持 ``aws``
（Prime Video）、``hbo``（HBO Max）与 ``netflix``（Netflix），默认 ``aws``
以保持既有调用方兼容。

第一版不调用 LLM。播放器异常会持久化事实并发出 ``playback_interrupted``；C++ 通过
``monitor/stop`` / 下一次 ``monitor/start`` 明确管理监控生命周期与同剧集恢复。
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import json
import math
import queue
import re
import sys
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit
from uuid import uuid4

import pv_episodes
from aws_media_identity import AwsMediaIdentity
from aws_vod import vod_from_selection
from episode_continuity import EpisodeContinuity
from media_metadata import normalize_media
from playback_audit import (
    BACKUP_COUNT,
    MAX_FILE_BYTES,
    append_jsonl,
    archive_current_segment,
    beijing_stamp,
    current_log_directory,
    summarize_archives,
    summarize_params,
)
from page_forensics import RecentRequests, read_forensics
from playback_errors import CommandError, OperationCancelled
from playback_record import PlaybackRecord
from playback_recovery import (
    MAX_NETWORK_FAILURES,
    RecoveryStore,
    default_debug_log_path,
    default_event_log_path,
    default_faults_log_path,
    default_log_root,
    default_requests_log_path,
    safe_url,
)
from playback_recovery import (
    utc_now as recovery_utc_now,
)
from playback_transitions import (
    # 数值门槛的唯一权威在推导层；这里 re-export 供旧引用点（外部无引用，仅保持
    # 模块表面不变）。worker 自身不再散装比对这些门槛。
    DURATION_DRIFT_SECONDS,
    EPISODE_DURATION_MAX_RATIO,
    EPISODE_END_WINDOW_SECONDS,
    EPISODE_START_WINDOW_SECONDS,
    POSITION_REWIND_SECONDS,
    VERDICT_CONTENT_REPLACED_MID,
    VERDICT_EPISODE_ADVANCED,
    VERDICT_EPISODE_ADVANCED_BY_COORDINATES,
    VERDICT_EPISODE_COMPLETE,
    VERDICT_EPISODE_REPLACED_HEAD,
    VERDICT_NAVIGATING,
    VERDICT_PAGE_LEFT_DOMAIN,
    VERDICT_PLAYER_INVISIBLE,
    VERDICT_PLAYER_MISSING,
    VERDICT_PROMO_PLAYING,
    VERDICT_SAME_PAUSED,
    VERDICT_SAME_PLAYING,
    VERDICT_SEEK_BACK,
    VERDICT_SERIES_CHANGED_AT_END,
    VERDICT_STALLED_WINDOW,
    VERDICT_TRANSITION_PENDING,
    Derivation,
    TransitionCaps,
    TickObservation,
    coordinates_adjacent,
    derive,
)
from playwright.sync_api import BrowserContext, Page, Playwright, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout
from providers import (
    CONTROLS_FADE_TIMEOUT_SECONDS,
    DEFAULT_PROVIDER,
    PROVIDER_AWS,
    PROVIDER_CHOICES,
    EpisodeControls,
    Provider,
    get_provider,
    host_belongs_to,
    hover_visible_player,
    provider_public_fields,
)
from pv_browser import BROWSER_CHOICES, launch, viewing_profile, widevine_report
from pv_page import click_trigger, find_play_trigger
from pv_seek import AT_START_SECONDS
from vod_info import VodInfo
from win_fullscreen import (
    DISPLAY_TARGETS,
    browser_executable_for,
    chrome_windows,
    focus_unique_chrome_window,
    measure_browser_fullscreen,
    position_unique_chrome_window,
    send_f11,
    set_browser_executable,
)
from win_fullscreen import (
    snapshot as window_snapshot,
)

PROTOCOL_VERSION = "prime-video-worker/v1"
LAUNCH_MODES = ("app", "web")
# 开窗默认就进浏览器级 F11。全屏意图是会话级的，``monitor/start`` 省略 ``fullscreen``
# 时继承它，所以这一个默认值就覆盖「人工选片 → 监控 → 中断恢复」整条链路；
# 要窗口态就在开窗时（或 ``…/fullscreen``）显式传 false。
DEFAULT_FULLSCREEN = True
# 开窗阶段等播放器壳的预算：必须留在 transient activation 的窗口内（约 5 秒），
# 否则元素接口一定报 not granted、只能走会移动鼠标的点击兜底。实测播放器壳
# 在 domcontentloaded 之后 1-3 秒内出现，4 秒足够且留了余量。
# F11 之后到元素接口之间的尾部预算：实测 F11 引起的视口变化会让 Netflix **重挂播放器壳**
# （MISSING → 400ms 后才重新出现），所以尾部队列里还要再轮询一下，但整段仍必须留在
# transient activation 的 5 秒窗口内（F11 校验本身已占 1.5 秒）。
PLAYER_FULLSCREEN_TAIL_MS = 2_500
# 等播放器壳的预算（F11 之前）：实测 /watch 页壳在 domcontentloaded 之后数秒内出现，
# 这条等待不吃用户手势窗口（还没按键），所以可以给宽一点；非目标页不等待。
PLAYER_SHELL_WAIT_MS = 15_000
PLAYER_SHELL_POLL_MS = 400
DEFAULT_SAMPLE_INTERVAL_SECONDS = 5.0
MIN_SAMPLE_INTERVAL_SECONDS = 2.0
MAX_SAMPLE_INTERVAL_SECONDS = 60.0
# 日志段截断的触发点：**宿主会因此停录**的五类事件（与 MFC 的
# ClassifyPlaybackEvent 故障集合一致）。其余事件（心跳、content_notice、
# playback_ended、next_episode_ready、监控正常 stop）一律不切段。
LOG_ARCHIVE_EVENTS = (
    "playback_interrupted",
    "manual_intervention_required",
    "next_episode_missing",
    "worker_error",
    "browser_closed",
)
# 复位「同一事故已切段」标记的事件：新会话 / 新的一次录制 / 宿主声明重新开始。
# 统一在 ``event()`` 里复位，避免漏掉某个发射点（三处都走同一条事件通道）。
LOG_ARCHIVE_RESET_EVENTS = ("browser_opened", "monitor_started", "monitor_reset")
STALL_SAMPLE_LIMIT = 3
# 长暂停分级（2026-11 驱动）：旧实现把暂停当永久合法状态——停滞每拍清零、
# ``playback_paused`` 只在进入暂停时发一条，于是「暂停 40 分钟」与「暂停 2 秒」
# 在事件上完全同形（宿主漏掉那一条就永远看不到异常，而 ``monitor/start`` 再被
# ``monitor_already_running`` 挡回）。60 秒起每满一分钟发一次
# ``playback_paused_long``（带 ``paused_seconds``）；300 秒升级 ``paused_too_long``：
# 写恢复目标（位置=冻结点）并停止采样，宿主按既有 stop→start 链路续播。
# 门槛是**墙钟秒**，不是采样拍数（采样间隔可调 2-60 秒）。
PAUSE_NOTICE_SECONDS = 60.0
PAUSE_TOO_LONG_SECONDS = 300.0
# 元素侧片尾候选（2026-12-03，``Downloads/disney`` 实机）：Disney+ 播完停在 postplay 时
# 站点进度条**整条不在 DOM**（逐拍 no-reveal 读不到），播放页 uuid 也不变，于是
# 「站点位置到 max」与「站点自己换集」两条片尾出口同时失效——整集播完被当成普通暂停，
# 300 秒后升级 ``paused_too_long``。元素读数在这一刻是可信的（实测 ``ended=true``、
# ``t=duration=3923.79``，此后 300 秒不动），但 F-022 已证明元素 ``ended``/``duration``
# 在 MSE 分段末尾也会成立（实测 21-68 秒、之后照常播下去），所以门槛必须是
# 「暂停 + ended + 位置到元素时长 + 元素时长与起播站点时长同量级 + 连续两拍」。
# 比例带 0.8-1.25：实测元素 3923.79 / 站点 3904 = 1.005；分段形态 44/2287 = 0.019
# 会被直接拒掉。站点基线缺失时退回「元素时长至少像一整集」的 300 秒下限。
ELEMENT_END_MIN_SAMPLES = 2
ELEMENT_END_DURATION_RATIO = (0.8, 1.25)
ELEMENT_END_MIN_SECONDS = 300.0
# 换集/换内容的阈值常量（片尾窗口/片头窗口/时长漂移/比值帽/回退门槛）已迁至
# ``playback_transitions``（本文件顶部 re-export）；monitor_tick 的分类判定不再
# 散装比对这些门槛，全部交给推导层。
# 转移待定（transition_pending）的有界确认预算：20 轮 × 1.5s = 30s。新内容事实读不到
# 时推导层绝不猜，但也不能无限等——预算耗尽按现行 identity 变化分支升级中断。
# 30s 的依据（2026-11-18 同一台机 netflix，6 次换页「首探针→读到正片」）：
# 6.1 / 9.1 / 12.1 / 12.1 / 15.1 / 18.1 秒——旧的 6s 会在换页慢的那次误判中断
# （Downloads/3 13:44 实测：4 轮全 pending → page_navigated）。
TRANSITION_PENDING_MAX_ATTEMPTS = 20
TRANSITION_PENDING_POLL_MS = 1_500
# 推导层「内容转移」判定的集合（分派入口用）：接管三种 + 换片 + 季末换剧；
# episode_complete 是同内容的片尾，不在此集合。判定与顺序见 playback_transitions.derive。
_CONTENT_TRANSITION_VERDICTS = (
    VERDICT_EPISODE_ADVANCED,
    VERDICT_EPISODE_ADVANCED_BY_COORDINATES,
    VERDICT_EPISODE_REPLACED_HEAD,
    VERDICT_SERIES_CHANGED_AT_END,
    VERDICT_CONTENT_REPLACED_MID,
)
# 升级 playback_stalled 前复核：等这么久再读一次位置（给真实播放留出可观测的推进量），
# 比停滞读数多走这么多秒就说明其实在播。
STALL_CONFIRM_WAIT_MS = 1_200
# 「文案 + readyState 低值」还不足以判死：升级前再复读一轮（与停滞同一种模式）。
# 实测（2026-11-14，Downloads/look）：人工把进度条拖到片尾，播放器换流期间同一采样是
# size=1920x1080 / error=null / ready=1 / paused=true，同时 3 条 DASH 分片 ERR_ABORTED、
# 页面文案「Subtítulos no disponibles」；旧写法 32ms 后就 playback_interrupted。
CONTENT_ERROR_CONFIRM_WAIT_MS = 1_800
CONTENT_ERROR_CONFIRM_POLL_MS = 300
# 关播放器覆盖层：Escape 只在播放器自己拿着键盘焦点时才生效。实测（2026-11-14
# `tools/probe_escape_close.py`，Prime）：程序化起播 + 静默暂停之后 `document.activeElement`
# 停在详情页 `BODY`，此时 Escape 与 Space 都被丢弃（0/1、0/3），键盘事件根本没进播放器；
# 真实点击画面一次之后 4/4 都在 1.14-1.19 秒内关掉（指针位移不能转移焦点，0/3）。
# 所以按键只是第一步，真正的判据是轮询「正片是否从 DOM 消失」。
CLOSE_PLAYER_POLL_MS = 250
# 第一次按键的耐心：能关掉时实测只要 1.14-1.28 秒，所以 2.5 秒（旧固定值）足够；
# 超时就说明键没进播放器，再等也没用 —— 直接改走「点击 + 再按」。
CLOSE_PLAYER_FIRST_ESCAPE_SECONDS = 2.5
# 点击交出输入之后的耐心：容纳站点真正拆除覆盖层（实测点击后 1.2 秒内关掉）。
CLOSE_PLAYER_RETRY_TIMEOUT_SECONDS = 6.0
VIEWPORT_JS = "() => ({w: window.innerWidth, h: window.innerHeight})"
CLOSE_PLAYER_DOM_JS = r"""() => {
  const ae = document.activeElement;
  const hit = document.elementFromPoint(window.innerWidth / 2, window.innerHeight / 2);
  const describe = el => el ? {tag: el.tagName, id: el.id.slice(0, 60), cls: String(el.className).slice(0, 60)} : null;
  return {
    activeElement: describe(ae), hasFocus: document.hasFocus(),
    hitTarget: describe(hit), visibilityState: document.visibilityState,
    viewport: {w: window.innerWidth, h: window.innerHeight},
  };
}"""
STALL_CONFIRM_PROGRESS_SECONDS = 0.5
# 片尾候选的确认次数上限（每拍一次）：播放器消失后逐拍重读剧集页，确认是预期下一集就
# 按片尾收口；连续这么多拍都确认不了才退回原有停滞升级（不猜、不无限等）。
# 「片尾窗口内 hero 仍停在刚播完的这一集、清单里却有下一集」不吃这个额度，见
# END_CANDIDATE_SELF_ADVANCE_SECONDS。
END_CANDIDATE_MAX_ATTEMPTS = 3
# 站点没把 hero 翻到下一集时的等待（墙钟秒）。满了仍是同一结论，就按片尾收口，
# 由既有切集链路自己打开下一集入口。2026-12-06 T4 E40：3 次 hero_mismatch 后被
# 误升 playback_stalled，宿主按塌缩位置把本集重录了一遍。
END_CANDIDATE_SELF_ADVANCE_SECONDS = 60.0
# 片尾切集的暂时性失败：首次尝试失败后最多再重试 5 轮（间隔 5/10/20/40/60 秒）。
EPISODE_ADVANCE_RETRY_DELAYS_SECONDS = (5, 10, 20, 40, 60)
EPISODE_ADVANCE_TRANSIENT_CODES = frozenset({
    "inventory_incomplete", "inventory_unreadable", "episode_page_timeout",
    "episode_page_error", "playback_did_not_advance", "pause_not_confirmed",
})
# 读落点前的固定等待：给异步 seek 落地/页面重载留余量。
# 旧值 5 秒是为「播放态拖动 + 之后才暂停」的漂移留的余量；现在暂停在 seek 之前，
# 位置本来就冻结，只要够读，不需要再等站点把推进停下来。
SEEK_SETTLE_MS = 1_500
# 暂停确认：落点读数前复查 paused。预暂停对「机制自己起播」的站点无效
# （HBO 的 restart_button 点击即起播、Netflix 机制内主动恢复播放），所以这里必须复查，
# 不成立就再钉一次。
SEEK_PAUSE_CONFIRM_ATTEMPTS = 3
SEEK_PAUSE_CONFIRM_POLL_MS = 400
# 恢复播放的“第二向”校验：`paused=false` 只代表元素自己承认在播，站点控制器仍可能
# 把播放压回（Disney+ pbx 实测：元素 `play()` 被压回、媒体实际不动）。所以恢复之后
# 必须再看到位置真的往前走才算数。预算 6 秒 / 0.6 秒一拍：非单调站点（Disney+）
# 按 `progress_min_seconds`（2 秒）判推进，预算过短会把门控刷新当停滞。
RESUME_ADVANCE_SECONDS = 6.0
RESUME_ADVANCE_POLL_MS = 600
# 落点容差（秒）：判据还要把「松开进度条之后已经流走的时间」加回来——有的机制会自己
# 起播（HBO 点 restart_button 立即播、Netflix 机制内主动恢复播放），播放态位置按 1.00x
# 在走，不加会假失败。值本身只覆盖「暂停态下从未拖动过」的那一段：真实拖动落点实测
# 0.02-0.5 秒（Prime）/ 0.01（HBO restart_button）/ 0.06（Netflix），而机制失败时的
# 读数就是「刚从 0 起播的几秒」（2026-11-14 两次实机为 4.88 / 5.02 秒）。
# 旧值 15 秒是给「先拖后暂停」时代的读取漂移留的（当时正常落点被读成 2.62 秒），
# 顺序改成暂停在 seek 之前后漂移已不存在，15 秒会把 8-14 秒的错起点也当开头。
SEEK_LANDING_TOLERANCE_SECONDS = 5.0
# 录制文件命名的季号兜底：宿主按 `<名>_T%d_E%d` 拼文件名（实测 MFC 宿主二进制里的
# `%s_T%d_E%d`），没有「未知」表示 —— 缺失就写 0。所以事件载荷里的季号读不到时
# 统一兜底 1（只影响命名标签），集号不做兜底。内部锚点与审计里的读数仍保留诚实的
# null：Disney+ 实测标题栏写成 `13: E11 …`（省略了季号的 `T` 前缀），那个 13 确实是
# 季号，但按用户决定（2026-11-22）不解析它，统一按 T1 命名。
EPISODE_NAMING_SEASON_FALLBACK = 1
# 推进等待期间的补恢复次数：Prime 的站点控制器会把程序化 play() 重新按回暂停
# （实测 resume 报 ok 后 19 个采样全部 paused=true）；有界补推，耗尽后交给原有的
# playback_did_not_advance 错误，而不是无限等人工。
STARTUP_RESUME_ATTEMPTS = 2
# 人工站点（auto_play=False）的起播决策等待预算：宿主常在人刚点播放、<video> 还没
# 挂载时就调 monitor/start（实测 2026-11-17 14:40：open_browser 后 15 秒、页面已在
# /watch/<id>，单帧快照读到 feature_player=null → 1.5 秒即 manual_selection_required，
# 而 Netflix 的 <video> 实测要 ~20.6s 才挂载）。宿主 monitor/start 读超时是 15s，
# 10s 等待 + 命令自身开销仍在预算内。
MANUAL_PLAY_WAIT_SECONDS = 10.0
MANUAL_PLAY_POLL_MS = 1000
RECOVERY_RETRY_DELAYS_SECONDS = (5, 10, 20)
WINDOW_METRICS_JS = """() => ({innerHeight: window.innerHeight, documentFullscreen: Boolean(document.fullscreenElement)})"""
# 监控中发现全屏掉了以后，每个 tick 最多补按几次 F11。超出就不再尝试：人工主动退出
# 全屏时，无限抢回来会把用户的窗口变成 Agent 的。上限只用来兜住真掉一次的情况。
FULLSCREEN_RESTORE_MAX_ATTEMPTS = 3
# 只读命令（宿主会高频轮询）成功时不进命令审计：一次 TargetClosed 自旋实测 5 秒
# 几百条，全记会把真正的 stop/start 挤出轮转窗口。它们的**失败**照记。
READ_ONLY_METHODS = frozenset({"health", "get_debug_settings", "get_browser_state",
                             "get_playback_state"})
# 读观看档案失败的采样限速：这条面包屑跑在每一拍/每个 get_browser_state 上
VIEWING_PROFILE_ERROR_INTERVAL_SECONDS = 5.0


def browser_fullscreen_state(page: Page) -> dict[str, Any]:
    """只读判定页面所在浏览器窗口是否处于 F11 全屏（不夺前台、不发按键）。

    窗口身份不唯一（标题变了、或有同名窗口）时返回 ``known=False``：读不到不等于
    「全屏掉了」，不能据此按 F11（参见 F-probe-silent）。
    """
    try:
        expected_title = page.title()
    except PlaywrightError:
        return {"known": False, "reason": "page_unavailable"}
    candidates = chrome_windows(expected_title)
    if len(candidates) != 1:
        return {"known": False, "reason": "window_identity",
                "candidates": [item.to_dict() for item in candidates]}
    try:
        return {"known": True, **measure_browser_fullscreen(candidates[0].hwnd)}
    except (OSError, RuntimeError) as exc:
        return {"known": False, "reason": exc.__class__.__name__}


def ensure_browser_fullscreen(page: Page) -> dict[str, Any]:
    """把浏览器钉在 F11 全屏；**已经在全屏时零动作**（F11 是 toggle，再按一次会退出）。

    验收沿用实测判据：client-area 高度增幅 >=60 且无 document.fullscreenElement
    （F11 是浏览器 UI 全屏，非 DOM 全屏）。窗口身份不唯一、无法置前台或验证异常
    都返回 ``entered=False`` 带原因，不抛异常，由调用方决定怎么处理。
    """
    state = browser_fullscreen_state(page)
    if state.get("fullscreen"):
        return {"entered": True, "already": True, "geometry": state}
    expected_title = page.title()
    page.bring_to_front()
    before = page.evaluate(WINDOW_METRICS_JS)
    candidates = chrome_windows(expected_title)
    target = focus_unique_chrome_window(expected_title)
    if target is None:
        return {"entered": False, "reason": state.get("reason") or "window_identity",
                "candidates": [item.to_dict() for item in candidates], "geometry": state}
    try:
        send_f11(target.hwnd)
        page.wait_for_timeout(1_500)
        after = page.evaluate(WINDOW_METRICS_JS)
        window = window_snapshot(target.hwnd)
        geometry = measure_browser_fullscreen(target.hwnd)
    except (OSError, PlaywrightError, RuntimeError) as exc:
        return {"entered": False, "reason": exc.__class__.__name__}
    # 尺寸增量是**事实**，前台只是发送前提：真实输入只发给了那个 hwnd，`focus_unique_chrome_window`
    # 返回非 None 说明它当时确实在前台。拍快照的瞬间前台已经切给别人（实测用户在切换窗口）
    # 不能把已经生效的 F11 判成失败——旧判据会因此报 422 `fullscreen_failed`，把一次好开窗废掉。
    # 反过来，尺寸没涨就仍然是失败：那才是真的没进全屏。
    height_gain = after["innerHeight"] - before["innerHeight"]
    entered = bool(height_gain >= 60 and not after["documentFullscreen"])
    return {"entered": entered, "already": False, "height_gain": height_gain,
            "foreground": window.foreground, "before": before, "after": after,
            "window": window.to_dict(), "geometry": geometry}


def ensure_browser_windowed(page: Page) -> dict[str, Any]:
    """把浏览器退回窗口态；**已经不在全屏时零动作**（F11 是 toggle）。

    验收是 `ensure_browser_fullscreen` 的反向：innerHeight 回落 >=60、窗口仍在前台，
    且只读几何判据不再报全屏。
    """
    state = browser_fullscreen_state(page)
    if state.get("known") and not state.get("fullscreen"):
        return {"windowed": True, "already": True, "geometry": state}
    expected_title = page.title()
    page.bring_to_front()
    before = page.evaluate(WINDOW_METRICS_JS)
    candidates = chrome_windows(expected_title)
    target = focus_unique_chrome_window(expected_title)
    if target is None:
        return {"windowed": False, "reason": state.get("reason") or "window_identity",
                "candidates": [item.to_dict() for item in candidates], "geometry": state}
    try:
        send_f11(target.hwnd)
        page.wait_for_timeout(1_500)
        after = page.evaluate(WINDOW_METRICS_JS)
        window = window_snapshot(target.hwnd)
        geometry = measure_browser_fullscreen(target.hwnd)
    except (OSError, PlaywrightError, RuntimeError) as exc:
        return {"windowed": False, "reason": exc.__class__.__name__}
    windowed = bool(window.foreground and before["innerHeight"] - after["innerHeight"] >= 60
                    and not geometry["fullscreen"])
    return {"windowed": windowed, "already": False, "before": before, "after": after,
            "window": window.to_dict(), "geometry": geometry}
MessageListener = Callable[[dict[str, Any]], None]


@dataclass
class CommandEnvelope:
    """HTTP 适配器的命令信封：命令本体 + 容量 1 的回执队列。"""

    command: dict[str, Any]
    reply: queue.Queue[dict[str, Any]]
    # 命令审计上下文：入队时刻、来源、入队前状态、前面还有几条、调用方是否已放弃。
    # 实测 2026-11-12：`monitor_started` 后 1.25 秒的 `monitor_stopped` 就是一条
    # 在慢 start 期间入队、start 结束后才执行的 stop —— waited_ms 是唯一证据。
    queued_at: float | None = None
    client: str | None = None
    state_before: str | None = None
    queued_behind: int = 0
    timed_out: bool = False
    # 调用方已放弃等待后仍要把真实结果送回去的出口（request_id 登记表靠它从
    # "执行中" 转到 "已完成"），否则对账方会一直读到假的 command_in_progress。
    on_result: Callable[[dict[str, Any]], None] | None = None
    cancel_generation: int | None = None
    mutation_generation: int | None = None


@dataclass
class StdioCommand:
    """A stdin command and its enqueue-time cancellation ordering."""

    command: dict[str, Any]
    cancel_generation: int | None = None
    mutation_generation: int | None = None


class WorkerState(str, Enum):
    IDLE = "idle"
    BROWSER_OPEN = "browser_open"
    STARTING = "starting"
    MONITORING = "monitoring"
    INTERRUPTED_WAITING = "interrupted_waiting"
    ENDED = "ended"


def utc_now() -> str:
    """返回当前 UTC 时间的 ISO 8601 字符串，用于协议消息的时间戳。"""
    return datetime.now(timezone.utc).isoformat()


def _state_name(state: Any) -> str | None:
    """把 WorkerState 枚举（或已是字符串/None）统一成字符串，供审计日志落盘。"""
    if state is None:
        return None
    value = getattr(state, "value", state)
    return str(value)


def paused_of_state(provider: Provider, state: dict[str, Any] | None) -> bool | None:
    """从播放器快照读 ``paused``：``True``/``False``，读不到正片才是 ``None``。

    读不到必须与「在播」区分开：把未知当 False 会让落点判据在两个方向上都说假话
    （参见 failures.md 的 F-probe-silent）。
    """
    feature = provider.feature_state(state)
    if feature is None:
        return None
    paused = feature.get("paused")
    return None if paused is None else bool(paused)


SUBTITLE_ONLY_NOTICE_RE = re.compile(
    r"^\s*(?:subt[ií]tulos?|subtitles?)\s+"
    r"(?:no\s+disponibles?|not\s+available|unavailable|n[aã]o\s+dispon[ií]ve(?:is|l)?)"
    r"\s*\.?\s*$",
    re.IGNORECASE,
)


def _subtitle_only_notice(text: str | None) -> bool:
    """整条文案只是「字幕不可用」类 toast：与播放无关，不构成内容错误。

    实机（2026-11-18 06:04，Downloads/look）：拖动触发的「Subtítulos no disponibles」
    恰好活到片尾塌缩那一拍，与「正片消失」叠成 content_or_player_error，把正常
    切集打断成 playback_interrupted。字幕 toast 完全不影响播放——整条命中即放行
    （快照原文案仍随心跳带回）；混入其它词（如「Vídeo no disponible」）不匹配，
    仍走播放侧证据判据。
    """
    return bool(text) and bool(SUBTITLE_ONLY_NOTICE_RE.match(text.strip()))


def _normalized_series(title: str) -> str:
    """剧名归一：压缩空白 + casefold。

    只用于**相等性**比较（不解析语义、不拆词）：落地剧名校验要容忍大小写/空白
    差异，但不能容忍“另一部剧”。测试见 ``tests/test_playback_worker_protocol.py``
    的 Netflix 落地用例。
    """
    return " ".join(title.split()).casefold()


AWS_RECOVERY_ATTEMPTS = 3
AWS_RECOVERY_SECONDS = 150.0


@dataclass
class AwsEpisodeRecovery:
    natural_end_confirmed: bool
    source: dict[str, Any]
    target: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    deadline: float | None = None
    queued: bool = False

    def evidence(self) -> dict[str, Any]:
        target = self.target or {}
        return {"trigger": "stale_content_error_at_end",
                "natural_end_confirmed": self.natural_end_confirmed,
                "source_entry": safe_url(self.source.get("current_entry_url")),
                "target": {k: target[k] for k in ("season", "episode", "detail_id") if k in target},
                "attempts": [dict(item) for item in self.history]}


class PlaybackWorker:
    """拥有唯一 Playwright context 的常驻浏览器自动化 Worker。"""

    # 会话级全屏状态：类属性兼容测试里绕过 __init__ 的 __new__ 构造。
    fullscreen_requested: bool = False
    fullscreen: dict[str, Any] | None = None
    fullscreen_restore_attempts: int = 0
    # 上一条非阻断性页面文案（只在文案变化时发 content_notice，避免每拍刷事件）
    last_content_notice: str | None = None
    last_healthy_aws_message: str | None = None
    aws_episode_recovery: AwsEpisodeRecovery | None = None
    # 长暂停通知已发到第几分钟（0 = 本段暂停还没发过）：按分钟去重，
    # 进入暂停后第一分钟发一条，之后每满一分钟再发一条。离开暂停时归零。
    paused_notice_minute: int = 0
    # 片尾候选状态（仅 ``provider.end_candidate`` 站点）：类属性兼容测试里绕过
    # ``__init__`` 的 ``__new__`` 构造，与上面几个会话级字段同一做法。
    end_candidate: dict[str, Any] | None = None
    # 候选额度已用尽：本集内不再探确认（否则会「试 3 拍→升级 1 拍」反复循环，
    # 把真正的播放器丢失拖成几倍时长才报）。重开监控或正片恢复后清除。
    end_candidate_exhausted: bool = False
    # 元素侧片尾候选已连续成立的拍数（见 ``_element_end_tick``）；类属性原因同上。
    element_end_samples: int = 0
    # 连续单集：片尾切集的状态机（agent/episode_continuity.py），
    # 与清单读取用的季页地址
    episodes: Any = None
    season_url: str | None = None
    # 核心线程的 ident：命令超时时用它取卡住位置的回溯（只读，不打断线程）
    thread_ident: int | None = None
    # 调试日志路径：``__init__`` 会覆盖它；类级默认值给的是 ``__new__`` 构造的测试
    # 路径（没有 __init__）。缺省时必须能静默降级——``event()`` 现在也写调试日志，
    # 而它跑在监控拍的关铬路径上，不能因为「没有日志文件」把事件发出去这件事弄挂。
    debug_log_path: Path | None = None
    # 事件日志路径（常开）：未设置时同样静默降级，理由同上
    event_log_path: Path | None = None
    # 命令审计与故障日志路径（均常开）：同样允许缺失
    requests_log_path: Path | None = None
    faults_log_path: Path | None = None
    # 日志段目录：``<log_root>/debug-log/current/`` 是正在写的那一段，宿主停录事件发生时
    # 整目录改成 ``<北京时间戳>_<事件>``。路径字符串本身不变（目录名固定 current），
    # 所以事件回调分发器构造时快照的路径在截断后仍然有效。
    log_root: Path | None = None
    # 本段的起点（UTC ISO）：写进归档清单，回答“这一段从什么时候开始”。
    log_segment_started_at: str | None = None
    # 同一事故只切一次：``playback_interrupted`` 后紧跟的 ``manual_intervention_required``
    # 或 ``browser_closed`` 不再多切一个只有两行的目录。
    log_archive_incident: bool = False
    # 最近一次归档的结果（``/v1/debug`` 可查；失败也要可见）
    last_log_archive: dict[str, Any] | None = None
    # 读观看档案失败的限速状态（见 ``_note_viewing_profile_failure``）
    viewing_profile_error_at: float = 0.0
    viewing_profile_error_count: int = 0

    @property
    def state(self) -> WorkerState:
        return self._state

    @state.setter
    def state(self, value: WorkerState) -> None:
        lock = getattr(self, "_browser_snapshot_lock", None)
        if lock is None:
            self._state = value
            return
        with lock:
            self._state = value
            if self._browser_snapshot is not None:
                self._browser_snapshot["state"] = value.value

    @property
    def monitoring(self) -> bool:
        return self._monitoring

    @monitoring.setter
    def monitoring(self, value: bool) -> None:
        lock = getattr(self, "_browser_snapshot_lock", None)
        if lock is None:
            self._monitoring = value
            return
        with lock:
            self._monitoring = value
            if self._browser_snapshot is not None:
                self._browser_snapshot["monitoring"] = value

    # ---- 单集记录状态（PlaybackRecord）：推导层每拍产出新副本，worker 只持有当前份 ----

    @property
    def record(self) -> PlaybackRecord:
        """当前内容的记录状态；懒建以兼容绕过 ``__init__`` 的 ``__new__`` 测试路径。"""
        record = self.__dict__.get("_record")
        if record is None:
            record = self._record = PlaybackRecord()
        return record

    @record.setter
    def record(self, value: PlaybackRecord) -> None:
        self._record = value

    # 下面六个是历史散装字段的属性别名（测试与旧调用点仍按原名读写）：真正的状态
    # 只存在 ``record`` 里，由 ``derive`` 的副本语义统一更新。

    @property
    def content_id(self) -> str | None:
        return self.record.content_id

    @content_id.setter
    def content_id(self, value: str | None) -> None:
        self.record.content_id = value

    @property
    def last_position(self) -> float | None:
        return self.record.last_position

    @last_position.setter
    def last_position(self, value: float | None) -> None:
        record = self.record
        record.last_position = value
        # 门控推进以 best_position 为门（见 PlaybackRecord.best_position），外部直接
        # 写 last 的路径（seek 命令/停滞复核）必须同步抬高 best，维持 best >= last。
        if value is not None and (record.best_position is None
                                  or value > record.best_position):
            record.best_position = value

    @property
    def last_duration(self) -> float | None:
        return self.record.last_duration

    @last_duration.setter
    def last_duration(self, value: float | None) -> None:
        self.record.last_duration = value

    @property
    def last_advance_at(self) -> float | None:
        return self.record.last_advance_at

    @last_advance_at.setter
    def last_advance_at(self, value: float | None) -> None:
        self.record.last_advance_at = value

    @property
    def stall_samples(self) -> int:
        return self.record.stall_samples

    @stall_samples.setter
    def stall_samples(self, value: int) -> None:
        self.record.stall_samples = value

    @property
    def paused_head_samples(self) -> int:
        return self.record.paused_head_samples

    @paused_head_samples.setter
    def paused_head_samples(self, value: int) -> None:
        self.record.paused_head_samples = value

    def __init__(
        self,
        stdout: TextIO | None,
        stderr: TextIO,
        on_event: MessageListener | None = None,
    ) -> None:
        """初始化协议通道与全部会话/监控状态；stdout 为 None 时不输出协议消息
        （HTTP 模式复用），on_event 为可选的旁路事件观察者（HTTP 服务用）。"""
        self.stdout = stdout
        self.stderr = stderr
        self.on_event = on_event
        self.commands: queue.Queue[CommandEnvelope | StdioCommand | AwsEpisodeRecovery | dict[str, Any] | None] = queue.Queue()
        self._browser_snapshot_lock = threading.Lock()
        self._browser_snapshot: dict[str, Any] | None = None
        self.runtime_ready = threading.Event()
        self.startup_error: str | None = None
        self.cancel_requested = threading.Event()
        # Only queue admission and stop coordination use this lock; never hold it
        # over Playwright, callbacks, command execution, or waiting for a reply.
        self._stop_coordination_lock = threading.Lock()
        self._cancel_generation = 0
        self._mutation_generation = 0
        self._active_stop: dict[str, Any] | None = None
        self._shutdown_requested = False
        self._executing_stop: tuple[int, int] | None = None
        self._executing_start_generation: int | None = None
        self.running = True
        self.playwright: Playwright | None = None
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.browser: str | None = None
        self.launch_mode: str | None = None
        self.display_target: str | None = None
        self.window_placement: dict[str, Any] | None = None
        # 会话级全屏意图：开着它 monitor/start 不传 fullscreen 时继承，恢复链路也不会丢
        self.fullscreen_requested = False
        self.fullscreen: dict[str, Any] | None = None
        self.fullscreen_restore_attempts = 0
        self.provider: Provider = get_provider(DEFAULT_PROVIDER)
        self.session_id: str | None = None
        self.state = WorkerState.IDLE
        self.monitoring = False
        self.sample_interval_seconds = DEFAULT_SAMPLE_INTERVAL_SECONDS
        self.next_sample_at: float | None = None
        # Disney+ 标题栏样式要在监控期间反复补写；None = 下一轮空闲立即补一次。
        self._next_overlay_refresh_at: float | None = None
        self.target_url: str | None = None
        # 单集记录状态（content_id/位置/时长/门控/时钟/计数）：状态机重构第二步起
        # 收编为 PlaybackRecord，monitor_tick 每拍交给推导层 derive 出新副本。
        self.record = PlaybackRecord()
        # 片尾候选（仅 ``provider.end_candidate`` 站点）：正片消失/收起时先确认是否已进入
        # 预期下一集。纯内部状态，没有对外事件；转换记录进调试日志（force=True）。
        self.end_candidate: dict[str, Any] | None = None
        self.end_candidate_exhausted = False
        # 切集暂时性失败的有界重试计划（非阻塞，由核心循环按 next_at 触发）。
        self._episode_retry: dict[str, Any] | None = None
        self.element_end_samples = 0
        self.last_observed_status: str | None = None
        # 拉取通道的事件镜像（GET /v1/sessions/{id} 的 data.last_event）
        self.last_event: dict[str, Any] | None = None
        self.event_seq = 0
        self.recovery_history: list[dict[str, Any]] = []
        self.detail_url: str | None = None
        self.episodes = EpisodeContinuity()
        self.season_url: str | None = None
        self.content_id: str | None = None
        self.network_failures: list[dict[str, Any]] = []
        # 与列表分开：取消请求会占满 MAX_NETWORK_FAILURES，不能把更早的真失败挤掉后漏报。
        self._blocking_media_network_failure = False
        # 片尾取证用的请求摘要（见 page_forensics）：只在本拍监控中记录，按时间窗取用
        self.recent_requests = RecentRequests()
        self._network_observer_page: Page | None = None
        self._aws_media_identity: AwsMediaIdentity | None = None
        self.recovery_store = RecoveryStore()
        self.recovery_owner = "host"
        self.debug_enabled = False
        self.log_root = default_log_root()
        self.log_segment_started_at = utc_now()
        self.log_archive_incident = False
        self.last_log_archive = None
        self.debug_log_path = default_debug_log_path()
        self.event_log_path = default_event_log_path()
        self.requests_log_path = default_requests_log_path()
        self.faults_log_path = default_faults_log_path()

    def emit(self, payload: dict[str, Any]) -> None:
        """stdout 是机器协议通道，任何日志都必须走 stderr。"""
        message = {
            "protocol": PROTOCOL_VERSION,
            "at": utc_now(),
            **payload,
        }
        if self.stdout is not None:
            self.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.stdout.flush()
        if payload.get("type") == "event" and self.on_event is not None:
            try:
                self.on_event(message)
            except Exception as exc:  # noqa: BLE001 - observer failure must not stop browser control.
                self.log(f"event observer failed: {exc.__class__.__name__}")

    def log(self, message: str) -> None:
        """向 stderr 写一行带前缀的日志并立即 flush。"""
        self.stderr.write(f"[playback_worker] {message}\n")
        self.stderr.flush()

    @staticmethod
    def _debug_value(value: Any, key: str = "") -> Any:
        """递归脱敏调试数据：URL 去 query/fragment，包含凭据的 URL 不落盘。"""
        if isinstance(value, dict):
            return {str(item_key): PlaybackWorker._debug_value(item_value, str(item_key))
                    for item_key, item_value in value.items()}
        if isinstance(value, list):
            return [PlaybackWorker._debug_value(item, key) for item in value]
        if isinstance(value, str) and (key in ("src", "href") or key.endswith("url")):
            clean = safe_url(value)
            return None if clean is not None and "@" in urlsplit(clean).netloc else clean
        return value

    def _append_log_line(self, path: Path | None, payload: dict[str, Any],
                         kind: str) -> None:
        """向某个 JSONL 审计文件追加一行；写失败只记 stderr（日志不得影响自动化）。

        ``path is None`` 静默返回：``__new__`` 构造的测试路径没有 ``__init__``。
        """
        try:
            append_jsonl(path, payload)
        except OSError as exc:
            self.log(f"{kind} write failed: {exc.__class__.__name__}")

    def debug(self, event: str, *, force: bool = False, **data: Any) -> None:
        """未开调试时零开销直接返回；开启则把事件追加写入调试日志（JSONL），
        写失败只记 stderr，不影响自动化。

        ``force=True`` 用于故障取证（如命令超时时的线程栈）：那种时候调试开关本身
        可能是关的，而事后唯一能看的就剩日志文件。
        """
        if not force and not getattr(self, "debug_enabled", False):
            return
        self._append_log_line(
            self.debug_log_path,
            {"at": utc_now(), "event": event, "data": self._debug_value(data)},
            "debug log",
        )

    def record_event(self, event: str, data: dict[str, Any]) -> None:
        """把即将上报的事件追加进事件日志（常开，不受 /v1/debug 开关影响）。

        “宿主到底收到哪条事件”只能从上报侧固定下来：调试日志是 Agent 视角的采样，
        callback 是否投递成功也不在那里。心跳只记轻量版（不带 snapshot）：同一拍的
        完整快照已在 ``monitor_observation``，而心跳每 5 秒一条，带全量会每小时涨几 MB。
        """
        payload = data
        if event == "playback_heartbeat" and "snapshot" in data:
            payload = {key: value for key, value in data.items() if key != "snapshot"}
            payload["snapshot_omitted"] = True
        self._append_log_line(
            self.event_log_path,
            {"at": utc_now(), "session_id": getattr(self, "session_id", None),
             "event": event, "data": self._debug_value(payload)},
            "event log",
        )

    def record_request(self, method: Any, params: Any, *, ok: bool,
                       error: dict[str, Any] | None = None,
                       queued_at: float | None = None,
                       started_at: float | None = None,
                       queued_behind: int = 0,
                       client: str | None = None,
                       state_before: Any = None, state_after: Any = None,
                       timed_out: bool = False, suppressed: int = 0,
                       request_id: str | None = None) -> None:
        """把一条命令写进命令审计日志（常开，不受 /v1/debug 开关影响）。

        这是「谁在什么时候发了 monitor/stop」的唯一落盘证据：HTTP 访问日志只进
        stderr，冻结成 exe 后就是宿主的管道（实测 2026-11-12 那次什么都没留下）。
        ``origin`` 区分宿主与 Agent 自己的恢复动作（Agent 命令带 ``_agent_recovery``），
        ``client`` 是 TCP 来源。``waited_ms`` 是入队到开始执行的等待：Worker 单线程，
        一段慢 start 会把后面的 stop 压住，那个差值就是“刚 start 就 stop”的成因。
        ``timed_out`` 表示调用方已放弃等待；同一请求因此可能先有一条 ``executed=false``
        的超时行、后有一条 ``executed=true`` 的实际执行行（命令终究被核心线程取到）。
        ``suppressed`` 是这段时间里被限速压掉的同类只读失败条数（不丢信息，只丢重复）。
        ``request_id`` 是宿主自己生成的追踪键（HTTP 层可选传入）：宿主卡顿丢了响应后，
        这行就是它拿同一个 id 回来对账的落盘依据——事件日志没有它，命令审计也就无法
        回答「那条请求到底执行了没」。
        """
        now = time.monotonic()
        if started_at is None:
            waited_ms = None if queued_at is None else round((now - queued_at) * 1000, 1)
            duration_ms = None
        else:
            waited_ms = None if queued_at is None else round((started_at - queued_at) * 1000, 1)
            duration_ms = round((now - started_at) * 1000, 1)
        self._append_log_line(
            getattr(self, "requests_log_path", None),
            {
                "at": utc_now(),
                "request_id": request_id,
                "method": method,
                "ok": ok,
                "error": (error or {}).get("code"),
                "executed": started_at is not None,
                "timed_out": timed_out,
                "client": client,
                "origin": ("agent" if isinstance(params, dict) and params.get("_agent_recovery")
                           else "host"),
                "params": summarize_params(params),
                "state_before": _state_name(state_before),
                "state_after": _state_name(state_after),
                "monitoring_after": getattr(self, "monitoring", None),
                "queued_behind": queued_behind,
                "suppressed": suppressed,
                "waited_ms": waited_ms,
                "duration_ms": duration_ms,
            },
            "requests log",
        )

    def record_fault(self, event: str, **data: Any) -> None:
        """把一次故障写进故障日志（常开，不受 /v1/debug 开关影响）。

        只放「程序无法自行继续」或「现场已被破坏」的时刻：播放中断、人工介入、
        命令失败/超时、未捕获线程异常、Worker 启动失败。调试日志是采样，会被
        自旋洪水轮转掉；这份的量级是「一次事故几十行」，所以留得住。

        调用方传入的字段排后面：重名时以 Worker 自己的会话事实为准（``setdefault``），
        否则一个同名参数会直接抛 ``TypeError``，把故障路径变成第二次故障。
        """
        record: dict[str, Any] = {
            "at": utc_now(),
            "event": event,
            "session_id": getattr(self, "session_id", None),
            "provider": getattr(getattr(self, "provider", None), "id", None),
            "state": _state_name(getattr(self, "state", None)),
            "target_url": safe_url(getattr(self, "target_url", None)),
            "detail_url": safe_url(getattr(self, "detail_url", None)),
        }
        for key, value in self._debug_value(data).items():
            record.setdefault(key, value)
        self._append_log_line(getattr(self, "faults_log_path", None), record, "faults log")

    def get_debug_settings(self) -> dict[str, Any]:
        """返回调试开关与四份日志的路径，供 /v1/debug GET 查看。

        ``event_log_path`` / ``requests_log_path`` / ``faults_log_path`` 始终有值且
        不受开关影响：事件、命令与故障都是常开的审计轨迹。``log_rotation_*`` 是
        四份日志共用的轮转上限（超过就滚成 ``.1``/``.2``，不删现场）。

        段布局类字段（2026-11-23）：``log_root`` 是 ``debug-log`` 根，``log_directory``
        是正在写的 ``current``，``archives`` 是已归档段的数量与占用（**只统计不清理**），
        ``archive_trigger_events`` 是会切段的五类事件，``last_log_archive`` 是最近一次的
        结果（失败也可见）。
        """
        requests_log_path = getattr(self, "requests_log_path", None)
        faults_log_path = getattr(self, "faults_log_path", None)
        log_root = getattr(self, "log_root", None)
        # 归档**永不自动删除**（用户选择）：这里只统计数量与占用，清理由人工决定。
        archives = summarize_archives(log_root)
        return {"enabled": self.debug_enabled, "log_path": str(self.debug_log_path),
                "event_log_path": str(self.event_log_path) if self.event_log_path else None,
                "event_log_enabled": True,
                "requests_log_path": str(requests_log_path) if requests_log_path else None,
                "faults_log_path": str(faults_log_path) if faults_log_path else None,
                "log_root": str(log_root) if log_root else None,
                "log_directory": (str(current_log_directory(log_root))
                                  if log_root else None),
                "log_segment_started_at": getattr(self, "log_segment_started_at", None),
                "archive_trigger_events": list(LOG_ARCHIVE_EVENTS),
                "archive_incident_active": bool(getattr(self, "log_archive_incident", False)),
                "archives": archives,
                "last_log_archive": getattr(self, "last_log_archive", None),
                "aws_action_audit_error": getattr(self, "_last_aws_action_audit_error", None),
                "episode_lifecycle_audit_error": getattr(self, "_last_episode_lifecycle_audit_error", None),
                "empty_title_audit_error": getattr(self, "_last_empty_title_audit_error", None),
                "log_rotation_bytes": MAX_FILE_BYTES,
                "log_rotation_backups": BACKUP_COUNT}

    def set_debug(self, params: dict[str, Any]) -> dict[str, Any]:
        """开启/关闭调试日志；enabled 非布尔时抛 invalid_debug_enabled，
        成功后返回与 get_debug_settings 相同的结构。"""
        enabled = params.get("enabled")
        if not isinstance(enabled, bool):
            raise CommandError("invalid_debug_enabled", "enabled must be a boolean.")
        self.debug_enabled = enabled
        self.debug("debug_mode_changed", enabled=enabled)
        return self.get_debug_settings()

    @contextlib.contextmanager
    def automation_log_to_stderr(self) -> Any:
        """现有 CLI 辅助函数会 print；Worker 不能污染 stdout 协议。"""
        with contextlib.redirect_stdout(self.stderr):
            yield

    def _result_payload(
        self,
        request_id: Any,
        *,
        ok: bool,
        data: dict[str, Any] | None = None,
        error: CommandError | None = None,
    ) -> dict[str, Any]:
        """构造 result 协议消息：成功带 data，失败必带 CommandError（否则抛
        RuntimeError 防御性地暴露编程错误）。"""
        payload: dict[str, Any] = {"type": "result", "request_id": request_id, "ok": ok}
        if ok:
            payload["data"] = data or {}
        else:
            if error is None:
                raise RuntimeError("error result requires CommandError")
            payload["error"] = {
                "code": error.code,
                "message": str(error),
                "details": error.details,
            }
        return payload

    def result(
        self,
        request_id: Any,
        *,
        ok: bool,
        data: dict[str, Any] | None = None,
        error: CommandError | None = None,
    ) -> None:
        """构造并立即 emit 一条 result 消息（保留的通用发结果接口）。"""
        self.emit(self._result_payload(request_id, ok=ok, data=data, error=error))

    def event(self, event: str, **data: Any) -> None:
        """发出一条带当前 session_id 的事件消息（type=event，会触发 on_event）。

        除心跳外都往调试日志落一条 ``event_emitted``（``force=True``，调试开关关着也写）：
        宿主只拿得到 callback，事后审计只剩这份日志。实测就吃过这个亏——
        ``next_episode_ready`` 到底发没发过，从 ``playback-debug.log`` 里无法证实。
        心跳不落（每 5 秒一条，纯噪声）。
        """
        # ``browser_opened`` 的载荷来自 ``_browser_data()``，自带一份 ``last_event``：
        # 不剔除就会在镜像里套自己一层，推送体也随之多出一个陈旧副本。
        data.pop("last_event", None)
        if event in LOG_ARCHIVE_RESET_EVENTS:
            # 新会话 / 新录制：下一次停录事件重新切一段
            self.log_archive_incident = False
        if event != "playback_heartbeat":
            self.debug("event_emitted", force=True, name=event, payload=data)
        self.record_event(event, data)
        # 截断点：宿主会因这条事件停录，先把「截断前」的证据整目录归档再上报。
        # 顺序是刻意的——事件自己的那两行（event_emitted / 事件日志）留在归档段里，
        # 新段记录 log_archive；异常投递与宿主审计通过实际目录名追加到原归档。
        if event in LOG_ARCHIVE_EVENTS:
            self._archive_logs_for(event)
            data.update(self._incident_log_fields())
        # 同一份载荷镜像给拉取通道，宿主只轮询时字段名与推送体一致
        self.event_seq = getattr(self, "event_seq", 0) + 1
        self.last_event = {"event": event, "event_seq": self.event_seq,
                           "at": utc_now(), **data}
        # 切集可能阻塞整轮监控，不能等监控拍结束才发布事件。
        self._publish_browser_state()
        self.emit({"type": "event", "event": event, "session_id": self.session_id, **data})

    def _incident_log_fields(self) -> dict[str, str | None]:
        # 同一事故后续事件不会再次归档。仅在本次事故有效时复用实际目录（可能带 -2）。
        if not self.log_archive_incident:
            return {}
        result = self.last_log_archive or {}
        directory = result.get("directory") if result.get("archived") else None
        return {"log_archive_dir": Path(directory).name if directory else None}

    def _archive_logs_for(self, event: str, *, provider_id: str | None = None,
                          browser: str | None = None,
                          reason: str | None = None) -> dict[str, Any] | None:
        """把当前日志段归档成带北京时间后缀的目录；非停录事件零动作。

        触发集合见 ``LOG_ARCHIVE_EVENTS``（宿主会停录的五类）。同一事故只切一次：
        ``playback_interrupted`` 后紧跟的 ``browser_closed`` 不该再切出一个只含两行
        的目录；标记在 ``browser_opened`` / ``monitor_started`` / ``monitor_reset`` 复位。

        **归档失败不得打断事件上报**：这里吞掉一切异常，只往新段写一行
        ``log_archive``（含失败原因），且 ``last_log_archive`` 让 ``/v1/debug`` 可见。
        """
        if event not in LOG_ARCHIVE_EVENTS:
            return None
        if getattr(self, "log_archive_incident", False):
            return None
        root = getattr(self, "log_root", None)
        if root is None:  # __new__ 构造的离线测试路径没有 __init__
            return None
        # 只归档“确实属于本段”的日志：四份路径任一被静音（离线测试常见写法），或者
        # 注入了落别处的自定义路径时，切段会搬错目录（实测：协调性测试把真实
        # ``%LOCALAPPDATA%`` 里别的用例的文件当成本段搬走了）。
        paths = (getattr(self, "debug_log_path", None),
                 getattr(self, "event_log_path", None),
                 getattr(self, "requests_log_path", None),
                 getattr(self, "faults_log_path", None))
        if any(path is None for path in paths):
            return None
        if Path(paths[0]).parent != current_log_directory(root):
            return None
        self.log_archive_incident = True
        session_id = getattr(self, "session_id", None)
        parts = [beijing_stamp(), event, (session_id or "").replace(" ", "-")[:64]]
        suffix = "_".join(part for part in parts if part)
        manifest = {
            "event": event,
            "reason": reason,
            "session_id": session_id,
            "provider": provider_id or getattr(getattr(self, "provider", None), "id", None),
            "browser": browser or getattr(self, "browser", None),
            "launch_mode": getattr(self, "launch_mode", None),
            "state": _state_name(getattr(self, "state", None)),
            "segment_started_at_utc": getattr(self, "log_segment_started_at", None),
        }
        try:
            result = archive_current_segment(root, suffix=suffix,
                                             manifest=self._debug_value(manifest))
        except Exception as exc:  # noqa: BLE001 - 归档永远不得阻断事件上报
            result = {"archived": False, "reason": "unexpected_error",
                      "error": exc.__class__.__name__}
        self.last_log_archive = result
        self.log_segment_started_at = utc_now()
        self.debug("log_archive", force=True, trigger=event, result=result)
        return result

    def start_runtime(self) -> None:
        """启动 Playwright 驱动进程；只能由核心线程在监听命令之前调用一次。"""
        self.playwright = sync_playwright().start()
        self.log("Playwright runtime started")

    def _pages(self) -> list[Page]:
        """列出当前 context 中未关闭的页面；无 context 时返回空列表。"""
        if self.context is None:
            return []
        return [page for page in self.context.pages if not page.is_closed()]

    def _page_list(self) -> list[dict[str, str]]:
        """返回各页面的 (url, title) 摘要；导航中读不到 title 时记 <navigating>。"""
        pages: list[dict[str, str]] = []
        for page in self._pages():
            try:
                pages.append({"url": page.url, "title": page.title()})
            except PlaywrightError:
                pages.append({"url": page.url, "title": "<navigating>"})
        return pages

    def _viewing_profile(self, context: BrowserContext | None = None) -> str | None:
        """读观看档案指纹；读不到（含临时读失败）返回 None，**绝不抛出**。

        ``ctx.cookies()`` 会因为 context 关闭/导航失败而抛 ``PlaywrightError``，而调用点
        在监控拍、中断收口与 ``get_browser_state`` 上：一次瞬时读失败不该让整轮监控或
        整个核心线程结束（9 月实测过一次：``_monitor_record → viewing_profile →
        ctx.cookies()`` 抛错打死核心线程，宿主侧表现为「exe 直接关闭」）。
        """
        ctx = self.context if context is None else context
        if ctx is None:
            return None
        try:
            return viewing_profile(ctx)
        except PlaywrightError as exc:
            self._note_viewing_profile_failure(exc)
            return None

    def _note_viewing_profile_failure(self, exc: Exception) -> None:
        """读档案失败的采样限速：5 秒一条，期间的条数只累计。

        实测（2026-11-12）：浏览器目标被关掉后宿主自旋轮询 `get_browser_state`，
        这条面包屑在 5 秒里刷出几百行，把调试日志顶成了只剩它一种事件，
        真正的故障现场（stop 来源、超时栈前后发生了什么）全部被轮转掉。
        """
        now = time.monotonic()
        repeated = getattr(self, "viewing_profile_error_count", 0) + 1
        since_last = now - getattr(self, "viewing_profile_error_at", 0.0)
        if since_last < VIEWING_PROFILE_ERROR_INTERVAL_SECONDS:
            self.viewing_profile_error_count = repeated
            return
        self.viewing_profile_error_at = now
        self.viewing_profile_error_count = 0
        self.debug("viewing_profile_unreadable", error=exc.__class__.__name__,
                   suppressed=repeated - 1,
                   interval_seconds=VIEWING_PROFILE_ERROR_INTERVAL_SECONDS)

    def _browser_data(self) -> dict[str, Any]:
        """汇总当前会话快照：session/状态/provider/窗口/页面列表/观看 profile，
        作为多数命令返回值与 browser_opened 事件的公共部分。"""
        data = {
            "session_id": self.session_id,
            "state": self.state.value,
            "provider": self.provider.id,
            "browser": self.browser,
            "launch_mode": self.launch_mode,
            "display_target": self.display_target,
            "browser_open": self.context is not None,
            "monitoring": self.monitoring,
            "pages": self._page_list(),
            "window_placement": self.window_placement,
            "fullscreen_requested": self.fullscreen_requested,
            "fullscreen": self.fullscreen,
            "viewing_profile": self._viewing_profile(),
            "last_event": getattr(self, "last_event", None),
        }
        lock = getattr(self, "_browser_snapshot_lock", None)
        if lock is not None and self.context is not None:
            with lock:
                self._browser_snapshot = {**copy.deepcopy(data), "snapshot_at": utc_now()}
        return data

    def _publish_browser_state(self) -> None:
        lock = getattr(self, "_browser_snapshot_lock", None)
        if lock is None:
            return
        with lock:
            if self.context is None:
                self._browser_snapshot = None
            elif self._browser_snapshot is not None:
                # 缓存快照只在命令里整体重建，而心跳与片尾切集都发生在两次命令之间
                self._browser_snapshot.update(
                    state=self.state.value, monitoring=self.monitoring,
                    last_event=getattr(self, "last_event", None))

    def cached_browser_state(self, request_id: str, session_id: str) -> dict[str, Any]:
        with self._browser_snapshot_lock:
            snapshot = copy.deepcopy(self._browser_snapshot)
        if not self.runtime_ready.is_set():
            error = CommandError("worker_not_ready", "Playwright runtime has not started.")
        elif snapshot is None:
            error = CommandError("browser_not_open", "Open the browser before sending this command.")
        elif session_id != snapshot["session_id"]:
            error = CommandError("unknown_session", "session_id does not match the active browser session.")
        else:
            return self._result_payload(request_id, ok=True, data=snapshot)
        return self._result_payload(request_id, ok=False, error=error)

    def _recovery_page(self, context: BrowserContext) -> Page:
        """恢复导航用的页面：优先本会话页，否则取第一个标签页（历史行为）。"""
        return self.page if self.page is not None and not self.page.is_closed() \
            else (context.pages[0] if context.pages else context.new_page())

    def _identify_selection(self, page: Page) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """关掉残留播放器后识别用户当前选择；返回（身份, 证据）。

        用户要求：即使已经手动播放，也要关播播放器回详情页确认播放信息再重新播放。
        Prime 的播放器是覆盖层，身份以详情页为准，所以先 ``Escape`` 收掉它；
        Netflix 的 ``/watch/<id>`` 本身就是身份（``close_before_identify=False``），
        不关播放器，否则会丢掉当前进度。解析不出就是 None（调用方必须拒绝启动）。
        """
        provider = self.provider
        feature = provider.feature_state(provider.read_state(page))
        played_before = bool(feature is not None and feature.get("size") != "0x0"
                             and (feature.get("t") or 0) > 0)
        evidence: dict[str, Any] = {
            "played_before": played_before,
            "duration_before": provider.duration_of(feature) if feature is not None else None,
        }
        close_error: dict[str, Any] | None = None
        if provider.close_before_identify and feature is not None \
                and feature.get("size") != "0x0":
            close_error = self._try_close_player(page)
            page.wait_for_timeout(2_500)
        selection = provider.identify_selection(page)
        evidence["page_url"] = safe_url(page.url)
        evidence["player_closed"] = close_error is None
        if close_error is not None:
            evidence["player_close_error"] = close_error
            # force=True：这是「辅助动作失败但识别成功」的唯一记录。调试开关关着也要留，
            # 否则以后分不清「覆盖层本来就没开」与「关不掉但身份读到了」。
            self.debug("player_close_skipped", force=True,
                       reason=close_error.get("code"), message=close_error.get("message"),
                       details=close_error.get("details"))
        # 默认不落盘；/v1/debug 开启后才能在 playback-debug.log 里人工复盘。
        self.debug("selection_identified", selection=selection, evidence=evidence)
        return selection, evidence

    def _verify_selection(self, page: Page, started: dict[str, Any],
                          selection: dict[str, Any],
                          evidence: dict[str, Any]) -> dict[str, Any]:
        """确认「重新播的」仍是启动前识别的那一集；不一致必须拒绝启动。

        主判据是落地 URL 的集 ID。时长基线是第二条证据，但**不是与详情页无关的**：
        详情页在点播放前就预挂着 dur 与正片一致的 0x0 元素（实测 Reacher 未播放时
        也读到 3021s），所以它只能发现「重播到了另一集」，不能单独证明用户手点过哪一集。
        """
        provider = self.provider
        landed_url = safe_url(page.url)
        identity_of = provider.page_identity
        landed_id = identity_of(landed_url) if identity_of is not None else None
        expected_id = selection.get("detail_id")
        if expected_id is not None and landed_id is None:
            raise CommandError(
                "selection_landing_unverified",
                "Could not read the landed title identity, so the selected episode is unverified.",
                {"selection": selection, "landed_url": landed_url},
            )
        if expected_id is not None and landed_id != expected_id:
            raise CommandError(
                "selection_landing_mismatch",
                "Playback landed on a different title than the one selected on the detail page.",
                {"expected_detail_id": expected_id, "landed_detail_id": landed_id,
                 "selection": selection, "landed_url": landed_url},
            )
        feature = provider.feature_state(started)
        duration = provider.duration_of(feature) if feature is not None else None
        baseline = evidence.get("duration_before")
        duration_consistent: bool | None = None
        if baseline and duration:
            duration_consistent = abs(float(baseline) - float(duration)) <= 1.0
            if not duration_consistent:
                raise CommandError(
                    "selection_duration_mismatch",
                    "Playback duration does not match what was playing before the restart.",
                    {"duration_before": baseline, "duration_after": duration,
                     "selection": selection},
                )
        # 关播放器是辅助动作（2026-11-14）：关不掉但身份读到了仍会继续启动，此时必须把这件事
        # 随 metadata.selection 带出去，否则调用方分不清「覆盖层本来就没开」与「关不掉但认到了」。
        close_error = evidence.get("player_close_error") or {}
        close_details = close_error.get("details") or {}
        return {
            **selection,
            "landed_detail_id": landed_id,
            "duration_before": baseline,
            "duration_after": duration,
            "duration_consistent": duration_consistent,
            "played_before": evidence.get("played_before"),
            "player_close_skipped": bool(close_error),
            **({"player_close_error": {"code": close_error.get("code"),
                                       "attempts": close_details.get("attempts"),
                                       "dom": close_details.get("dom")}}
               if close_error else {}),
        }

    def _selected_detail_page(self) -> Page:
        """选出唯一的 provider 页面；无 provider 页或多个 provider 页均抛 CommandError
        （provider.selection_error / ambiguous_selection），强制调用方保持单标签。

        URL 判据是**主机级模糊匹配**（``host_belongs_to``），只要页面属于该 provider
        的域名就算找到：详情页路径形态很多（新剧集页/深链/带 query），严格路径前缀会把
        已选定的页面误判成「没有页面」。真正「是否已选定一集」由后续步骤判定
        （``manual_selection_required`` / ``play_trigger_not_found``）。
        """
        provider = self.provider
        candidates = [page for page in self._pages() if host_belongs_to(provider, page.url)]
        if len(candidates) == 1:
            return candidates[0]
        if not candidates:
            raise CommandError(
                provider.selection_error,
                f"No {provider.label} page is open. Select one episode before starting monitoring.",
                {"pages": self._page_list(), "provider": provider.id,
                 "home_url": provider.home_url},
            )
        raise CommandError(
            "ambiguous_selection",
            "More than one target page is open. Keep exactly one selected episode tab.",
            {"pages": [{"url": page.url} for page in candidates]},
        )

    def _require_context(self) -> BrowserContext:
        """返回当前 BrowserContext；未开浏览器时抛 browser_not_open。"""
        if self.context is None:
            raise CommandError("browser_not_open", "Open the browser before sending this command.")
        return self.context

    def _close_browser(self, *, reason: str, emit_event: bool) -> None:
        """彻底重置会话状态并关闭 context（异常只记日志），可选发 browser_closed。

        同步设置 cancel_requested，令仍在进行中的启动流程尽快取消。
        """
        self.monitoring = False
        self.next_sample_at = None
        self.cancel_requested.set()
        context = self.context
        session_id = self.session_id
        # provider/browser 在后面会被重置成默认值，而归档清单要记的是**出事时**的
        # 那个站点，所以先捕获。
        provider_id = getattr(getattr(self, "provider", None), "id", None)
        browser = getattr(self, "browser", None)
        had_browser = context is not None
        lock = getattr(self, "_stop_coordination_lock", None)
        if lock is None:  # Some offline tests construct a worker without __init__.
            self.context = None
        else:
            with lock:
                self.context = None
        self._publish_browser_state()
        self.page = None
        self.browser = None
        # 会话结束后恢复宽匹配（下个会话可能在另一个浏览器里开）。
        set_browser_executable(None)
        self.launch_mode = None
        self.display_target = None
        self.window_placement = None
        self.fullscreen_requested = False
        self.fullscreen = None
        self.fullscreen_restore_attempts = 0
        self.last_content_notice = None
        self.last_healthy_aws_message = None
        self.paused_notice_minute = 0
        self.provider = get_provider(DEFAULT_PROVIDER)
        self.aws_episode_recovery = None
        self.target_url = None
        self.detail_url = None
        self.started_episode_label = None
        # 起播时的集入口地址（hero 反查结果）：片尾切集的身份锚点，必须在
        # 「片尾前」取值——hero 到片尾已翻到下一集（见 pv_episodes.advance_episode）
        self.started_episode_entry_url: str | None = None
        self._episode_state().reset()
        self.season_url = None
        self.record = PlaybackRecord()
        self._clear_network_failures()
        self._network_observer_page = None
        self._aws_media_identity = None
        self.end_candidate = None
        self.end_candidate_exhausted = False
        self._clear_episode_retry()
        self.element_end_samples = 0
        self.last_observed_status = None
        self.recovery_history = []
        # 清掉旧会话镜像：_browser_data 早于 browser_opened 调用，否则新会话会先带上它
        self.last_event = None
        self.event_seq = 0
        self.state = WorkerState.IDLE
        if context is not None:
            try:
                context.close()
            except PlaywrightError as exc:
                self.log(f"context.close failed: {exc.__class__.__name__}")
        if emit_event and had_browser:
            # 关窗也是宿主判定停录的事件：先归档截断前的证据再发事件（provider/browser
            # 已在上面捕获，此刻会话事实已经清空）。
            self._archive_logs_for("browser_closed", provider_id=provider_id,
                                   browser=browser, reason=reason)
            self.emit(
                {
                    "type": "event",
                    "event": "browser_closed",
                    **self._incident_log_fields(),
                    "session_id": session_id,
                    "reason": reason,
                }
            )

    def open_browser(self, params: dict[str, Any]) -> dict[str, Any]:
        """打开唯一的浏览器会话：校验 provider/display_target/launch_mode/browser
        组合，定位窗口到指定显示器，等待页面 ready 后进入 BROWSER_OPEN 态。

        任一步骤失败都会关闭已启动的 context 并抛带错误码的 CommandError；
        成功时发 browser_opened 事件并返回会话快照。
        """
        if self.context is not None:
            raise CommandError(
                "session_already_open",
                "A browser session is already open. Close it before opening another one.",
                self._browser_data(),
            )
        try:
            provider = get_provider(params.get("provider"))
        except KeyError:
            raise CommandError(
                "invalid_provider",
                "provider must be one of the configured playback sites.",
                {"choices": list(PROVIDER_CHOICES)},
            ) from None
        display_target = params.get("display_target", "primary")
        if display_target not in DISPLAY_TARGETS:
            raise CommandError(
                "invalid_display_target",
                "display_target must select either the primary or secondary display.",
                {"choices": list(DISPLAY_TARGETS)},
            )
        fullscreen = params.get("fullscreen", DEFAULT_FULLSCREEN)
        if not isinstance(fullscreen, bool):
            raise CommandError("invalid_fullscreen", "fullscreen must be a boolean.")
        fullscreen_result: dict[str, Any] | None = None
        opening_fullscreen: dict[str, Any] | None = None
        # 默认窗口模式按 provider 取：aws 保持历史的 app，hbo 只有 web。
        # 否则 hbo 调用方不传 launch_mode 会拿到一个「app 不被支持」的误导性错误。
        requested_mode = params.get("launch_mode")
        launch_mode = provider.launch_modes[0] if requested_mode is None else requested_mode
        if launch_mode not in LAUNCH_MODES:
            raise CommandError(
                "invalid_launch_mode",
                "launch_mode must select either the app or web window mode.",
                {"choices": list(LAUNCH_MODES)},
            )
        if launch_mode not in provider.launch_modes:
            raise CommandError(
                "invalid_launch_mode_for_provider",
                f"{provider.id} does not support the {launch_mode} window mode.",
                {"provider": provider.id, "launch_modes": list(provider.launch_modes)},
            )
        requested_browser = params.get("browser")
        if launch_mode == "app":
            if requested_browser not in (None, "edge"):
                raise CommandError(
                    "invalid_browser_for_launch_mode",
                    "app launch_mode always uses Edge and does not accept another browser.",
                    {"launch_mode": launch_mode, "browser": "edge"},
                )
            browser = "edge"
        else:
            # 默认跟 provider 的首选浏览器走：Disney+ 实测 Edge 上「切片请求成功但画面不播」
            # （readyState 长期 0/1、内容时间冻结），所以它把 chrome 排在第一位；
            # aws/hbo/netflix 的首位仍是 edge，行为与改造前完全一致。
            browser = requested_browser or provider.browsers[0]
            if browser not in BROWSER_CHOICES:
                raise CommandError(
                    "invalid_browser",
                    "browser must be one of the configured browser choices",
                    {"choices": list(BROWSER_CHOICES)},
                )
            if browser not in provider.browsers:
                raise CommandError(
                    "invalid_browser_for_provider",
                    f"{provider.id} does not support the {browser} browser profile.",
                    {"provider": provider.id, "browsers": list(provider.browsers)},
                )
        entry_url = self._entry_url(provider, params.get("url"))
        if self.playwright is None:
            raise CommandError("worker_not_ready", "Playwright runtime has not started.")
        # 窗口身份只认本进程启动的那个浏览器：用户自己的另一个浏览器停在同一个站时，
        # 标题子串会碰撞（实测：自动化 Edge + 用户 Chrome 都含 “Netflix”）→ 身份不唯一，
        # 落位与 F11 全部安全拒绝。
        set_browser_executable(browser_executable_for(browser))
        context = launch(
            self.playwright,
            browser=browser,
            # F11 是浏览器 UI；web 与 app 都必须使用真实 client-area，
            # 否则固定 Playwright viewport 会让 HBO 的全屏高度验收失真。
            native_window=True,
            app_url=entry_url if launch_mode == "app" else None,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(entry_url, wait_until="domcontentloaded", timeout=60_000)
            dcl_at = time.monotonic()
            placement = position_unique_chrome_window(page.title(), display_target)
            if not placement.get("ok"):
                if placement.get("reason") == "empty_window_title":
                    try:
                        open_attempt_id = str(uuid4())
                        self.debug("empty_window_title_detected", force=True,
                                   open_attempt_id=open_attempt_id, session_id=None,
                                   provider=provider.id, browser=browser,
                                   display_target=display_target, launch_mode=launch_mode)
                        self._audit_empty_title(page, dcl_at, provider.id, browser,
                                                display_target, launch_mode, open_attempt_id)
                    except Exception as exc:  # noqa: BLE001 - preserve the placement failure.
                        self._last_empty_title_audit_error = type(exc).__name__
                raise CommandError(
                    "display_target_failed",
                    f"Could not verify the browser window on the {display_target} display.",
                    placement,
                )
            if fullscreen:
                # **先等播放器壳就绪，再按 F11**：F11 后立即调元素接口（窗口在前台是元素
                # 接口成立的实测前提；拒绝的根因是窗口不在前台，不是 activation 过期）。
                self._wait_player_shell(page, provider)
                # 窗口刚落位就紧跟 F11：人工选片阶段也应在全屏窗口里进行，而这个会话级
                # 意图会被 monitor/start 继承，调用方不需要再传一次。
                fullscreen_result = ensure_browser_fullscreen(page)
                if not fullscreen_result["entered"]:
                    raise CommandError(
                        "fullscreen_failed",
                        "Could not enter browser F11 fullscreen.",
                        fullscreen_result,
                    )
                # 播放器层全屏必须在**这里**做，不能等 _wait_page_ready 之后：那次等待是
                # 「正片 ready」，实测要十几秒；趁窗口刚在前台把元素接口调出去。
                # 目标页给播放器壳一点轮询预算，非目标页不等。
                opening_ready = provider.is_target_url(page.url) if page.url else False
                opening_fullscreen = self._player_fullscreen(
                    page, provider, True,
                    wait_ms=PLAYER_FULLSCREEN_TAIL_MS if opening_ready else 0)
            self._wait_page_ready(page, provider)
        except Exception:
            context.close()
            raise

        # Publish the context/session pair together for enqueue-time cancellation
        # checks. The core thread remains the only owner of the context itself.
        with self._stop_coordination_lock:
            self.context = context
            self.session_id = f"{provider.id}-{uuid4()}"
        self.page = page
        self.browser = browser
        self.launch_mode = launch_mode
        self.display_target = display_target
        self.window_placement = placement
        self.fullscreen_requested = fullscreen
        self.fullscreen = fullscreen_result
        self.fullscreen_restore_attempts = 0
        self.provider = provider
        # 仅按站点显式配置在开窗时隐藏；默认让用户在 start 前操作控件。
        if provider.suppress_overlay_from_open:
            self._set_overlay_hidden(page, True)
        if fullscreen and opening_fullscreen is not None:
            # 开窗时已经在 F11 的 activation 窗口里试过（见上），这里只把结果记账：
            # 成功就是 element_api，跳过就是首页/目录页（等 monitor/start 再补）。
            if fullscreen_result is not None:
                self.fullscreen = {**fullscreen_result,
                                   "player_fullscreen": opening_fullscreen}
        self.state = WorkerState.BROWSER_OPEN
        with self._stop_coordination_lock:
            if not self._shutdown_requested:
                self.cancel_requested.clear()
        data = self._browser_data()
        self.event("browser_opened", **data)
        return data

    def _audit_empty_title(self, page: Page, dcl_at: float, provider: str,
                           browser: str, display_target: str, launch_mode: str,
                           open_attempt_id: str) -> None:
        """Read-only, error-path observations; never use them to retry placement."""
        started = time.monotonic()
        samples = []
        became_nonempty = False
        for index in range(5):
            if index and time.monotonic() - started >= 2.0:
                break
            sample: dict[str, Any] = {"at": utc_now(),
                "elapsed_since_dcl_ms": round((time.monotonic() - dcl_at) * 1000)}
            try:
                # Locator timeout bounds waiting for an HTML document during navigation.
                observed = page.locator("html").evaluate(
                    """() => ({length: document.title.length,
                        ready: document.readyState, visibility: document.visibilityState,
                        url: location.origin})""", timeout=250)
                length = observed["length"]
                if not isinstance(length, int) or isinstance(length, bool) or length < 0:
                    raise ValueError("invalid title length")
                origin = urlsplit(observed["url"])
                host = origin.hostname
                domain = next((allowed for allowed in get_provider(provider).host_domains
                               if host and (host == allowed or host.endswith("." + allowed))), None)
                sample.update(title_empty=length == 0, title_length=length,
                              ready=observed["ready"] if observed["ready"] in
                              ("loading", "interactive", "complete") else None,
                              visibility=observed["visibility"] if observed["visibility"] in
                              ("visible", "hidden", "prerender") else None,
                              url_scheme=origin.scheme if origin.scheme in ("http", "https") else None,
                              host_domain=domain)
                became_nonempty |= length > 0
            except Exception as exc:
                sample.update(uncertain=True, error_class=type(exc).__name__)
                samples.append(sample)
                break
            samples.append(sample)
            if became_nonempty:
                break
            remaining = 2.0 - (time.monotonic() - started)
            if index < 4 and remaining > 0:
                time.sleep(min(0.4, remaining))
        self.debug("empty_window_title_audit", force=True, provider=provider,
                   browser=browser, display_target=display_target, launch_mode=launch_mode,
                   session_id=None, open_attempt_id=open_attempt_id,
                   initial_title_empty=True, became_nonempty=became_nonempty,
                   uncertainty="samples_only_not_continuous; read errors or navigation may obscure state",
                   samples=samples)

    def _wait_page_ready(self, page: Page, provider: Provider) -> None:
        """入口是详情页时，轮询 provider 的 ready 判据，直到满足或超预算。

        不能只靠 ``domcontentloaded``：HBO 是纯 SPA，实测 dcl 仅 0.07-2.15s，
        而可操作的控件要到 14.14-17.6s 才出现（两次相差 3.5s）。按 dcl 判断会让
        后续步骤对着空白壳读播放器，把「页还没加载完」误报成「没有播放入口」。
        轮询而非固定 sleep：14-17.6s 的抖动使任何定值都会偶发失败。

        **入口是首页时不等待**：ready 判据（正片播放器 / ``play_button``）按定义
        只存在于详情页，对 ``primevideo.com`` 或 ``play.hbomax.com/home`` 永远不成立。
        在那里轮询只会白等满超时（实测：旧调用方开窗从十几秒退到 55.8s 并打出
        ``page not ready`` —— 这是真的回归）。首页后的人工导航/选剧由后续步骤处理。
        """
        if not provider.is_target_url(page.url):
            return
        deadline = time.monotonic() + provider.page_ready_timeout
        while True:
            if provider.page_ready(page):
                return
            if time.monotonic() >= deadline:
                # 不算失败：页面可能本来就慢。后续步骤各自有明确错误码
                # （play_trigger_not_found / manual_selection_required）。
                print(f"[WARN] page not ready within {provider.page_ready_timeout}s; "
                      f"continuing so later steps can report the real reason")
                return
            page.wait_for_timeout(500)

    def _entry_url(self, provider: Provider, requested: Any) -> str:
        """校验调用方传入的 URL，返回开窗入口 URL。

        省略 → ``provider.home_url``；非字符串/非 http(s) → ``invalid_url``；
        域名不属于该 provider → ``url_not_for_provider``（不再退回入口页——
        退回会把调用方传错的 URL 静默换成首页）。
        """
        if requested is None:
            return provider.home_url
        if not isinstance(requested, str) or not requested.startswith(("http://", "https://")):
            raise CommandError(
                "invalid_url",
                "url must be an absolute http(s) URL.",
                {"provider": provider.id, "home_url": provider.home_url},
            )
        if not host_belongs_to(provider, requested):
            raise CommandError(
                "url_not_for_provider",
                f"url host does not belong to provider {provider.id}.",
                {"provider": provider.id, "url": requested, "home_url": provider.home_url},
            )
        return requested

    def _wait_for_advance(self, page: Page, attempts: int = 20,
                          minimum_duration: float | None = None,
                          page_only: bool = False,
                          checkpoint: Callable[[], bool] | None = None) -> dict[str, Any]:
        """等待正片推进，并把 Prime 播放器切换期的空探针视为暂态。

        ``page_only=True`` 只认传入页：启动前已识别了身份，就不能再因为另一个标签页
        在播而改判（那等于把监控交给另一部剧）。

        等待期间正片持续暂停时主动补恢复（有界）：Prime 的站点控制器会把程序化的
        ``play()`` 重新按回暂停（实测 2026-11：resume 报了 ok，57 秒里 19 个采样全部
        paused=true，直到人工取消暂停才继续）。只等不补会把 60 秒预算耗尽成
        ``playback_did_not_advance``，而现场只是一个可修复的暂停态。
        """
        provider = self.provider
        previous: float | None = None
        latest: dict[str, Any] | None = None
        unreadable_samples = 0
        observed_pages: list[str] = []
        best_position: float | None = None
        resume_attempts = 0
        for attempt in range(attempts):
            if self.cancel_requested.is_set():
                raise OperationCancelled()
            if checkpoint is not None:
                checkpoint()
            candidates = [page]
            if not page_only and self.context is not None:
                candidates.extend(candidate for candidate in self.context.pages if candidate is not page)
            for candidate in candidates:
                if candidate.is_closed():
                    continue
                state = provider.read_state(candidate)
                if state is None:
                    unreadable_samples += 1
                    observed_url = safe_url(candidate.url)
                    if observed_url is not None:
                        observed_pages.append(observed_url)
                    self.debug("startup_probe_unreadable", attempt=attempt + 1,
                               url=candidate.url, page_count=len(candidates))
                    continue
                self.page = candidate
                page = candidate
                feature = provider.feature_state(state)
                # 先读后补：持续暂停的可见正片在这里再推一次（有界）。禁盲 toggle 的
                # 规则仍然成立——只在读到 paused=true 时才推。
                if (feature is not None and feature.get("paused")
                        and feature.get("size") != "0x0"
                        and resume_attempts < STARTUP_RESUME_ATTEMPTS):
                    resume_attempts += 1
                    self.debug("startup_resume", attempt=resume_attempts,
                               position=provider.time_of(state))
                    with self.automation_log_to_stderr():
                        self._set_playback_state(candidate, True)
                # 位置必须用 provider.time_of：Disney+ 的 feature["t"] 是恒为 20 的
                # currentTime（实测），用它判「是否推进」永远不成立（monitor/start 报 422）。
                # time_of 对 aws/hbo/netflix 与 feature["t"] 等价（aws 读 featurePlayer.time）。
                position = provider.time_of(state)
                self.debug("startup_probe", attempt=attempt + 1, url=candidate.url,
                           feature=feature, videos=state.get("videos", []))
                duration = provider.duration_of(feature) if feature is not None else None
                matches_duration = minimum_duration is None or (
                    duration is not None and duration >= minimum_duration
                )
                # `ready>=2` 只能是 Prime/HBO/Netflix 的判据：Disney+ 的 MSE 播放器实测
                # readyState 常常就是 0/1（片源在播期间全采样 {0,1}）。
                ready_enough = (feature or {}).get("ready", 0) >= 2 \
                    or not provider.monotonic_position
                if feature and matches_duration and ready_enough and position is not None \
                        and position > 0:
                    latest = state
                    if provider.monotonic_position:
                        if previous is not None and position > previous:
                            return state
                        previous = position
                    else:
                        # 非单调站点：内容时间门控刷新（实测空档 3s/4s/12s）且会小幅倒退，
                        # 所以按「比见过的最好位置多走 progress_min_seconds」判推进；
                        # 首次采样只建立基线（否则会把基线本身当成推进）。
                        #
                        # 大幅回退必须重锚（与 monitor derive 的 POSITION_REWIND 同源）：
                        # Disney+ 无缝切集时 URL 已换、元素 ``currentTime`` 仍短暂停在上一集
                        # 末尾（实测 1665 / 2021），随后 MSE 换源归零。若不重锚，新一集
                        # 只会在 0–90s 推进、永远到不了 best+2，60s 后误报
                        # ``playback_did_not_advance`` → ``manual_intervention_required``
                        # （Downloads/disney 2026-12-04 E8→E9 / E9→E10）。
                        if best_position is None:
                            best_position = position
                        elif position < best_position - POSITION_REWIND_SECONDS:
                            self.debug(
                                "startup_position_reanchor",
                                attempt=attempt + 1,
                                previous_best=best_position,
                                position=position,
                                rewind_seconds=POSITION_REWIND_SECONDS,
                            )
                            best_position = position
                        elif position >= best_position + provider.progress_min_seconds:
                            return state
                        elif position > best_position:
                            best_position = position
                break
            page.wait_for_timeout(3_000)
        raise CommandError(
            "playback_did_not_advance",
            "The selected feature player did not advance after the play action.",
            {"last_snapshot": latest, "unreadable_samples": unreadable_samples,
             "observed_pages": list(dict.fromkeys(observed_pages))},
        )

    def _decide_manual_play_action(self, page: Page,
                                   initial: dict[str, Any]) -> dict[str, Any]:
        """人工站点（auto_play=False）的起播决策：有界等待人工播放真正开始。

        单帧快照会把「人已点播放但 <video> 还没挂载」误判成「什么都没播」（实测
        2026-11-17 14:40：open_browser 后 15 秒、页面已在 /watch/<id>，Agent 读到
        feature_player=null，1.5 秒即 manual_selection_required；Netflix 的 <video>
        实测要 ~20.6s 才挂载）。每轮重读快照：挂载且在播 → 确认；挂载但暂停 →
        机械解锁（与 auto 路径同一分支）；预算耗尽才报 manual_selection_required
        （带 waited_seconds 证据）。
        """
        provider = self.provider
        started_at = time.monotonic()
        snapshot = initial
        while True:
            feature = provider.feature_state(snapshot)
            visible_player = feature is not None and feature.get("size") != "0x0"
            if visible_player and feature.get("paused"):
                control = self._set_playback_state(page, True)
                if not control["ok"]:
                    self.state = WorkerState.BROWSER_OPEN
                    raise CommandError(
                        "resume_paused_failed",
                        "The feature player stayed paused after the resume attempt.",
                        {"provider": provider.id, "feature_player": feature},
                    )
                return {"action": "resume_paused_playback", "control": control}
            if feature and not feature.get("paused") and (feature.get("t") or 0) > 0:
                return {"action": "confirm_human_playback"}
            if time.monotonic() - started_at >= MANUAL_PLAY_WAIT_SECONDS:
                break
            page.wait_for_timeout(MANUAL_PLAY_POLL_MS)
            refreshed = provider.read_state(page)
            if refreshed is not None:
                snapshot = refreshed
        self.state = WorkerState.BROWSER_OPEN
        episode_prepared = self._handles_episode_flow() and self._episode_state().prepared
        raise CommandError(
            provider.no_trigger_error,
            f"{provider.label} did not confirm feature playback is advancing. "
            f"Press play in the browser if nothing is playing, then start the monitor again.",
            {"provider": provider.id, "status": snapshot.get("status"),
             "auto_play": provider.auto_play, "episode_prepared": episode_prepared,
             "feature_player": provider.feature_state(snapshot),
             "waited_seconds": round(time.monotonic() - started_at, 2)},
        )

    def _decide_play_action(self, page: Page, initial: dict[str, Any]) -> dict[str, Any]:
        """选择本轮起播动作并执行前置页面动作；失败抛 CommandError 并复位状态。

        三条互斥路径：正片在但暂停 → 机械解锁（先读后按，禁盲 toggle）；人工站点
        （auto_play=False）只确认推进，不碰页面；auto 站点在详情页找播放入口。
        正片不存在时绝不走机械解锁——那一下会落到详情页的 hero 预告上。
        """
        provider = self.provider
        if not provider.auto_play:
            return self._decide_manual_play_action(page, initial)
        feature = provider.feature_state(initial)
        # 播放器没真正打开的暂停元素不算「宿主留下的暂停态」：Prime 详情页在点播放前就
        # 挂着一个 0x0、paused=true 的正片元素（dur 与正片一致），对它解除暂停只会起
        # 一个不可见的音轨，监控随即 feature_player_missing（实测 Rings of Power T3
        # 详情页直接 start）；在「不 await play()」修复之前，这里也是 operation_timeout
        # 的入口：await 一个 ready=0 元素的 play() 可能永不 settle。0x0 一律去点入口。
        visible_player = feature is not None and feature.get("size") != "0x0"
        if visible_player and feature.get("paused"):
            # 宿主 pause（录制分段边界）留下的暂停态：机械性解除暂停（先读后按，
            # 禁盲 toggle）。这不是「续播位置」语义：from_start 随后会把位置砸回 0；
            # start_mode=resume 时它恰好就是站点原生续播。
            control = self._set_playback_state(page, True)
            if not control["ok"]:
                self.state = WorkerState.BROWSER_OPEN
                raise CommandError(
                    "resume_paused_failed",
                    "The feature player stayed paused after the resume attempt.",
                    {"provider": provider.id, "feature_player": feature},
                )
            return {"action": "resume_paused_playback", "control": control}
        if not provider.auto_play:
            # auto_play 不控制暂停恢复或连续单集切集；HBO 的播放入口虽存在但未启用自动点击。
            if feature and not feature.get("paused") and (feature.get("t") or 0) > 0:
                return {"action": "confirm_human_playback"}
            self.state = WorkerState.BROWSER_OPEN
            episode_prepared = self._handles_episode_flow() and self._episode_state().prepared
            raise CommandError(
                provider.no_trigger_error,
                f"{provider.label} did not confirm feature playback is advancing. "
                f"Press play in the browser if nothing is playing, then start the monitor again.",
                {"provider": provider.id, "status": initial.get("status"),
                 "auto_play": provider.auto_play, "episode_prepared": episode_prepared,
                 "feature_player": feature},
            )
        if feature and not feature.get("paused") and (feature.get("t") or 0) > 0:
            # 正片已经在推进时不能再次点详情页的 Reanudar：该点击会触发一次新导航，
            # 使本轮的推进确认读到短暂的空探针。
            return {"action": "already_playing"}
        with self.automation_log_to_stderr():
            provider.dismiss_consent(page)
            trigger, label = find_play_trigger(page)
        if trigger is None:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError(
                provider.no_trigger_error,
                "No playable top-level entry was found on the selected detail page.",
                {"visible_labels": initial.get("buttons", [])},
            )
        with self.automation_log_to_stderr():
            return {"action": "click_play_trigger", "label": label,
                    "input": click_trigger(page, trigger)}

    def start_playback_monitor(self, params: dict[str, Any]) -> dict[str, Any]:
        """启动一轮播放监控生命周期：校验参数与状态机约束，可选恢复上次中断
        目标（recovery_target 命中时导航到 detail_url），点播放/确认人工播放，
        可选 seek 回开头，可选进全屏，最后进入 MONITORING 并发 monitor_started。

        生命周期约束：Agent 拥有恢复时宿主不得 start（除非带 _agent_recovery）；
        interrupted_waiting 态必须先 stop_monitor；校验失败抛 CommandError 且
        状态回退到 BROWSER_OPEN。恢复成功时 mark_recovery_succeeded 收敛审计态。
        """
        context = self._require_context()
        active_recovery = self.recovery_store.load().get("last_interruption") or {}
        if (getattr(self, "recovery_owner", "host") == "agent"
                and active_recovery.get("agent_managed")
                and active_recovery.get("session_id") == self.session_id
                and active_recovery.get("recovery_status") in ("pending", "attempting")
                and not params.get("_agent_recovery")):
            raise CommandError("agent_owns_recovery", "Python Agent owns this interrupted session.")
        if self.monitoring:
            raise CommandError("monitor_already_running", "Playback monitoring is already running.")
        if self.state is WorkerState.INTERRUPTED_WAITING:
            raise CommandError(
                "monitor_stop_required",
                "Call stop_monitor after playback_interrupted before starting the next monitoring lifecycle.",
            )
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        if self.aws_episode_recovery is not None:
            blocked = self._episode_state().blocked_error()
            if blocked is not None:
                raise CommandError(blocked[0], "Episode recovery failed.", blocked[1])
            raise CommandError("episode_recovery_pending", "Wait for next_episode_ready before starting.")
        # 默认 resume：从头开始只由显式 start_mode=from_start 触发。
        start_mode = params.get("start_mode", "resume")
        if start_mode not in ("resume", "from_start"):
            raise CommandError(
                "invalid_start_mode", "start_mode must be resume or from_start."
            )
        hold_paused = params.get("hold_paused", False)
        if not isinstance(hold_paused, bool):
            raise CommandError("invalid_hold_paused", "hold_paused must be a boolean.")
        if hold_paused and start_mode != "from_start":
            raise CommandError(
                "invalid_hold_paused", "hold_paused requires start_mode=from_start."
            )
        # fullscreen 省略 = 继承会话意图（POST /v1/sessions 传过 true，或上一轮 monitor/start
        # 传过）。恢复链路（recovery_agent 只传 start_mode）因此不会把全屏弄丢。
        fullscreen_param = params.get("fullscreen")
        if fullscreen_param is None:
            fullscreen = self.fullscreen_requested
        elif not isinstance(fullscreen_param, bool):
            raise CommandError("invalid_fullscreen", "fullscreen must be a boolean.")
        else:
            fullscreen = fullscreen_param
        interval = params.get("sample_interval_seconds", DEFAULT_SAMPLE_INTERVAL_SECONDS)
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise CommandError("invalid_interval", "sample_interval_seconds must be a number.")
        try:
            interval = float(interval)
        except (TypeError, ValueError) as exc:
            raise CommandError("invalid_interval", "sample_interval_seconds must be a number.") from exc
        if not MIN_SAMPLE_INTERVAL_SECONDS <= interval <= MAX_SAMPLE_INTERVAL_SECONDS:
            raise CommandError(
                "invalid_interval",
                f"sample_interval_seconds must be within {MIN_SAMPLE_INTERVAL_SECONDS}-{MAX_SAMPLE_INTERVAL_SECONDS}.",
            )
        # 定档会话意图必须排在全部参数校验之后：请求被拒时不得留下副作用。
        self.fullscreen_requested = fullscreen
        # fullscreen=false 只清除全屏记录，不会主动发 F11 把已经全屏的窗口退回去：
        # 本服务只负责“要全屏时保证全屏”，退出全屏归宿主/人工。
        if not fullscreen:
            self.fullscreen = None
            self.fullscreen_restore_attempts = 0

        saved_target = self.recovery_store.recovery_target(
            provider=self.provider.id,
            viewing_profile=self._viewing_profile(context),
        )
        self.debug("monitor_start_requested", state=self.state.value, start_mode=start_mode,
                   saved_target=saved_target)
        provider = self.provider
        selection: dict[str, Any] | None = None
        selection_evidence: dict[str, Any] = {}
        if provider.identify_selection is not None:
            # 先认用户当前选择，再决定要不要用恢复目标：旧目标不得静默覆盖刚选的剧
            # （实测：同一 provider/profile 下 pending 记录会无条件 goto 旧 detail_url，
            # 于是「选 A 调 /start」会直接跳到 B 并开始监控）。
            page = self._recovery_page(context) if saved_target is not None \
                else self._selected_detail_page()
            early = provider.read_state(page)
            if early is not None and provider.is_signed_out(early):
                # 身份门排在原来位置之前，这里要先保住 signed_out 语义：
                # 登录页没有可识别的内容，报 identity_unknown 会误导宿主去选集。
                self.state = WorkerState.BROWSER_OPEN
                raise CommandError(
                    "signed_out",
                    f"The browser profile is not signed in to {provider.label}.",
                    {"provider": provider.id},
                )
            selection, selection_evidence = self._identify_selection(page)
            if selection is not None and saved_target is not None:
                self.debug("recovery_target_ignored", selection=selection,
                           saved_target=saved_target.get("detail_url"))
                saved_target = None
        if saved_target is not None:
            page = self._recovery_page(context)
            page.goto(saved_target["detail_url"], wait_until="domcontentloaded", timeout=60_000)
            self._wait_page_ready(page, self.provider)
            self.recovery_store.mark_recovery_started(
                provider=self.provider.id, viewing_profile=self._viewing_profile(context)
            )
            if provider.identify_selection is not None:
                selection, selection_evidence = self._identify_selection(page)
        elif provider.identify_selection is None:
            page = self._selected_detail_page()
        if provider.identify_selection is not None and selection is None:
            # 识别不出（例：aws 从搜索结果页起播后退回 /search；netflix 停在 /browse）
            # 就不许启动。auto_play=false 的站点保留原来的 manual_selection_required
            # 语义（那是「还没选片/点播放」的信号，宿主已按它分支）。
            # 覆盖层关不掉时错误码指它（真正拦住识别的是那层覆盖层），两份现场一起带出去。
            self.state = WorkerState.BROWSER_OPEN
            hints = ("Open the show's season page, pick an episode, play it briefly, then retry."
                     if provider.auto_play
                     else "Select a title and press play in the browser, then retry.")
            close_error = selection_evidence.get("player_close_error") or {}
            if close_error:
                code = "player_not_closed"
                message = str(close_error.get("message")
                              or "The player overlay did not close and no selection was identified.")
            else:
                code = "selection_identity_unknown" if provider.auto_play \
                    else provider.no_trigger_error
                message = f"Could not identify what is selected. {hints}"
            raise CommandError(
                code,
                message,
                {"evidence": selection_evidence, "pages": self._page_list(),
                 "auto_play": provider.auto_play,
                 "episode_prepared": self._handles_episode_flow()
                 and self._episode_state().prepared,
                 **(close_error.get("details") or {})},
            )
        placement = position_unique_chrome_window(page.title(), self.display_target or "primary")
        if not placement.get("ok"):
            raise CommandError(
                "display_target_failed",
                f"Could not verify the browser window on the {self.display_target} display.",
                placement,
            )
        self.window_placement = placement
        if fullscreen:
            # 窗口刚被挪动就紧跟 F11：position_window_on_monitor 会 SetWindowPos 到工作区，
            # 而原先 F11 排在起播确认与 seek 之后，中间几十秒都是非全屏状态。
            self._ensure_fullscreen(page)
        self.page = page
        self._attach_network_observers(page)
        # 起播/恢复前就开启抑制：resume 模式的播放转换也会唤出控件条 ~2.2s，
        # 而那时录制已经在进行（宿主的起录先于 monitor/start）。
        self._set_overlay_hidden(page, True)
        selected_detail_url = safe_url(page.url)
        self.state = WorkerState.STARTING
        self._publish_browser_state()
        generation = getattr(self, "_executing_start_generation", None)
        if generation is None:
            self.cancel_requested.clear()
        elif not self._consume_stop_cancellation(generation):
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError("start_cancelled", "Playback start was cancelled by stop_monitor.")
        initial = provider.read_state(page)
        if initial is None:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError("page_navigating", "The selected page is still navigating. Try again shortly.")
        if provider.is_signed_out(initial):
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError(
                "signed_out",
                f"The browser profile is not signed in to {provider.label}.",
                {"provider": provider.id},
            )

        if selection is not None and self.season_url is not None:
            identity_of = provider.page_identity
            current_id = identity_of(selection.get("detail_url")) if identity_of else None
            season_id = identity_of(self.season_url) if identity_of else None
            if current_id is not None and season_id is not None and current_id != season_id:
                # 上一轮片尾切集的季页属于别的剧：补做会再次把页面导到旧剧。
                self.debug("episode_flow_discarded", season_url=self.season_url,
                           selection=selection)
                self._episode_state().reset()
        # Only collect after the identity gate and before this start launches the feature.
        self._aws_media_identity = (AwsMediaIdentity(time.monotonic())
                                    if provider.id == PROVIDER_AWS else None)
        try:
            advanced = self._take_episode_flow(page)
        except OperationCancelled:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError(
                "start_cancelled", "Playback start was cancelled by stop_monitor.") from None
        except CommandError:
            self.state = WorkerState.BROWSER_OPEN
            raise
        if advanced:
            # 内部切集已导航到下一集入口：页面事实与 detail_url 都必须跟着变
            selected_detail_url = safe_url(page.url)
            initial = provider.read_state(page)
            if initial is None:
                self.state = WorkerState.BROWSER_OPEN
                raise CommandError(
                    "page_navigating", "The next episode page is still loading. Try again shortly.")
            if selection is not None and provider.page_identity is not None:
                # 补做完的切集才是当前目标：沿用切集前的身份会把它重播回上一集。
                # 切集已自带「入口 ID == 落地 ID」校验（pv_episodes._launch_entry），
                # 这里只把身份换成落地页并降为 detail_page（不再重复导航）。
                landed_page_id = provider.page_identity(selected_detail_url)
                if landed_page_id is not None:
                    selection = {
                        **selection,
                        "detail_id": landed_page_id,
                        "detail_url": selected_detail_url,
                        "entry_url": None,
                        "source": "detail_page",
                    }
                    selection_evidence["after_episode_advance"] = True
        else:
            # 季页地址是下一集清单的读取点：记在人工/自动点播放之前
            self.season_url = selected_detail_url

        if selection is not None and provider.launch_selection is not None \
                and selection.get("source") == "hero_inventory":
            # 用户要求：确认身份后从该集入口重新起播，不点 hero（hero 会随最近观看翻转）。
            with self.automation_log_to_stderr():
                action = provider.launch_selection(page, selection)
        else:
            action = self._decide_play_action(page, initial)
        # 本轮起播入口的文案是「播的是哪一集」的权威锚点：片尾时站点常已把下一集
        # 挂出来、hero 随之翻转（实测会因此跳集），只能当回退。
        self.started_episode_label = action.get("label")

        page_only = provider.identify_selection is not None
        try:
            started = self._wait_for_advance(page, page_only=page_only)
            # 「在播的不是正片」门：仅装配了时长帽的站点启用。Disney+ 已撤销
            # （元素 duration 是 MSE 分段、不是整集，见 providers 的注释）；
            # 有限分段时长不再被当成预告拒掉。
            promo_limit = provider.promo_max_duration_seconds
            if promo_limit is not None:
                started_feature = provider.feature_state(started)
                started_duration = provider.duration_of(started_feature) \
                    if started_feature is not None else None
                if started_duration is not None and started_duration < promo_limit:
                    raise CommandError(
                        "content_not_feature",
                        "The playing video is short-form promo content, "
                        "not the feature title.",
                        {"feature": started_feature,
                         "duration_seconds": started_duration,
                         "promo_max_duration_seconds": promo_limit,
                         "pages": self._page_list()},
                    )
            if start_mode == "from_start":
                # 抑制必须先于 seek：拖动/点按钮本身会唤出控件，而 hold 模式下录制
                # 就发生在暂停帧上——晚一步注入就会把控件条录进片头。
                self._set_overlay_hidden(page, True)
                # 暂停在 seek 之前：播放态拖动位置会接着走，落点读数只能靠容差吸收漂移
                seek_result, pause_state = self._seek_to_start(page, started)
                # 落点时间窗从机制返回（= 松开进度条 / 点完按钮）那一刻算起
                settle = self._settle_after_seek(page, seek_result,
                                                 seeked_at=time.monotonic(),
                                                 pause_state=pause_state,
                                                 hold_paused=hold_paused)
                self.last_position = settle["after_seek_position"]
                self.last_advance_at = time.monotonic()
                self.stall_samples = 0
                # best_position 只抬不降（见 PlaybackRecord）；seek 回开头后必须显式
                # 压下去，否则门控站点会拿旧高位当门槛假报停滞
                self.record.best_position = settle["after_seek_position"]
                if hold_paused:
                    # hold：落 0 后保持暂停等宿主起录（resume_playback 放行），
                    # 暂停态位置不推进，起播复查只会在恢复后通过心跳完成
                    started = settle["after_seek"]
                else:
                    expected_duration = provider.duration_of(provider.feature_state(started) or {})
                    # Disney+ 是 MSE 流，duration 永远为 None；拿不到时长就不拿它当门槛
                    # （否则 matches_duration 恒为假，seek 完成后又报 playback_did_not_advance）
                    minimum_duration = expected_duration * 0.5 if expected_duration else None
                    started = self._wait_for_advance(page, minimum_duration=minimum_duration,
                                                     page_only=page_only)
                action = {**action, "start_mode": start_mode,
                          "seek_to_start": {"mechanism": settle["mechanism"],
                                            "seek_mechanism_failed": settle["seek_mechanism_failed"],
                                            **({"seek_result": settle["seek_result"]}
                                               if "seek_result" in settle else {}),
                                            **({"mechanism_detail": settle["mechanism_detail"]}
                                               if "mechanism_detail" in settle else {}),
                                            "landed_at_start": settle["landed_at_start"],
                                            "after_seek_position": settle["after_seek_position"],
                                            # 落点判据用的是哪个读数：站点 ARIA 滑块 vs 元素时钟。
                                            # Disney+ 的元素时钟与画面脱节，不写出这一项就分不清
                                            # 「真的回到开头」与「拿错钟凑巧放行」。
                                            "position_for_landing": settle.get("position_for_landing"),
                                            "position_source": settle.get("position_source"),
                                            "site_landing": settle.get("site_landing"),
                                            "paused_before_wait": settle["paused_before_wait"],
                                            "controls_hidden": settle["controls_hidden"],
                                            "controls_fade_seconds": settle["controls_fade_seconds"],
                                            "pause_mechanism": settle["pause_mechanism"],
                                            "resumed": settle["resumed"],
                                            "resume_mechanism": settle["resume_mechanism"],
                                            "resume_advance": settle.get("resume_advance"),
                                            "resume_fallback_reason": settle["resume_fallback_reason"],
                                            "resumed_controls_hidden": settle["resumed_controls_hidden"],
                                            "resumed_controls_fade_seconds": settle["resumed_controls_fade_seconds"]}}
            else:
                action = {**action, "start_mode": start_mode}
            action = {**action, "hold_paused": hold_paused}
            if fullscreen:
                fullscreen_result = self._ensure_fullscreen(page)
                if not fullscreen_result.get("already"):
                    # 真按了一次 F11 才重新确认推进；已在全屏时零动作也零等待
                    started = self._wait_for_advance(page, attempts=3, page_only=page_only)
                action = {**action, "fullscreen": fullscreen_result}
            if selection is not None:
                # 进监控前的最后一道门：重新播的必须还是启动前识别的那一集
                selection_check = self._verify_selection(page, started, selection,
                                                         selection_evidence)
                # 与 selection_identified 成对：识别值 vs 落地值可对照（debug 开关控制）
                self.debug("selection_verified", selection=selection_check)
            else:
                selection_check = None
        except OperationCancelled:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError("start_cancelled", "Playback start was cancelled by stop_monitor.") from None
        except CommandError:
            self.state = WorkerState.BROWSER_OPEN
            raise

        feature = provider.feature_state(started)
        if feature is None:
            self.state = WorkerState.BROWSER_OPEN
            raise CommandError("feature_player_missing", "Feature player disappeared after playback started.")
        self.sample_interval_seconds = interval
        self.detail_url = selected_detail_url
        self.target_url = started.get("url")
        # 起播基线必须和监控后的观测同源：Disney+ 的元素位置/时长是 MSE 分段级，
        # 站点进度条才是内容值。上一集的基线（尤其接近片尾的 last_position/duration）
        # 如果带进新一集，首拍就会被判「换内容 + 已到尾」再次 ended。
        site = self._content_progress(page, reveal=True)
        site_seconds = site.get("seconds") if site and site.get("mounted") else None
        site_maximum = site.get("max_seconds") if site and site.get("mounted") else None
        if site_seconds is not None and isinstance(site_seconds, (int, float)) \
                and not isinstance(site_seconds, bool):
            content_position: float | None = round(float(site_seconds), 2)
        elif provider.landing_position is not None:
            content_position = None
        else:
            content_position = provider.time_of(started)
        if site_maximum is not None and isinstance(site_maximum, (int, float)) \
                and not isinstance(site_maximum, bool):
            content_duration: float | None = float(site_maximum)
        elif provider.landing_position is not None:
            content_duration = None
        else:
            content_duration = provider.duration_of(feature)
        self.last_position = content_position
        # last_position 的 setter 只抬不降，best 要显式重立，否则上一集的高位会
        # 一直压着门控推进判定。
        self.record.best_position = content_position
        self.started_episode_label = action.get("label")
        self.started_episode_entry_url = self._selection_anchor(selection)
        self.paused_head_samples = 0
        self.paused_notice_minute = 0
        # 起播基线重立：上一段（上一次监控/上一集）的暂停时钟不能带进来，否则
        # 新内容一开头就暂停会被当成「已经暂停了几百秒」直接升级中断。
        self.record.paused_since = None
        self.end_candidate = None
        self.end_candidate_exhausted = False
        self.element_end_samples = 0
        self.last_duration = content_duration
        # 内容身份基线：站点自己切集时它会变（无缝连播），片尾判据靠它（见 monitor_tick）
        self.content_id = provider.content_identity(started) if provider.content_identity else None
        # 起播基线坐标（aws 用 selection 零页面开销，其余零动作读页面；失败 None 不阻断启动）
        self.record.vod = self._baseline_vod(page, selection)
        self.last_advance_at = time.monotonic()
        self.stall_samples = 0
        self.last_observed_status = "paused" if hold_paused else "playing"
        if self._handles_episode_flow():
            self._episode_state().note_started()
        self.recovery_history = [{"at": utc_now(), "result": "started", **action}]
        self._clear_network_failures()
        self.last_healthy_aws_message = None
        # 监控期间抑制控件浮层（netflix / disneyplus / aws 提供能力；from_start 的
        # settle 里已提前开过，这里幂等再保证一次，覆盖 resume 模式）。
        overlay = self._set_overlay_hidden(page, True)
        if self._aws_media_identity is not None:
            if self.page is page:
                self._aws_media_identity.seal_start()
            else:
                # A page handoff cannot inherit the stream of the verified page.
                self._aws_media_identity = None
        self.monitoring = True
        # 标题栏这会儿多半已随控件卸下。进监控后的第一轮空闲就重放样式，
        # 不要等满 overlay_refresh_seconds。
        self._next_overlay_refresh_at = None
        if saved_target is not None:
            self.recovery_store.mark_recovery_succeeded(
                provider=provider.id, viewing_profile=self._viewing_profile(context)
            )
        self.state = WorkerState.MONITORING
        self.next_sample_at = time.monotonic() + interval
        self.debug("monitor_started", detail_url=self.detail_url, target_url=self.target_url,
                   start_mode=start_mode, sample_interval_seconds=interval,
                   selection=selection_check, snapshot=started)
        if overlay is not None:
            # rules 是「哪条规则命中了几个元素」：选择器随站点改版失效时这里能直接看出
            # 是哪一条没命中（Netflix 那条只回报 style 元素已建，不回报命中）。
            self.debug("overlay_suppressed", provider=provider.id,
                       ok=bool(overlay.get("ok")), reason=overlay.get("reason"),
                       rules=overlay.get("rules"))
        metadata = {
            "provider": provider.id,
            "detail_url": self.target_url,
            "title": started.get("title"),
            "feature_player": feature,
            "vod": self.record.vod.to_payload() if self.record.vod is not None else None,
            "viewing_profile": self._viewing_profile(context),
            "widevine": widevine_report(page),
            "play_action": action,
            "selection": selection_check,
            # 控件浮层抑制的实际结果（仅装配了该能力的站点；其他站为 null）。
            # `rules` 是「哪条规则命中了几个元素」——选择器失效时这里直接能看出是哪条没中。
            "overlay": None if overlay is None else {
                "ok": bool(overlay.get("ok")),
                "active": bool(overlay.get("active")),
                "reason": overlay.get("reason"),
                "rules": overlay.get("rules"),
            },
            "start_mode": start_mode,
        }
        self.event("monitor_started", metadata=metadata)
        return {**self._browser_data(), "metadata": metadata}

    def _seek_to_start(self, page: Page, snapshot: dict[str, Any] | None = None,
                       ) -> tuple[dict[str, Any], dict[str, Any]]:
        """先暂停、再让 provider 把正片挪回开头；返回（机制结果，预暂停状态）。

        顺序依据（实测）：播放态拖动时位置按 1.00x 继续走（``pv_seek.drag_to_start``
        按住期间只采样不提交，位置只在松手时改变），所以旧序列只能在 seek 之后暂停、
        固定等 5 秒再读落点，还得用 ``SEEK_LANDING_TOLERANCE_SECONDS + elapsed``
        容差吸收那段漂移（Prime 实测过 2.62 秒的假失败）。先暂停则位置冻结，落点即时可读。

        Netflix 的静默暂停失败时停止；其他站点由收敛序列复查暂停状态。
        """
        if snapshot is None:
            snapshot = self.provider.read_state(page)
        pause_state = self._set_seek_playback_state(page, False)
        if self.provider.id == "netflix" and not pause_state.get("ok"):
            raise CommandError("seek_pause_failed", "Could not pause playback before seeking.",
                               {"pause_state": pause_state})
        with self.automation_log_to_stderr():
            result = self.provider.seek_to_start(page, snapshot)
        return result, pause_state

    def _settle_after_seek(self, page: Page, seek_result: dict[str, Any], *,
                           seeked_at: float | None = None,
                           pause_state: dict[str, Any] | None = None,
                           hold_paused: bool = False) -> dict[str, Any]:
        """回到开头后的收敛序列：读落点 → 等进度栏消退 → 恢复播放 → 再等一次消退。

        暂停由调用方（``_seek_to_start``）在 **seek 之前**做，这里的 ``pause_state`` 就是那一次
        的记录；不传时才现钉一次暂停（直接调用本方法的路径）。

        顺序不可换：暂停态位置冻结，落点读数才等于真实落点；而指针不动时站点才会自动
        收起进度栏（任何真实位移都会把隐藏计时重置）。

        暂停与恢复都先试站点自己的媒体接口（零输入事件）：走原生按键的话，这里的
        「等消退」必然被下一次唤出抹掉（实测过）。

        ``seeked_at`` 是**机制返回（松开进度条）**的时刻，落点的时间窗从它算起。旧实现
        在 settle **之后**才取时刻，于是 ``elapsed_since_seek`` 恒为 0.01 秒、门槛
        恒为 2 秒——注释声称的「把已经播了多久算进去」根本没生效（Prime 实测落点 2.62 秒
        因此被误判成「没回到开头」）。
        """
        seeked_at = time.monotonic() if seeked_at is None else seeked_at
        if pause_state is None:
            pause_state = self._set_seek_playback_state(page, False)
        paused_before_wait = pause_state["ok"]
        page.wait_for_timeout(SEEK_SETTLE_MS)
        after_seek = self.provider.read_state(page)
        after_seek_position = self.provider.time_of(after_seek)
        paused = paused_of_state(self.provider, after_seek)
        pause_attempts = 0
        # 暂停态是落点判据的前提：站点在 settle 期间把播放恢复时，位置会一直走，
        # 拿这种读数下结论会把「已回到开头」判成失败，也会把真没回到开头读成 0 秒。
        while paused is False and pause_attempts < SEEK_PAUSE_CONFIRM_ATTEMPTS:
            pause_attempts += 1
            self.log(f"feature player was playing {SEEK_SETTLE_MS / 1000:.1f}s after the seek; "
                     f"re-pausing (attempt {pause_attempts}/{SEEK_PAUSE_CONFIRM_ATTEMPTS})")
            pause_state = self._set_seek_playback_state(page, False)
            page.wait_for_timeout(SEEK_PAUSE_CONFIRM_POLL_MS)
            after_seek = self.provider.read_state(page)
            after_seek_position = self.provider.time_of(after_seek)
            paused = paused_of_state(self.provider, after_seek)
        elapsed_since_seek = time.monotonic() - seeked_at
        # 落点读数：声明了 ``landing_position`` 的站点用站点自己的内容位置（Disney+ 的
        # 元素 currentTime 是每个 MSE 源自己的时钟：站点 0:01 时读数 ≈24 秒，
        # 12:36 时也是 ≈24 秒），**不**回退元素时钟；读不到就不算成功（不把未知当成功）。
        site_landing: dict[str, Any] | None = None
        if self.provider.landing_position is not None:
            site_landing = self.provider.landing_position(page)
            site_seconds = (site_landing or {}).get("seconds")
            position_for_landing = site_seconds if isinstance(site_seconds, (int, float)) \
                and not isinstance(site_seconds, bool) else None
            position_source = "site_progress_bar" if position_for_landing is not None \
                else "site_progress_bar_unreadable"
        else:
            position_for_landing = after_seek_position
            position_source = "element_clock"
        landed_at_start = not self.provider.snapshot_unreadable(after_seek) \
            and paused is True \
            and position_for_landing is not None \
            and position_for_landing <= SEEK_LANDING_TOLERANCE_SECONDS + elapsed_since_seek
        evidence = {"seek_result": seek_result, "after_seek": after_seek,
                    "after_seek_position": after_seek_position,
                    "position_for_landing": position_for_landing,
                    "position_source": position_source,
                    "site_landing": site_landing,
                    "paused": paused,
                    "pause_attempts": pause_attempts, "pause_state": pause_state,
                    "landed_at_start": landed_at_start,
                    "elapsed_since_seek": round(elapsed_since_seek, 2)}
        # 机制失败（拖不到轨道 / 按钮不在）只说明「这次动作没做成」，不说明「没回到开头」。
        # 实测 2026-11-14 两次 422：`?autoplay=1` 重播后暂停态位置 4.88 / 5.02 秒，
        # 控件条整条没渲染 → `find_scrubber` 报 scrubber_not_found → 旧判据把「已经
        # 在开头」升级成 `start_from_beginning_failed`。落点达标就放行；`seek_result`
        # 原样留在证据里（不改写 `ok`），否则以后分不清「真拖成了」与「容差放行」。
        mechanism_failed = not seek_result.get("ok")
        already_at_start = mechanism_failed and landed_at_start is True
        if mechanism_failed and landed_at_start is not True:
            raise CommandError(
                "start_from_beginning_failed",
                "The feature player did not reach the beginning after starting playback.",
                evidence,
            )
        if not landed_at_start and paused is not True:
            # 只有暂停没成立才走这条：此时位置在继续走，读数不能当落点。
            # 与「真的没回到开头」分开报，否则现场只是一次读取时序问题却看起来像确定失败。
            raise CommandError(
                "seek_pause_failed",
                "The feature player did not stay paused after seeking, "
                "so the landing position could not be verified.",
                evidence,
            )
        if not landed_at_start:
            raise CommandError(
                "start_from_beginning_failed",
                "The feature player did not reach the beginning after starting playback.",
                evidence,
            )
        # 控件浮层视觉抑制（netflix / disneyplus）：从现在起监控期间浮层不可见，录制画面
        # 不会出现条子；撤除时机在监控结束（stop/_escalate/片尾收口），探针与原生输入不受影响。
        self._set_overlay_hidden(page, True)
        # 等进度栏自然消退：纯 DOM 轮询（零鼠标输入）。超时只警告——控件没消退
        # 不该把「已回到开头」变成失败，本轮已经用暂停态的落点读过判据了。
        # 耗时写进元数据：它既是「消退了多久」的证据，也是校准预算的唯一依据。
        fade_started_at = time.monotonic()
        controls_hidden = self.provider.wait_controls_hidden(page)
        controls_fade_seconds = round(time.monotonic() - fade_started_at, 2)
        if not controls_hidden:
            self.log(f"playback controls did not fade within "
                     f"{CONTROLS_FADE_TIMEOUT_SECONDS}s; resuming playback anyway")
        resume_advance: dict[str, Any] | None = None
        if hold_paused:
            resume_state = {"ok": False, "mechanism": "hold_paused"}
            resumed_controls_hidden = None
            resumed_controls_fade_seconds = None
        else:
            resume_state = self._set_seek_playback_state(page, True)
            # 双向校验：`paused=false`（方向一）之外，还要看到位置真的往前走（方向二）。
            # 旧实现只认方向一，且只有 netflix 会把恢复失败升级成错误——Disney+ 的
            # `resumed:false` 被写进元数据后监控就带着暂停的正片跑下去（pbx 实测元素
            # `play()` 会被控制器压回）。读不到位置（`ok=None`）不算失败，保留未知。
            resume_advance = self._confirm_advancing(page) if resume_state.get("ok") else None
            resumed_ok = bool(resume_state.get("ok")) and (resume_advance or {}).get("ok") is not False
            if not resumed_ok and self.provider.id in ("netflix", "disneyplus"):
                raise CommandError("seek_resume_failed", "Could not resume playback after seeking.",
                                   {"resume_state": resume_state,
                                    "resume_advance": resume_advance,
                                    "after_seek_position": after_seek_position})
            # 恢复本身就是最后一次状态变更：Netflix 实测「暂停→播放」的转换必然唤出进度条
            # （~2.2s 后自消，与输入方式无关，tools/probe_netflix_silent_resume.py 矩阵 m1-m12），
            # 所以恢复之后必须再等一次消退；其他站不唤出时这次等待瞬时返回（首拍即不可见）。
            resumed_fade_started_at = time.monotonic()
            resumed_controls_hidden = self.provider.wait_controls_hidden(page)
            resumed_controls_fade_seconds = round(time.monotonic() - resumed_fade_started_at, 2)
            if not resumed_controls_hidden:
                self.log("playback controls did not fade after resuming within "
                         f"{CONTROLS_FADE_TIMEOUT_SECONDS}s; continuing anyway")
        return {"after_seek": after_seek, "after_seek_position": after_seek_position,
                # 落点读数：站点自己的内容位置（声明了 landing_position 的站点）或元素时钟。
                "position_for_landing": position_for_landing,
                "position_source": position_source,
                "site_landing": site_landing,
                # 机制名：没拖成但落点达标时由调用方按 already_at_start 记账
                "mechanism": "already_at_start" if already_at_start
                else seek_result.get("mechanism"),
                # 机制细节：首选路径（player_api）为何降级、降级到哪一步，
                # 不留在证据里以后就分不清「播放器接口没法用」与「调度没走到那条路」。
                **{"mechanism_detail": {key: seek_result[key] for key in
                                       ("player_seek", "fallback_reason", "player_seek_skipped")
                                       if key in seek_result}},
                "seek_mechanism_failed": mechanism_failed,
                "landed_at_start": landed_at_start,
                # 只在降级时带原值：正常路径不把候选列表灌进事件元数据
                **({"seek_result": seek_result} if already_at_start else {}),
                "paused_before_wait": paused_before_wait,
                "pause_attempts": pause_attempts, "paused": paused,
                "elapsed_since_seek": round(elapsed_since_seek, 2),
                "pause_mechanism": pause_state["mechanism"],
                "controls_hidden": controls_hidden,
                "controls_fade_seconds": controls_fade_seconds,
                "resumed": resume_state["ok"],
                "resume_advance": resume_advance,
                "resume_mechanism": resume_state["mechanism"],
                "resume_fallback_reason": resume_state.get("quiet_reason"),
                "resumed_controls_hidden": resumed_controls_hidden,
                "resumed_controls_fade_seconds": resumed_controls_fade_seconds,
                "hold_paused": hold_paused}

    def _confirm_advancing(self, page: Page, *,
                           seconds: float = RESUME_ADVANCE_SECONDS) -> dict[str, Any]:
        """恢复播放的第二向校验：位置必须真的往前走（零输入、纯轮询）。

        `paused=false` 只是元素自己的说法：站点控制器可以把播放压回（Disney+ pbx 实测
        元素 `play()` applied=true 而媒体不动），也可能元素在播而画面冻住。所以恢复之后
        再采一段位置，只有「读到位置 **且** 比基线多走 `progress_min_seconds`（单调站点
        走任意增量）」才算恢复成立。

        判据与 `_wait_for_advance` 同源，区别只在于：这里**不补按键**（seek 之后任何原生
        输入都可能被控制器拿来重同步）且预算短（6 秒）。读不到位置不算“失败”也不算“成功”：
        `ok=None` + `reason=position_unreadable`，由调用方保留未知语义。
        """
        provider = self.provider
        started_at = time.monotonic()
        # 采样次数上限与墙钟预算同时生效：离线骨架的 wait_for_timeout 是空操作，
        # 只按墙钟判会空转满预算（全套测试从 47s 涨到 156s）。
        attempts = max(2, int(seconds / (RESUME_ADVANCE_POLL_MS / 1000.0)) + 1)
        first: float | None = None
        last: float | None = None
        paused: bool | None = None
        samples: list[dict[str, Any]] = []
        for attempt in range(1, attempts + 1):
            state = provider.read_state(page)
            position = provider.time_of(state) if state is not None else None
            paused = paused_of_state(provider, state) if state is not None else None
            samples.append({"t": position, "paused": paused})
            if position is not None:
                last = position
                if first is None:
                    first = position
                need = first + (0.05 if provider.monotonic_position
                                else provider.progress_min_seconds)
                if position >= need and paused is False:
                    return {"ok": True, "first": first, "last": position,
                            "samples": samples, "reason": None,
                            "elapsed_seconds": round(time.monotonic() - started_at, 2)}
            if attempt >= attempts or time.monotonic() - started_at >= seconds:
                break
            page.wait_for_timeout(RESUME_ADVANCE_POLL_MS)
        if first is None:
            reason = "position_unreadable"
        else:
            reason = "still_paused" if paused is True else "not_advancing"
        return {"ok": None if first is None else False, "first": first, "last": last,
                "samples": samples, "reason": reason,
                "elapsed_seconds": round(time.monotonic() - started_at, 2)}

    def _set_seek_playback_state(self, page: Page, want_playing: bool) -> dict[str, Any]:
        if self.provider.id == "netflix":
            return self.provider.set_playing_quiet(page, want_playing)
        return self._set_playback_state(page, want_playing)

    def _set_playback_state(self, page: Page, want_playing: bool) -> dict[str, Any]:
        """切换播放/暂停：先试站点自己的媒体接口（零输入事件），失败才退回原生按键。

        退回必须保留：``play()`` 可能被 autoplay 策略 reject，站点控制器也可能不跟随元素
        状态（都未取证）。但原生按键一定会唤出进度条，所以退回时必须把静默失败的原因
        带进证据，调用方才能分清“静默成功”与“静默不可用”。
        """
        quiet = self.provider.set_playing_quiet(page, want_playing)
        if quiet.get("ok"):
            return quiet
        with self.automation_log_to_stderr():
            if want_playing:
                ok = self.provider.ensure_playing(page)
            else:
                ok = self.provider.ensure_paused(page)
        return {"ok": ok, "mechanism": "native_key", "quiet_reason": quiet.get("reason"),
                "quiet": quiet}

    def _set_overlay_hidden(self, page: Page | None, hidden: bool, *,
                            log_failure: bool = True) -> dict[str, Any] | None:
        """控件浮层视觉抑制（仅 provider 提供该能力时生效，其他站零动作）。

        失败只打日志：抑制是视觉增强不是判据，探针与原生输入在注入期间均不受影响
        （实机验证见 ``providers._netflix_set_overlay_hidden`` /
        ``providers._disneyplus_set_overlay_hidden`` 的常量注释）。
        ``ok=False`` 不代表画面坏了：它表示「这次抑制没证明生效」（典型原因：站点改版
        导致选择器不命中），此时录制会退回“有条子”。
        ``log_failure=False`` 留给监控期补写：标题栏此刻不在 DOM 上是常态，
        每半秒打一行失败会把日志刷满；真正的异常（evaluate 抛错）仍然记。
        """
        set_hidden = getattr(self.provider, "set_overlay_hidden", None)
        if set_hidden is None or page is None or page.is_closed():
            return None
        try:
            result = set_hidden(page, hidden)
        except Exception as exc:  # noqa: BLE001 - 中断/收口路径上不得因视觉增强再抛错
            self.log(f"overlay suppression toggle raised: {exc.__class__.__name__}")
            return {"ok": False, "hidden": hidden, "reason": exc.__class__.__name__}
        if not result.get("ok") and log_failure:
            self.log(f"overlay suppression toggle failed: {result.get('reason')}")
        return result

    def _seconds_until_overlay_refresh(self, now: float) -> float | None:
        """距离下一次浮层补写的秒数。不该补写时返回 None（不缩短主循环等待）。"""
        provider = getattr(self, "provider", None)
        seconds = getattr(provider, "overlay_refresh_seconds", None)
        if (not self.monitoring or not seconds or self.page is None
                or getattr(provider, "set_overlay_hidden", None) is None):
            return None
        due = getattr(self, "_next_overlay_refresh_at", None)
        if due is None:
            return 0.0
        return max(0.0, due - now)

    def _refresh_overlay_if_due(self, now: float) -> None:
        """监控期间把同一段浮层 CSS 再写进当前的 shadow root。

        Disney+ 的 ``title-bug`` 随控件从 DOM 卸下。隐藏样式写在它的父 shadow 上，
        父节点还在，但选择器要等 ``title-bug`` 重新挂上才匹配得到。进度条的
        ``.controls-footer`` 一直留在 DOM 里。采样间隔 5 秒，长于控件大约 3 秒的
        可见窗口，只在 tick 里补写会整段错过标题栏。这里按
        ``overlay_refresh_seconds`` 重放。
        """
        if self._seconds_until_overlay_refresh(now) != 0.0:
            return
        self._next_overlay_refresh_at = now + float(self.provider.overlay_refresh_seconds)
        self._set_overlay_hidden(self.page, True, log_failure=False)

    def _ensure_fullscreen(self, page: Page) -> dict[str, Any]:
        """确保浏览器级全屏并把结果记进会话状态；失败转 fullscreen_failed 交调用方。"""
        result = ensure_browser_fullscreen(page)
        if not result["entered"]:
            raise CommandError("fullscreen_failed", "Could not enter browser F11 fullscreen.", result)
        self.fullscreen_restore_attempts = 0
        player_result = self._player_fullscreen(page, self.provider, True)
        if player_result is not None:
            result = {**result, "player_fullscreen": player_result}
        self.fullscreen = result
        return result

    def _wait_player_shell(self, page: Page, provider: Provider) -> bool:
        """等播放器壳渲染完成（只读，不需要用户手势），最多 ``PLAYER_SHELL_WAIT_MS``。

        放在 F11 之前：把「等页面出现播放器」的时间移到按键之前，调元素接口时
        窗口才在前台（实测拒绝的根因是窗口不在前台，不是 activation 过期）。
        非目标页或没有该能力的 provider 直接返回。
        """
        probe = getattr(provider, "player_shell_ready", None)
        if probe is None or page is None or page.is_closed():
            return False
        try:
            if not provider.is_target_url(page.url):
                return False
        except PlaywrightError:
            return False
        deadline = time.monotonic() + PLAYER_SHELL_WAIT_MS / 1000.0
        polls = 0
        while time.monotonic() < deadline:
            polls += 1
            if probe(page):
                self.debug("player_shell_ready", found=True, polls=polls, url=safe_url(page.url))
                return True
            page.wait_for_timeout(PLAYER_SHELL_POLL_MS)
        self.debug("player_shell_ready", found=False, polls=polls, url=safe_url(page.url))
        return False

    def _player_fullscreen(self, page: Page | None, provider: Provider, want: bool,
                           wait_ms: int = 0) -> dict[str, Any] | None:
        """F11 之上的**播放器层**全屏（仅提供该能力的 provider，其他站零动作）。

        为什么要有这一层：F11 只隐藏浏览器 UI，``document.fullscreenElement`` 仍是 null；
        netflix 还要进一层播放器 DOM 全屏。只使用元素接口（provider 内部调接口前
        先带回前台），不使用鼠标兜底。

        失败**不抛**：F11 已经把画面铺满，这层是叠加；失败就发
        ``player_fullscreen_failed`` 并把原结果带进元数据，绝不静默降级。
        """
        apply = getattr(provider, "player_fullscreen", None)
        if apply is None or page is None or page.is_closed():
            return None
        try:
            result = apply(page, want, wait_ms=wait_ms)
        except Exception as exc:  # noqa: BLE001 - 叠加动作不得把会话打断
            result = {"ok": False, "wanted": want, "reason": exc.__class__.__name__}
        if result.get("ok") or result.get("skipped"):
            self.debug("player_fullscreen", provider=provider.id, wanted=want,
                       result=result)
        else:
            self.event("player_fullscreen_failed", wanted=want, result=result)
        return result

    def _maintain_fullscreen(self, page: Page) -> None:
        """监控期间维持全屏：掉了就有限次补按 F11，**不升级成播放中断**。

        全屏是观感/录制质量，不是播放故障；``_escalate`` 会真关掉监控并把生命周期交给
        恢复流程，代价远大于补一下按键。补按次数耗尽后不再按键（否则人工退出全屏会被
        无休止地抢回来），只发一次 fullscreen_unrecoverable 把事实交给调用方。
        """
        state = browser_fullscreen_state(page)
        if state.get("fullscreen"):
            self.fullscreen_restore_attempts = 0
            return
        if not state.get("known"):
            return
        if self.fullscreen_restore_attempts >= FULLSCREEN_RESTORE_MAX_ATTEMPTS:
            return
        self.fullscreen_restore_attempts += 1
        try:
            result = ensure_browser_fullscreen(page)
        except (PlaywrightError, OSError, RuntimeError) as exc:
            result = {"entered": False, "reason": exc.__class__.__name__}
        self.fullscreen = result
        self.event("fullscreen_restore", ok=bool(result.get("entered")),
                   attempt=self.fullscreen_restore_attempts, geometry=state, result=result)
        if (not result.get("entered")
                and self.fullscreen_restore_attempts >= FULLSCREEN_RESTORE_MAX_ATTEMPTS):
            self.event("fullscreen_unrecoverable",
                       attempts=self.fullscreen_restore_attempts, last=result)

    def _attach_network_observers(self, page: Page) -> None:
        """记录 HTTP 失败，并为 AWS 采集成功的正片分片响应。"""
        if self._network_observer_page is page:
            return
        self._aws_media_identity = None
        self._network_observer_page = page
        page.on("response", lambda response: self._observe_response(response, page=page))
        page.on("requestfailed", self._observe_request_failed)
        page.on("request", self._observe_request)

    def _observe_request(self, request: Any) -> None:
        """记录发起过的请求摘要（方法/主机/路径）供片尾取证。

        片尾那几秒“站点有没有去要下一集”是区分「连播被拦」与「连播没启动」的唯一
        网络侧证据，而成功请求本来是不落盘的（``_observe_response`` 只收 200/206
        的媒体响应）。这里只求存下摘要：路径超长段已抹成 ``*``，不带 query。
        """
        if not self.monitoring:
            return
        ring = getattr(self, "recent_requests", None)
        if ring is None:
            return
        try:
            method, url, resource_type = request.method, request.url, request.resource_type
        except PlaywrightError:  # 目标已关闭时读属性会抛，取证不得影响采样
            return
        ring.record(at=time.monotonic(), method=method, url=url,
                    resource_type=resource_type)

    def _append_network_failure(self, *, source: str, url: str, resource_type: str,
                                status: int | None = None, failure: str | None = None) -> None:
        """追加一条脱敏网络失败记录（去 query），按媒体类型标记 media_related，
        并截断到 MAX_NETWORK_FAILURES 条。"""
        media_like = resource_type == "media" or url.lower().split("?", 1)[0].endswith(
            (".m3u8", ".mpd", ".m4s", ".ts", ".ism")
        )
        item = {
            "at": recovery_utc_now(), "source": source, "url": safe_url(url),
            "resource_type": resource_type, "status": status, "failure": failure,
            "media_related": media_like,
        }
        if self._network_failure_blocks_playback(item):
            self._blocking_media_network_failure = True
        self.network_failures = [*self.network_failures, item][-MAX_NETWORK_FAILURES:]
        self.debug("network_failure", failure=item)

    def _observe_response(self, response: Any, *, page: Page | None = None) -> None:
        """保持原失败判据；成功响应只进当前 AWS 起播/监控轮次的私有观察器。"""
        if response.status in (200, 206):
            tracker = getattr(self, "_aws_media_identity", None)
            if (tracker is not None and page is not None and page is self.page
                    and (self.monitoring or self.state is WorkerState.STARTING)):
                request = response.request
                if request.method == "GET":
                    started_ms = request.timing.get("startTime", 0)
                    if started_ms > 0:
                        now = time.monotonic()
                        # Playwright startTime is wall-clock epoch ms. Compare in the
                        # monitor's clock domain; a late response from an earlier start
                        # must not seed this round's identity.
                        age = time.time() - started_ms / 1_000.0
                        if age >= -1.0:
                            tracker.record_response(response.url, response.status,
                                                    requested_at=now - max(age, 0.0), now=now)
            return
        if not self.monitoring or response.status < 400:
            return
        request = response.request
        self._append_network_failure(
            source="http_response", url=response.url, resource_type=request.resource_type,
            status=response.status,
        )

    def _observe_request_failed(self, request: Any) -> None:
        """requestfailed 监听器：仅在监控中记录请求失败及其原因字符串。"""
        if not self.monitoring:
            return
        self._append_network_failure(
            source="request_failed", url=request.url, resource_type=request.resource_type,
            failure=str(request.failure or "unknown"),
        )

    def _monitor_record(self, snapshot: dict[str, Any] | None, status: str) -> None:
        """把当前观测（位置/暂停/ready/网络/媒体错误/停滞计数/网络失败）
        脱敏后写入 RecoveryStore 的 active_monitor，供崩溃后审计。"""
        feature = self.provider.feature_state(snapshot)
        self.recovery_store.record_monitor({
            "session_id": self.session_id, "provider": self.provider.id,
            "viewing_profile": self._viewing_profile(),
            "detail_url": self.detail_url, "playback_url": safe_url(self.page.url) if self.page else None,
            "started_at": self.recovery_history[0]["at"] if self.recovery_history else None,
            "last_observation": {
                "at": recovery_utc_now(), "status": status,
                "current_time": self._reportable_position(snapshot),
                "paused": feature.get("paused") if feature else None,
                "ready_state": feature.get("ready") if feature else None,
                "network_state": feature.get("network") if feature else None,
                "media_error": self.provider.player_error(snapshot),
                "player_message": self.provider.content_error(snapshot),
                "stall_samples": self.stall_samples,
                "network_failures": self.network_failures,
            },
        })

    @staticmethod
    def _network_failure_blocks_playback(item: dict[str, Any]) -> bool:
        """媒体请求失败是否应升级为 ``network_http_error``。

        ``net::ERR_ABORTED`` / ``ERR_CANCELED`` 是客户端取消（ABR 换档、丢掉备用
        playlist）。Disney+ 正片仍在推进时，一条被取消的 ``.m3u8`` 不能停录。
        记录仍留在 ``network_failures`` 里。HTTP ≥400 与真正的连接失败照旧立即打断。
        """
        if not item.get("media_related"):
            return False
        if item.get("source") != "request_failed":
            return True
        text = str(item.get("failure") or "").lower()
        return "err_aborted" not in text and "err_canceled" not in text and "err_cancelled" not in text

    def _clear_network_failures(self) -> None:
        """丢掉本轮网络失败，并清掉阻断标记。"""
        self.network_failures = []
        self._blocking_media_network_failure = False

    def _has_media_network_failure(self) -> bool:
        """是否存在应打断播放的媒体网络失败。客户端取消只作证据，不升级。

        标记在写入时置位，不随环形列表被后续取消请求挤掉。
        """
        return self._blocking_media_network_failure

    @staticmethod
    def recovery_retry_policy() -> dict[str, Any]:
        """宿主模式的重试策略：无限重试，初始延迟 5/10/20 秒封顶；
        随 playback_interrupted 事件的 retry_policy 字段下发给 C++。"""
        return {
            "owner": "host",
            "mode": "infinite",
            "initial_delays_seconds": list(RECOVERY_RETRY_DELAYS_SECONDS),
            "max_delay_seconds": RECOVERY_RETRY_DELAYS_SECONDS[-1],
        }

    def _reportable_position(self, snapshot: dict[str, Any] | None) -> float | None:
        """上报用位置：正片收起/缺失时保留最后一条健康位置，不用隐藏元素时钟冒充。

        实测（2026-12-16，South of Hell S1E2）：片尾播放器收成 0x0 后元素时钟变成
        8.85 秒，而最后一条健康播放位置是 2463.02/2465；恢复目标必须带 2463.02。
        """
        feature = self.provider.feature_state(snapshot)
        current = self.provider.time_of(snapshot)
        if feature is None or feature.get("size") == "0x0" or current is None:
            last = self.last_position
            if last is not None:
                return last
        return current

    def _escalate(self, classification: str, snapshot: dict[str, Any] | None) -> None:
        """升级为播放中断：停止监控、进入 interrupted_waiting，生成 incident
        （含证据与按 owner 区分的重试策略）持久化后发 playback_interrupted。

        agent_managed 时策略为 bounded 3 次（Agent 自主重试），否则宿主无限重试；
        resume_target 携带 detail_url/playback_url/position_seconds 供恢复使用。
        """
        self.monitoring = False
        self.next_sample_at = None
        self._aws_media_identity = None
        self.state = WorkerState.INTERRUPTED_WAITING
        # 监控结束：恢复控件浮层可见（浏览器保持打开，后续人工/恢复阶段需要它）
        self._set_overlay_hidden(self.page, False)
        feature = self.provider.feature_state(snapshot)
        agent_managed = getattr(self, "recovery_owner", "host") == "agent"
        retry_policy = ({"owner": "agent", "mode": "bounded", "max_attempts": 3}
                        if agent_managed else self.recovery_retry_policy())
        interruption = {
            "incident_id": str(uuid4()), "session_id": self.session_id, "agent_managed": agent_managed,
            "at": recovery_utc_now(), "provider": self.provider.id,
            "viewing_profile": self._viewing_profile(),
            "detail_url": self.detail_url, "playback_url": safe_url(self.page.url) if self.page else None,
            "position_seconds": self._reportable_position(snapshot), "classification": classification,
            "recovery_status": "pending", "retry_policy": retry_policy,
            "evidence": {
                "paused": feature.get("paused") if feature else None,
                "ready_state": feature.get("ready") if feature else None,
                "network_state": feature.get("network") if feature else None,
                "media_error": self.provider.player_error(snapshot),
                "player_message": self.provider.content_error(snapshot),
                "stall_samples": self.stall_samples,
                "network_failures": self.network_failures,
            },
        }
        self.recovery_store.record_interruption(interruption)
        self.debug("playback_interrupted", classification=classification, interruption=interruption)
        self.record_fault("playback_interrupted", classification=classification,
                          interruption=interruption)
        self.event(
            "playback_interrupted", classification=classification,
            incident_id=interruption["incident_id"], provider=self.provider.id,
            viewing_profile=interruption["viewing_profile"],
            resume_target={key: interruption[key] for key in ("detail_url", "playback_url", "position_seconds")},
            evidence=interruption["evidence"], attempt_history=self.recovery_history,
            retry_policy=interruption["retry_policy"],
            required_lifecycle=("agent_owned" if agent_managed else
                                "call monitor/stop, wait using retry_policy, then call monitor/start to resume this target"),
        )

    def _emit_observation(self, event_name: str, snapshot: dict[str, Any] | None,
                          status: str) -> None:
        """一次采样的三件套：写调试日志、持久化监控记录、发心跳/终态事件。"""
        self.debug("monitor_observation", event_name=event_name, status=status,
                   state=self.state.value, snapshot=snapshot, stall_samples=self.stall_samples,
                   network_failures=self.network_failures)
        self._monitor_record(snapshot, status)
        self.event(
            event_name,
            state=self.state.value,
            status=status,
            snapshot=snapshot,
            target_url=self.target_url,
            stall_samples=self.stall_samples,
            **({"episode_recovery": self.aws_episode_recovery.evidence()}
               if event_name == "playback_ended" and self.aws_episode_recovery else {}),
        )

    def _safe_monitor_tick(self) -> None:
        """监控拍的异常边界：拍内任何未捕获异常都不得打死核心线程。

        实测（2026-11-12，Netflix 片尾切集）：``_advance_episode`` 抛出的异常既不是
        ``CommandError`` 也不是 ``PlaywrightError``，一路冲出 ``monitor_tick`` 与 ``run()``
        的 while 循环，核心线程结束而 HTTP 线程还活着 —— 之后每条命令都回
        ``worker_not_ready``，宿主侧表现为「exe 直接关闭」，日志里只剩一条
        ``command_timeout_stack`` 的 ``<no frame>``（traceback 只写了 stderr，宿主不落盘）。
        """
        try:
            self.monitor_tick()
        except Exception as exc:  # noqa: BLE001 - tick 边界：可以降级，不能死线程
            trace = traceback.format_exc()
            self.log(trace)
            self.debug("monitor_tick_error", force=True, error=exc.__class__.__name__,
                       traceback=trace.splitlines()[-20:])
            self._abort_after_tick_error(exc, trace)
        finally:
            self._publish_browser_state()

    def _abort_after_tick_error(self, exc: BaseException, trace: str) -> None:
        """拍内异常后的收口：优先走标准中断事件（宿主已有 stop/start 重试链路）。

        ``_escalate`` 自己也要读播放器与观看档案，若它同样失败，就退到最小动作：
        停监控 + 发一条 ``worker_error``，绝不让异常再冒出去。事件只带异常类名，
        不把可能含带签名 URL 的异常文案推给宿主（完整 traceback 在本地调试日志）。
        """
        self.monitoring = False
        self.next_sample_at = None
        # 收口路径恢复控件可见；helper 自带异常吞并（视觉增强不得破坏收口）
        self._set_overlay_hidden(self.page, False)
        try:
            self._escalate("worker_error", None)
            return
        except Exception as escalate_exc:  # noqa: BLE001 - 收口本身失败时只能降级
            self.log(traceback.format_exc())
            self.debug("monitor_tick_error_escalate_failed", force=True,
                       error=escalate_exc.__class__.__name__)
        self.state = WorkerState.BROWSER_OPEN
        self.event("worker_error", stage="monitor_tick",
                   error={"code": exc.__class__.__name__},
                   traceback=trace.splitlines()[-20:])

    def monitor_tick(self) -> None:
        """监控采样的单次 tick：检查页面存活/导航、网络失败、播放器错误、
        暂停、播完，以及停滞判定（时间窗 + 连续样本双条件）。

        判定异常时经 _escalate 中断监控并 return（不再排下一次采样）；
        正常时把 next_sample_at 推进一个采样间隔。
        """
        if not self.monitoring:
            return
        page = self.page
        provider = self.provider
        if page is None or page.is_closed() or self.context is None:
            self._close_browser(reason="browser_window_closed", emit_event=True)
            return
        # 模糊匹配：只要还在 provider 域名内就算同一页面。严格路径前缀会把
        # 站内导航（播放页 → 详情页）或未知路径形态误报成 page_navigated，
        # 一进监控就 _escalate 把 monitoring 关掉。
        if not host_belongs_to(provider, page.url):
            self._escalate("page_navigated", {"url": page.url, "target_url": self.target_url})
            return

        snapshot = provider.read_state(page)
        content_error: str | None = None
        # 停滞复核要跟本拍的位置比，只有「播放」分支会读位置；初始化必须在快照可读
        # 判定**之前**——读不到那一支不经过下面的 else，尾部仍会读它（否则
        # page_navigating 第三拍抛 UnboundLocalError，被兜底成 worker_error）。
        position: float | None = None
        if self._has_media_network_failure():
            self._emit_observation("playback_heartbeat", snapshot, "network_http_error")
            self._escalate("network_http_error", snapshot)
            return
        derivation, snapshot, obs = self._derive_transition(page, snapshot)
        verdict = derivation.verdict
        if verdict == VERDICT_PAGE_LEFT_DOMAIN:
            # 推导层兑底（宿主级检查在读取快照前已拦过；挂起轮询期间域名再变走这条）
            self._escalate("page_navigated", {"url": page.url, "target_url": self.target_url})
            return
        axis = (derivation.evidence.get("content_change") or {}).get("axis")
        # 内容转移（身份轴）与挂起收口：与旧 identity 分支同位——先于文案/媒体错误门
        if (verdict == VERDICT_TRANSITION_PENDING
                or (verdict in _CONTENT_TRANSITION_VERDICTS and axis == "identity")):
            self._dispatch_content_transition(page, snapshot, derivation, obs)
            return
        feature = provider.feature_state(snapshot)
        # 候选期间正片又可见了 ⇒ 不是片尾（用户暂停/拖动/站点重载），回到正常监控。
        if (self.end_candidate is not None and feature is not None
                and feature.get("size") != "0x0"):
            self._end_candidate_finish(
                "ending_candidate_recovered",
                {"size": feature.get("size"),
                 "paused": feature.get("paused"),
                 "position_seconds": provider.time_of(snapshot)})
            self.end_candidate_exhausted = False
        content_error = provider.content_error(snapshot)
        if _subtitle_only_notice(content_error):
            # 字幕不可用 toast 与播放无关：放行，原文案仍随快照带回（见 helper 注释）。
            self.debug("subtitle_notice_ignored", message=content_error)
            content_error = None
        previous_healthy_message = self.last_healthy_aws_message
        self.last_healthy_aws_message = None
        if provider.id == PROVIDER_AWS and feature is not None:
            current_position = provider.time_of(snapshot)
            if (feature.get("size") and feature["size"] != "0x0" and feature.get("paused") is False
                    and (feature.get("ready") or 0) >= 2
                    and not provider.player_error(snapshot)
                    and current_position is not None and self.last_position is not None
                    and current_position > self.last_position + 0.1):
                self.last_healthy_aws_message = content_error
        candidate = self.end_candidate or {}
        stale_message = (previous_healthy_message == content_error
                         or (candidate.get("reason") == "stale_content_error_at_end"
                             and candidate.get("content_error") == content_error))
        if (provider.id == PROVIDER_AWS and content_error and stale_message
                and not self.end_candidate_exhausted
                and verdict in (VERDICT_PLAYER_MISSING, VERDICT_PLAYER_INVISIBLE)
                and self.last_position is not None and self.last_duration is not None
                and self.last_duration > 0
                and self.last_position >= self.last_duration - EPISODE_END_WINDOW_SECONDS
                and not provider.player_error(snapshot) and not self.network_failures):
            if self._end_candidate_tick(snapshot, reason="stale_content_error_at_end"):
                if self.end_candidate is not None:
                    self.end_candidate["content_error"] = content_error
                    self._emit_observation("playback_heartbeat", snapshot, "feature_player_missing")
                    self.next_sample_at = time.monotonic() + self.sample_interval_seconds
            else:
                # 站点连播确认不了：先通知宿主停录，页面动作留给 stop_monitor 补做。
                self._begin_aws_episode_recovery(confirmed=False)
                self._finish_episode(snapshot, advance=False)
            return
        if content_error and self._content_error_blocks_playback(snapshot, feature):
            confirm = self._content_error_confirmed(page, snapshot, feature)
            if not confirm["blocks"]:
                # 复读发现播放侧已恢复（换流/缓冲结束/只是暂停）：只当提示上报
                self.debug("content_error_softened", message=content_error,
                           attempts=confirm["attempts"])
                self._record_content_notice(snapshot, content_error)
            else:
                self.debug("content_error_confirmed", message=content_error,
                           reason=confirm["reason"], attempts=confirm["attempts"])
                self._emit_observation("playback_heartbeat", snapshot, "player_message")
                self._escalate("content_or_player_error", snapshot)
                return
        if provider.player_error(snapshot):
            self._emit_observation("playback_heartbeat", snapshot, "media_error")
            self._escalate("media_error", snapshot)
            return
        # 转移（时长轴：aws 的 URL 不随集变，换内容靠时长漂移发现，旧 _content_swap 语义）
        if verdict in _CONTENT_TRANSITION_VERDICTS:
            self._dispatch_content_transition(page, snapshot, derivation, obs)
            return
        if verdict == VERDICT_EPISODE_COMPLETE:
            # 现行语义：paused/0x0 外观下「位置到尾」不判完、等显式 ended
            # （test_paused_near_end_without_ended_keeps_monitoring 钉死）——
            # 剥掉位置/时长重判，落回 same_paused / player_invisible。
            if ("position_at_duration" in derivation.evidence
                    and not derivation.evidence.get("ended")
                    and feature is not None
                    and (feature.get("paused") or feature.get("size") == "0x0")):
                derivation = derive(self.record, replace(obs, position=None, duration=None),
                                    self._transition_caps())
                verdict = derivation.verdict
            else:
                self.record = derivation.record
                self._finish_episode(snapshot)
                return

        if self._confirm_aws_media_transition(snapshot, obs, feature):
            return
        if self._dispatch_steady_state(provider, page, snapshot, derivation, obs):
            scheduled = getattr(self, "next_sample_at", None)
            if self.monitoring and scheduled is not None:
                self.next_sample_at = self._aws_media_sample_at(scheduled)
            return
        if verdict in (VERDICT_SAME_PLAYING, VERDICT_SEEK_BACK, VERDICT_STALLED_WINDOW):
            # 停滞复核只跟「读得到位置且在推进判定里」的拍比（现行语义：缺位态无位置可比）
            position = obs.position

        # 时间窗（而非采样次数）：provider 的位置读数刷新粒度不同，Disney+ 实测有空档 12s
        stalled_for = None
        if self.last_advance_at is not None:
            stalled_for = time.monotonic() - self.last_advance_at
        if self.stall_samples >= STALL_SAMPLE_LIMIT or (
            self.last_observed_status == "stalled"
            and stalled_for is not None
            and stalled_for >= provider.stall_window_seconds
        ):
            # 只对「读得到位置但没推进」这一条做复核：播放器消失/页面跳转那些分支
            # 本来就没有位置可比，行为保持原样。
            fresh = snapshot
            if position is not None:
                page.wait_for_timeout(STALL_CONFIRM_WAIT_MS)
                fresh = provider.read_state(page)
                fresh_feature = provider.feature_state(fresh)
                fresh_t = provider.time_of(fresh)
                if provider.landing_position is not None:
                    # 位置是站点内容位置；复核也必须用同一时钟（元素 t 是分段内时间，
                    # 直接比会把冻结的站点误判成「在推进」）。复核是罕见路径，允许 reveal。
                    site = self._content_progress(page, reveal=True)
                    if site is not None and site.get("mounted"):
                        seconds = site.get("seconds")
                        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
                            fresh_t = round(float(seconds), 2)
                if (fresh_feature is not None and not fresh_feature.get("paused")
                        and fresh_t is not None
                        and fresh_t > position + STALL_CONFIRM_PROGRESS_SECONDS):
                    self.last_position = fresh_t
                    self.last_advance_at = time.monotonic()
                    self.stall_samples = 0
                    self.last_observed_status = "playing"
                    self._emit_observation("playback_heartbeat", fresh, "playing")
                    self.next_sample_at = self._aws_media_sample_at(
                        time.monotonic() + self.sample_interval_seconds)
                    return
            self._escalate("playback_stalled", fresh)
            return
        if self.fullscreen_requested:
            self._maintain_fullscreen(page)
        if content_error:
            self._record_content_notice(snapshot, content_error)
        self.next_sample_at = self._aws_media_sample_at(
            time.monotonic() + self.sample_interval_seconds)

    def _confirm_aws_media_transition(
        self, snapshot: dict[str, Any] | None, obs: TickObservation,
        feature: dict[str, Any] | None,
    ) -> bool:
        tracker = getattr(self, "_aws_media_identity", None)
        if tracker is None or self.provider.end_tail_ratio is None or self.cancel_requested.is_set():
            return False
        # Keep a private tail sample: normal seek_back intentionally resets the
        # general position baseline before later head observations can confirm.
        healthy = bool(obs.readable and feature is not None and obs.size
                       and obs.size != "0x0" and feature.get("paused") is False
                       and (feature.get("ready") or 0) >= 2)
        evidence = tracker.observe(now=obs.now, position=obs.position, duration=obs.duration,
                                   healthy=healthy, tail_ratio=self.provider.end_tail_ratio,
                                   head_window=EPISODE_START_WINDOW_SECONDS)
        if evidence is None or self.cancel_requested.is_set():
            return False
        self.debug("aws_media_transition_confirmed", force=True, evidence=evidence,
                   started_episode_entry_url=self.started_episode_entry_url)
        self._finish_episode(snapshot)
        return True

    def _aws_media_sample_at(self, regular_sample_at: float) -> float:
        tracker = getattr(self, "_aws_media_identity", None)
        deadline = tracker.pending_until if tracker is not None else None
        if deadline is None:
            return regular_sample_at
        # Don't wait inside the worker: stop/reset retain their normal priority.
        now = time.monotonic()
        return min(regular_sample_at, now + 1.0, max(now + 0.1, deadline))

    def _transition_caps(self) -> TransitionCaps:
        """从 Provider 装配推导参数（会话内不变；每拍新建，避免缓存失配）。"""
        provider = self.provider
        return TransitionCaps(
            has_identity=provider.content_identity is not None,
            monotonic_position=provider.monotonic_position,
            head_start_takeover=provider.head_start_takeover,
            end_tail_ratio=provider.end_tail_ratio,
            progress_min_seconds=provider.progress_min_seconds,
            stall_window_seconds=provider.stall_window_seconds,
            promo_max_duration_seconds=provider.promo_max_duration_seconds,
            identity_change_confirms_advance=provider.identity_change_confirms_advance,
            series_identity=provider.series_identity,
        )

    def _project_observation(self, page: Page,
                             snapshot: dict[str, Any] | None) -> TickObservation:
        """快照 → 归一化观察；vod_now 由挂起确认循环按需补，快判恒 None。

        Disney+ 等声明了 ``landing_position`` 的站点：元素 ``currentTime``/``duration``
        是 MSE 分段级（实测 25-68 秒、随分段追加增长），**不能**当内容位置/整集时长。
        这里读站点自己的进度条（``aria-valuenow``/``aria-valuemax``）作为内容真值；
        站点进度读不到时整集时长/元素 ``ended`` 一律不参与内容判定（duration/ended 为
        None），位置保留元素读数**仅用于“是否在推进/停滞”的活性检测**（元素 t 是分段内
        时间，源切换时会回退，由 seek_back 重锚）。进度条属性读得到时，内容位置仍用
        它；元素时钟另记在 ``media_position``，只有它相对上一拍往前走，才否定停滞
        （属性可以钉在拖动落点上，而画面还在播）。
        """
        provider = self.provider
        feature = provider.feature_state(snapshot)
        identity_of = provider.content_identity
        element_position = provider.time_of(snapshot)
        position = element_position
        media_position = None
        duration = provider.duration_of(feature) if feature is not None else None
        site = self._content_progress(page)
        if provider.landing_position is not None:
            if site is not None and site.get("mounted"):
                seconds = site.get("seconds")
                maximum = site.get("max_seconds")
                if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
                    position = round(float(seconds), 2)
                    # 进度条属性当内容位置；元素时钟单独留下，只用于否定假停滞。
                    if isinstance(element_position, (int, float)) and not isinstance(
                            element_position, bool):
                        media_position = round(float(element_position), 2)
                if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
                    duration = float(maximum)
                self.debug("content_progress", source="site_progress_bar",
                           seconds=position, max_seconds=duration,
                           text=site.get("text"), attempts=site.get("attempts"))
            else:
                # 控件收回/唤起失败：内容时长未知，不参与任何内容判定；位置保留元素
                # 读数只为活性检测（不含内容语义）。
                duration = None
                self.debug("content_progress", source="site_progress_bar",
                           found=site.get("found") if site else False,
                           mounted=False,
                           error=(site or {}).get("error"))
        return TickObservation(
            host_ok=host_belongs_to(provider, page.url),
            readable=not provider.snapshot_unreadable(snapshot),
            identity=identity_of(snapshot) if identity_of is not None else None,
            position=position,
            duration=duration,
            media_position=media_position,
            paused=feature.get("paused") if feature is not None else None,
            # 站点进度为内容真值时，元素的 ended 是**分段结束**标记（实测
            # 21.76/21.76 的 segment 末尾就会 ended=true），不能当整集片尾。
            ended=(None if provider.landing_position is not None
                   else (feature.get("ended") if feature is not None else None)),
            size=feature.get("size") if feature is not None else None,
            feature_present=feature is not None,
            vod_now=None,
            now=time.monotonic(),
        )

    def _content_progress(self, page: Page, *, reveal: bool = False) -> dict[str, Any] | None:
        """站点自己的内容进度（Disney+：进度条 ARIA 滑块）；不支持/读不到返回 None。

        ``reveal=False``（监控逐拍）用 no-reveal 读取，不把控件条反复唤到画面上；
        ``reveal=True``（start 基线 / 换集落点 / 停滞复核）才允许一次真实位移。
        """
        provider = self.provider
        read = provider.landing_position
        if not reveal and provider.content_progress is not None:
            read = provider.content_progress
        if read is None:
            return None
        try:
            report = read(page)
        except Exception:  # noqa: BLE001 — 假页面/上下文销毁一律按读不到处理
            return None
        return report if isinstance(report, dict) else None

    def _read_vod(self, page: Page) -> VodInfo | None:
        """读当前 VOD 坐标；读取器缺失/抛错（含假页面的非 Playwright 异常）一律
        None——坐标是证据增强不是门槛，失败绝不阻断监控。"""
        reader = self.provider.vod_reader
        if reader is None:
            return None
        try:
            return reader(page)
        except Exception:  # noqa: BLE001 — 假页面抛 AttributeError、上下文销毁抛
            # PlaywrightError：统一按「读不到」处理，语义见 docstring
            return None

    def _baseline_vod(self, page: Page, selection: dict[str, Any] | None) -> VodInfo | None:
        """起播基线坐标：aws 用 selection（零页面开销），其余站点零动作读页面。"""
        if self.provider.id == PROVIDER_AWS:
            try:
                return vod_from_selection(selection)
            except Exception:  # noqa: BLE001 — 同 _read_vod：失败不阻断启动
                return None
        return self._read_vod(page)

    def _derive_transition(self, page: Page,
                           snapshot: dict[str, Any] | None,
    ) -> tuple[Derivation, dict[str, Any] | None, TickObservation]:
        """快判 + 挂起确认：transition_pending 时有界轮询重读（含坐标），返回
        (derivation, 最新 snapshot, 最新 obs)。轮询让位于 cancel_requested。"""
        provider = self.provider
        caps = self._transition_caps()
        obs = self._project_observation(page, snapshot)
        derivation = derive(self.record, obs, caps)
        axis = (derivation.evidence.get("content_change") or {}).get("axis")
        # 坐标/剧级证据优先于位置启发式，但**只补读位置启发式落定的判定**：
        # replaced_head / content_replaced_mid 靠坐标；identity 轴的 episode_advanced
        # 靠剧名（Disney+ 换剧时季/集号常已收起，只剩 document.title）。
        # 时长轴的 episode_advanced 不补读：它由完成证据（旧内容已到片尾）得出，本就不
        # 需要坐标；而 aws 换集拍仍停在集入口页（`/detail/<集 id>`），顶部主按钮读成刚播完
        # 那一集（2026-11-23 实机，session aws-8770de2e），把这种陈旧读数当新内容坐标会把
        # 合法的站点连播翻成 content_replaced_mid，再被确认链判成 content_changed_unconfirmed。
        if ((derivation.verdict in (VERDICT_EPISODE_REPLACED_HEAD,
                                    VERDICT_CONTENT_REPLACED_MID)
             or (axis == "identity" and derivation.verdict == VERDICT_EPISODE_ADVANCED))
                and provider.vod_reader is not None
                and self.record.vod is not None
                and (self.record.vod.coordinates_known()
                     or (caps.series_identity and self.record.vod.series_title))):
            vod = self._read_vod(page)
            if vod is not None and (vod.coordinates_known()
                                    or (caps.series_identity and vod.series_title)):
                derivation = derive(self.record, replace(obs, vod_now=vod), caps)
        attempts = 0
        while (derivation.verdict == VERDICT_TRANSITION_PENDING
               and attempts < TRANSITION_PENDING_MAX_ATTEMPTS):
            cancel = getattr(self, "cancel_requested", None)
            if cancel is not None and cancel.is_set():
                break
            page.wait_for_timeout(TRANSITION_PENDING_POLL_MS)
            attempts += 1
            try:
                snapshot = provider.read_state(page)
            except PlaywrightError:
                self.debug("transition_pending_probe", attempts=attempts,
                           error="read_failed")
                continue
            obs = self._project_observation(page, snapshot)
            if provider.vod_reader is not None:
                vod = self._read_vod(page)
                if vod is not None:
                    obs = replace(obs, vod_now=vod)
            derivation = derive(self.record, obs, caps)
            self.debug("transition_pending_probe", attempts=attempts,
                       verdict=derivation.verdict)
        if derivation.verdict == VERDICT_TRANSITION_PENDING:
            derivation.evidence["pending_exhausted"] = {
                "attempts": attempts, "poll_ms": TRANSITION_PENDING_POLL_MS}
        return derivation, snapshot, obs

    def _dispatch_content_transition(self, page: Page, snapshot: dict[str, Any] | None,
                                     derivation: Derivation, obs: TickObservation) -> None:
        """内容转移分派：接管三种 → 片尾流程；挂起耗尽/换片 → 中断或清单确认链。"""
        self.record = derivation.record
        verdict = derivation.verdict
        if verdict == VERDICT_SERIES_CHANGED_AT_END:
            # 季末/剧末：站点把播放页换成了另一部剧（不是本剧的下一集）。
            self.debug("transition_series_changed", verdict=verdict,
                       evidence=derivation.evidence)
            self._finish_series(snapshot, derivation.evidence)
            return
        if verdict in (VERDICT_EPISODE_ADVANCED, VERDICT_EPISODE_ADVANCED_BY_COORDINATES,
                       VERDICT_EPISODE_REPLACED_HEAD):
            self.debug("transition_takeover", verdict=verdict,
                       evidence=derivation.evidence)
            self._finish_episode(snapshot)
            return
        axis = (derivation.evidence.get("content_change") or {}).get("axis")
        if verdict == VERDICT_CONTENT_REPLACED_MID and axis == "duration":
            # aws：URL 不随集变，时长漂移的换内容交季页清单确认链（语义更强）
            self._recover_swapped_episode(snapshot, position=obs.position,
                                          duration=obs.duration)
            return
        series = derivation.evidence.get("series") or {}
        if (verdict == VERDICT_CONTENT_REPLACED_MID and axis == "identity"
                and series.get("different")):
            # 换到另一部剧且旧内容不在片尾窗口：不是站点连播（人工换片等）。
            # 不能按 page_navigated 自动重试——恢复目标指向旧集，重试只会反复重录上一集；
            # 走既有的「换内容无法确认」契约：停监控 + 人工事件 + 挡住下一次 start。
            self._content_change_manual(snapshot, position=obs.position,
                                        duration=obs.duration, confirm=derivation.evidence)
            return
        current = obs.identity if obs.identity is not None else self._page_content_id(page)
        self._escalate("page_navigated", {
            "url": page.url, "target_url": self.target_url,
            "previous_content_id": self.content_id, "content_id": current})

    def _dispatch_steady_state(self, provider: Any, page: Page,
                               snapshot: dict[str, Any] | None, derivation: Derivation,
                               obs: TickObservation) -> bool:
        """稳态/缺位态分派；返回 True 表示本拍到此为止（片尾候选探针继续）。

        缺位态（导航/播放器消失）不更新 last_observed_status——窗口升级依赖它
        只在真实推进/停滞状态间切换（现行语义）。"""
        verdict = derivation.verdict
        if verdict == VERDICT_PAGE_LEFT_DOMAIN:
            self._escalate("page_navigated", {"url": page.url, "target_url": self.target_url})
            return True
        if verdict == VERDICT_NAVIGATING:
            # 读取失败/导航中：证据链断了，元素侧片尾候选不连续，计数归零
            self.element_end_samples = 0
            self.record = derivation.record
            self._emit_observation("playback_heartbeat", None, "page_navigating")
            return False
        if verdict == VERDICT_PROMO_PLAYING:
            # 仅装配了 promo 时长帽的站点会判到这里；Disney+ 已撤销该判据
            # （元素 duration 是 MSE 分段，不是整集，见 providers 的注释）。
            # 保留分支供未来站点使用；不走 _escalate：恢复目标指向旧内容，
            # 宿主自动重试只会重播旧内容（与 content_changed_unconfirmed 同一取舍）。
            self.monitoring = False
            self.next_sample_at = None
            self.state = WorkerState.ENDED
            self._set_overlay_hidden(self.page, False)
            evidence = {
                **derivation.evidence,
                "url": safe_url(page.url),
                "last_position": self.last_position,
                "last_duration": self.last_duration,
                "content_id": self.content_id,
            }
            self.debug("promo_playing", **evidence)
            self._manual_intervention("content_not_feature", **evidence)
            return True
        if verdict in (VERDICT_PLAYER_MISSING, VERDICT_PLAYER_INVISIBLE):
            # 候选只能由「连续暂停拍」累积：正片消失/收起是另一条路径，计数归零
            self.element_end_samples = 0
            reason = ("feature_player_missing" if verdict == VERDICT_PLAYER_MISSING
                      else "feature_player_invisible")
            if self._end_candidate_tick(snapshot, reason=reason):
                # 候选已经按片尾收口（monitoring 已停）：不要再补一条
                # feature_player_missing 心跳，否则会盖住 playback_ended。
                if not self.monitoring:
                    return True
                # 候选探针继续：不采纳记录（候选期不计停滞，SiteAutoAdvanceTest 钉死）
                self._emit_observation("playback_heartbeat", snapshot,
                                       "feature_player_missing")
                self.next_sample_at = time.monotonic() + self.sample_interval_seconds
                return True
            self.record = derivation.record
            self._emit_observation("playback_heartbeat", snapshot,
                                   "feature_player_missing")
            return False
        if verdict == VERDICT_SAME_PAUSED:
            self.record = derivation.record
            # 站点进度条读不到时，元素自证的「播完并停住」在这里兜底（见 _element_end_tick）；
            # 确认即是片尾，直接收口，不再按暂停上报
            if self._element_end_tick(snapshot, obs):
                return True
            self._emit_observation("playback_heartbeat", snapshot, "paused")
            if self.last_observed_status != "paused":
                self.event("playback_paused", snapshot=snapshot)
            self.last_observed_status = "paused"
            # True = 已升级为 paused_too_long（监控已停），本拍不再做全屏维护/排下一拍
            return self._report_long_pause(
                snapshot, derivation.evidence.get("paused_seconds"))
        if verdict in (VERDICT_SAME_PLAYING, VERDICT_SEEK_BACK, VERDICT_STALLED_WINDOW):
            self.record = derivation.record
            self.paused_notice_minute = 0
            # 位置在推进（或在停滞窗口内）：元素侧片尾候选不成立，计数归零
            self.element_end_samples = 0
            if verdict == VERDICT_STALLED_WINDOW:
                self.last_observed_status = "stalled"
                self._emit_observation("playback_heartbeat", snapshot, "not_advancing")
            else:
                self.last_observed_status = "playing"
                if derivation.evidence.get("media_liveness"):
                    self.debug("media_liveness",
                               **derivation.evidence["media_liveness"])
                self._emit_observation("playback_heartbeat", snapshot, "playing")
            return False
        raise RuntimeError(f"unhandled derivation verdict: {verdict!r}")

    def _report_long_pause(self, snapshot: dict[str, Any] | None,
                          paused_seconds: Any) -> bool:
        """长暂停分级上报；返回 True 表示已升级中断（本拍必须收口）。

        ``paused_seconds`` 由推导层给出（``PlaybackRecord.paused_since``）。读不到就
        零动作——采样间隔可调 2-60 秒，「停了多少拍」不是时长。
        60 秒起按整分钟发 ``playback_paused_long``（同一分钟只发一条）——单条
        ``playback_paused`` 丢了不会一直静音；300 秒走 ``_escalate``
        （``paused_too_long``），恢复目标里的位置就是冻结点，宿主按既有
        stop→start 链路续播。这里**不自动恢复播放**：``playback_paused`` 的既有
        契约是不自动执行恢复，续不续由宿主决定（站点遮罩/DRM 过期也可能让它失败）。
        """
        if isinstance(paused_seconds, bool) or not isinstance(paused_seconds, (int, float)):
            return False
        if paused_seconds >= PAUSE_TOO_LONG_SECONDS:
            self._escalate("paused_too_long", snapshot)
            return True
        if paused_seconds < PAUSE_NOTICE_SECONDS:
            return False
        minute = int(paused_seconds // PAUSE_NOTICE_SECONDS)
        if minute <= self.paused_notice_minute:
            return False
        self.paused_notice_minute = minute
        feature = self.provider.feature_state(snapshot)
        self.event("playback_paused_long",
                   paused_seconds=round(float(paused_seconds), 1),
                   threshold_seconds=PAUSE_NOTICE_SECONDS,
                   position_seconds=self._reportable_position(snapshot),
                   paused=None if feature is None else feature.get("paused"))
        return False

    def _element_end_tick(self, snapshot: dict[str, Any] | None,
                          obs: TickObservation) -> bool:
        """元素侧片尾候选：站点进度条读不到时，用元素自证「正片已播完并停住」。

        为什么需要这一层（2026-12-03，``Downloads/disney``，session
        ``disneyplus-9aafba4b``，La corona perfecta S1E9）：Disney+ 播完停在 postplay
        （播放器塌成 480x270 + ``VER EL SIGUIENTE``）时，站点进度条整条不在 DOM
        （836/836 拍 ``found=false``），播放页 uuid 也不变。于是推导层的两条片尾判据
        同时失效：站点位置读数不可用（``duration`` 被投影层置 None），身份轴又没变化
        ——整集播完被归为 ``same_paused``，60/120/180/240 秒提醒后 300 秒升级
        ``paused_too_long``，``playback_ended`` / ``next_episode_ready`` 一条都发不出去。

        元素读数在那一刻是可信的（``ended=true``、``t=duration=3923.79``，此后 300 秒
        不变），但**不能退回「元素 ended 就片尾」**：F-022（2026-11-22）实测元素
        ``duration`` 在 MSE 分段阶段是 21-68 秒、``ended`` 在分段末尾也会 true，随后照常
        播下去。所以四道门缺一不可：

        1. 只在站点读数不可用的拍（``obs.duration is None``）参与；站点读数可用时
           由推导层按 ``position >= duration-1`` 判，本层不动。
        2. 元素必须 ``paused`` **且** ``ended``，位置到元素时长（``t >= duration-1``）、
           正片没被收起（``size != 0x0``）。分段末尾的 ``ended`` 发生在播放态。
        3. 元素时长必须与起播时站点 ``aria-valuemax`` 同量级（0.8-1.25）：实测
           3923.79/3904=1.005，而分段形态 44/2287=0.019 一律拒掉；没有站点基线时
           要求元素时长至少 300 秒（分段远小于此）。
        4. 连续 ``ELEMENT_END_MIN_SAMPLES`` 拍成立（采样间隔 5 秒时 ≈ 10 秒），
           期间任一拍恢复播放/可读站点读数/正片消失都清零重来。

        确认后走既有收口：``playback_ended`` + 切集（与站点自己换集、站点位置到 max
        两种形态共用同一个 ``_finish_episode``）。拒绝/未成立的证据写可关的调试日志，
        成立写 ``force=True``，开不开 ``/v1/debug`` 都能对账。
        """
        provider = self.provider
        if provider.landing_position is None:
            self.element_end_samples = 0
            return False
        feature = provider.feature_state(snapshot)
        # 站点读数可用的拍归推导层；正片 DOM 不在归 player_missing 分支
        if obs.duration is not None or feature is None:
            self.element_end_samples = 0
            return False
        duration = feature.get("duration")
        # 两只钟必须同源：这里成对比较的是**元素自己的** t 与 duration。
        # 不能用 ``provider.time_of``（Disney+ 优先取 ``contentT``，那是站点另一只钟——
        # F-022 实测同一刻元素 20s / contentT 51s / 站点 145s）也不走
        # ``duration_of`` 的 ``contentDuration`` 回退。
        position = feature.get("t")
        duration_ok = (isinstance(duration, (int, float)) and not isinstance(duration, bool)
                       and math.isfinite(duration) and duration > 0)
        position_ok = (isinstance(position, (int, float)) and not isinstance(position, bool)
                       and math.isfinite(position))
        stopped = bool(feature.get("paused") is True and feature.get("ended") is True)
        visible = feature.get("size") not in (None, "0x0")
        at_tail = bool(duration_ok and position_ok and position >= duration - 1)
        if not (stopped and visible and at_tail):
            self.element_end_samples = 0
            return False
        baseline = self.last_duration
        baseline_ok = (isinstance(baseline, (int, float))
                       and not isinstance(baseline, bool)
                       and math.isfinite(baseline) and baseline > 0)
        if baseline_ok:
            ratio: float | None = round(float(duration) / float(baseline), 3)
            low, high = ELEMENT_END_DURATION_RATIO
            plausible = low <= ratio <= high
        else:
            ratio = None
            plausible = float(duration) >= ELEMENT_END_MIN_SECONDS
        evidence: dict[str, Any] = {
            "position": round(float(position), 2),
            "element_duration": round(float(duration), 2),
            "baseline_duration": round(float(baseline), 2) if baseline_ok else None,
            "ratio": ratio,
            "size": feature.get("size"),
        }
        if not plausible:
            self.element_end_samples = 0
            self.debug("element_end_rejected", session_id=self.session_id, **evidence)
            return False
        self.element_end_samples = int(getattr(self, "element_end_samples", 0) or 0) + 1
        evidence["samples"] = self.element_end_samples
        if self.element_end_samples < ELEMENT_END_MIN_SAMPLES:
            self.debug("element_end_probe", session_id=self.session_id, **evidence)
            return False
        self.debug("element_end_confirmed", force=True, session_id=self.session_id,
                   **evidence)
        self._finish_episode(snapshot)
        return True

    def _content_error_blocks_playback(self, snapshot: dict[str, Any] | None,
                                       feature: dict[str, Any] | None) -> bool:
        """页面文案命中「不可用」类判据时，播放侧是否真的不能播。

        光有文案不够：`media_probe` 与 `pv_page` 的 errorText 正则把
        `no disponible|not available|try again|problem|unavailable` 一网打尽，而 Prime
        拖动回开头后弹的「Subtítulos no disponibles」止于字幕，正片照常推进
        （`tools/probe_toast_window.py` 采样 20 次 content_error 全程为 None，
        是否命中取决于时序）。
        真不可播的签名是播放器不见了 / 媒体错误 / 正片被收起 / 单调站点 readyState 起不来；
        位置不动的兜底仍由停滞时间窗负责，不在这里另造一套。
        """
        if feature is None or self.provider.player_error(snapshot):
            return True
        if feature.get("size") == "0x0":
            return True
        # 暂停是合法状态，而且真暂停时浏览器会主动丢缓冲（readyState 跌到 1 很常见）。
        # 实测 2026-11-14（Downloads/look）：人工拖到片尾后正片 paused=true / ready=1，
        # 旧写法把它当「单调站点起不来」升级成 content_or_player_error，监控直接停了。
        # 真不可播仍会被兑住：位置不动走停滞时间窗，媒体错误走 media_error。
        if feature.get("paused"):
            return False
        # Disney+ 在播时 readyState 实测只有 {0,1}，这条判据只对单调站点生效
        return self.provider.monotonic_position and (feature.get("ready") or 0) < 2

    def _content_error_confirmed(self, page: Page, snapshot: dict[str, Any] | None,
                                 feature: dict[str, Any] | None) -> dict[str, Any]:
        """升级前复读一轮：文案与低 readyState 都可能只是换流/缓冲的瞬时读数。

        硬信号（没有正片 / 正片被收起 / 媒体错误）不在这里复核 —— 那些已经在
        ``_content_error_blocks_playback`` 里直接返回 True，且没有任何恢复语义。
        每轮把读数记进 ``attempts``：事后能从调试日志分清「真的不能播」与
        「看完就恢复了」，否则现场只剩一句文案。
        """
        if feature is None or feature.get("size") == "0x0" or self.provider.player_error(snapshot):
            return {"blocks": True, "reason": "hard_signal", "attempts": []}
        attempts: list[dict[str, Any]] = []
        waited_ms = 0
        while waited_ms < CONTENT_ERROR_CONFIRM_WAIT_MS:
            page.wait_for_timeout(CONTENT_ERROR_CONFIRM_POLL_MS)
            waited_ms += CONTENT_ERROR_CONFIRM_POLL_MS
            fresh = self.provider.read_state(page)
            fresh_feature = self.provider.feature_state(fresh)
            text = self.provider.content_error(fresh)
            attempts.append({
                "waited_ms": waited_ms,
                "text": text,
                "size": None if fresh_feature is None else fresh_feature.get("size"),
                "ready": None if fresh_feature is None else fresh_feature.get("ready"),
                "paused": None if fresh_feature is None else fresh_feature.get("paused"),
            })
            if not text or not self._content_error_blocks_playback(fresh, fresh_feature):
                return {"blocks": False, "attempts": attempts}
        return {"blocks": True, "reason": "still_blocked", "attempts": attempts}

    def _record_content_notice(self, snapshot: dict[str, Any] | None, message: str) -> None:
        """非阻断性页面提示：只说一次，不停监控也不升级。

        文案本来就在 heartbeat 的 snapshot 里（`player_message`/`contentError`），这里只负责
        「不影响播放但宿主应该知道」的信号；按变化发事件是为了避免每拍刷。"""
        if message != self.last_content_notice:
            feature = self.provider.feature_state(snapshot)
            self.event("content_notice", message=message,
                       paused=None if feature is None else feature.get("paused"),
                       position_seconds=self.provider.time_of(snapshot))
        self.last_content_notice = message

    def get_browser_state(self, params: dict[str, Any]) -> dict[str, Any]:
        """返回当前会话快照；session_id 不匹配或未开浏览器时抛 CommandError。"""
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        return self._browser_data()

    def get_playback_state(self, params: dict[str, Any]) -> dict[str, Any]:
        """返回会话快照 + 目标 URL + 当前页面播放器快照 + Widevine 报告；
        页面不可用时抛 page_not_available。"""
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        snapshot = self.provider.read_state(page)
        return {
            **self._browser_data(),
            "target_url": self.target_url,
            "snapshot": snapshot,
            "widevine": widevine_report(page),
        }

    def seek_to_start(self, params: dict[str, Any]) -> dict[str, Any]:
        """把正片回到开头。四站机制不同，均封在 provider.seek_to_start。

        **先暂停、再 seek**（`_seek_to_start`）：播放态拖动期间位置按 1.00x 继续走，
        落点读数就不准；暂停态位置冻结，1.5 秒后读到的就是真实落点。命令结束前把自己
        那次暂停恢复掉（原本就暂停的不碰）。

        **必须重置 ``last_position``/``stall_samples``/``last_advance_at``**：监控判推进靠
        ``position > last_position + 0.1``，而 seek 后位置从（比如）600 秒跌到 0，
        若不重置基线会把“成功回到开头”当成停滞，连打 STALL_SAMPLE_LIMIT 次后
        ``_escalate`` 停掉监控。停滞时间窗同理：不等基线一起重置，消退等待那几秒会被
        算成「很久没推进」。

        ``wait_controls``（默认 true）：seek 本身必然唤出进度条（拖动与点按钮都是真实
        输入），不等就是一直挂在画面上；恢复播放也是最后一次状态变更（Netflix 实测
        「暂停→播放」必唤出，~2.2s 自消），所以恢复之后还会再等一次消退。传 false
        可立即返回（宿主自己掌控时延）。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        wait_controls = params.get("wait_controls", True)
        if not isinstance(wait_controls, bool):
            raise CommandError("invalid_wait_controls", "wait_controls must be a boolean.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        provider = self.provider
        if not provider.seek:
            raise CommandError(
                "seek_not_supported",
                f"{provider.label} does not support seeking back to the start.",
                {"provider": provider.id},
            )

        before = provider.read_state(page)
        before_t = provider.time_of(before)
        was_paused = paused_of_state(provider, before)
        before_duration = None
        feature = provider.feature_state(before)
        if feature is not None:
            before_duration = provider.duration_of(feature)

        # 同 monitor/start：先暂停、再 seek。这条命令原本不动播放状态，所以结束时
        # 要把自己造成的那次暂停恢复掉（原本就暂停的不碰）。
        # A commanded rewind must not look like an automatic episode boundary.
        tracker = getattr(self, "_aws_media_identity", None)
        if tracker is not None:
            tracker.discard_boundary(time.monotonic())
        result, pause_state = self._seek_to_start(page, before)

        # seek 会让播放器短暂重载；等它就绪，否则紧接着的采样会读到
        # readyState=0 的占位元数据（实测 HBO 会先出现 dur=360000 的占位值）。
        page.wait_for_timeout(1_500)
        after = provider.read_state(page)
        after_t = provider.time_of(after)
        if provider.snapshot_unreadable(after):
            # 读不到不代表失败（页面正在重载），但必须显式说明，不能默认成功。
            landed: bool | None = None
            position_for_landing: float | None = None
            position_source = "unreadable"
            site_landing: dict[str, Any] | None = None
        elif provider.landing_position is not None:
            # 站点自己的内容位置（元素时钟与画面脱节的站点）：不拿元素时钟当落点。
            site_landing = provider.landing_position(page)
            site_seconds = (site_landing or {}).get("seconds")
            position_for_landing = site_seconds if isinstance(site_seconds, (int, float)) \
                and not isinstance(site_seconds, bool) else None
            position_source = "site_progress_bar" if position_for_landing is not None \
                else "site_progress_bar_unreadable"
            landed = (None if position_for_landing is None
                      else position_for_landing <= AT_START_SECONDS)
        else:
            position_for_landing = after_t
            position_source = "element_clock"
            landed = after_t is not None and after_t <= AT_START_SECONDS
            site_landing = None

        if landed:
            self.last_position = after_t
            self.stall_samples = 0
            self.last_advance_at = time.monotonic()
        controls_hidden: bool | None = None
        controls_fade_seconds: float | None = None
        if landed and wait_controls:
            # 纯 DOM 轮询（零输入），典型 3.4s、上限 CONTROLS_FADE_TIMEOUT_SECONDS；
            # 没等到只记录不报错：控件没消退不该把「已回到开头」变成失败。
            fade_started_at = time.monotonic()
            controls_hidden = provider.wait_controls_hidden(page)
            controls_fade_seconds = round(time.monotonic() - fade_started_at, 2)
        # 这次暂停是本命令自己加的，必须还给调用方：原本就是暂停态的不碰
        # （``was_paused`` 读不到时也不碰，不拿猜测去改用户的播放状态）。
        resume_state = (self._set_seek_playback_state(page, True)
                        if was_paused is False else None)
        restore_pause_state = None
        if (provider.id == "netflix" and was_paused is True
                and result.get("player_seek", {}).get("resumed")):
            restore_pause_state = self._set_seek_playback_state(page, False)
        # 恢复是最后一次状态变更：Netflix 实测「暂停→播放」必唤出进度条（~2.2s 自消，
        # 与输入方式无关），所以恢复之后要再等一次消退（不唤出的站瞬时返回）。
        # 门槛与上一次消退等待一致（landed 且 wait_controls）：失败路径要尽快返回诊断。
        resumed_controls_hidden: bool | None = None
        resumed_controls_fade_seconds: float | None = None
        if landed and wait_controls and resume_state is not None:
            resumed_fade_started_at = time.monotonic()
            resumed_controls_hidden = provider.wait_controls_hidden(page)
            resumed_controls_fade_seconds = round(
                time.monotonic() - resumed_fade_started_at, 2)
        self.event("seek_to_start", before_t=before_t, after_t=after_t,
                   landed_at_start=landed, mechanism=result.get("mechanism"),
                   controls_hidden=controls_hidden)
        action_ok = bool(result.get("ok"))
        return {
            **self._browser_data(),
            "mechanism": result.get("mechanism"),
            # 只有「确实读到落在开头」才报成功。读不到位置（landed=None）时 ok=False，
            # 由 landed_at_start=None 与 landed_at_start=False 区分「未知」与「确定没到」。
            # 详见 failures.md 的 F-probe-silent：空/缺省结果不得直接当事实。
            "ok": bool(action_ok and landed and (provider.id != "netflix"
                        or ((resume_state is None or resume_state.get("ok"))
                            and (restore_pause_state is None or restore_pause_state.get("ok"))))),
            "landed_at_start": landed,
            "position_for_landing": position_for_landing,
            "position_source": position_source,
            "site_landing": site_landing,
            "before_t": before_t,
            "after_t": after_t,
            "duration": before_duration,
            # null = 没等（wait_controls=false 或没落在开头），不是「已消退」
            "controls_hidden": controls_hidden,
            "controls_fade_seconds": controls_fade_seconds,
            # 本命令自己暂停的那次是否已恢复（原本就暂停时两者都为 null，表示没动状态）
            "paused_for_seek": pause_state["ok"],
            "resumed": None if resume_state is None else resume_state["ok"],
            "resume_mechanism": None if resume_state is None else resume_state["mechanism"],
            "resume_reason": None if resume_state is None else resume_state.get("reason"),
            "restore_pause_state": restore_pause_state,
            # null = 没等（没恢复 / wait_controls=false / 没落在开头），不是「已消退」
            "resumed_controls_hidden": resumed_controls_hidden,
            "resumed_controls_fade_seconds": resumed_controls_fade_seconds,
            "detail": result,
        }

    def set_fullscreen(self, params: dict[str, Any]) -> dict[str, Any]:
        """显式切换浏览器级全屏（幂等）：true 保证进入，false 保证退出。

        `monitor/start` 的 `fullscreen=false` 只清除意图、**不会**退全屏（不能让一次普通
        start 把用户的窗口状态改掉），所以收窗必须由这条显式命令发起。会话意图随之定档：
        退全屏后 `monitor_tick` 不再补按 F11。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        wanted = params.get("fullscreen")
        if not isinstance(wanted, bool):
            raise CommandError("invalid_fullscreen", "fullscreen must be a boolean.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        with self.automation_log_to_stderr():
            result = (ensure_browser_fullscreen(page) if wanted
                      else ensure_browser_windowed(page))
        achieved = bool(result.get("entered") if wanted else result.get("windowed"))
        if not achieved:
            raise CommandError(
                "fullscreen_failed" if wanted else "unfullscreen_failed",
                "Could not enter browser F11 fullscreen." if wanted
                else "Could not leave browser F11 fullscreen.",
                result,
            )
        self.fullscreen_requested = wanted
        self.fullscreen_restore_attempts = 0
        # 进/退 DOM 全屏也可能是“站点重挂播放器壳”的瞬间：给一小段轮询预算，
        # 别把「壳正在重建」当成「页面没有播放器」。
        player_result = self._player_fullscreen(
            page, self.provider, wanted, wait_ms=PLAYER_FULLSCREEN_TAIL_MS)
        if player_result is not None:
            result = {**result, "player_fullscreen": player_result}
        self.fullscreen = result if wanted else None
        self.event("fullscreen_changed", fullscreen=wanted, already=bool(result.get("already")),
                   geometry=result.get("geometry"))
        return {**self._browser_data(), "fullscreen": result}

    def pause_playback(self, params: dict[str, Any]) -> dict[str, Any]:
        """暂停正片并结束本轮监控生命周期（宿主录制任务的收口动作）。

        语义边界：先读 ``paused`` 再决定按 Space（复用 ``provider.ensure_paused``，
        禁盲 toggle）；只有确认读到 ``paused=True`` 才算成功并停监控——读不到正片
        不按键直接报错，按了读不回成功也报错且监控原地不动，宿主可继续查状态。
        返回的位置是暂停态读数（冻结值），可作录制分段边界对账。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        provider = self.provider
        before = provider.read_state(page)
        before_feature = provider.feature_state(before) if before is not None else None
        if before_feature is None:
            raise CommandError(
                "feature_player_missing",
                f"No feature player to pause on the {provider.label} page.",
                {"provider": provider.id, "status": (before or {}).get("status")},
            )
        before_paused = bool(before_feature.get("paused"))
        pause_state = self._set_playback_state(page, False)
        after_paused = pause_state["ok"]
        if not after_paused:
            raise CommandError(
                "pause_not_confirmed",
                "The feature player did not confirm paused after the pause action.",
                {"before_paused": before_paused, "after_paused": after_paused,
                 "mechanism": pause_state["mechanism"]},
            )
        paused_state = provider.read_state(page)
        position_seconds = provider.time_of(paused_state)
        monitor_stopped = self.monitoring or self.state in {
            WorkerState.STARTING,
            WorkerState.INTERRUPTED_WAITING,
        }
        if monitor_stopped:
            self.stop_monitor({"keep_browser_open": True})
        self.event("playback_paused_by_host", before_paused=before_paused,
                   position_seconds=position_seconds, monitor_stopped=monitor_stopped)
        return {
            **self._browser_data(),
            "before_paused": before_paused,
            "after_paused": True,
            "position_seconds": position_seconds,
            "monitor_stopped": monitor_stopped,
        }

    def resume_playback(self, params: dict[str, Any]) -> dict[str, Any]:
        """恢复被 hold 在开头的正片（宿主录制器就绪后的放行动作）。

        只在监控生命周期内有效：``monitor/start start_mode=from_start, hold_paused=true``
        落 0 后保持暂停，宿主起录完成后调本命令恢复播放。hold 期间是合法暂停，
        恢复时复位暂停时钟与停滞基线，避免残留成 ``paused_too_long``/停滞误报。
        读不到正片不按键直接报错；恢复后等一次控件消退（恢复必唤出进度条）。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        if not self.monitoring:
            raise CommandError(
                "monitor_not_running",
                "Playback monitoring is not running; resume_playback releases a held start.",
            )
        page = self.page
        if page is None or page.is_closed():
            raise CommandError("page_not_available", "No active browser page is available.")
        provider = self.provider
        before = provider.read_state(page)
        before_feature = provider.feature_state(before) if before is not None else None
        if before_feature is None:
            raise CommandError(
                "feature_player_missing",
                f"No feature player to resume on the {provider.label} page.",
                {"provider": provider.id, "status": (before or {}).get("status")},
            )
        before_paused = bool(before_feature.get("paused"))
        # hold 期间到放行可能隔保护多秒：重新注入一次（幂等），页重挂也不会漏
        self._set_overlay_hidden(page, True)
        resume_state = self._set_seek_playback_state(page, True)
        if not resume_state["ok"]:
            raise CommandError(
                "resume_not_confirmed",
                "The feature player did not confirm playing after the resume action.",
                {"before_paused": before_paused, "mechanism": resume_state["mechanism"]},
            )
        # 第二向：`paused=false` 只代表元素承认在播，站点控制器仍可能把播放压回
        # （Disney+ pbx 实测元素 play() applied=true 且媒体不动）。放行前必须看到位置
        # 真的在推进；读不到位置（ok=None）不判失败，但证据里要能看出这是未知。
        resume_advance = self._confirm_advancing(page)
        if resume_advance.get("ok") is False:
            raise CommandError(
                "resume_not_confirmed",
                "The feature player reported playing but its position did not advance.",
                {"before_paused": before_paused, "mechanism": resume_state["mechanism"],
                 "resume_advance": resume_advance},
            )
        resumed_fade_started_at = time.monotonic()
        resumed_controls_hidden = provider.wait_controls_hidden(page)
        resumed_controls_fade_seconds = round(time.monotonic() - resumed_fade_started_at, 2)
        after = provider.read_state(page)
        position_seconds = provider.time_of(after)
        self.record.paused_since = None
        self.paused_head_samples = 0
        self.paused_notice_minute = 0
        self.element_end_samples = 0
        self.last_advance_at = time.monotonic()
        self.stall_samples = 0
        self.last_observed_status = "playing"
        self.event("playback_resumed_by_host", before_paused=before_paused,
                   position_seconds=position_seconds,
                   mechanism=resume_state["mechanism"],
                   resume_advance=resume_advance,
                   resumed_controls_hidden=resumed_controls_hidden,
                   resumed_controls_fade_seconds=resumed_controls_fade_seconds)
        return {
            **self._browser_data(),
            "resumed": True,
            "before_paused": before_paused,
            "mechanism": resume_state["mechanism"],
            "position_seconds": position_seconds,
            "resumed_controls_hidden": resumed_controls_hidden,
            "resumed_controls_fade_seconds": resumed_controls_fade_seconds,
        }

    # ---- 单集连续：片尾内部切集的识别、推导与执行（站点动作在 Provider.episodes） ----

    def _manual_intervention(self, reason: str, *,
                             event_name: str = "manual_intervention_required",
                             **context: Any) -> None:
        """统一人工处理事件：所有「程序无法安全继续」的情况都走这里。

        ``event_name`` 只给需要单发事件的场景覆盖（``no_next_episode`` →
        ``next_episode_missing``）；故障日志仍统一记 ``manual_intervention``，
        两类日志的分工不变。
        """
        self.log(f"manual intervention required: {reason}")
        self.record_fault("manual_intervention", reason=reason, **context)
        self.event(event_name, reason=reason,
                   provider=self.provider.id, episode=self._episode_state().anchor, **context)

    def _handles_episode_flow(self) -> bool:
        """片尾切集是否由该站点支持（provider 侧装了 EpisodeAdapter 才算）。"""
        return self.provider.episodes is not None

    def _episode_state(self) -> EpisodeContinuity:
        """切集状态机（站点无关）；__new__ 构造的测试路径没有 __init__，按需补建。"""
        if self.episodes is None:
            self.episodes = EpisodeContinuity()
        return self.episodes

    def _audit_aws_player_action(self, page: Page, stage: str, *,
                                 state: Any = ..., **details: Any) -> None:
        """Capture bounded diagnostics without replacing the player action's result."""
        if self.provider.id != "aws" or getattr(self, "debug_log_path", None) is None:
            return
        fields = ("size", "dur", "t", "paused", "ended", "ready", "muted", "network")

        def summarize(item: dict[str, Any]) -> dict[str, Any]:
            result = {}
            for key in fields:
                value = item.get(key)
                result[key] = value[:120] if isinstance(value, str) else (
                    value if value is None or isinstance(value, (int, float, bool)) else type(value).__name__)
            return result

        try:
            if state is ...:
                state = self.provider.read_state(page)
            page_url = safe_url(page.url)
            if page_url is not None and "@" in urlsplit(page_url).netloc:
                page_url = None
            readable = isinstance(state, dict) and "featurePlayer" in state
            snapshot: dict[str, Any] = {"url": page_url[:2048] if page_url else None,
                                        "readable": readable}
            if isinstance(state, dict):
                if not readable:
                    snapshot["state_error"] = "feature_field_missing"
                feature = self.provider.feature_state(state)
                snapshot["feature"] = summarize(feature) if isinstance(feature, dict) else None
                videos = state.get("videos")
                snapshot["video_count"] = len(videos) if isinstance(videos, list) else None
                snapshot["videos"] = [summarize(video) for video in videos[:8] if isinstance(video, dict)] \
                    if isinstance(videos, list) else None
            try:
                dom = page.evaluate(CLOSE_PLAYER_DOM_JS)
                snapshot["dom"] = ({key: dom.get(key) for key in
                                    ("activeElement", "hasFocus", "hitTarget", "visibilityState", "viewport")}
                                   if isinstance(dom, dict) else None)
            except PlaywrightError as exc:
                snapshot["dom_error"] = type(exc).__name__
            cancel = getattr(self, "cancel_requested", None)
            snapshot["cancel_requested"] = cancel.is_set() if cancel is not None else None
        except OperationCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - diagnostics must not replace the player action.
            snapshot = {"readable": None, "diagnostic_error": type(exc).__name__}
        try:
            self.debug("aws_episode_player_action", force=True,
                       session_id=getattr(self, "session_id", None),
                       advance_id=getattr(self, "_active_episode_audit_id", None), stage=stage,
                       snapshot=snapshot, **details)
        except OperationCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - a failed audit must not replace the action.
            self._last_aws_action_audit_error = type(exc).__name__

    def _playing_feature(self, page: Page) -> dict[str, Any] | None:
        """读到「正在播的正片」（长、未暂停、有画面且非静音）则返回其状态。"""
        state = self.provider.read_state(page)
        feature = self.provider.feature_state(state) if state is not None else None
        if state is None or (self.provider.id == "aws" and "featurePlayer" not in state):
            decision = "unreadable"
        elif not feature:
            decision = "no_feature"
        elif (not isinstance(feature.get("paused"), bool)
              or not isinstance(feature.get("muted"), bool)
              or not isinstance(feature.get("size"), str)):
            decision = "feature_state_unknown"
        elif feature.get("paused"):
            decision = "paused"
        elif feature.get("muted"):
            decision = "muted"
        elif (feature.get("dur") or 0) <= 300:
            decision = "duration_not_long"
        elif feature.get("size") == "0x0":
            decision = "invisible"
        else:
            decision = "playing"
        self._audit_aws_player_action(page, "playing_check", state=state, decision=decision)
        return feature if decision == "playing" else None

    def _pause_feature(self, page: Page, *, best_effort: bool = False) -> float | None:
        """暂停正片并返回暂停位置；确认失败抛 CommandError。

        ``best_effort`` 只给片尾导航前那一次防御性暂停用：片尾站点会重挂 MSE 源，
        那一刻 ``duration`` 会变回 null（实测 2026-11-18 18:48:57：同一元素 33ms 内
        从 `dur=2571/ready=4/network=2` 变成 `dur=null/ready=0/network=0/paused=true`），
        身份判据读不到正片并不等于「没停下来」。此时只要没有任何未静音的视频在播
        就视为已停；读到确实在播仍报确认失败。落地暂停不得启用。
        """
        self._audit_aws_player_action(page, "before_pause")
        try:
            control = self._set_playback_state(page, False)
        except PlaywrightError as exc:
            self._audit_aws_player_action(page, "pause_error", error_type=type(exc).__name__)
            raise
        self._audit_aws_player_action(page, "pause_result", control={
            key: control.get(key) for key in ("ok", "mechanism", "reason", "quiet_reason")})
        if not control.get("ok"):
            if best_effort and self._feature_not_playing(page):
                self._audit_aws_player_action(page, "pause_skipped", reason="feature_gone")
                return None
            raise CommandError(
                "pause_not_confirmed",
                "The feature player did not confirm paused.",
                {"mechanism": control.get("mechanism"),
                 "quiet_reason": control.get("quiet_reason")},
            )
        state = self.provider.read_state(page)
        return self.provider.time_of(state)

    def _feature_not_playing(self, page: Page) -> bool:
        """没有任何未静音的视频在播（正片已卸载/已停）；静音 hero 预告不算。

        只看 ``paused`` 会被详情页那个自动播放的静音预告挡回去（与 ``PROBE_JS``
        区分正片的依据一致）。``read_state`` 抛错时照旧上抛：读不到与读出错不能
        混为一谈——静默跳过会把一次真故障变成「已暂停」。
        """
        state = self.provider.read_state(page) or {}
        videos = state.get("videos") or []
        return not any(video.get("paused") is False and video.get("muted") is False
                       for video in videos)

    def _close_player(self, page: Page) -> None:
        """Escape 关闭播放器覆盖层，并验证正片已从 DOM 消失（0x0 或无正片）。

        只按键不够：焦点不在播放器上时 Escape/Space 都会被丢弃（见
        ``CLOSE_PLAYER_FIRST_ESCAPE_SECONDS`` 的实测依据），所以第二趟先在画面中心
        做一次真实点击把输入交给播放器再按；判据始终是轮询正片是否真的消失，
        失败时把当时的状态带出去（旧写法只留一句 message，现场无法复盘）。
        """
        attempts: list[str] = []
        close_id = str(uuid4())
        for number, (action, timeout_seconds) in enumerate((
                ("escape", CLOSE_PLAYER_FIRST_ESCAPE_SECONDS),
                ("click+escape", CLOSE_PLAYER_RETRY_TIMEOUT_SECONDS)), start=1):
            evidence = {"close_id": close_id, "attempt": number}
            if action == "click+escape":
                self._audit_aws_player_action(page, "before_click", **evidence)
                before_click = self._wait_player_closed(page, 0)
                if before_click is not False:
                    self._audit_aws_player_action(page, "before_click_check", closed=before_click, **evidence)
                    if before_click:
                        return
                    raise CommandError(
                        "player_not_closed", "The player state could not be read before clicking.",
                        {"attempts": attempts, "close_failure_reason": "close_state_unreadable",
                         **self._player_close_evidence(page)})
                try:
                    click = self._click_player_area(page)
                except PlaywrightError as exc:
                    self._audit_aws_player_action(page, "click_error", error_type=type(exc).__name__, **evidence)
                    raise
                self._audit_aws_player_action(page, "after_click", click=click, **evidence)
                closed_after_click = self._wait_player_closed(page, 0)
                self._audit_aws_player_action(page, "after_click_check", closed=closed_after_click, **evidence)
                if closed_after_click is None:
                    raise CommandError(
                        "player_not_closed", "The player state could not be read after clicking.",
                        {"attempts": [*attempts, "click"], "close_failure_reason": "close_state_unreadable",
                         **self._player_close_evidence(page)})
                if closed_after_click:
                    return
            self._audit_aws_player_action(page, "before_escape", **evidence)
            before_escape = self._wait_player_closed(page, 0)
            if before_escape is not False:
                self._audit_aws_player_action(page, "before_escape_check", closed=before_escape, **evidence)
                if before_escape:
                    return
                raise CommandError(
                    "player_not_closed", "The player state could not be read before Escape.",
                    {"attempts": attempts, "close_failure_reason": "close_state_unreadable",
                     **self._player_close_evidence(page)})
            try:
                page.keyboard.press("Escape")
            except PlaywrightError as exc:
                self._audit_aws_player_action(page, "escape_error", error_type=type(exc).__name__, **evidence)
                raise
            self._audit_aws_player_action(page, "after_escape", **evidence)
            attempts.append(action)
            started = time.monotonic()
            try:
                closed = self._wait_player_closed(page, timeout_seconds)
            except PlaywrightError as exc:
                self._audit_aws_player_action(page, "wait_error", error_type=type(exc).__name__, **evidence)
                raise
            self._audit_aws_player_action(page, "after_wait", closed=closed,
                                          timeout_seconds=timeout_seconds,
                                          elapsed_seconds=round(time.monotonic() - started, 3), **evidence)
            if closed is None:
                raise CommandError(
                    "player_not_closed", "The player state could not be read after Escape.",
                    {"attempts": attempts, "close_failure_reason": "close_state_unreadable",
                     **self._player_close_evidence(page)})
            if closed:
                return
        raise CommandError(
            "player_not_closed", "The player overlay did not close after Escape.",
            {"attempts": attempts, **self._player_close_evidence(page)})

    def _try_close_player(self, page: Page) -> dict[str, Any] | None:
        """尽力关掉播放器覆盖层；关不掉返回失败现场，不抛错。

        身份只靠详情页 DOM（``read_prime_inventory`` 不筛可见性），而识别成功后紧接着
        ``launch_selection`` 就会 ``goto(集入口?autoplay=1)``，覆盖层本来会被导航丢掉，
        所以「关不掉」不该单独判整轮失败（2026-11-14 实测：``activeElement`` 已在
        ``#dv-web-player-3``、``hasFocus=true``，两次 Escape + 画面中心点击对播放器
        均零效果，旧写法直接把 ``monitor/start`` 报成 422）。

        ``_close_player`` 的致命语义保留给片尾切集（那里不关掉就回不到季页）。
        """
        try:
            self._close_player(page)
        except CommandError as exc:
            return {"code": exc.code, "message": str(exc), "details": exc.details}
        return None

    def _wait_player_closed(self, page: Page, timeout_seconds: float) -> bool | None:
        """Return None if the last observation was unreadable, not a closed/open verdict."""
        waited = 0.0
        while True:
            state = self.provider.read_state(page)
            closed = None
            if isinstance(state, dict) and (self.provider.id != "aws" or "featurePlayer" in state):
                feature = self.provider.feature_state(state)
                if feature is None:
                    return True
                if isinstance(feature, dict) and isinstance(feature.get("size"), str):
                    closed = feature["size"] == "0x0"
                    if closed:
                        return True
            if waited >= timeout_seconds:
                return closed
            page.wait_for_timeout(CLOSE_PLAYER_POLL_MS)
            waited += CLOSE_PLAYER_POLL_MS / 1000.0

    def _click_player_area(self, page: Page) -> dict[str, Any]:
        """在画面中心做一次真实点击，返回实际坐标与是否使用了默认视口。"""
        try:
            metrics = page.evaluate(VIEWPORT_JS) or {}
        except PlaywrightError:
            metrics = {}
        has_width = isinstance(metrics.get("w"), (int, float))
        has_height = isinstance(metrics.get("h"), (int, float))
        width = metrics["w"] if has_width else 1600
        height = metrics["h"] if has_height else 900
        page.mouse.click(width / 2, height / 2)
        return {"x": width / 2, "y": height / 2, "viewport_fallback": not (has_width and has_height)}

    def _player_close_evidence(self, page: Page) -> dict[str, Any]:
        """关播放器失败时的现场：正片读数 + DOM 焦点，供失败后复盘。"""
        evidence: dict[str, Any] = {}
        try:
            state = self.provider.read_state(page)
            evidence["feature"] = self.provider.feature_state(state)
        except OperationCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - preserve the original close failure.
            evidence.update(feature=None, state_error=type(exc).__name__)
        try:
            evidence["url"] = self._debug_value(page.url, "url")
        except OperationCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - preserve the original close failure.
            evidence.update(url=None, url_error=type(exc).__name__)
        try:
            evidence["dom"] = page.evaluate(CLOSE_PLAYER_DOM_JS)
        except OperationCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - preserve the original close failure.
            evidence["dom"] = {"error": type(exc).__name__}
        return evidence

    def _episode_payload(self, landed: dict[str, Any]) -> dict[str, Any]:
        """就绪事件的公共字段：集身份 + 暂停位置 + 通用播放元数据。

        ``episode`` 保持历史键序与形状（季/集号读不到就省略键，Netflix 只有 ``detail_id``；
        例外只有季号的命名兜底，见下）；
        ``media`` 是四站同形状的描述性元数据（固定键、未知为 null），归一化在
        ``media_metadata.normalize_media``：站点模块给原文，worker 用锚点与落地时长兜底。

        **季号读不到时在载荷里兜底 1**（`EPISODE_NAMING_SEASON_FALLBACK`）：宿主的录制
        文件名是 `<名>_T%d_E%d`，没有「未知」表示（D:/look 19 条事件全成了 `T0_E0`）。
        这是**命名标签**，不是身份断言 —— 内部锚点、审计与 ``monitor_started.vod`` 仍
        保留 null，读不到的集号也不兜底（不把 0 当真实集号）。
        """
        anchor = self._episode_state().anchor
        if anchor is None or not anchor.get("detail_id"):
            raise CommandError("episode_identity_unknown", "No episode anchor is recorded.")
        season = anchor.get("season")
        if season is None:
            season = EPISODE_NAMING_SEASON_FALLBACK
        payload: dict[str, Any] = {
            "provider": self.provider.id,
            "episode": {key: value for key, value in
                        (("season", season), ("episode", anchor.get("episode")),
                         ("detail_id", anchor.get("detail_id")))
                        if value is not None},
        }
        if landed.get("position_seconds") is not None:
            payload["position_seconds"] = landed["position_seconds"]
        payload["media"] = normalize_media(
            landed.get("media"),
            content_id=anchor.get("detail_id"),
            season=season,
            episode=anchor.get("episode"),
            duration_seconds=landed.get("duration_seconds"),
            source="episode_anchor",
        )
        return payload

    def _episode_controls(self) -> EpisodeControls:
        """把 worker 的播放控制交给站点模块（页面动作的站点差异在那边）。"""
        return EpisodeControls(
            playing=self._playing_feature,
            pause=self._pause_feature,
            close_player=self._close_player,
            wait_advance=self._wait_for_advance,
            reveal=hover_visible_player,
            cancelled=self.cancel_requested.is_set,
        )

    def _finish_episode(self, snapshot: dict[str, Any] | None, *,
                        advance: bool = True) -> None:
        """片尾收口：先按原语义发 playback_ended，默认再把下一集备好。

        切集是内部行为（没有对外命令）：宿主只消费事件并 stop/start，下一集由站点
        模块（`Provider.episodes`）切过去并暂停在起点，随后发 next_episode_ready；
        下一次 monitor/start 直接续播即可。

        ``advance=False`` 用于剧末，或 AWS 未确认的片尾恢复（先通知宿主停录）。
        """
        # 正对照：无论从哪条路到达片尾（候选确认/位置到时长/站点换集），都在
        # 导航前留一句同一格式的现场，才能和“站点没连播”的那几拍直接对比
        self._episode_end_forensics("finish", snapshot, advance=advance)
        self.monitoring = False
        self.next_sample_at = None
        self.state = WorkerState.ENDED
        self._aws_media_identity = None
        # 片尾收口：下一集会暂停在起点等待宿主 stop/start，控件浮层恢复可见便于人工核对
        self._set_overlay_hidden(self.page, False)
        self.end_candidate = None
        self._clear_episode_retry()
        self.element_end_samples = 0
        if self._handles_episode_flow():
            self._episode_state().note_episode_ended()
        self._emit_observation("playback_ended", snapshot, "ended")
        if advance:
            self._prepare_next_episode()

    def _finish_series(self, snapshot: dict[str, Any] | None,
                       evidence: dict[str, Any]) -> None:
        """季末/剧末：站点自己把播放页换成了另一部剧，本剧没有下一集。

        与 ``_finish_episode`` 的区别只有一处：**不切集**。站点换来的内容不是本剧的
        下一集，把它当下一集会录错片（2026-11-22 ``D:/look``：The Beauty S1E11
        播完，站点自动播 American Horror Story，宿主录成了 ``23_T0_E0``）。
        事件面与「页面没有下一集控件」一致：``playback_ended`` +
        ``next_episode_missing{reason=no_next_episode}``，宿主按既有契约停机；
        后续 monitor/start 也原样报同一个错误码，不静默重播上一集。
        """
        previous_series = (self.record.vod.series_title
                           if self.record.vod is not None else None)
        series_evidence = evidence.get("series") or {}
        next_series = series_evidence.get("new_series")
        if next_series is None:
            # 坐标证据路径（relation=different_series）没有 series 片段
            coordinates = evidence.get("coordinates") or {}
            next_series = (coordinates.get("new") or {}).get("series")
        self._finish_episode(snapshot, advance=False)
        landing: dict[str, Any] = {}
        page = self.page
        if page is not None and not page.is_closed():
            # 站点已经在别的剧上自动播放：best-effort 暂停，别让它继续播下去。
            # 这里不是落地暂停（那个仍要求读到正片），只求「不再有未静音的播放」。
            try:
                self._pause_feature(page, best_effort=True)
            except (CommandError, PlaywrightError) as exc:
                landing["pause_error"] = exc.__class__.__name__
            landing["url"] = safe_url(page.url)
            try:
                landed_id = self._page_content_id(page)
            except PlaywrightError:
                # 换剧刚发生，页面可能还在导航：证据缺失不能把收口路径变成第二次故障。
                landed_id = None
            if landed_id:
                landing["detail_id"] = landed_id
        details = {
            "series_title": previous_series,
            "next_series_title": next_series,
            "landed": landing,
            "last_position": self.last_position,
            "last_duration": self.last_duration,
            "content_id": self.content_id,
            "evidence": evidence,
        }
        self._episode_state().note_blocked("no_next_episode", details)
        self._manual_intervention("no_next_episode",
                                  event_name="next_episode_missing", **details)

    def _clear_episode_retry(self) -> None:
        self._episode_retry = None

    def _episode_retry_due_at(self) -> float | None:
        state = getattr(self, "_episode_retry", None)
        if not isinstance(state, dict):
            return None
        next_at = state.get("next_at")
        return float(next_at) if isinstance(next_at, (int, float)) else None

    def _schedule_episode_retry(self, code: str, details: dict[str, Any],
                                *, pause_at_start: bool) -> bool:
        """暂时性切集失败排下一次重试；首次失败后最多 5 轮，间隔 5/10/20/40/60 秒。"""
        if code not in EPISODE_ADVANCE_TRANSIENT_CODES:
            return False
        # AWS 旧的恢复任务自带 3 次/150 秒总预算，不能再叠一层，以免突破既有契约。
        if getattr(self, "aws_episode_recovery", None) is not None:
            return False
        state = getattr(self, "_episode_retry", None)
        if not isinstance(state, dict):
            state = {"attempts": 0, "pause_at_start": pause_at_start}
            self._episode_retry = state
        attempt = state.get("attempts", 0)
        if attempt >= len(EPISODE_ADVANCE_RETRY_DELAYS_SECONDS):
            return False
        delay = EPISODE_ADVANCE_RETRY_DELAYS_SECONDS[attempt]
        state["attempts"] = attempt + 1
        state["last_delay"] = delay
        state["last_code"] = code
        state["last_details"] = details
        state["pause_at_start"] = pause_at_start
        state["next_at"] = time.monotonic() + delay
        self._audit_episode_lifecycle(
            "episode_advance_retry_scheduled", session_id=self.session_id,
            retry=state["attempts"], delay_seconds=delay, code=code,
            next_at_in_seconds=delay)
        return True

    def _emit_episode_advance_failure(self, exc: CommandError) -> None:
        """切集最终失败（不再重试）时上报一条人工事件；保留既有保留键清洗规则。"""
        details = dict(exc.details)
        conflicts = {key: details.pop(key) for key in
                     ("reason", "provider", "episode", "event_name", "event", "name")
                     if key in details}
        if conflicts:
            if "error_detail_conflicts" in details:
                conflicts["error_detail_conflicts"] = details.pop("error_detail_conflicts")
            details["error_detail_conflicts"] = conflicts
        event_name = ("next_episode_missing" if exc.code == "no_next_episode"
                      else "manual_intervention_required")
        self._manual_intervention(exc.code, event_name=event_name, **details)

    def _prepare_next_episode(self, *, stop_side: bool = False) -> None:
        """片尾那一拍就切集：成功则下一集已就绪并暂停在起点。

        暂时性页面/清单失败按 5/10/20/40/60 秒排重试（由核心循环的定时器触发，
        不占住宿主 stop 的 HTTP 响应）；stop 再次到达时取消标记会让正在执行的
        尝试立即让位，下一次 stop/start 仍可继续待办的切集。
        """
        if not self._handles_episode_flow() or self.page is None or self.page.is_closed():
            return
        state = getattr(self, "_episode_retry", None)
        pause_at_start = bool(state.get("pause_at_start", True)) if isinstance(state, dict) else True
        previous = getattr(self, "_defer_episode_failure", False)
        self._defer_episode_failure = True
        try:
            try:
                self._advance_episode(self.page, pause_at_start=pause_at_start)
            except CommandError:
                raise
            except PlaywrightError as exc:
                details: dict[str, Any] = {"error": exc.__class__.__name__}
                if self._schedule_episode_retry("inventory_unreadable", details,
                                               pause_at_start=pause_at_start):
                    return
                self._clear_episode_retry()
                # 保留页面访问失败的证据；AWS 恢复还需通知等待 next_episode_ready 的宿主。
                self.debug("episode_advance_failed", code="inventory_unreadable",
                           error=exc.__class__.__name__)
                if self.aws_episode_recovery is not None:
                    details["episode_recovery"] = self.aws_episode_recovery.evidence()
                    self._manual_intervention("inventory_unreadable", **details)
                self._episode_state().note_blocked("inventory_unreadable", details)
        except OperationCancelled:
            # 宿主在片尾 stop/close（两者都预先置 cancel_requested）：切集让位，
            # 下一次 monitor/start 的 _take_episode_flow 会补做。
            self.log("stop-side episode advance cancelled; the next monitor/start will finish it"
                     if stop_side else
                     "episode advance cancelled by stop_monitor; the next monitor/start will finish it")
        except CommandError as exc:
            if self._schedule_episode_retry(exc.code, exc.details,
                                            pause_at_start=pause_at_start):
                return
            self._clear_episode_retry()
            self._emit_episode_advance_failure(exc)
            self._episode_state().note_blocked(exc.code, exc.details)
        else:
            self._clear_episode_retry()
        finally:
            self._defer_episode_failure = previous

    def _service_episode_retry(self, now: float | None = None) -> bool:
        """核心循环到点触发一次重试；返回是否执行了一次尝试。"""
        state = getattr(self, "_episode_retry", None)
        if not isinstance(state, dict):
            return False
        current = time.monotonic() if now is None else now
        next_at = state.get("next_at")
        if not isinstance(next_at, (int, float)) or current < next_at:
            return False
        if self.cancel_requested.is_set():
            # 新 stop/close 命令刚入队但还没执行：稍后再看，避免空转。
            state["next_at"] = current + 0.25
            return False
        if not self._handles_episode_flow() or self.page is None or self.page.is_closed():
            self._clear_episode_retry()
            return False
        if not self._episode_state().needs_advance():
            self._clear_episode_retry()
            return False
        self._prepare_next_episode()
        return True

    def _take_episode_flow(self, page: Page) -> bool:
        """monitor/start 侧兜底：片尾那次切集被打断时在这里补做。

        返回 True 表示页面已被导航到下一集入口，调用方必须重读页面事实。
        """
        if not self._handles_episode_flow() or not self._episode_state().needs_advance():
            return False
        self._clear_episode_retry()
        blocked = self._episode_state().blocked_error()
        if blocked is not None:
            code, details = blocked
            raise CommandError(
                code,
                "The next episode could not be prepared after the previous one ended.",
                details,
            )
        self._advance_episode(page, pause_at_start=False)
        return True

    def _selection_anchor(self, selection: dict[str, Any] | None) -> str | None:
        """把起播时的选择转成「片尾反查清单用」的集锚点。

        ``entry_url`` 是 hero 反查出来的集入口地址（最直接）；补做完切集的分支会把
        ``entry_url`` 置空、只留落地集 ID，此时用 ``/detail/<id>``——
        ``pv_episodes.entry_detail_id`` 只看路径里的 ``detail/<id>`` 段，不要求绝对地址。
        """
        if not selection:
            return None
        entry_url = selection.get("entry_url")
        if isinstance(entry_url, str) and entry_url:
            return entry_url
        detail_id = selection.get("detail_id")
        return f"/detail/{detail_id}" if detail_id else None

    def _audit_episode_lifecycle(self, event: str, **data: Any) -> None:
        try:
            self.debug(event, force=True, **data)
        except OperationCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - audit failure must not replace playback errors.
            self._last_episode_lifecycle_audit_error = type(exc).__name__

    def _begin_aws_episode_recovery(self, *, confirmed: bool) -> None:
        self.aws_episode_recovery = AwsEpisodeRecovery(confirmed, {
            "current_entry_url": self.started_episode_entry_url,
            "started_label": self.started_episode_label,
            "season_url": self.season_url,
            "detail_url": self.detail_url,
            "target_url": self.target_url,
        })

    def _recover_aws_episode(self, page: Page, task: AwsEpisodeRecovery) -> dict[str, Any]:
        if task.deadline is None:
            task.deadline = time.monotonic() + AWS_RECOVERY_SECONDS
        deadline = task.deadline

        def check() -> bool:
            if self.cancel_requested.is_set():
                raise OperationCancelled()
            if time.monotonic() >= deadline:
                raise CommandError("episode_recovery_timeout", "Episode recovery time budget expired.")
            if page.is_closed():
                raise CommandError("page_not_available", "The episode page was closed.")
            return False

        controls = replace(self._episode_controls(), cancelled=check,
                           wait_advance=lambda p: self._wait_for_advance(p, page_only=True,
                                                                         checkpoint=check))
        try:
            while len(task.history) < AWS_RECOVERY_ATTEMPTS:
                check()
                attempt = {"attempt": len(task.history) + 1,
                           "stage": "prepare" if task.target is None else "launch"}
                task.history.append(attempt)
                try:
                    if task.target is None:
                        target = pv_episodes.prepare_next_target(page, controls, **task.source)
                        if not target.get("detail_id") or not host_belongs_to(self.provider, target["entry_url"]):
                            raise CommandError("invalid_entry_url", "The target has no usable Prime episode entry.")
                        task.target = target
                    check()
                    attempt["stage"] = "launch"
                    landed = pv_episodes.launch_next_target(page, controls, task.target, pause=True)
                    if landed["anchor"]["detail_id"] != task.target["detail_id"]:
                        raise CommandError("episode_landing_mismatch", "Landed on a different episode.",
                                           {"landed_detail_id": landed["anchor"]["detail_id"]})
                    check()
                    attempt["result"] = "verified"
                    return landed
                except OperationCancelled:
                    attempt["result"] = "cancelled"
                    raise
                except PlaywrightTimeout as exc:
                    error = CommandError("episode_page_timeout", "Episode page action timed out.",
                                         {"error": type(exc).__name__})
                except PlaywrightError as exc:
                    error = CommandError("episode_page_error", "Episode page action failed.",
                                         {"error": type(exc).__name__})
                except CommandError as exc:
                    error = exc
                    # 清单空时无法反查一个已保存的集入口，不能等同于没有起播身份。
                    if (exc.code == "episode_identity_unknown" and exc.details.get("entries") == []
                            and task.source.get("current_entry_url")):
                        error = CommandError("inventory_incomplete", "Episode entries are not loaded.", exc.details)
                attempt["result"] = error.code
                self._audit_episode_lifecycle("aws_episode_recovery_attempt", **task.evidence())
                if (len(task.history) == AWS_RECOVERY_ATTEMPTS or error.code not in {
                        "inventory_incomplete", "inventory_unreadable", "episode_page_timeout",
                        "playback_did_not_advance", "pause_not_confirmed"}):
                    raise error
            # 最后一次主动尝试被 stop 打断：不得给补做另发三次额度。
            raise CommandError("episode_recovery_exhausted", "All recovery attempts were used.")
        except CommandError as exc:
            raise CommandError(exc.code, str(exc), {**exc.details, "episode_recovery": task.evidence()}) from exc

    def _run_queued_aws_recovery(self, task: AwsEpisodeRecovery) -> None:
        task.queued = False
        if (task is not self.aws_episode_recovery or self.cancel_requested.is_set()
                or self._episode_state().blocked_error() is not None):
            return
        try:
            if self.page is None or self.page.is_closed():
                raise CommandError("page_not_available", "The episode page was closed.")
            self._prepare_next_episode()
        except Exception as exc:  # noqa: BLE001 - queued page work must not kill the core thread.
            code = exc.code if isinstance(exc, CommandError) else "episode_recovery_failed"
            details = {"episode_recovery": task.evidence(), "error_type": type(exc).__name__}
            self._episode_state().note_blocked(code, details)
            self._manual_intervention(code, **details)
        finally:
            self._publish_browser_state()

    def _advance_episode(self, page: Page, *, pause_at_start: bool) -> dict[str, Any]:
        """片尾切集：页面动作交站点模块（Provider.episodes），这里只管状态机与事件。

        站点模块只抛 ``CommandError``（含 ``no_next_episode`` / ``inventory_unreadable`` /
        ``episode_landing_mismatch`` 等）；这里统一发 ``manual_intervention_required``，
        唯一例外是 ``no_next_episode`` 单发 ``next_episode_missing``（宿主不必再解 reason），
        失败不做自动回滚，错误码留给下一次 ``monitor/start`` 原样报出。
        """
        adapter = self.provider.episodes
        if adapter is None:
            raise CommandError(
                "episode_flow_not_supported",
                f"{self.provider.label} does not implement automatic next-episode playback.",
                {"provider": self.provider.id},
            )
        # 切集是监控拍/stop 内的后台动作，除事件外没有其它落点；不写调试日志的话，
        # 失败只能靠猜（实测 Carrie 一轮：debug 日志里完全看不到切集做到哪一步）。
        advance_id = str(uuid4())
        self._audit_episode_lifecycle("episode_advance_started", advance_id=advance_id,
                   session_id=self.session_id, pause_at_start=pause_at_start,
                   previous_id=self.content_id, season_url=self.season_url,
                   detail_url=self.detail_url)
        self._active_episode_audit_id = advance_id
        try:
            if self.aws_episode_recovery is not None:
                landed = self._recover_aws_episode(page, self.aws_episode_recovery)
            else:
                landed = adapter.advance(
                    page, self._episode_controls(), pause=pause_at_start,
                    previous_id=self.content_id, season_url=self.season_url,
                    detail_url=self.detail_url, target_url=self.target_url,
                    started_label=getattr(self, "started_episode_label", None),
                    current_entry_url=getattr(self, "started_episode_entry_url", None),
                )
            self._verify_landed_series(landed)
        except CommandError as exc:
            self._audit_episode_lifecycle("episode_advance_failed", advance_id=advance_id,
                       session_id=self.session_id, code=exc.code, details=exc.details)
            if not getattr(self, "_defer_episode_failure", False):
                self._emit_episode_advance_failure(exc)
            raise
        except Exception as exc:  # noqa: BLE001 - record the boundary and propagate the original error.
            self._audit_episode_lifecycle("episode_advance_aborted", advance_id=advance_id,
                       session_id=self.session_id, error_type=type(exc).__name__)
            raise
        finally:
            self._active_episode_audit_id = None
        self._audit_episode_lifecycle("episode_advance_landed", advance_id=advance_id,
                   session_id=self.session_id, anchor=landed.get("anchor"),
                   url=safe_url(page.url), mechanism=landed.get("mechanism"),
                   clicked=landed.get("clicked"), range=landed.get("range"),
                   range_note=landed.get("range_note"),
                   inventory=landed.get("inventory"),
                   # 落地坐标读数的证据：读不到季集时靠它区分「标题栏没挂载」
                   # 与「读到了但解析不出」（D:/look 19 条全 null 时日志里看不出原因）
                   vod=landed.get("vod"), vod_evidence=landed.get("vod_evidence"))
        # 元素位置/时长是分段级：落地事件的内容位置与整集时长只能取站点进度条。
        # 站点进度读不到时对于这类站点必须留 None（事件省略该键），不能拿元素
        # 分段值冒充整集；其他站点保持原行为。换集落点是一次事件，允许 reveal。
        site = self._content_progress(page, reveal=True)
        site_read = site is not None and bool(site.get("mounted"))
        if site_read:
            seconds = site.get("seconds")
            maximum = site.get("max_seconds")
            if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
                landed["position_seconds"] = round(float(seconds), 2)
            if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
                landed["duration_seconds"] = float(maximum)
        if self.provider.landing_position is not None:
            if not site_read:
                landed["position_seconds"] = None
                landed["duration_seconds"] = None
        elif landed.get("duration_seconds") is None:
            landed["duration_seconds"] = self._episode_duration(page)
        self._episode_state().note_advanced(landed["anchor"], paused=pause_at_start)
        # 新集的锚点就是下一次片尾的「刚播完的集」：不刷新的话连切两集会拿旧集推导
        self.started_episode_entry_url = landed["anchor"].get("entry_url")
        self.detail_url = safe_url(page.url)
        self.content_id = self._page_content_id(page)
        if self.state is WorkerState.ENDED:
            self.state = WorkerState.BROWSER_OPEN
        # 只有「片尾自备下一集」才发事件（此时正片暂停在起点）；start 侧补做不发，
        # 因为调用方就在那次 start 里，monitor_started 就是就绪信号。
        if pause_at_start:
            payload = self._episode_payload(landed)
            if self.aws_episode_recovery is not None:
                payload["episode_recovery"] = self.aws_episode_recovery.evidence()
                self.aws_episode_recovery = None
            self.event("next_episode_ready", **payload)
        return landed

    def _verify_landed_series(self, landed: dict[str, Any]) -> None:
        """落地校验（第二道网）：站点换来的内容必须还是同一部剧。

        只在声明了 ``landed_series_check`` 的站点启用：

        - ``disneyplus``：剧名来自 ``document.title``。实机（2026-11-22 ``D:/look``）：
          The Beauty S1E11 播完，站点自动跳到 American Horror Story；判定层若没读到
          剧名，这里用落地读到的 ``media.series_title`` 拦住，不发 next_episode_ready。
        - ``netflix``：剧名来自元数据树 ``video.title``。实机（2026-11-22，
          ``tools/probe_netflix_series_title.py``）：同剧连续 3 集、控件收回/唤出
          两种状态共 12 次读数逐字一致；零动作 9/9 可读；API 与 DOM 前缀 8/8 相同。

        判定顺序：剧名归一化后相同 ⇒ 放行；不同时看坐标——**坐标邻接（同季 E+1 /
        跨季首集）就信坐标**，剧名装饰差异不能把正常下一集误判成换剧；坐标读不到或
        非邻接才按 ``no_next_episode`` 收口。任一侧剧名读不到也放行（未知 ≠ 换剧）。
        站点模块此时已按 ``pause`` 把新内容暂停在起点。
        """
        if not self.provider.landed_series_check:
            return
        previous = self.record.vod.series_title if self.record.vod is not None else None
        media_raw = landed.get("media")
        media = media_raw if isinstance(media_raw, dict) else {}
        current = media.get("series_title")
        if not isinstance(previous, str) or not previous.strip():
            return
        if not isinstance(current, str) or not current.strip():
            return
        if _normalized_series(previous) == _normalized_series(current):
            return
        anchor_raw = landed.get("anchor")
        anchor = anchor_raw if isinstance(anchor_raw, dict) else {}
        old_season = self.record.vod.season if self.record.vod is not None else None
        old_episode = self.record.vod.episode if self.record.vod is not None else None
        new_season = anchor.get("season")
        if new_season is None:
            new_season = media.get("season")
        new_episode = anchor.get("episode")
        if new_episode is None:
            new_episode = media.get("episode")
        adjacent = coordinates_adjacent(old_season, old_episode,
                                         new_season, new_episode)
        if adjacent is True:
            # 坐标已证明是下一集：剧名差异按装饰噪音处理，不拦。
            return
        raise CommandError(
            "no_next_episode",
            "The next content belongs to a different series.",
            {"expected_series_title": previous,
             "landed_series_title": current,
             "expected_series_key": _normalized_series(previous),
             "landed_series_key": _normalized_series(current),
             "expected_detail_id": self.content_id,
             "landed_detail_id": anchor.get("detail_id"),
             "expected_coordinates": [old_season, old_episode],
             "landed_coordinates": [new_season, new_episode],
             "coordinates_adjacent": adjacent,
             "landed_entry_url": safe_url(str(anchor.get("entry_url") or "")) or None,
             "mechanism": landed.get("mechanism")},
        )

    def _page_content_id(self, page: Page) -> str | None:
        """当前页面的内容身份（仅声明了 ``content_identity`` 的站点，如 Netflix）。"""
        identity_of = self.provider.content_identity
        if identity_of is None:
            return None
        return identity_of(self.provider.read_state(page))

    def _episode_duration(self, page: Page) -> float | None:
        """刚落地的这一集时长（秒）；读不到返回 None（不填 0）。

        站点字段名不同（Prime ``dur`` / media 探针 ``duration``），统一经
        ``provider.duration_of`` 抹平。Disney+ 这里是**元素分段时长**，不是整集；
        worker 在 ``_advance_episode`` 会用站点进度条的 ``aria-valuemax`` 覆盖。
        """
        try:
            state = self.provider.read_state(page)
        except PlaywrightError:
            return None
        feature = self.provider.feature_state(state) if state is not None else None
        if not feature or feature.get("size") == "0x0":
            return None
        return self.provider.duration_of(feature)

    def _episode_end_forensics(self, phase: str, snapshot: dict[str, Any] | None,
                               **extra: Any) -> None:
        """片尾取证（只读、强制落盘）：回答「站点这次为什么没有连播」。

        实测背景（2026-12，``C:/Users/admin/Downloads/aws``）：站点偶尔不把 hero
        主按钮翻到下一集，连播因此没发生，而当时的日志只能证明 hero 没翻。这里补三
        类当时缺失的事实：页面可见性/焦点、hero 文案（每次候选探一句，形成时间序列）、
        以及塌缩前后发起过的请求摘要。

        ``force=True``：开关关着也要落盘，否则下一次事故还是只能靠人工重跑。
        没有调试日志路径的稀疏构造（离线测试）直接跳过，不为取证改变任何判定。
        """
        if not getattr(self, "debug_log_path", None):
            return
        page = getattr(self, "page", None)
        page_state: dict[str, Any] = {"ok": False, "error": "no_page"}
        if page is not None:
            try:
                closed = bool(page.is_closed())
            except Exception:  # noqa: BLE001 - 稀疏构造的假 page 没有这个方法
                closed = False
            if not closed:
                page_state = read_forensics(page)
        ring = getattr(self, "recent_requests", None)
        requests = ring.snapshot(time.monotonic()) if ring is not None else []
        self.debug(
            "episode_end_forensics", force=True, phase=phase, page=page_state,
            requests=requests, request_count=len(requests),
            player=self.provider.feature_state(snapshot),
            **extra)

    def _end_candidate_tick(self, snapshot: dict[str, Any] | None, *, reason: str) -> bool:
        """片尾候选：正片消失/不可见时，先确认是否已进入预期下一集。

        实测（2026-11-13，aws「La lista final」T2 E2）：最后一拍正片 ``t=3402.70``、
        ``duration=3408`` 仍在播，下一拍站点已把播放器收起（``0x0``、``t=0``、
        ``paused=true``），``ended`` 与 ``t>=duration-1`` 都落在两拍之间；
        旧逻辑连数三拍 ``feature_player_missing`` 就升级 ``playback_stalled``，
        ``playback_ended`` 永远发不出去。

        所以这一拍不再直接计停滞，而是问站点自己的内库：「现在在播的是不是预期的
        下一集」（``confirm_swap``，只读）。

        - 确认 → 按片尾收口（发 ``playback_ended``）；
        - 本季没有下一集且在片尾窗口内 → 同样按片尾收口；
        - 片尾窗口内 hero 仍停在刚播完的这一集、清单里有下一集 → 等到
          ``END_CANDIDATE_SELF_ADVANCE_SECONDS`` 再按片尾收口（自己切，不吃 3 次额度）；
        - 其余确认不了且额度未尽 → 留在候选，下拍再试（不计停滞）；
        - 额度用尽 → 清候选、返回 False，由调用方按原逻辑计拍并升级（不猜）。

        纯内部状态：不发新事件，心跳 status 仍用旧值；转换记录进调试日志（``force=True``，
        开不开 ``/v1/debug`` 都落盘）。
        """
        if not self.provider.end_candidate or self.end_candidate_exhausted:
            return False
        page = self.page
        if page is None or page.is_closed():
            return False
        candidate = self.end_candidate
        if candidate is None:
            candidate = {
                "reason": reason,
                "entered_at": utc_now(),
                "entered_monotonic": time.monotonic(),
                "attempts": 0,
                "last_position": self.last_position,
                "last_duration": self.last_duration,
                "url": safe_url(page.url),
            }
            self.end_candidate = candidate
            self.debug("ending_candidate_entered", force=True,
                       session_id=self.session_id, reason=reason,
                       last_position=self.last_position,
                       last_duration=self.last_duration,
                       started_label=self.started_episode_label,
                       url=candidate["url"])
        adapter = self.provider.episodes
        confirm = getattr(adapter, "confirm_swap", None) if adapter is not None else None
        if confirm is None:
            # 没有确认手段就不要反复进候选（每次都会无果而终，还拖慢停滞升级）
            self.end_candidate_exhausted = True
            self._end_candidate_finish("ending_candidate_unconfirmed",
                                       {"confirm_reason": "no_confirm_hook"})
            return False
        candidate["attempts"] += 1
        try:
            options = {"allow_range_switch": False} if reason == "stale_content_error_at_end" else {}
            verdict = confirm(page, season_url=self.season_url,
                              detail_url=self.detail_url, target_url=self.target_url,
                              started_label=self.started_episode_label,
                              current_entry_url=getattr(self, "started_episode_entry_url", None),
                              **options)
        except PlaywrightError as exc:
            verdict = {"confirmed": False, "reason": "inventory_unreadable",
                       "error": exc.__class__.__name__}
        # 每次候选探都留一句现场：hero 文案 + 可见性/焦点 + 最近请求，
        # 让“站点到底翻了没有、翻了多久”变成可读序列（成功/失败采用同一格式）
        self._episode_end_forensics(
            "candidate", snapshot,
            attempts=candidate["attempts"],
            confirm_reason=verdict.get("reason"),
            recorded=verdict.get("recorded"),
            expected=verdict.get("expected"),
            current=verdict.get("current"),
            hero_label=verdict.get("hero_label"),
            episode_complete=verdict.get("episode_complete"),
            next_started=verdict.get("next_started"),
            next_available=verdict.get("next_available"),
            last_position=candidate.get("last_position"),
            last_duration=candidate.get("last_duration"))
        if verdict.get("confirmed"):
            self._end_candidate_finish(
                "ending_candidate_confirmed",
                {"attempts": candidate["attempts"],
                 "confirm_reason": verdict.get("reason"),
                 "recorded": verdict.get("recorded"),
                 "expected": verdict.get("expected"),
                 "current": verdict.get("current")})
            if reason == "stale_content_error_at_end":
                self._begin_aws_episode_recovery(confirmed=True)
            self._finish_episode(snapshot)
            return True
        if self._end_candidate_episode_complete(verdict, snapshot):
            # 本集已结束（播放器收起 + 终态重看按钮 + 最后健康位置在片尾窗口内），
            # 但站点没有自动开始下一集：独立收口并主动进入下一集准备。
            self._end_candidate_finish(
                "ending_candidate_episode_ended",
                {"attempts": candidate["attempts"],
                 "confirm_reason": verdict.get("reason"),
                 "recorded": verdict.get("recorded"),
                 "expected": verdict.get("expected"),
                 "current": verdict.get("current"),
                 "hero_label": verdict.get("hero_label"),
                 "next_started": bool(verdict.get("next_started")),
                 "next_available": bool(verdict.get("next_available"))})
            if reason == "stale_content_error_at_end":
                self._begin_aws_episode_recovery(confirmed=True)
            self._finish_episode(snapshot)
            return True
        if self._end_candidate_settles_episode(verdict):
            self._end_candidate_finish(
                "ending_candidate_no_next_episode",
                {"attempts": candidate["attempts"],
                 "confirm_reason": verdict.get("reason"),
                 "recorded": verdict.get("recorded"),
                 "hydration": verdict.get("hydration")})
            if reason == "stale_content_error_at_end":
                self._begin_aws_episode_recovery(confirmed=True)
            self._finish_episode(snapshot)
            return True
        waited = self._end_candidate_self_advance_wait(verdict)
        if waited is not None and waited >= END_CANDIDATE_SELF_ADVANCE_SECONDS:
            # 站点没连播，但清单里的下一集是明确的：自己切，不再升成停滞。
            # stale_content_error 那条路仍由调用方按 advance=False 收口，不在这里导航。
            self._end_candidate_finish(
                "ending_candidate_self_advance",
                {"attempts": candidate["attempts"],
                 "waited_seconds": round(waited, 3),
                 "confirm_reason": verdict.get("reason"),
                 "recorded": verdict.get("recorded"),
                 "expected": verdict.get("expected"),
                 "current": verdict.get("current")})
            self._finish_episode(snapshot)
            return True
        if (waited is None
                and candidate["attempts"] >= END_CANDIDATE_MAX_ATTEMPTS):
            self.end_candidate_exhausted = True
            self._end_candidate_finish(
                "ending_candidate_unconfirmed",
                {"attempts": candidate["attempts"],
                 "confirm_reason": verdict.get("reason"),
                 "expected": verdict.get("expected"),
                 "current": verdict.get("current"),
                 "page_detail_id": verdict.get("page_detail_id")})
            return False
        # 还在额度内：只记一条可关的探针，不刷强制日志
        self.debug("ending_candidate_probe", session_id=self.session_id,
                   attempts=candidate["attempts"],
                   confirm_reason=verdict.get("reason"))
        return True

    def _end_candidate_in_end_window(self) -> bool:
        """候选记下的最后一条健康拍是否落在片尾窗口内。"""
        candidate = self.end_candidate or {}
        position = candidate.get("last_position")
        duration = candidate.get("last_duration")
        for value in (position, duration):
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return False
        return duration > 0 and position >= duration - EPISODE_END_WINDOW_SECONDS

    def _end_candidate_episode_complete(self, verdict: dict[str, Any],
                                        snapshot: dict[str, Any] | None) -> bool:
        """终态页面独立证明本集已播完（不依赖下一集是否已自动开始）。

        必须同时满足：站点确认链已识别刚播完的集并给出终态证据（重看按钮
        ``Ver de nuevo`` 等）、最后健康位置/时长在片尾窗口内、且没有媒体错误或
        会打断播放的媒体网络失败。``network_failures`` 里的非媒体取消
        （2026-12-17 South of Hell T1 E6：片尾 ``2467.69/2470``、按钮
        ``Ver de nuevo``、期望 E7，但 24 分钟前一条遥测 ``ERR_ABORTED`` 仍在
        环里）不否定片尾；那种失败 ``_has_media_network_failure`` 为假。
        真实丢播放器（无终态证据或离片尾很远）仍走原停滞升级。
        """
        if not verdict.get("episode_complete") or verdict.get("next_started"):
            return False
        if not self._end_candidate_in_end_window():
            return False
        if self._has_media_network_failure() or self.provider.player_error(snapshot):
            return False
        return True

    @staticmethod
    def _episode_coordinate(payload: Any) -> tuple[int, int] | None:
        """确认结论里的季/集。缺字段或类型不对就当未知，不猜。"""
        if not isinstance(payload, dict):
            return None
        season = payload.get("season")
        episode = payload.get("episode")
        if (isinstance(season, bool) or isinstance(episode, bool)
                or not isinstance(season, int) or not isinstance(episode, int)):
            return None
        return season, episode

    def _end_candidate_site_stayed(self, verdict: dict[str, Any]) -> bool:
        """片尾窗口内，hero 仍停在刚播完的这一集，且清单给出了不同的下一集。

        2026-12-06 T4 E40：播放器在 ``1434.91/1436`` 后收成 ``0x0``，
        ``confirm_swap`` 三次都是 ``hero_mismatch``（期望 E41，hero 仍是 E40）。
        这是站点没连播，不是跳到了别的集。hero 指向其他集、或离片尾还远，都不算。
        """
        if verdict.get("reason") != "hero_mismatch":
            return False
        if (self.end_candidate or {}).get("reason") == "stale_content_error_at_end":
            return False
        if not self._end_candidate_in_end_window():
            return False
        recorded = self._episode_coordinate(verdict.get("recorded"))
        current = self._episode_coordinate(verdict.get("current"))
        expected = self._episode_coordinate(verdict.get("expected"))
        return (recorded is not None and current == recorded
                and expected is not None and expected != recorded)

    def _end_candidate_self_advance_wait(self, verdict: dict[str, Any]) -> float | None:
        """该自己切下一集时返回已经等了多少秒；其他现场返回 None（继续吃 3 次额度）。"""
        if not self._end_candidate_site_stayed(verdict):
            return None
        entered = (self.end_candidate or {}).get("entered_monotonic")
        if not isinstance(entered, (int, float)) or isinstance(entered, bool):
            return None
        return max(0.0, time.monotonic() - entered)

    def _end_candidate_settles_episode(self, verdict: dict[str, Any]) -> bool:
        """候选确认不到、但本集确实已播完（本季没有下一集）时收口成片尾。

        实测 2026-12-04（F-039，``Downloads/aws``，DOM S2E8）：站点播完最后一集后
        收起播放器，本季清单只有 8 集、没有 E+1，``confirm_swap`` 只能报
        ``next_not_listed``。旧逻辑把这种「本站没有下一集」当成「没连播」，候选额度
        用尽后 2 秒（媒体身份跟踪把采样压到 1 秒）就升级 ``playback_stalled``，宿主再
        按中断把整集重录一遍（F-035 同签名）。

        判据只用候选自己记下的最后一条健康拍 + 这次确认结论：

        - ``reason == next_not_listed``：清单已注水且 ``compute_next`` 说本季没有 E+1
          （区间覆盖 E+1 却没读到的情况是 ``inventory_incomplete``，不在这里）；
        - 最后健康位置在 ``EPISODE_END_WINDOW_SECONDS`` 片尾窗口内。

        媒体错误不用再查：``monitor_tick`` 在分派到候选之前就以 ``media_error`` 升级。
        收口后照常走 ``_finish_episode``：跨季由 ``advance_episode`` 导航下一季，
        没有下一集则由它报 ``no_next_episode``（单发 ``next_episode_missing``）。
        """
        if verdict.get("reason") != "next_not_listed":
            return False
        return self._end_candidate_in_end_window()

    def _end_candidate_finish(self, event: str, evidence: dict[str, Any]) -> None:
        """候选状态收口：先写一条强制日志，再清状态（保证日志与后续事件可对账）。"""
        candidate = self.end_candidate or {}
        payload = {"reason": candidate.get("reason"),
                   "entered_at": candidate.get("entered_at"),
                   "attempts": candidate.get("attempts"),
                   "last_position": candidate.get("last_position"),
                   "last_duration": candidate.get("last_duration")}
        payload.update(evidence)
        self.debug(event, force=True, session_id=self.session_id, **payload)
        self.end_candidate = None

    def _episode_replaced(self, snapshot: dict[str, Any] | None) -> bool:
        """【已由 playback_transitions.derive 取代，仅因 tests/test_playback_worker_protocol.py
        直接调用而保留（EpisodeReplacedTest）】原语义：

        站点自己把内容换成了另一集（不是我们切的），且上一拍确实已接近片尾。
        实测 Netflix 的无缝连播在片尾前约 25 秒就自动切到下一集，所以「位置到达时长」
        永远等不到；不认这个信号的话，切集后位置从 0 重新计数，旧位置又很大，会被
        “未推进”一直逼到 ``playback_stalled`` 把监控停掉。

        反过来，上一拍离片尾还很远时不能这么判：那是用户中途换了内容，属于中断。
        两条判据：

        - **已知时长**（Prime / Netflix / HBO）：上一拍位置在片尾窗口内；
        - **时长读不到的非单调站点**（Disney+ 的元素 ``duration`` 是 MSE 分段、
          整集时长在站点进度条）：新内容从片头起播（位置 ≤
          ``EPISODE_START_WINDOW_SECONDS``）就是“播放器换了一条内容”的播放侧签名。它无法区分“站点自动连播”与“用户手动换片”——
          后者的代价是被当成切集接管（暂停在新内容起点并发 ``next_episode_ready``），
          而按旧逻辑会升级成 ``page_navigated`` 中断并由恢复流程导航回**已播完的那一集**。
        """
        identity_of = self.provider.content_identity
        if identity_of is None or not self.content_id:
            return False
        current = identity_of(snapshot)
        if current is None or current == self.content_id:
            return False
        near_end = (
            self.last_position is not None
            and self.last_duration is not None
            and self.last_position >= self.last_duration - EPISODE_END_WINDOW_SECONDS
        )
        if near_end:
            return True
        if self.provider.monotonic_position:
            return False
        position = self.provider.time_of(snapshot)
        return bool(
            position is not None
            and position <= EPISODE_START_WINDOW_SECONDS
            and self.last_position is not None
            and self.last_position > EPISODE_START_WINDOW_SECONDS
        )

    def _recover_swapped_episode(self, snapshot: dict[str, Any] | None, *,
                                 position: float | None,
                                 duration: float | None) -> None:
        """「换了内容但无法确认」的恢复入口：确认是站点连播就并入片尾流程。

        确认是**只读**的（清单锚点与 hero 都在播放器覆盖层底下，不必关播放器），
        由 ``EpisodeAdapter.confirm_swap`` 提供（目前仅 aws 有季页清单可查；
        netflix/disneyplus 的身份在 URL、hbo 无切集流程，没有确认手段）。
        确认成功 ⇒ ``_finish_episode``（``playback_ended`` → 切集 →
        ``next_episode_ready``，与正常片尾同一流程）；确认失败 ⇒ 人工事件，
        绝不静默继续录，也不走 ``_escalate``（那会写旧剧集的恢复目标并触发
        宿主自动重试回旧剧集 —— 方向就错了）。
        """
        page = self.page
        if page is None or page.is_closed():
            return
        adapter = self.provider.episodes
        confirm = getattr(adapter, "confirm_swap", None) if adapter is not None else None
        if confirm is None:
            self._content_change_manual(snapshot, position=position, duration=duration,
                                        confirm={"reason": "unsupported_for_provider"})
            return
        try:
            verdict = confirm(page, season_url=self.season_url,
                              detail_url=self.detail_url, target_url=self.target_url,
                              started_label=self.started_episode_label,
                              current_entry_url=getattr(self, "started_episode_entry_url", None))
        except PlaywrightError as exc:
            self._content_change_manual(snapshot, position=position, duration=duration,
                                        confirm={"reason": "inventory_unreadable",
                                                 "error": exc.__class__.__name__})
            return
        if verdict.get("confirmed"):
            self.debug("content_swap_confirmed", recorded=verdict.get("recorded"),
                       expected=verdict.get("expected"), current=verdict.get("current"))
            self._finish_episode(snapshot)
            return
        self._content_change_manual(snapshot, position=position, duration=duration,
                                    confirm=verdict)

    def _content_change_manual(self, snapshot: dict[str, Any] | None, *,
                               position: float | None, duration: float | None,
                               confirm: dict[str, Any] | None) -> None:
        """「换了内容且无法确认是站点连播」的收口：停监控 + 人工事件 + 挡下一次 start。

        ``note_episode_ended`` + ``note_blocked`` 让下一次 ``monitor/start`` 原样报
        ``content_changed_unconfirmed``（与切集失败同一契约：不静默重播上一集，
        人工确认后重开会话）。
        """
        self.monitoring = False
        self.next_sample_at = None
        self.state = WorkerState.ENDED
        # 换内容无法确认：人工接管，控件浮层必须恢复可见
        self._set_overlay_hidden(self.page, False)
        evidence = {
            "last_position": self.last_position,
            "last_duration": self.last_duration,
            "position": position,
            "duration": duration,
            "url": safe_url(self.page.url) if self.page else None,
            "confirm": confirm or {},
        }
        self._episode_state().note_episode_ended()
        self._episode_state().note_blocked("content_changed_unconfirmed", evidence)
        self.debug("content_change_unconfirmed", **evidence)
        self._manual_intervention("content_changed_unconfirmed", **evidence)

    @staticmethod
    def _ordinary_stop(params: Any, session_id: str | None) -> bool:
        """Only identical, keep-open stops targeting the validated live session qualify."""
        if (not isinstance(params, dict)
                or not params.keys() <= {"session_id", "keep_browser_open"}
                or params.get("keep_browser_open", True) is not True):
            return False
        requested = params.get("session_id")
        return (isinstance(session_id, str) and bool(session_id)
                and (requested is None or (isinstance(requested, str)
                                            and requested in ("", session_id))))

    def request_shutdown_cancellation(self) -> None:
        """Keep shutdown cancellation active until the worker exits."""
        lock = getattr(self, "_stop_coordination_lock", None)
        if lock is None:
            self._shutdown_requested = True
            self.cancel_requested.set()
            return
        with lock:
            self._shutdown_requested = True
            self._cancel_generation += 1
            self._mutation_generation += 1
            if self._active_stop is not None:
                self._active_stop["duplicates_allowed"] = False
            self.cancel_requested.set()

    def _enqueue_command(self, command: dict[str, Any],
                         item: CommandEnvelope | StdioCommand) -> None:
        """Order pre-cancellation and queue insertion together across both transports."""
        method = command.get("method")
        lock = getattr(self, "_stop_coordination_lock", None)
        if lock is None:  # Compatibility with lightweight __new__ test workers.
            if method in ("stop_monitor", "reset_monitor", "pause_playback",
                          "close_browser", "shutdown"):
                self.cancel_requested.set()
            self.commands.put(item)
            return
        with lock:
            active = self._active_stop
            params = command.get("params", {})
            controls = ("stop_monitor", "reset_monitor", "pause_playback",
                        "close_browser", "shutdown")
            valid = isinstance(params, dict)
            if valid and method in controls and method != "shutdown":
                requested = params.get("session_id")
                valid = self.context is None or not requested or requested == self.session_id
                if method == "stop_monitor":
                    valid = valid and isinstance(params.get("keep_browser_open", True), bool)
            duplicate = (valid and active is not None and active["duplicates_allowed"]
                         and method == "stop_monitor"
                         and self._ordinary_stop(params, active["session_id"]))
            read_only = isinstance(method, str) and method in READ_ONLY_METHODS
            if valid and not duplicate and not read_only:
                self._mutation_generation += 1
                if active is not None:
                    # An intervening mutation may start a new lifecycle or close
                    # the session before a later stop reaches the core thread.
                    active["duplicates_allowed"] = False
            if valid and not duplicate and method in controls:
                self._cancel_generation += 1
                self.cancel_requested.set()
            if method in ("stop_monitor", "start_playback_monitor"):
                item.cancel_generation = self._cancel_generation
            if method == "stop_monitor":
                item.mutation_generation = self._mutation_generation
            self.commands.put(item)

    @contextlib.contextmanager
    def _track_stop(self, params: dict[str, Any]) -> Any:
        """Publish a validated stop only for its execution, never across sessions."""
        lock = getattr(self, "_stop_coordination_lock", None)
        if lock is None:
            yield None
            return
        marker = None
        with lock:
            executing = self._executing_stop
            generation = self._cancel_generation if executing is None else executing[0]
            if executing is not None and self._ordinary_stop(params, self.session_id):
                marker = {"session_id": self.session_id,
                          "duplicates_allowed": executing[1] == self._mutation_generation}
                self._active_stop = marker
        try:
            yield generation
        finally:
            if marker is not None:
                with lock:
                    if self._active_stop is marker:
                        self._active_stop = None

    def _consume_stop_cancellation(self, generation: int | None) -> bool:
        """Do not clear a newer pause/close/other stop just before preparation."""
        lock = getattr(self, "_stop_coordination_lock", None)
        if lock is None:
            if getattr(self, "_shutdown_requested", False):
                return False
            self.cancel_requested.clear()
            return True
        with lock:
            if self._shutdown_requested or generation != self._cancel_generation:
                return False
            self.cancel_requested.clear()
            return True

    def stop_monitor(self, params: dict[str, Any]) -> dict[str, Any]:
        """停止监控生命周期：置 cancel_requested 并回 BROWSER_OPEN 态，已结束则保留 ENDED；
        keep_browser_open=False 时连浏览器一并关闭。返回是否此前确在监控中。

        宿主「片尾立即 stop」接线（playback_ended → monitor/stop → 等 next_episode_ready
        → monitor/start）的补做点：片尾切集在 monitor_tick 里发起，会被这次 stop 的
        cancel_requested 打断；若不在这里补做，next_episode_ready 就永远不发，等它才
        start 的宿主与 Agent 互相等待（实测 2026-11 Carrie：切集被 stop 让位后停摆）。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        keep_browser_open = params.get("keep_browser_open", True)
        if not isinstance(keep_browser_open, bool):
            raise CommandError("invalid_keep_browser_open", "keep_browser_open must be a boolean.")
        with self._track_stop(params) as generation:
            was_monitoring = self.monitoring or self.state in {
                WorkerState.STARTING,
                WorkerState.INTERRUPTED_WAITING,
            }
            # Consume only this stop's pre-cancellation; a newer tracked request must remain visible.
            page = None
            prepare = False
            if (keep_browser_open and self._handles_episode_flow()
                    and self._episode_state().needs_advance()
                    and self._episode_state().blocked_error() is None):
                page = self.page
                if self.aws_episode_recovery is None and (page is None or page.is_closed()):
                    page = self.context.pages[0] if self.context.pages else None
                if page is not None or self.aws_episode_recovery is not None:
                    prepare = self._consume_stop_cancellation(generation)
            if not prepare:
                self.cancel_requested.set()
                self._clear_episode_retry()
            self.monitoring = False
            self.next_sample_at = None
            self.stall_samples = 0
            self._aws_media_identity = None
            # 监控结束：控件浮层恢复可见（浏览器保持打开的人工阶段需要它）
            overlay = self._set_overlay_hidden(self.page, False)
            if self.state is not WorkerState.ENDED:
                self.state = WorkerState.BROWSER_OPEN
            self.debug("monitor_stopped", was_monitoring=was_monitoring,
                       keep_browser_open=keep_browser_open, overlay=overlay)
            self.event("monitor_stopped", was_monitoring=was_monitoring, keep_browser_open=keep_browser_open)
            if not keep_browser_open:
                self._close_browser(reason="stop_monitor_requested_close", emit_event=True)
            elif prepare and self.aws_episode_recovery is not None:
                # 等 stop 返回再在同一核心线程执行，不让多轮起播占住宿主的 HTTP 请求。
                task = self.aws_episode_recovery
                if not task.queued:
                    task.queued = True
                    self.commands.put(task)
            elif prepare and getattr(self, "_episode_retry", None) is not None:
                # 暂时性失败已经有重试计划：stop 只负责消费取消标记并立即返回，
                # 剩余退避由核心循环按 next_at 继续（不占住宿主的 HTTP 超时）。
                pass
            elif prepare and not self.cancel_requested.is_set():
                self._prepare_next_episode(stop_side=True)
            return {**self._browser_data(), "was_monitoring": was_monitoring,
                    "keep_browser_open": keep_browser_open}

    def reset_monitor(self, params: dict[str, Any]) -> dict[str, Any]:
        """人工换内容前的状态重置：停监控、把播放监控状态机清回起点，浏览器与页面保持原样。

        与 ``stop_monitor`` 的区别：**不补做片尾切集**（那会把页面导回旧内容），
        并且清空本会话的播放状态（待办/基线/锚点/恢复目标）。下一次 ``monitor/start``
        因此从当前页面重新起录。它是 ``blocked`` 闸唯一的会话内出口：宿主声明“我在人工
        换内容”，worker 不需要猜；平台自动切内容的场景没人调它，所以仍被原样挡住。

        任何阶段都可调用（``browser_open`` / ``starting`` / ``monitoring`` /
        ``interrupted_waiting`` / ``ended``）；``starting`` 时会先取消那次 start
        （与 ``monitor/stop`` 同一套预取消），重复调用幂等。
        """
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        was_monitoring = self.monitoring or self.state in {
            WorkerState.STARTING,
            WorkerState.INTERRUPTED_WAITING,
        }
        was_state = _state_name(self.state)
        episodes = self._episode_state()
        cleared = {
            # 被清掉的那条待办：下一次 start 不再报它，证据只能靠这里留
            "blocked": ({"code": episodes.blocked["code"],
                         "details": episodes.blocked["details"]}
                        if episodes.blocked is not None else None),
            "episode_pending": {"ended": episodes.ended, "prepared": episodes.prepared},
            "content_id": self.content_id,
            "detail_url": self.detail_url,
            "target_url": self.target_url,
            "season_url": self.season_url,
        }
        # 和 stop 一样先置取消标记：进行中的 start 会在下一个检查点退出（start_cancelled），
        # 否则 reset 与那次 start 会相互覆盖状态
        self.cancel_requested.set()
        self.monitoring = False
        self.next_sample_at = None
        self._set_overlay_hidden(self.page, False)
        self.state = WorkerState.BROWSER_OPEN
        episodes.reset()
        self._clear_episode_retry()
        self.aws_episode_recovery = None
        self._aws_media_identity = None
        self.season_url = None
        self.started_episode_label = None
        self.started_episode_entry_url = None
        self.content_id = None
        self.record = PlaybackRecord()
        self.end_candidate = None
        self.end_candidate_exhausted = False
        self.element_end_samples = 0
        self.last_observed_status = None
        self.last_content_notice = None
        self.last_healthy_aws_message = None
        self.paused_notice_minute = 0
        self.stall_samples = 0
        self.last_advance_at = time.monotonic()
        self.recovery_history = []
        self._clear_network_failures()
        self.detail_url = None
        self.target_url = None
        self.fullscreen_restore_attempts = 0
        # 持久化事实也要清：不放弃恢复目标的话，下一次 start 会按旧中断导航回旧剧
        cleared["recovery_target"] = self.recovery_store.dismiss_recovery(
            provider=self.provider.id, viewing_profile=self._viewing_profile())
        self.recovery_store.clear_monitor()
        url = None
        if self.page is not None:
            try:
                url = safe_url(self.page.url)
            except PlaywrightError:
                # 页面已被人工关掉：证据缺失不能把重置变成半截失败
                url = None
        self.debug("monitor_reset", force=True, was_state=was_state,
                   was_monitoring=was_monitoring, cleared=cleared, url=url)
        self.event("monitor_reset", was_monitoring=was_monitoring,
                   was_state=was_state, cleared=cleared)
        return {**self._browser_data(), "was_monitoring": was_monitoring,
                "was_state": was_state, "cleared": cleared}

    def close_browser(self, params: dict[str, Any]) -> dict[str, Any]:
        """校验 session_id 后关闭浏览器会话并发出 browser_closed 事件。"""
        self._require_context()
        requested_session = params.get("session_id")
        if requested_session and requested_session != self.session_id:
            raise CommandError("unknown_session", "session_id does not match the active browser session.")
        session_id = self.session_id
        self._close_browser(reason="close_browser_requested", emit_event=True)
        return {"session_id": session_id, "state": self.state.value, "browser_open": False}

    def health(self) -> dict[str, Any]:
        """返回健康检查信息：协议版本、状态机、Playwright 就绪情况、
        各 provider 公开字段、可选浏览器与窗口模式。"""
        return {
            "protocol": PROTOCOL_VERSION,
            "state": self.state.value,
            "playwright_ready": self.playwright is not None,
            "provider": self.provider.id,
            "providers": provider_public_fields(),
            "browser_choices": list(BROWSER_CHOICES),
            "launch_modes": list(LAUNCH_MODES),
        }

    def process_command(self, command: dict[str, Any]) -> dict[str, Any]:
        """在唯一 Playwright 线程执行一条 transport-neutral 命令。"""
        request_id = command.get("request_id")
        try:
            method = command.get("method")
            params = command.get("params", {})
            if not isinstance(method, str):
                raise CommandError("invalid_command", "method must be a string.")
            if not isinstance(params, dict):
                raise CommandError("invalid_command", "params must be an object.")
            methods = {
                "health": self.health,
                "get_debug_settings": self.get_debug_settings,
                "set_debug": lambda: self.set_debug(params),
                "open_browser": lambda: self.open_browser(params),
                "get_browser_state": lambda: self.get_browser_state(params),
                "start_playback_monitor": lambda: self.start_playback_monitor(params),
                "get_playback_state": lambda: self.get_playback_state(params),
                "seek_to_start": lambda: self.seek_to_start(params),
                "set_fullscreen": lambda: self.set_fullscreen(params),
                "pause_playback": lambda: self.pause_playback(params),
                "resume_playback": lambda: self.resume_playback(params),
                "stop_monitor": lambda: self.stop_monitor(params),
                "reset_monitor": lambda: self.reset_monitor(params),
                "close_browser": lambda: self.close_browser(params),
                "shutdown": self._shutdown_command,
            }
            handler = methods.get(method)
            if handler is None:
                raise CommandError("unknown_method", f"Unknown method: {method}")
            return self._result_payload(request_id, ok=True, data=handler())
        except CommandError as exc:
            return self._result_payload(request_id, ok=False, error=exc)
        except PlaywrightError as exc:
            self.log(traceback.format_exc())
            return self._result_payload(
                request_id,
                ok=False,
                error=CommandError("playwright_error", exc.__class__.__name__),
            )
        except Exception as exc:  # noqa: BLE001 - every transport needs a JSON error at this process boundary.
            self.log(traceback.format_exc())
            return self._result_payload(
                request_id,
                ok=False,
                error=CommandError("worker_error", exc.__class__.__name__),
            )

    def dispatch(self, command: dict[str, Any], *, queued: StdioCommand | None = None) -> None:
        """JSON Lines adapter: process then publish its response on stdout.

        stdin 适配器：处理命令并把结果以一行 JSON 写到 stdout 协议通道；命令审计
        把来源计为 ``stdio``（与 HTTP 适配器的 ``client`` 区分开）。
        """
        self.emit(self._execute_command(
            command, queued_at=None, client="stdio", state_before=getattr(self, "state", None),
            cancel_generation=None if queued is None else queued.cancel_generation,
            mutation_generation=None if queued is None else queued.mutation_generation))

    def submit(self, command: dict[str, Any], timeout_seconds: float,
               *, client: str | None = None,
               on_result: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """HTTP adapter: queue work and wait without touching Playwright from its request thread.

        HTTP 适配器：runtime 未就绪直接返回 worker_not_ready；stop_monitor 预先
        置取消标记以便打断进行中的启动；命令入队后在回执队列上限时等待，超时
        返回 operation_timeout。请求线程全程不触碰 Playwright。

        入队时刻、来源与入队前状态随信封带去核心线程，命令审计靠它们说清
        「stop 是何时到的、前面压着哪条命令」。超时那一条在这里就地记（命令
        还没被执行，核心线程无权替它写）。``on_result`` 是超时之后真实结果的
        出口（对账方靠它把请求从 "执行中" 转成 "已完成"），正常路径也会调一次。
        """
        if not self.runtime_ready.is_set():
            return self._result_payload(
                command.get("request_id"),
                ok=False,
                error=CommandError("worker_not_ready", "Playwright runtime has not started."),
            )
        # Admission and later validation must see the same stop parameters even
        # if a Python caller retains and mutates its input while waiting.
        if command.get("method") == "stop_monitor":
            command = copy.deepcopy(command)
        reply: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        envelope = CommandEnvelope(
            command=command, reply=reply, queued_at=time.monotonic(), client=client,
            state_before=_state_name(getattr(self, "state", None)),
            queued_behind=self.commands.qsize(), on_result=on_result,
        )
        self._enqueue_command(command, envelope)
        try:
            return reply.get(timeout=timeout_seconds)
        except queue.Empty:
            envelope.timed_out = True
            self._log_timeout_stack(command.get("method"))
            self.record_request(command.get("method"), command.get("params"), ok=False,
                                error={"code": "operation_timeout"},
                                queued_at=envelope.queued_at, started_at=None,
                                queued_behind=envelope.queued_behind, client=client,
                                state_before=envelope.state_before,
                                state_after=getattr(self, "state", None), timed_out=True,
                                request_id=command.get("request_id"))
            return self._result_payload(
                command.get("request_id"),
                ok=False,
                error=CommandError("operation_timeout", "The automation command did not finish before its timeout."),
            )

    def _execute_envelope(self, envelope: CommandEnvelope) -> dict[str, Any]:
        """HTTP 命令的信封分支：带上入队上下文执行，回执给 ``submit`` 的等待者。"""
        return self._execute_command(
            envelope.command, queued_at=envelope.queued_at, client=envelope.client,
            state_before=envelope.state_before, queued_behind=envelope.queued_behind,
            timed_out=envelope.timed_out, cancel_generation=envelope.cancel_generation,
            mutation_generation=envelope.mutation_generation,
        )

    def _audit_window(self, key: tuple[Any, ...], window_seconds: float = 1.0) -> int | None:
        """只读命令失败的审计限速：可写时返回被压掉的条数，窗口内重复返回 None。

        宿主能把同一个失败轮询成每秒几十条（实测 2026-11-12 的 TargetClosed 自旋），
        而首先要保住的是其它命令的审计行。被压掉的条数不会丢：下一条可写记录带
        ``suppressed``。改状态的命令永远不过这道闸。
        """
        windows = getattr(self, "_audit_windows", None)
        if windows is None:
            windows = self._audit_windows = {}
        now = time.monotonic()
        last_at, suppressed = windows.get(key, (0.0, 0))
        if now - last_at < window_seconds:
            windows[key] = (last_at, suppressed + 1)
            return None
        windows[key] = (now, 0)
        return suppressed

    def _execute_command(self, command: dict[str, Any], *, queued_at: float | None,
                         client: str | None, state_before: Any,
                         queued_behind: int = 0, timed_out: bool = False,
                         cancel_generation: int | None = None,
                         mutation_generation: int | None = None) -> dict[str, Any]:
        """执行一条命令并写命令审计：改状态的命令成功也记，只读轮询只在失败时记。"""
        started_at = time.monotonic()
        previous_stop = getattr(self, "_executing_stop", None)
        previous_start = getattr(self, "_executing_start_generation", None)
        self._executing_stop = ((cancel_generation, mutation_generation)
                                if command.get("method") == "stop_monitor"
                                and cancel_generation is not None and mutation_generation is not None
                                else None)
        self._executing_start_generation = (cancel_generation
                                            if command.get("method") == "start_playback_monitor" else None)
        try:
            result = self.process_command(command)
        finally:
            self._executing_stop = previous_stop
            self._executing_start_generation = previous_start
        self._publish_browser_state()
        method = command.get("method")
        ok = bool(result.get("ok"))
        if ok and method in READ_ONLY_METHODS:
            return result
        error = result.get("error") or {}
        suppressed = 0
        if method in READ_ONLY_METHODS:
            window = self._audit_window((method, error.get("code"), "poll"))
            if window is None:
                return result
            suppressed = window
        self.record_request(method, command.get("params"), ok=ok, error=error,
                            queued_at=queued_at, started_at=started_at,
                            queued_behind=queued_behind, client=client,
                            state_before=state_before, state_after=getattr(self, "state", None),
                            timed_out=timed_out, suppressed=suppressed,
                            request_id=command.get("request_id"))
        if not ok:
            self.record_fault("command_failed", method=method, client=client,
                              request_id=command.get("request_id"),
                              error=error.get("code"), message=error.get("message"),
                              details=error.get("details"), timed_out=timed_out,
                              suppressed=suppressed, state_before=_state_name(state_before))
        return result

    def _log_timeout_stack(self, method: Any) -> None:
        """命令超时：把核心线程当前的调用栈写进 stderr、调试日志与故障日志。

        ``operation_timeout`` 只是症状：线程卡在某个 Playwright 调用里时，任何日志都写
        不出来（命令、事件、调试都在那一帧之后），错误 details 也没有信息。这里用
        ``sys._current_frames`` 读出那一帧，不打断它，只在超时那一刻留下唯一的证据 ——
        否则现场只剩“超时了”这一个事实，无法定位到具体调用。
        """
        frame = sys._current_frames().get(self.thread_ident) if self.thread_ident else None
        stack = "".join(traceback.format_stack(frame)) if frame is not None else "<no frame>"
        self.log(f"command {method} timed out; worker thread stack:\n{stack}")
        self.debug("command_timeout_stack", force=True, method=method,
                   stack=stack.splitlines())
        self.record_fault("command_timeout", method=method, stack=stack.splitlines()[-20:])

    def _shutdown_command(self) -> dict[str, Any]:
        """shutdown 命令实现：置 running=False 令主循环退出，并关闭浏览器。"""
        session_id = self.session_id
        self.running = False
        self._close_browser(reason="shutdown_requested", emit_event=True)
        return {"session_id": session_id, "state": self.state.value}

    def _reader(self) -> None:
        """stdin 读取线程：逐行解析 JSON 命令入队（非法行发 _invalid_json 占位），
        stop_monitor 预先置取消标记；stdin 关闭时投递 None 哨兵触发停机。"""
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                command = json.loads(line)
            except json.JSONDecodeError:
                self.commands.put({"_invalid_json": True})
                continue
            if isinstance(command, dict):
                self._enqueue_command(command, StdioCommand(command))
            else:
                self.commands.put({"_invalid_json": True})
        self.commands.put(None)

    def _install_thread_excepthook(self) -> None:
        """把线程未捕获异常的 traceback 落进调试日志（保留默认 stderr 行为）。

        默认 hook 只写 stderr，而冻结成 exe 后 stderr 是宿主的管道：宿主不落盘就等于
        现场全丢（实测 2026-11-12 片尾切集那次，调试日志里只剩 ``command_timeout_stack``
        的 ``<no frame>``，traceback 无处可查）。
        """
        previous = threading.excepthook

        def hook(args: Any) -> None:
            try:
                trace = "".join(traceback.format_exception(
                    args.exc_type, args.exc_value, args.exc_traceback))
                self.debug("thread_exception", force=True,
                           thread=getattr(args.thread, "name", None),
                           error=getattr(args.exc_type, "__name__", None),
                           traceback=trace.splitlines()[-20:])
                self.record_fault("thread_exception",
                                  thread=getattr(args.thread, "name", None),
                                  error=getattr(args.exc_type, "__name__", None),
                                  traceback=trace.splitlines()[-20:])
            except Exception:  # noqa: BLE001 - hook 自己抛错会盖掉原始异常
                pass
            previous(args)

        threading.excepthook = hook

    def run(self, *, read_stdin: bool = True) -> int:
        """核心线程主循环：启动 Playwright（失败序列化 startup_error 后返回 1），
        可选启动 stdin 读取线程，然后按「下一次采样时间 vs 队列超时」驱动——
        队列为空且到点时执行 monitor_tick，否则处理命令/信封/协议错误。
        退出时保证关闭浏览器、停止 Playwright 并清理就绪事件。
        """
        self.thread_ident = threading.get_ident()
        self._install_thread_excepthook()
        # 进程重启标记：日志被外部截断/轮转时，这是唯一能把“这份文件属于哪次进程”
        # 对齐到时间轴的一行（实测 2026-11-12 日志被重启清空，事后无法判断断点）。
        self.debug("worker_start", force=True, frozen=bool(getattr(sys, "frozen", False)),
                   log_dir=str(getattr(self, "debug_log_path", None)),
                   log_root=str(getattr(self, "log_root", None)),
                   log_segment_started_at=getattr(self, "log_segment_started_at", None),
                   requests_log_path=str(getattr(self, "requests_log_path", None)),
                   faults_log_path=str(getattr(self, "faults_log_path", None)))
        try:
            self.start_runtime()
            self.runtime_ready.set()
        except Exception as exc:  # noqa: BLE001 - startup failures must be serialized for the C++ host.
            self.startup_error = exc.__class__.__name__
            self.runtime_ready.set()
            self.log(traceback.format_exc())
            self.record_fault("worker_start_failed", error=exc.__class__.__name__,
                              traceback=traceback.format_exc().splitlines()[-20:])
            self.emit(
                {
                    "type": "event",
                    "event": "worker_start_failed",
                    "error": {"code": "startup_error", "message": exc.__class__.__name__},
                }
            )
            return 1

        if read_stdin:
            reader = threading.Thread(target=self._reader, name="json-lines-reader", daemon=True)
            reader.start()
        try:
            next_snapshot_at = time.monotonic() + 5.0
            while self.running:
                now = time.monotonic()
                timeout = max(0.0, next_snapshot_at - now)
                if self.monitoring and self.next_sample_at is not None:
                    timeout = min(timeout, max(0.0, self.next_sample_at - now))
                overlay_delay = self._seconds_until_overlay_refresh(now)
                if overlay_delay is not None:
                    timeout = min(timeout, overlay_delay)
                retry_at = self._episode_retry_due_at()
                if retry_at is not None:
                    timeout = min(timeout, max(0.0, retry_at - now))
                try:
                    command = self.commands.get(timeout=timeout)
                except queue.Empty:
                    now = time.monotonic()
                    if self.monitoring and self.next_sample_at is not None and now >= self.next_sample_at:
                        self._safe_monitor_tick()
                    if now >= next_snapshot_at:
                        next_snapshot_at = time.monotonic() + 5.0
                        if self.context is not None:
                            try:
                                self._browser_data()
                            except PlaywrightError as exc:
                                self.log(f"browser snapshot refresh failed: {exc.__class__.__name__}")
                    self._refresh_overlay_if_due(time.monotonic())
                    try:
                        self._service_episode_retry(now)
                    except Exception as exc:  # noqa: BLE001 - a retry must not kill the core loop
                        self.debug("episode_retry_error", force=True,
                                   error=type(exc).__name__)
                        self._clear_episode_retry()
                        details = {"error": type(exc).__name__}
                        self._episode_state().note_blocked("episode_recovery_failed", details)
                        self._manual_intervention("episode_recovery_failed", **details)
                    continue
                if command is None:
                    self.log("stdin closed; shutting down")
                    self.running = False
                    continue
                if isinstance(command, AwsEpisodeRecovery):
                    self._run_queued_aws_recovery(command)
                    continue
                if isinstance(command, CommandEnvelope):
                    result = self._execute_envelope(command)
                    command.reply.put(result)
                    if command.on_result is not None:
                        try:
                            command.on_result(result)
                        except Exception as exc:  # noqa: BLE001 - 回写失败不能影响后续命令
                            self.debug("envelope_result_callback_failed", force=True,
                                       error=type(exc).__name__)
                    continue
                if isinstance(command, StdioCommand):
                    self.dispatch(command.command, queued=command)
                    continue
                if command.get("_invalid_json"):
                    self.emit(
                        {
                            "type": "event",
                            "event": "protocol_error",
                            "error": {"code": "invalid_json", "message": "Each command must be one JSON object."},
                        }
                    )
                    continue
                self.dispatch(command)
        finally:
            self._close_browser(reason="worker_exit", emit_event=False)
            if self.playwright is not None:
                self.playwright.stop()
                self.playwright = None
            self.runtime_ready.clear()
            self.log("Worker stopped")
        return 0


def parse_args() -> argparse.Namespace:
    """解析命令行；强制要求 --stdio，保持 JSON Lines 运行方式的显式性。"""
    parser = argparse.ArgumentParser(description="Prime Video JSON Lines automation worker")
    parser.add_argument("--stdio", action="store_true", required=True,
                        help="Use stdin/stdout for the JSON Lines protocol.")
    return parser.parse_args()


def main() -> int:
    """命令行入口：以真实 stdout/stderr 运行 Worker 主循环。"""
    parse_args()
    return PlaybackWorker(sys.stdout, sys.stderr).run()


if __name__ == "__main__":
    raise SystemExit(main())
