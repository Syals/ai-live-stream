"""实测 Netflix「静默恢复播放」的可行路径：哪些方法能起播且不唤出进度条。

背景：`monitor/start start_mode=from_start` 的收敛序列在恢复播放时先试静默路径
（对正片 ``<video>`` 调 ``play()``，零输入事件），失败才退回原生
``mouse.move`` + ``Space``（`agent/providers.py:_set_playing_quiet`）。Netflix 上
「恢复之后进度条还亮着」被怀疑与站点的播放控制方式有关，但仓库里没有任何 Netflix
的静默恢复实测记录（事件日志里也没有 ``resume_mechanism`` 的实测值）。

本探针把「恢复」拆成互相独立的方法，每个方法都从**同一个基线**开始：

    正片在播 → 元素级 ``pause()`` 暂停（零输入）→ 等控件自然收回（纯 DOM 轮询）
    → 只执行该方法 → 在窗口内读 ``paused`` / 位置 / 控件是否再现 / 各发生时刻

方法（``--list`` 可列）：

    m1  element_play          生产路径本身：``provider.set_playing_quiet(page, True)``
    m2  element_play_retry    ``play()`` 后仍暂停就再 ``play()``（最多 3 次，间隔 300ms）
    m3  element_play_ready    等到 ``!seeking && readyState>=3`` 再 ``play()``
    m4  muted_play            ``muted=true`` → ``play()`` → 400ms 后还原音量/静音位
    m5  zero_volume_play      ``volume=0`` → ``play()`` → 400ms 后还原
    m6  synthetic_click       对站点自己的播放按钮做 JS ``click()``（无指针位移）
    m7  media_session         ``navigator.mediaSession.playbackState = 'playing'``
    m8  player_app_api        Netflix 自己的 playerApp ``videoPlayer.play()``
    m9  pause_only            对照：只做暂停，看暂停本身会不会唤出控件
    m10 native_space          对照：真实指针位移 + 原生 ``Space``（预期唤出控件）

两个对照不能省：m9 证明「暂停后控件能收回」（否则后面的 appeared 判据没有基线），
m10 证明 DOM 探针在「有控件」一侧没有坏（否则 m1-m8 的 appeared=false 不可信）。

判据全部走 CDP 数值与纯 DOM 探针；DRM 画面是黑帧，不做截图/像素判断。**测量期间
除方法自身外不产生任何输入**（不移动指针、不按键），位置与 paused 只读采样。
不修改页面源码、不注入行为脚本：m6-m8 只是调用站点自己的按钮/对象，结果里如实标注。

用法：
  python tools/probe_netflix_silent_resume.py --url "https://www.netflix.com/watch/<id>"
  python tools/probe_netflix_silent_resume.py --list
  python tools/probe_netflix_silent_resume.py --url ... --methods m1,m4,m10 --json shots/netflix-silent.json
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import feature_video, identify, read_player, set_media_playing
from providers import Provider, get_provider
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

DEFAULT_URL = "https://www.netflix.com/watch/81023598"
BROWSE_URL = "https://www.netflix.com/browse"
# 正片判据沿用 media_probe 的时长门槛（Netflix 的预览片只有几十秒）
FEATURE_MIN_SECONDS = 300.0
# 控件是否再现的采样步长（纯 DOM 探针，零输入）
POLL_MS = 200
# 等控件自然收回的上限：超过就记 baseline_visible=true（站点在暂停态也常显）
FADE_TIMEOUT_SECONDS = 20.0


def feature_frame(page: Page, feature: dict[str, Any]):
    """正片所在 frame（``media_probe`` 用 index 标记；越界退回主文档）。"""
    index = feature.get("frame")
    frames = page.frames
    if isinstance(index, int) and 0 <= index < len(frames):
        return frames[index]
    return page.main_frame


# 只碰正片元素本身：选择规则与 media_probe.MEDIA_SET_JS 同源（时长池 + size 钉住）
ELEMENT_JS = r"""async ([mode, size, prev]) => {
  const list = [];
  const seen = new Set();
  const walk = (node) => {
    for (const v of node.querySelectorAll('video')) if (!list.includes(v)) list.push(v);
    for (const el of node.querySelectorAll('*')) {
      if (el.shadowRoot && !seen.has(el.shadowRoot)) { seen.add(el.shadowRoot); walk(el.shadowRoot); }
    }
  };
  walk(document);
  const dur = (v) => (v.duration && isFinite(v.duration) ? v.duration : 0);
  let pool = list.filter((v) => dur(v) > 300);
  if (!pool.length) pool = list.filter((v) => !v.muted && dur(v) > 0);
  if (size) {
    const exact = list.filter((v) => `${v.clientWidth}x${v.clientHeight}` === size);
    if (exact.length) pool = exact;
  }
  if (!pool.length) return {found: 0, reason: 'no_media_element'};
  const target = pool.reduce((a, b) => (dur(b) > dur(a) ? b : a));
  const note = (extra) => ({
    found: pool.length, paused: target.paused, t: Number(target.currentTime.toFixed(3)),
    ready: target.readyState, muted: target.muted, volume: target.volume,
    seeking: target.seeking, ...extra,
  });
  let error = null;
  try {
    if (mode === 'play') {
      const pending = target.play();
      if (pending && typeof pending.then === 'function') {
        pending.then(() => {}, (e) => { error = String((e && e.name) || e); });
      }
    } else if (mode === 'pause') {
      target.pause();
    } else if (mode === 'muted_play') {
      const saved = {muted: target.muted, volume: target.volume};
      target.muted = true;
      const pending = target.play();
      if (pending && typeof pending.then === 'function') {
        pending.then(() => {}, (e) => { error = String((e && e.name) || e); });
      }
      return note({applied: !target.paused, saved, error});
    } else if (mode === 'zero_volume_play') {
      const saved = {muted: target.muted, volume: target.volume};
      target.volume = 0;
      const pending = target.play();
      if (pending && typeof pending.then === 'function') {
        pending.then(() => {}, (e) => { error = String((e && e.name) || e); });
      }
      return note({applied: !target.paused, saved, error});
    } else if (mode === 'restore_audio') {
      if (prev) { target.muted = Boolean(prev.muted); target.volume = Number(prev.volume); }
    }
  } catch (e) { error = String((e && e.name) || e); }
  return note({applied: mode === 'pause' ? target.paused : !target.paused, error});
}"""

# 站点自己的播放按钮：JS click 不产生指针位移（与原生 mouse.click 不同）
CONTROL_CLICK_JS = r"""() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const button = document.querySelector('[data-uia="control-play"]');
  const candidates = [...document.querySelectorAll('button, [role=button]')].filter(visible);
  const semantic = candidates.filter((el) => {
    const text = `${el.getAttribute('data-uia') || ''} ${el.getAttribute('aria-label') || ''} ${el.textContent || ''}`;
    return /play|reproducir|reanudar|continuar|播放|播放下一集/i.test(text)
      && !/pause|pausar|暂停|预告|trailer|compartir/i.test(text);
  });
  const target = button || semantic[0] || null;
  if (!target) return {clicked: false, reason: 'no_play_control', candidates: candidates.length};
  const label = `${target.getAttribute('data-uia') || ''} | ${target.getAttribute('aria-label') || ''}`
    + ` | ${(target.textContent || '').trim().slice(0, 40)}`;
  try { target.click(); return {clicked: true, label, synthetic: true}; }
  catch (e) { return {clicked: false, reason: String(e), label}; }
}"""

MEDIA_SESSION_JS = r"""() => {
  try {
    const session = navigator.mediaSession;
    if (!session) return {applied: false, reason: 'no_media_session_api'};
    const before = session.playbackState;
    session.playbackState = 'playing';
    return {applied: true, before, after: session.playbackState};
  } catch (e) { return {applied: false, reason: String((e && e.name) || e)}; }
}"""

# Netflix 自己的播放器 API（与 Disney+ 的 player_api 同构：只调站点自己的方法）
PLAYER_APP_JS = r"""() => {
  const out = {found: false, reason: null, sessionIds: [], calls: [], apiKeys: []};
  try {
    const app = window.netflix && window.netflix.appContext;
    if (!app) return {...out, reason: 'no_netflix_app_context'};
    const state = app.state;
    const playerApp = state && state.playerApp;
    const api = playerApp && typeof playerApp.getAPI === 'function' ? playerApp.getAPI() : null;
    if (!api) return {...out, reason: 'no_player_app_api'};
    const videoPlayer = api.videoPlayer;
    if (!videoPlayer) return {...out, reason: 'no_video_player_api'};
    const ids = typeof videoPlayer.getAllPlayerSessionIds === 'function'
      ? videoPlayer.getAllPlayerSessionIds() : [];
    out.sessionIds = ids;
    if (!ids.length) return {...out, reason: 'no_player_session'};
    const player = videoPlayer.getVideoPlayerBySessionId(ids[0]);
    if (!player) return {...out, reason: 'no_player_for_session'};
    out.found = true;
    out.apiKeys = Object.keys(player).slice(0, 24);
    if (typeof player.play === 'function') { player.play(); out.calls.push('play'); }
    else out.reason = 'player_has_no_play';
    return out;
  } catch (e) { return {...out, reason: String((e && e.name) || e)}; }
}"""


def read_playback(page: Page) -> dict[str, Any]:
    """只读采样：正片 paused/位置/readyState（不发任何输入）。"""
    feature = feature_video(read_player(page))
    if feature is None:
        return {"paused": None, "t": None, "ready": None, "size": None}
    return {"paused": bool(feature.get("paused")), "t": feature.get("t"),
            "ready": feature.get("ready"), "size": feature.get("size")}


def silent_pause(page: Page, provider: Provider) -> dict[str, Any]:
    """静默暂停（元素级 pause()，零输入），并确认 paused 跟上。"""
    result = provider.set_playing_quiet(page, False)
    return result


def wait_controls(page: Page, provider: Provider, *, want_visible: bool,
                  timeout_seconds: float) -> dict[str, Any]:
    """纯 DOM 轮询等控件出现/消失；返回是否达成与耗时（期间零输入）。"""
    started = time.monotonic()
    while True:
        visible = provider.controls_visible(page)
        waited = time.monotonic() - started
        if visible is want_visible:
            return {"ok": True, "visible": visible, "seconds": round(waited, 2)}
        if waited >= timeout_seconds:
            return {"ok": False, "visible": visible, "seconds": round(waited, 2)}
        page.wait_for_timeout(POLL_MS)


def observe(page: Page, provider: Provider, *, window_ms: int) -> dict[str, Any]:
    """方法执行后观察窗口：控件是否再现、何时再现、是否已自行消退。

    ``elapsed_ms`` 在**控件探针返回后立刻**取时间，不再把后续的播放状态读取
    （``read_player`` 会遍历 frame，几十毫秒）算进去，否则首次命中时刻会被虚增。
    """
    started = time.monotonic()
    appeared_at: float | None = None
    played_at: float | None = None
    timeline: list[dict[str, Any]] = []
    first: dict[str, Any] | None = None
    last: dict[str, Any] = read_playback(page)
    visible = provider.controls_visible(page)
    while (time.monotonic() - started) * 1000 < window_ms:
        elapsed_ms = round((time.monotonic() - started) * 1000)
        state = read_playback(page)
        last = state
        timeline.append({"ms": elapsed_ms, "controls": visible, "paused": state["paused"],
                         "t": state["t"]})
        if first is None:
            first = {**state, "controls_visible": visible, "ms": elapsed_ms}
        if visible and appeared_at is None:
            appeared_at = elapsed_ms
        if state["paused"] is False and played_at is None:
            played_at = elapsed_ms
        page.wait_for_timeout(POLL_MS)
        visible = provider.controls_visible(page)
    return {
        "controls_appeared": appeared_at is not None,
        "controls_appeared_ms": appeared_at,
        "controls_visible_at_end": visible,
        "played": played_at is not None,
        "played_ms": played_at,
        "first": first,
        "last": last,
        "timeline": timeline,
        "window_ms": window_ms,
    }


def wait_fade_after(page: Page, provider: Provider, timeout_seconds: float) -> dict[str, Any]:
    """观察窗口结束后继续等控件自然消退（纯 DOM 轮询，零输入）。"""
    started = time.monotonic()
    if not provider.controls_visible(page):
        return {"hidden": True, "seconds": 0.0}
    while time.monotonic() - started < timeout_seconds:
        page.wait_for_timeout(POLL_MS)
        if not provider.controls_visible(page):
            return {"hidden": True, "seconds": round(time.monotonic() - started, 2)}
    return {"hidden": False, "seconds": round(time.monotonic() - started, 2)}


def restore_playing(page: Page, provider: Provider, feature: dict[str, Any]) -> bool:
    """把正片恢复到在播（仅测试间准备，不属于被测方法）。

    先试元素级 ``play()``；仍不成立时用一次原生 Space 复位（这次输入发生在观察窗口
    之外，但会唤出控件，所以下一个方法的基线仍会重新等控件收回）。
    """
    state = read_playback(page)
    if state["paused"] is False:
        return True
    frame = feature_frame(page, feature)
    try:
        frame.evaluate(ELEMENT_JS, ["play", feature.get("size"), None])
    except Exception:  # noqa: BLE001 - 探针里任何异常都要落成事实
        pass
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if read_playback(page)["paused"] is False:
            return True
        page.wait_for_timeout(POLL_MS)
    print("[SETUP] 元素级恢复失败，用原生 Space 复位（仅测试准备）")
    page.mouse.move(200, 200)
    page.wait_for_timeout(200)
    page.keyboard.press("Space")
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if read_playback(page)["paused"] is False:
            return True
        page.wait_for_timeout(POLL_MS)
    return False


def method_element_play(page: Page, provider: Provider, feature: dict[str, Any]) -> dict[str, Any]:
    """m1：生产路径本身（``provider.set_playing_quiet(page, True)``）。"""
    result = provider.set_playing_quiet(page, True)
    return {"action": "set_playing_quiet(True)", "action_result": result}


def method_element_play_retry(page: Page, provider: Provider,
                              feature: dict[str, Any]) -> dict[str, Any]:
    """m2：``play()`` 后仍暂停就再 ``play()``（最多 3 次，间隔 300ms）。"""
    frame = feature_frame(page, feature)
    attempts: list[dict[str, Any]] = []
    for index in range(1, 4):
        result = frame.evaluate(ELEMENT_JS, ["play", feature.get("size"), None])
        attempts.append({"attempt": index, "result": result})
        page.wait_for_timeout(300)
        if read_playback(page)["paused"] is False:
            break
    return {"action": "element play x3", "attempts": attempts}


def method_element_play_ready(page: Page, provider: Provider,
                              feature: dict[str, Any]) -> dict[str, Any]:
    """m3：等 ``!seeking && readyState>=3`` 再 ``play()``（排查缓冲期拒绝）。"""
    frame = feature_frame(page, feature)
    waited = 0.0
    state: dict[str, Any] = {}
    while waited < 8.0:
        state = read_playback(page)
        raw = feature_video(read_player(page)) or {}
        if raw.get("ready", 0) >= 3:
            break
        page.wait_for_timeout(POLL_MS)
        waited += POLL_MS / 1000.0
    result = frame.evaluate(ELEMENT_JS, ["play", feature.get("size"), None])
    return {"action": "play when ready>=3", "waited_seconds": round(waited, 2),
            "state_before": state, "action_result": result}


def method_muted_play(page: Page, provider: Provider, feature: dict[str, Any]) -> dict[str, Any]:
    """m4：``muted=true`` → ``play()`` → 400ms 后还原（autoplay 策略规避）。"""
    frame = feature_frame(page, feature)
    result = frame.evaluate(ELEMENT_JS, ["muted_play", feature.get("size"), None])
    page.wait_for_timeout(400)
    restore = frame.evaluate(ELEMENT_JS, ["restore_audio", feature.get("size"), result.get("saved")])
    return {"action": "muted play then restore audio", "action_result": result, "restore": restore}


def method_zero_volume_play(page: Page, provider: Provider,
                            feature: dict[str, Any]) -> dict[str, Any]:
    """m5：``volume=0`` → ``play()`` → 400ms 后还原。"""
    frame = feature_frame(page, feature)
    result = frame.evaluate(ELEMENT_JS, ["zero_volume_play", feature.get("size"), None])
    page.wait_for_timeout(400)
    restore = frame.evaluate(ELEMENT_JS, ["restore_audio", feature.get("size"), result.get("saved")])
    return {"action": "zero-volume play then restore", "action_result": result, "restore": restore}


def method_synthetic_click(page: Page, provider: Provider,
                           feature: dict[str, Any]) -> dict[str, Any]:
    """m6：对站点自己的播放按钮做 JS ``click()``（无指针位移）。"""
    result = page.main_frame.evaluate(CONTROL_CLICK_JS)
    return {"action": "synthetic click on play control", "action_result": result}


def method_media_session(page: Page, provider: Provider, feature: dict[str, Any]) -> dict[str, Any]:
    """m7：``navigator.mediaSession.playbackState = 'playing'``。"""
    result = page.main_frame.evaluate(MEDIA_SESSION_JS)
    return {"action": "mediaSession.playbackState=playing", "action_result": result}


def method_player_app_api(page: Page, provider: Provider,
                          feature: dict[str, Any]) -> dict[str, Any]:
    """m8：Netflix 自己的 playerApp ``videoPlayer.play()``（站点内部 API）。"""
    result = page.main_frame.evaluate(PLAYER_APP_JS)
    return {"action": "netflix playerApp videoPlayer.play()", "action_result": result}


def method_pause_only(page: Page, provider: Provider, feature: dict[str, Any]) -> dict[str, Any]:
    """m9 对照：从在播态用元素级 ``pause()`` 暂停，看暂停本身会不会唤出控件。"""
    frame = feature_frame(page, feature)
    result = frame.evaluate(ELEMENT_JS, ["pause", feature.get("size"), None])
    return {"action": "element pause from playing", "action_result": result}


def method_play_when_playing(page: Page, provider: Provider,
                             feature: dict[str, Any]) -> dict[str, Any]:
    """m11 对照：已经在本播时再调一次 ``play()``（无状态变化）。

    回答：唤出控件是“播放状态变了”造成的，还是“调了元素 API”造成的。
    """
    frame = feature_frame(page, feature)
    result = frame.evaluate(ELEMENT_JS, ["play", feature.get("size"), None])
    return {"action": "element play while already playing", "action_result": result}


def method_pause_resume_quick(page: Page, provider: Provider,
                              feature: dict[str, Any]) -> dict[str, Any]:
    """m12：在播 → 暂停 300ms → 元素级 ``play()``（缩短暂停窗口的实验）。"""
    frame = feature_frame(page, feature)
    paused = frame.evaluate(ELEMENT_JS, ["pause", feature.get("size"), None])
    page.wait_for_timeout(300)
    resumed = frame.evaluate(ELEMENT_JS, ["play", feature.get("size"), None])
    return {"action": "pause 300ms then element play",
            "pause_result": paused, "action_result": resumed}


def method_native_space(page: Page, provider: Provider, feature: dict[str, Any]) -> dict[str, Any]:
    """m10 对照：真实指针位移 + 原生 Space（预期唤出控件）。"""
    metrics = page.evaluate("() => ({w: innerWidth, h: innerHeight})")
    page.mouse.move(metrics["w"] / 2, metrics["h"] / 2)
    page.wait_for_timeout(300)
    page.keyboard.press("Space")
    return {"action": "mouse move + native Space",
            "action_result": {"moved_to": [round(metrics["w"] / 2), round(metrics["h"] / 2)]}}


# 方法注册顺序＝执行顺序；baseline：paused=先静默暂停并等控件收回，playing=先确保在播
# 并等控件收回。m9/m10/m11/m12 是对照组，必须留在矩阵里。
METHODS: dict[str, tuple[Callable[..., dict[str, Any]], str, str]] = {
    "m1": (method_element_play, "element_play（生产静默路径）", "paused"),
    "m2": (method_element_play_retry, "element_play_retry（连试 3 次）", "paused"),
    "m3": (method_element_play_ready, "element_play_ready（等 ready>=3）", "paused"),
    "m4": (method_muted_play, "muted_play_then_unmute", "paused"),
    "m5": (method_zero_volume_play, "zero_volume_play", "paused"),
    "m6": (method_synthetic_click, "synthetic_click（JS 点站点播放按钮）", "paused"),
    "m7": (method_media_session, "media_session playbackState", "paused"),
    "m8": (method_player_app_api, "netflix playerApp API", "paused"),
    "m9": (method_pause_only, "对照：元素暂停（从在播）", "playing"),
    "m10": (method_native_space, "对照：原生位移 + Space", "paused"),
    "m11": (method_play_when_playing, "对照：在播时再调 play()", "playing"),
    "m12": (method_pause_resume_quick, "暂停 300ms 后立刻恢复", "playing"),
}


def wait_for_feature(page: Page, provider: Provider, wait_seconds: int) -> dict[str, Any] | None:
    """等正片可测（时长 > 门槛且 ready>=2）；未登录/无内容时返回 None。"""
    deadline = time.monotonic() + wait_seconds
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        state = provider.read_state(page)
        if state is not None and provider.is_signed_out(state):
            print("[FAIL] profile 未登录 Netflix（打开登录页）。请先人工登录该 profile。")
            return None
        if state is not None and state.get("status") == "login":
            print("[FAIL] 页面在登录/注册页，先人工登录。")
            return None
        feature = feature_video(read_player(page))
        if feature is not None and (feature.get("duration") or 0) > FEATURE_MIN_SECONDS \
                and (feature.get("ready") or 0) >= 2:
            last = feature
            return feature
        print(f"[WAIT] 等正片（当前 {identify(read_player(page))}）")
        time.sleep(5)
    print(f"[FAIL] 等满 {wait_seconds}s 仍没有可测正片；最后一次 {last}")
    return None


def run_method(page: Page, provider: Provider, feature: dict[str, Any], key: str,
               window_ms: int, fade_timeout: float) -> dict[str, Any]:
    """单个方法的完整流程：基线 → 方法 → 观察 → 消退观察 → 复位。"""
    name, description, baseline = METHODS[key]
    print(f"\n[TEST] {key} {description}（baseline={baseline}）")

    # 1) 基线：保证正片在播，并按 baseline 决定要不要先静默暂停
    before = read_playback(page)
    if before["paused"] is not False:
        print(f"[SETUP] 正片不在播，先复位：{before}")
        restore_playing(page, provider, feature)
    pause: dict[str, Any] = {"ok": True, "mechanism": "none"}
    if baseline == "paused":
        pause = silent_pause(page, provider)
        print(f"[BASE] 静默暂停：{pause.get('mechanism')} ok={pause.get('ok')} "
              f"paused={read_playback(page)['paused']}")

    # 2) 等控件自然收回（纯 DOM 轮询，零输入）
    fade = wait_controls(page, provider, want_visible=False, timeout_seconds=fade_timeout)
    print(f"[BASE] 控件收回：ok={fade['ok']} visible={fade['visible']} "
          f"seconds={fade['seconds']}")
    baseline_visible = bool(fade["visible"])
    if baseline_visible:
        print("[WARN] 基线里控件没有收回：本方法之后出现的「控件可见」"
              "无法区分是方法造成的还是本来就亮着（结果里 baseline_visible=true）")

    # 3) 执行方法 + 观察窗口（期间除方法本身外零输入）
    result = name(page, provider, feature)
    observed = observe(page, provider, window_ms=window_ms)

    # 4) 窗口结束后继续等它自己消退（这是「用户会不会看到条子」的实际答案）
    post_fade = wait_fade_after(page, provider, timeout_seconds=fade_timeout)

    # 5) 复位：回到在播，供下一个方法使用
    restore_playing(page, provider, feature)
    wait_controls(page, provider, want_visible=False, timeout_seconds=3.0)

    controls_appeared = observed["controls_appeared"] and not baseline_visible
    row = {
        "method": key,
        "description": description,
        "baseline": baseline,
        "baseline_visible": baseline_visible,
        "pause_ok": bool(pause.get("ok")),
        "pause_mechanism": pause.get("mechanism"),
        "played": observed["played"],
        "played_ms": observed["played_ms"],
        "controls_appeared": controls_appeared,
        "controls_appeared_ms": observed["controls_appeared_ms"],
        "controls_visible_at_window_end": observed["controls_visible_at_end"],
        "controls_hidden_after_seconds": post_fade["seconds"] if post_fade["hidden"] else None,
        "controls_ever_hidden_after": post_fade["hidden"],
        "paused_first": (observed["first"] or {}).get("paused"),
        "paused_last": (observed["last"] or {}).get("paused"),
        "action": result,
        "timeline": observed["timeline"],
    }
    if not row["played"]:
        verdict = "未起播"
    elif controls_appeared and row["controls_ever_hidden_after"]:
        verdict = f"起播+唤出后 {row['controls_hidden_after_seconds']}s 消退"
    elif controls_appeared:
        verdict = "起播且条子不再消退"
    else:
        verdict = "静默可用"
    row["verdict"] = verdict
    print(f"[RESULT] played={row['played']} ({row['played_ms']}ms) "
          f"controls_appeared={row['controls_appeared']} "
          f"({row['controls_appeared_ms']}ms) fade_after={row['controls_hidden_after_seconds']}s → {verdict}")
    return row


def main() -> int:
    """入口：开窗 → 等正片 → 逐个方法实测 → 打印矩阵与 JSON。"""
    parser = argparse.ArgumentParser(description="Netflix 静默恢复播放方法矩阵探针")
    parser.add_argument("--url", default=DEFAULT_URL, help="Netflix /watch/<id>（会自播）")
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--methods", default="", help="逗号分隔，如 m1,m4,m10（默认全部）")
    parser.add_argument("--window-ms", type=int, default=3000, help="每个方法的观察窗口")
    parser.add_argument("--fade-timeout", type=float, default=FADE_TIMEOUT_SECONDS)
    parser.add_argument("--wait-feature", type=int, default=90, help="等正片出现的上限（秒）")
    parser.add_argument("--json", default="", help="把结果写成 JSON 文件（可选）")
    parser.add_argument("--list", action="store_true", help="只列出方法名")
    args = parser.parse_args()

    if args.list:
        for key, (_fn, description, baseline) in METHODS.items():
            print(f"{key}\t{description}\tbaseline={baseline}")
        return 0

    selected = [item.strip() for item in args.methods.split(",") if item.strip()] or list(METHODS)
    unknown = [item for item in selected if item not in METHODS]
    if unknown:
        print(f"[FAIL] 未知方法：{unknown}")
        return 2

    provider = get_provider("netflix")
    print(f"[INFO] provider={provider.id} url={args.url} methods={selected}")
    rows: list[dict[str, Any]] = []
    with sync_playwright() as p:
        context = launch(p, browser=args.browser, native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            feature = wait_for_feature(page, provider, args.wait_feature)
            if feature is None:
                page.goto(BROWSE_URL, wait_until="domcontentloaded", timeout=60_000)
                return 1
            print(f"[INFO] 正片：{identify(read_player(page))}")
            for key in selected:
                rows.append(run_method(page, provider, feature, key,
                                       args.window_ms, args.fade_timeout))
                feature = feature_video(read_player(page)) or feature
        finally:
            context.close()

    print("\n=== 结果矩阵 ===")
    print(f"{'method':6} {'played':7} {'played_ms':10} {'controls':9} {'ctrl_ms':8} "
          f"{'fade_after':10} verdict")
    for row in rows:
        print(f"{row['method']:6} {str(row['played']):7} {str(row['played_ms']):10} "
              f"{str(row['controls_appeared']):9} {str(row['controls_appeared_ms']):8} "
              f"{str(row['controls_hidden_after_seconds']):10} {row['verdict']}")
    usable = [row["method"] for row in rows if row["verdict"] == "静默可用"]
    print(f"\n[SUMMARY] 静默可用：{usable or '无'}")
    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[INFO] 结果已写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
