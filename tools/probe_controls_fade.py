"""实测「暂停后进度栏自然消退」到底花了多久，并做正负对照。

背景：`monitor/start start_mode=from_start` 的收敛序列里，暂停之后要等控件
（进度栏）自然收回才恢复播放（`providers._wait_controls_hidden`）。接口侧首次
实测得到 `controls_hidden: true` 但 `controls_fade_seconds: 0.04` —— 即**首次
探测时控件就已经不在**。这有两种解释，必须分开：

  - 真的已经消退（暂停 + 指针不动超过站点的隐藏时长）；
  - 探针假阴性：把「读不到」当成「没有控件」。

`_wait_controls_hidden` 的判据本身没有任何反例约束，所以本探针做正负对照：

  1. 原生鼠标移动唤出控件 → 探针**必须**报 True（否则判据在「有控件」一侧坏掉，
     等待会立刻假成功）；
  2. 记录消退耗时（判据从 True 翻到 False 的间隔）——这才是校准
     `CONTROLS_FADE_TIMEOUT_SECONDS`（现记 10s）的依据；
  3. 探头在「暂停」与「播放」两种状态下都做一遍：站点在暂停时会不会保持常显，
     决定等待会不会白等满预算。

**轮询期间绝不移动指针**：任何真实位移都会重置站点的隐藏计时（这正是
`controls_visible` 必须是纯 DOM 探针的原因）。

--resume 三态对照（与上面的暂停/播放消退计时互斥：加了 --resume 就不跑
observe() 的那两个对照点）。目标判据是「从头开始播放的整条链路里，进度条一旦
消退就不得再出现」；候选修法是改用站点自己的媒体接口（video.play()/pause()）
做静默恢复。缺口在于三个变量从未被分离测量，所以对每种动作各做一个对照点：

  A  mousemove-only  —— 只做一次真实原生位移（不按键）。回答：单独一次位移
                        是否就足以唤出控件（已知会唤出，作三态里的基线/正参照）。
  B  keydown-only    —— 只按一次原生 Space（自「控件确已消退」起零指针位移）。
                        回答：单独一次 keydown 是否足以唤出控件；同时记录它对
                        paused 的影响（暂停→恢复正是真实链路要观察的情形；
                        在播→暂停则对照结束后用 provider.ensure_playing 还原
                        并在输出里注明）。
  C  media-play-only —— 不产生任何输入事件，用 page.evaluate 对正片 <video> 调
                        pause()+play()。回答：纯程序媒体接口是否唤出控件；
                        play() 的 reject（autoplay 策略）如实记录为失败证据，
                        绝不静默忽略。

每个对照点流程固定：正负对照（先真实位移唤出，探针必须报可见，否则该对照点判
FAIL——探针在「有控件」一侧坏掉了）→ 纯轮询确认控件已自然收回 → 只执行该动作
→ 0-2 秒窗口读 controls_appeared → 出现了就继续计消退秒数 → 还原播放状态并
注明。**轮询期间除该动作本身外绝不产生任何输入**（位置/paused 全走 provider
只读探针）。对照点的 ok 指「流程成立」（探针没坏、动作前确已消退、动作确实发
生、还原完成）；controls_appeared 是观测数据，本身不决定 ok。

用法：
  python tools/probe_controls_fade.py --provider disneyplus [--url "<play url>"] [--wait 600]
  python tools/probe_controls_fade.py --provider netflix --url "https://www.netflix.com/watch/<id>"
  python tools/probe_controls_fade.py --resume --provider disneyplus [--url "<play url>"] [--browser chrome] [--wait 600]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import FEATURE_MIN_SECONDS
from providers import CONTROLS_FADE_POLL_MS, get_provider, hover_visible_player
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 单次观测的轮询上限：够长到能区分「站点隐藏时长」与「常显」
OBSERVE_TIMEOUT_SECONDS = 25.0
# 唤出控件后先等它真的出现，再开始计时（否则会把「唤出中」算成「消退中」）
REVEAL_TIMEOUT_SECONDS = 5.0
# --resume：动作后看控件是否出现的窗口。真实输入后站点控件是即时出现的，随后约
# 3.3-3.4 秒收回（AGENTS.md 实测），2 秒窗口足够判定「出现/未出现」。
RESUME_APPEAR_WINDOW_SECONDS = 2.0
# 出现窗口的轮询粒度：比 CONTROLS_FADE_POLL_MS 细，只为给 appeared_after 更准的读数
RESUME_APPEAR_POLL_MS = 200
# 动作 C 里 play() 的 Promise 竞速上限：挂起时记为脚本侧超时（名字与 DOMException
# 区分开），不冒充站点行为，也不无限等
RESUME_PLAY_SETTLE_MS = 5000

# 动作 C 的内联 JS：遍历方式与 media_probe.VIDEO_JS 一致（document + open shadow root
# 收集 video/audio）；正片判据与 media_probe.feature_video 一致（时长 >
# FEATURE_MIN_SECONDS 的最长者 → 「未静音且有时长」的最长者），两池皆空时（Disney+
# 的 MSE 流 duration 为 Infinity，describe 归一成 null）退回「画面尺寸非 0」，与
# providers._disneyplus_feature_video 同口径。必须在脚本内另写这一份：动作 C 要在
# 选中的元素上直接调 play()/pause()，元素句柄拿不出 frame，只能同一次 evaluate 里
# 选中即操作。常量注入用与 media_probe.SCRUBBER_DEEP_JS 相同的 .replace 手法。
RESUME_VIDEO_JS = r"""async (arg) => {
  arg = arg || {};
  const root = document;
  const videos = [];
  const visited = new Set();
  const walk = (node) => {
    for (const v of node.querySelectorAll('video, audio')) {
      if (!videos.includes(v)) videos.push(v);
    }
    for (const el of node.querySelectorAll('*')) {
      if (el.shadowRoot && !visited.has(el.shadowRoot)) {
        visited.add(el.shadowRoot);
        walk(el.shadowRoot);
      }
    }
  };
  walk(root);
  const describe = (v) => ({
    tag: v.tagName.toLowerCase(),
    size: `${v.clientWidth}x${v.clientHeight}`,
    duration: v.duration && isFinite(v.duration) ? Math.round(v.duration * 100) / 100 : null,
    t: Math.round(v.currentTime * 100) / 100,
    paused: v.paused,
    muted: v.muted,
    ready: v.readyState,
    inShadow: !root.contains(v),
    src: (v.currentSrc || v.src || '').slice(0, 60),
  });
  const pixels = (d) => {
    const parts = String(d.size || '0x0').split('x');
    const w = parseInt(parts[0], 10);
    const h = parseInt(parts[1], 10);
    return (isFinite(w) && isFinite(h)) ? w * h : 0;
  };
  const raceTimeout = (promise) => Promise.race([promise, new Promise((_, reject) => {
    setTimeout(() => reject({
      name: 'play_promise_timeout',
      message: 'play() did not settle in ' + PLAY_SETTLE_MS + 'ms (script-side race)',
    }), PLAY_SETTLE_MS);
  })]);
  const tryPlay = async (el) => {
    try { await raceTimeout(el.play()); return null; }
    catch (e) { return `${(e && e.name) || String(e)}${e && e.message ? ': ' + e.message : ''}`; }
  };
  const ds = videos.map(describe);
  let pool = ds.filter((d) => (d.duration || 0) > FEATURE_MIN_SECONDS);
  let cmp = (a, b) => (b.duration || 0) - (a.duration || 0);
  if (!pool.length) {
    pool = ds.filter((d) => !d.muted && (d.duration || 0) > 0);
    if (!pool.length) {
      pool = ds.filter((d) => pixels(d) > 0);
      cmp = (a, b) => (pixels(b) - pixels(a)) || ((b.ready || 0) - (a.ready || 0));
    }
  }
  const pickedIndex = pool.length ? ds.indexOf(pool.slice().sort(cmp)[0]) : -1;
  const out = {frameUrl: location.href.slice(0, 80), shadowHosts: visited.size,
               candidates: ds, found: pickedIndex >= 0};
  if (pickedIndex < 0) return out;
  const el = videos[pickedIndex];
  out.selected = ds[pickedIndex];
  if (arg.mode === 'play') {
    if (arg.pauseFirst && !el.paused) { el.pause(); out.pausedByScript = true; }
    out.playRejected = await tryPlay(el);
    out.after = describe(el);
  } else if (arg.mode === 'restore') {
    if (arg.toPaused && !el.paused) { el.pause(); out.restored = 'pause'; }
    else if (!arg.toPaused && el.paused) {
      const rejected = await tryPlay(el);
      if (rejected) { out.restoreRejected = rejected; } else { out.restored = 'play'; }
    } else { out.restored = 'noop'; }
    out.after = describe(el);
  }
  return out;
}""".replace("FEATURE_MIN_SECONDS", str(FEATURE_MIN_SECONDS)) \
   .replace("PLAY_SETTLE_MS", str(RESUME_PLAY_SETTLE_MS))


def sample(page: Page, provider: Any) -> dict[str, Any]:
    """一次只读采样：取 provider 状态里的正片位置/暂停/就绪等关键字段。"""
    state = provider.read_state(page)
    feature = (state or {}).get("_feature") or {}
    return {"contentT": feature.get("contentT"), "t": feature.get("t"),
            "paused": feature.get("paused"), "ready": feature.get("ready"),
            "size": feature.get("size")}


def wait_readable(page: Page, provider: Any, wait_seconds: int) -> dict[str, Any] | None:
    """等正片可读；`/play/<uuid>` 与 `/watch/<id>` 都会自己起播，读不到就留给人工点播放。"""
    deadline = time.monotonic() + wait_seconds
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = sample(page, provider)
        if state.get("contentT") is not None or state.get("t") is not None:
            print(f"[INFO] player: {json.dumps(state, ensure_ascii=False)}", flush=True)
            return state
        last = state
        page.wait_for_timeout(3_000)
    print(f"[INFO] nothing readable before the wait expired: {json.dumps(last, ensure_ascii=False)}",
          flush=True)
    return None


def reveal(page: Page, provider: Any) -> dict[str, Any]:
    """原生位移唤出控件，并等到探针看见它们（正对照的起点）。"""
    deadline = time.monotonic() + REVEAL_TIMEOUT_SECONDS
    attempts = 0
    while time.monotonic() < deadline:
        hover_visible_player(page, settle_ms=600)
        attempts += 1
        if provider.controls_visible(page):
            return {"visible": True, "attempts": attempts}
        page.wait_for_timeout(300)
    return {"visible": False, "attempts": attempts,
            "visible_now": provider.controls_visible(page)}


def observe_fade(page: Page, provider: Any) -> dict[str, Any]:
    """只轮询探针（零鼠标输入），记录从「可见」翻到「不可见」的耗时。"""
    started = time.monotonic()
    polls = 0
    while True:
        visible = provider.controls_visible(page)
        polls += 1
        if not visible:
            return {"hidden": True, "seconds": round(time.monotonic() - started, 2), "polls": polls}
        if time.monotonic() - started >= OBSERVE_TIMEOUT_SECONDS:
            return {"hidden": False, "seconds": round(time.monotonic() - started, 2),
                    "polls": polls}
        page.wait_for_timeout(CONTROLS_FADE_POLL_MS)


def set_paused(page: Page, provider: Any, wanted: bool) -> dict[str, Any]:
    """按 Worker 的口径切暂停/播放（先读后按，禁盲 toggle）。"""
    for _attempt in range(6):
        state = sample(page, provider)
        paused = state.get("paused")
        if paused is None:
            return {"ok": False, "reason": "feature_unreadable", "state": state}
        if bool(paused) == wanted:
            return {"ok": True, "state": state}
        hover_visible_player(page, settle_ms=0)
        page.keyboard.press("Space")
        page.wait_for_timeout(1_000)
    return {"ok": False, "reason": "key_did_not_take", "state": sample(page, provider)}


def observe(page: Page, provider: Any, label: str, *, paused: bool) -> dict[str, Any]:
    """一个对照点：切到目标播放状态 → 唤出控件 → 纯轮询测消退。"""
    switch = set_paused(page, provider, paused)
    if not switch.get("ok"):
        print(f"[FAIL] {label}: could not reach paused={paused}: "
              f"{json.dumps(switch, ensure_ascii=False)}", flush=True)
        return {"label": label, "ok": False, "switch": switch}
    revealed = reveal(page, provider)
    if not revealed["visible"]:
        print(f"[FAIL] {label}: controls never appeared after a real reveal → the probe is "
              f"blind on the visible side: {json.dumps(revealed, ensure_ascii=False)}", flush=True)
        return {"label": label, "ok": False, "reveal": revealed}
    fade = observe_fade(page, provider)
    print(f"[RESULT] {label}: reveal_attempts={revealed['attempts']} "
          f"fade={json.dumps(fade, ensure_ascii=False)}", flush=True)
    return {"label": label, "ok": True, "reveal": revealed, "fade": fade,
            "state": switch["state"]}


def provider_reading(page: Page, provider: Any) -> dict[str, Any]:
    """一次只读采样（纯 DOM，零输入）：paused 走 provider.feature_state，位置一律
    provider.time_of——Disney+ 的 feature["t"] 恒为 20，不能直读。"""
    state = provider.read_state(page)
    feature = provider.feature_state(state)
    return {"paused": None if feature is None else bool(feature.get("paused")),
            "time": provider.time_of(state), "identity": provider.identify(state)}


def watch_controls_appear(page: Page, provider: Any,
                          window_seconds: float = RESUME_APPEAR_WINDOW_SECONDS) -> dict[str, Any]:
    """动作后立刻轮询控件可见性（纯 DOM，零输入）：窗口内出现即返回。"""
    started = time.monotonic()
    polls = 0
    while True:
        polls += 1
        if provider.controls_visible(page):
            return {"controls_appeared": True,
                    "appeared_after": round(time.monotonic() - started, 2), "polls": polls}
        if time.monotonic() - started >= window_seconds:
            return {"controls_appeared": False, "appeared_after": None, "polls": polls}
        page.wait_for_timeout(RESUME_APPEAR_POLL_MS)


def resume_pixels(video: dict[str, Any]) -> int:
    """从 '宽x高' 解析像素面积；形状异常记 0（与 providers._disneyplus_feature_video 同口径）。"""
    try:
        width_text, height_text = str(video.get("size") or "0x0").split("x", 1)
        return int(width_text) * int(height_text)
    except ValueError:
        return 0


def select_feature_video(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """跨 frame 的正片判据，与 media_probe.feature_video 一致：时长 > FEATURE_MIN_SECONDS
    的最长者 → 「未静音且有时长」的最长者；两池皆空（Disney+ MSE 流 duration 为
    Infinity→null）时退回「画面尺寸非 0」（providers._disneyplus_feature_video 的口径）。"""
    long_pool = [v for v in candidates if (v.get("duration") or 0) > FEATURE_MIN_SECONDS]
    if long_pool:
        return max(long_pool, key=lambda v: v.get("duration") or 0)
    audible = [v for v in candidates if not v.get("muted") and (v.get("duration") or 0) > 0]
    if audible:
        return max(audible, key=lambda v: v.get("duration") or 0)
    sized = [v for v in candidates if resume_pixels(v) > 0]
    if sized:
        return max(sized, key=lambda v: (resume_pixels(v), v.get("ready") or 0))
    return None


def probe_feature_videos(page: Page) -> dict[str, Any]:
    """跨 frame 只读普查媒体元素（RESUME_VIDEO_JS 的 describe 部分，遍历同
    media_probe.VIDEO_JS：document + open shadow root）。evaluate 失败按
    media_probe._frame_report 的口径带回 error 名，不静默丢弃。"""
    try:
        frames = page.frames
    except PlaywrightError:
        return {"reports": [], "frameErrors": ["page:PlaywrightError"]}
    reports: list[dict[str, Any]] = []
    errors: list[str] = []
    for index, frame in enumerate(frames):
        try:
            report = frame.evaluate(RESUME_VIDEO_JS, None)
        except PlaywrightError as exc:
            errors.append(f"frame{index}:{exc.__class__.__name__}")
            continue
        if isinstance(report, dict):
            reports.append({**report, "frame": index})
    return {"reports": reports, "frameErrors": errors}


def media_frame_action(page: Page, frame_index: int, arg: dict[str, Any]) -> dict[str, Any]:
    """在正片所在 frame 内对选中元素执行 play/restore（page.evaluate，零输入事件）。"""
    try:
        frames = page.frames
    except PlaywrightError as exc:
        return {"ok": False, "reason": exc.__class__.__name__}
    if frame_index >= len(frames):
        return {"ok": False, "reason": "frame_gone"}
    try:
        return {"ok": True, "result": frames[frame_index].evaluate(RESUME_VIDEO_JS, arg)}
    except PlaywrightError as exc:
        return {"ok": False, "reason": exc.__class__.__name__}


def pick_feature_video(page: Page) -> dict[str, Any]:
    """跨 frame 普查 + 按判据选正片；返回候选、选中项与其所在 frame 序号。"""
    probe = probe_feature_videos(page)
    candidates = [{**video, "frame": report["frame"]}
                  for report in probe["reports"] for video in report["candidates"]]
    return {"frameErrors": probe["frameErrors"], "candidates": candidates,
            "picked": select_feature_video(candidates)}


def resume_checkpoint(page: Page, provider: Any, action: str) -> dict[str, Any]:
    """--resume 的一个三态对照点：正负对照 → 确认消退 → 只做该动作 → 轮询读数 → 还原。

    ok 的语义是「流程成立」：探针正对照通过、动作前控件确已自然收回、动作确实发生
    （C 的 play() 未被 reject）、还原完成。controls_appeared 是观测数据，不决定 ok。
    """
    out: dict[str, Any] = {"action": action}
    revealed = reveal(page, provider)  # 正对照：真实位移唤出，探针必须报可见
    out["reveal"] = revealed
    if not revealed["visible"]:
        out.update(ok=False, reason="probe_blind_on_visible_side")
        print(f"[FAIL] {action}: controls never appeared after a real reveal → the probe is "
              f"blind on the visible side: {json.dumps(revealed, ensure_ascii=False)}", flush=True)
        return out
    fade = observe_fade(page, provider)  # 前置：控件确已自然收回（纯轮询，零输入）
    out["faded_before_action"] = fade
    if not fade["hidden"]:
        out.update(ok=False, reason="controls_did_not_fade")
        print(f"[FAIL] {action}: controls never faded on their own before the action "
              f"(site may pin them): {json.dumps(fade, ensure_ascii=False)}", flush=True)
        return out
    before = provider_reading(page, provider)
    out["before"] = {"paused": before["paused"], "time": before["time"]}
    print(f"[INFO] {action}: before paused={before['paused']} time={before['time']} "
          f"{before['identity']}", flush=True)

    picked: dict[str, Any] | None = None
    if action == "A_mousemove_only":
        # 动作 A：只做一次真实原生位移（自动化恢复播放用的同一入口），不按键。
        hover_visible_player(page, settle_ms=0)
        out["act"] = "one native mouse.move to the window centre (hover_visible_player settle_ms=0); no key press"
        out["play_rejected"] = None
    elif action == "B_keydown_only":
        # 动作 B：只按一次原生 Space。到这一行为止的路径（reveal → observe_fade →
        # provider_reading）除正对照那次位移外全是纯 DOM 读；消退确认之后零指针位移。
        page.keyboard.press("Space")
        out["act"] = "one native keyboard.press('Space'); zero pointer movement since the fade"
        out["play_rejected"] = None
    elif action == "C_media_play_only":
        out["act"] = ("programmatic pause()+play() on the feature <video> via page.evaluate; "
                      "zero input events")
        out["play_rejected"] = None
        pick = pick_feature_video(page)
        out["frameErrors"] = pick["frameErrors"]
        print(f"[INFO] {action}: media candidates={json.dumps(pick['candidates'], ensure_ascii=False)}",
              flush=True)
        picked = pick["picked"]
        if picked is None:
            out.update(ok=False, reason="no_feature_video_found")
            print(f"[FAIL] {action}: no media element matched the feature_video criteria "
                  f"(duration>{FEATURE_MIN_SECONDS}s → unmuted with duration → non-zero size)",
                  flush=True)
            return out
        # 下结论前先打印观测对象的身份：全局判据选中的候选 + frame 内实选的候选
        print(f"[INFO] {action}: picked by the feature_video criteria: "
              f"{json.dumps(picked, ensure_ascii=False)}", flush=True)
        act = media_frame_action(page, picked["frame"], {"mode": "play", "pauseFirst": True})
        out["media_action"] = act
        result = (act.get("result") or {}) if act.get("ok") else {}
        out["selected_in_frame"] = result.get("selected")
        out["play_rejected"] = result.get("playRejected")
        if not act.get("ok") or not result.get("found"):
            out.update(ok=False, reason=f"evaluate_failed:{act.get('reason') or 'not_found'}")
            print(f"[FAIL] {action}: page.evaluate could not reach the feature element: "
                  f"{json.dumps(act, ensure_ascii=False)}", flush=True)
            return out
        matches = all((result.get("selected") or {}).get(key) == picked.get(key)
                      for key in ("size", "src", "t", "duration"))
        out["frame_pick_matches_global"] = matches
        if not matches:
            out.update(ok=False, reason="frame_pick_mismatch")
            print(f"[FAIL] {action}: the element picked inside frame{picked['frame']} differs "
                  f"from the global pick: {json.dumps(result.get('selected'), ensure_ascii=False)}",
                  flush=True)
            return out
        print(f"[INFO] {action}: acted on {json.dumps(result.get('selected'), ensure_ascii=False)} "
              f"pausedByScript={result.get('pausedByScript')} "
              f"playRejected={out['play_rejected']}", flush=True)
    else:
        out.update(ok=False, reason=f"unknown_action:{action}")
        return out

    appear = watch_controls_appear(page, provider)
    out.update(appear)
    if appear["controls_appeared"]:
        out["fade_after_appeared"] = observe_fade(page, provider)
    after = provider_reading(page, provider)
    out["after"] = {"paused": after["paused"], "time": after["time"]}

    restore_ok = True
    if action == "B_keydown_only":
        if before["paused"] is False and after["paused"] is True:
            # 观测已结束，才允许再一次真实输入来还原（provider 内部会位移+按键）
            resumed = provider.ensure_playing(page)
            out["restore"] = {"method": "provider.ensure_playing", "ok": resumed,
                              "note": "Space paused a playing feature; resumed after the observation"}
            restore_ok = bool(resumed)
            print(f"[INFO] {action}: restored playback via provider.ensure_playing ok={resumed}",
                  flush=True)
        else:
            note = ("Space resumed a paused feature (the target scenario); left playing"
                    if before["paused"] is True and after["paused"] is False
                    else ("feature unreadable; nothing restored" if before["paused"] is None
                          else "paused unchanged; nothing to restore"))
            out["restore"] = {"method": None, "note": note}
            print(f"[INFO] {action}: no restore — {note}", flush=True)
    elif action == "C_media_play_only" and picked is not None:
        restore = media_frame_action(page, picked["frame"],
                                     {"mode": "restore", "toPaused": bool(picked.get("paused"))})
        out["restore"] = restore
        restore_ok = bool(restore.get("ok")) \
            and (restore.get("result") or {}).get("restoreRejected") is None
        print(f"[INFO] {action}: restore to paused={bool(picked.get('paused'))}: "
              f"{json.dumps(restore, ensure_ascii=False)}", flush=True)

    ok, reason = True, None
    if action == "C_media_play_only" and out.get("play_rejected"):
        # play() 被 autoplay 策略 reject：动作没真发生，这是失败证据，不是可忽略的噪声
        ok, reason = False, f"play_rejected:{out['play_rejected']}"
    elif not restore_ok:
        ok, reason = False, "restore_failed"
    out["ok"] = ok
    if reason:
        out["reason"] = reason
    print(f"[RESULT] {action}: controls_appeared={out.get('controls_appeared')} "
          f"appeared_after={out.get('appeared_after')}s "
          f"fade_after_appeared={(out.get('fade_after_appeared') or {}).get('seconds')}s "
          f"paused {out['before']['paused']}->{out['after']['paused']} "
          f"time {out['before']['time']}->{out['after']['time']} "
          f"play_rejected={out.get('play_rejected')}", flush=True)
    return out


def main() -> int:
    """打开播放页：默认在暂停态与播放态各做「唤出控件→纯轮询测消退」一个对照点；
    --resume 时改跑三态对照（mousemove/keydown/media-play），不跑那两个对照点。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="disneyplus")
    parser.add_argument("--url", default=None, help="省略则用 provider 首页，人工选片")
    parser.add_argument("--browser", default=None, help="省略则跟 provider 的首选浏览器")
    parser.add_argument("--wait", type=int, default=600, help="等正片可读/人工点播放的秒数")
    parser.add_argument("--resume", action="store_true",
                        help="三态对照：mousemove-only / keydown-only / media-play-only "
                             "各自是否唤回已消退的控件（与默认的暂停/播放消退计时互斥）")
    args = parser.parse_args()

    provider = get_provider(args.provider)
    browser = args.browser or provider.browsers[0]
    results: list[dict[str, Any]] = []
    with sync_playwright() as p:
        ctx = launch(p, browser=browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url or provider.home_url, wait_until="domcontentloaded", timeout=60_000)
            print(f"[INFO] provider={provider.id} browser={browser} url={page.url}", flush=True)
            if wait_readable(page, provider, args.wait) is None:
                print("[FAIL] no feature player was readable before the wait expired", flush=True)
            elif args.resume:
                # 三态对照：每个动作独立回答「仅此输入/仅程序接口是否唤出控件」。
                for action in ("A_mousemove_only", "B_keydown_only", "C_media_play_only"):
                    results.append(resume_checkpoint(page, provider, action))
            else:
                # 两个对照点：暂停态（真实流程用的状态）与播放态。
                results.append(observe(page, provider, "paused", paused=True))
                results.append(observe(page, provider, "playing", paused=False))
        finally:
            # 只有优雅关闭才落盘 cookie（AGENTS.md），中途抛错也不能跳过这一步
            ctx.close()

    print(f"[SUMMARY] {json.dumps(results, ensure_ascii=False)}", flush=True)
    return 0 if results and all(item.get("ok") for item in results) else 1


if __name__ == "__main__":
    sys.exit(main())
