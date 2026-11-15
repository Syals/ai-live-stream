"""实机验证 Netflix 站点播放器对象的 ``seek``：存在性、落点、是否唤出进度条。

背景（``tools/probe_netflix_silent_resume.py`` 的实测矩阵结论）：Netflix 上
「暂停 → 播放」这个状态转换必然唤出进度条（~2.1-2.4s 后自消），与走什么输入
（元素 API / 原生按键 / playerApp.play）无关；而在播态调 ``play()``（无状态
转换，m11）不唤出。因此「全程不亮条子」只剩一条没验过的路：**在播态直接
``player.seek(0)`` 回开头，全程不发生暂停/恢复**。

本探针回答三个问题（判据全走 CDP 数值 + 纯 DOM 控件探针，DRM 黑帧不截图）：

  1. ``player`` 对象上有没有 ``seek``（完整枚举 key，不截断）；
  2. ``seek(60)`` / ``seek(0)`` 的落点是否准确（先 seek(60) 验证单位与生效，
     再 seek(0) 验证回开头；两者的落点都能读才是证据）；
  3. 整条链路（不暂停、零输入）是否唤出进度条 —— 开头先做一次正对照
     （真实位移必唤出，否则控件探针坏了，后面全不可信），之后除 seek 外零输入。

不修改页面源码、不注入行为脚本：只调用站点挂在 ``window.netflix.appContext``
上的自己的方法（与 Disney+ 的 ``player_api`` 同构）。

用法：
  python tools/probe_netflix_player_seek.py [--url "https://www.netflix.com/watch/<id>"]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from media_probe import feature_video, identify, read_player  # noqa: E402
from probe_netflix_silent_resume import (  # noqa: E402
    DEFAULT_URL,
    launch,
    read_playback,
    wait_controls,
)
from providers import get_provider  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

POLL_MS = 200
FEATURE_MIN_SECONDS = 300.0

# 取 player 对象 + 完整枚举 key 类型；只调用与 seek 相关的方法
PLAYER_SEEK_JS = r"""([action, value]) => {
  const out = {found: false, action, value, reason: null};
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
    if (!player) return {...out, reason: 'no_player_for_session'};
    out.found = true;
    if (action === 'enumerate') {
      out.keys = Object.keys(player).map((k) => {
        let kind = 'unknown';
        try { kind = typeof player[k]; } catch (e) { kind = 'throws'; }
        return `${k}:${kind}`;
      });
      return out;
    }
    if (typeof player.seek !== 'function') {
      out.reason = 'player_has_no_seek';
      out.keys = Object.keys(player).filter((k) => /seek|time|position/i.test(k));
      return out;
    }
    if (action === 'seek') {
      out.seekLength = player.seek.length;
      try { player.seek(value); out.called = true; }
      catch (e) { out.called = false; out.error = String((e && e.name) || e); }
      return out;
    }
  } catch (e) {
    return {...out, reason: String((e && e.name) || e)};
  }
  return {...out, reason: 'unknown_action'};
}"""


def player_call(page: Page, action: str, value: float | None = None) -> dict[str, Any]:
    """在主文档里执行 PLAYER_SEEK_JS（playerApp 挂在主文档 window 上）。"""
    return page.main_frame.evaluate(PLAYER_SEEK_JS, [action, value])


def wait_feature(page: Page, wait_seconds: int) -> dict[str, Any] | None:
    """等正片可测（同 silent_resume 探针的门槛）。"""
    provider = get_provider("netflix")
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        state = provider.read_state(page)
        if state is not None and provider.is_signed_out(state):
            print("[FAIL] profile 未登录 Netflix。")
            return None
        feature = feature_video(read_player(page))
        if feature is not None and (feature.get("duration") or 0) > FEATURE_MIN_SECONDS \
                and (feature.get("ready") or 0) >= 2:
            return feature
        time.sleep(5)
    return None


def monitor(page: Page, seconds: float, label: str) -> dict[str, Any]:
    """观察窗口：控件是否出现、位置/暂停态轨迹（除被测动作外零输入）。"""
    started = time.monotonic()
    timeline: list[dict[str, Any]] = []
    while time.monotonic() - started < seconds:
        provider = get_provider("netflix")
        elapsed = round((time.monotonic() - started) * 1000)
        state = read_playback(page)
        timeline.append({"ms": elapsed, "controls": provider.controls_visible(page),
                         "paused": state["paused"], "t": state["t"]})
        page.wait_for_timeout(POLL_MS)
    flags = "".join("C" if row["controls"] else "." for row in timeline)
    appeared = any(row["controls"] for row in timeline)
    print(f"[MON {label}] controls_ever={appeared} {flags}")
    print(f"[MON {label}] t 轨迹: {[row['t'] for row in timeline]}")
    return {"controls_ever_appeared": appeared,
            "controls_appeared_ms": next((row["ms"] for row in timeline if row["controls"]), None),
            "timeline": timeline}


def main() -> int:
    """入口：开窗 → 正对照 → 枚举 → seek(60) → seek(0)，全程记录控件与落点。"""
    parser = argparse.ArgumentParser(description="Netflix player.seek(0) 实机验证")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--wait-feature", type=int, default=90)
    parser.add_argument("--window-seconds", type=float, default=8.0)
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    provider = get_provider("netflix")
    report: dict[str, Any] = {"url": args.url, "browser": args.browser, "phases": []}
    with sync_playwright() as p:
        context = launch(p, browser=args.browser, native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            feature = wait_feature(page, args.wait_feature)
            if feature is None:
                print("[FAIL] 没有可测正片")
                return 1
            print(f"[INFO] 正片：{identify(read_player(page))}")

            # 0) 正对照：真实位移必须唤出控件，否则后面的 controls=false 不可信
            metrics = page.evaluate("() => ({w: innerWidth, h: innerHeight})")
            page.mouse.move(metrics["w"] / 2 - 80, metrics["h"] / 2)
            page.wait_for_timeout(400)
            positive = provider.controls_visible(page)
            print(f"[CHECK] 正对照（真实位移后控件必须可见）：{positive}")
            report["probe_positive_control"] = positive
            if not positive:
                print("[FAIL] 控件探针在「有控件」一侧坏掉，终止。")
                return 1

            # 1) 等控件自然收回 + 确认在播（之后零输入）
            fade = wait_controls(page, provider, want_visible=False, timeout_seconds=20.0)
            playing = read_playback(page)
            print(f"[BASE] 控件收回 ok={fade['ok']} seconds={fade['seconds']}；"
                  f"paused={playing['paused']} t={playing['t']}")
            report["baseline"] = {"fade": fade, "state": playing}
            if playing["paused"] is not False:
                print("[FAIL] 基线不在播，先人工/脚本恢复后再跑")
                return 1
            if (playing["t"] or 0) < 30:
                print("[SETUP] 位置太靠头（<30s），等自然推进到 30s 以上再测，"
                      "否则 seek(0) 的落点没有区分度")
                while (read_playback(page)["t"] or 0) < 30:
                    page.wait_for_timeout(1000)

            # 2) 完整枚举 player 的 key（上一轮只截了 24 个）
            enum = player_call(page, "enumerate")
            seek_keys = [k for k in (enum.get("keys") or []) if "seek" in k.lower()]
            print(f"[ENUM] player keys 共 {len(enum.get('keys') or [])} 个；"
                  f"含 seek 的：{seek_keys}")
            report["enumeration"] = enum

            # 3) seek(60)：验证签名/单位与生效（0.06 vs 60 直接分辨 ms/s）
            before60 = read_playback(page)
            call60 = player_call(page, "seek", 60)
            print(f"[SEEK60] before t={before60['t']} call={json.dumps(call60)[:200]}")
            mon60 = monitor(page, args.window_seconds, "seek60")
            after60 = read_playback(page)
            print(f"[SEEK60] after t={after60['t']} paused={after60['paused']}")
            report["phases"].append({"name": "seek60", "before": before60, "call": call60,
                                     "after": after60, "monitor": mon60})

            # 4) 回到隐藏基线后再 seek(0)（目标问题本体）
            fade2 = wait_controls(page, provider, want_visible=False, timeout_seconds=20.0)
            before0 = read_playback(page)
            call0 = player_call(page, "seek", 0)
            print(f"[SEEK0] before t={before0['t']} call={json.dumps(call0)[:200]}")
            mon0 = monitor(page, args.window_seconds, "seek0")
            after0 = read_playback(page)
            print(f"[SEEK0] after t={after0['t']} paused={after0['paused']} ready={after0['ready']}")
            report["phases"].append({"name": "seek0", "baseline_fade": fade2,
                                     "before": before0, "call": call0,
                                     "after": after0, "monitor": mon0})
        finally:
            context.close()

    ok_seek = bool(call0.get("called"))
    landed = (after0.get("t") is not None and after0["t"] <= 2.0)
    no_bar = not (mon60["controls_ever_appeared"] or mon0["controls_ever_appeared"])
    print("\n=== 结论 ===")
    print(f"seek 存在并调用成功 : {ok_seek}（keys={seek_keys}）")
    print(f"seek(0) 落点 <= 2s   : {landed}（after t={after0.get('t')}）")
    print(f"全程未唤出进度条     : {no_bar}")
    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[INFO] 结果已写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
