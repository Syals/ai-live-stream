"""实机跑一遍 Netflix 的切集动作（`netflix_episodes.advance_episode`，不点「回到开头」）。

离线回归（`tests/test_netflix_episodes.py`）用的是假页面；这个探针用**真实播放页**
验证同一段代码：唤出控件 → 找到原生「下一集」→ 原生鼠标点它 → 等 URL 换集 +
正片推进 → 暂停在起点。跑完打印落点集 ID、暂停位置与用了哪条机制。

判据全部走 CDP 数值与 DOM 属性（DRM 画面是黑帧），不做像素比对；不修改页面源码、
不注入行为脚本。

用法：
  python tools/probe_netflix_advance.py [--url "https://www.netflix.com/watch/<id>"]
                                        [--browser edge] [--wait 120]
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

from media_probe import feature_video, read_player
from netflix_episodes import advance_episode, watch_id
from playback_errors import CommandError
from providers import EpisodeControls, get_provider, hover_visible_player
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WATCH_URL = "https://www.netflix.com/watch/81023598"
FEATURE_MIN_SECONDS = 300.0


def feature(page: Page) -> dict[str, Any] | None:
    """读正片（与 worker 判据同源：时长门槛 + 有画面）。"""
    player = read_player(page)
    video = feature_video(player)
    if video is None or (video.get("duration") or 0) <= FEATURE_MIN_SECONDS:
        return None
    return video


def controls_for(provider: Any) -> EpisodeControls:
    """用 provider 的公开能力拼出切集需要的控制（worker 里是同一套实现）。"""

    def pause(page: Page) -> float | None:
        if not provider.ensure_paused(page):
            raise RuntimeError("pause was not confirmed")
        video = feature(page)
        return video.get("t") if video else None

    def wait_advance(page: Page, **_kwargs: Any) -> dict[str, Any]:
        previous: float | None = None
        for _ in range(20):
            video = feature(page)
            if video is not None and not video.get("paused"):
                position = video.get("t")
                if previous is not None and position is not None and position > previous:
                    return {"t": position}
                previous = position
            page.wait_for_timeout(3_000)
        raise RuntimeError("the next episode did not advance")

    return EpisodeControls(
        playing=lambda page: (v if (v := feature(page)) and not v.get("paused") else None),
        pause=pause,
        close_player=lambda _page: None,  # Netflix 没有覆盖层要关
        wait_advance=wait_advance,
        reveal=hover_visible_player,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Netflix 切集动作实机验证")
    parser.add_argument("--browser", default="edge")
    parser.add_argument("--url", default=WATCH_URL)
    parser.add_argument("--wait", type=int, default=120, help="等待起播的秒数")
    args = parser.parse_args()

    provider = get_provider("netflix")
    controls = controls_for(provider)
    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            deadline = time.monotonic() + args.wait
            while time.monotonic() < deadline:
                video = feature(page)
                if video is not None and not video.get("paused") and (video.get("t") or 0) > 0:
                    break
                page.wait_for_timeout(3_000)
            else:
                print("[FAIL] no feature playback before the wait expired", flush=True)
                return 1
            current = watch_id(page.url)
            print(f"[INFO] playing {json.dumps({'url': page.url, 'detail_id': current, 't': video.get('t')})}",
                  flush=True)
            try:
                result = advance_episode(page, controls, pause=True, previous_id=current)
            except CommandError as exc:
                # 季末就是走这里：没有「下一集」控件 → no_next_episode（生产侧会变成
                # manual_intervention_required）。把 details 原样打出来当证据。
                print(f"[RESULT-NO-NEXT] code={exc.code} "
                      f"details={json.dumps(exc.details, ensure_ascii=False)}", flush=True)
                print(f"[SUMMARY] ok={exc.code == 'no_next_episode'} detail_id={current} "
                      f"reason={exc.code}", flush=True)
                return 0 if exc.code == "no_next_episode" else 1
            landed = watch_id(page.url)
            print(f"[RESULT] {json.dumps(result, ensure_ascii=False)}", flush=True)
            video = feature(page)
            ok = bool(
                landed
                and landed != current
                and result.get("anchor", {}).get("detail_id") == landed
                and video is not None
                and video.get("paused") is True
            )
            print(f"[SUMMARY] ok={ok} detail_id {current} -> {landed} "
                  f"paused={video.get('paused') if video else None} "
                  f"t={video.get('t') if video else None} "
                  f"mechanism={result.get('mechanism')}", flush=True)
            return 0 if ok else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
