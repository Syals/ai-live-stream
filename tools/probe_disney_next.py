"""实测 Disney+ 的「下一集从哪来」：控件普查、原生点击与切集落点。

Disney+ 没有 Netflix 的 ``[data-uia="control-next"]``、也没有 Prime 的季页集清单，
所以 ``agent/disneyplus_episodes.py`` 的判据分两层（集身份 = 播放页 URL 的 id 段；
下一集 = 语义文案 + 属性命名 + 视口位置的加权打分）。这个探针就是那两层判据的
实机取证入口，只读为主：

  A. **普查**（默认）：先做一次真实指针位移把控件栏唤出（不点击），再打印播放页的
     URL/标题/集 id、正片视频源与位置、**视口下半区全部可见控件**（真实文案与
     ``data-testid`` 都在这里，用来校准关键词表与选择器假设）、以及候选打分排序。
     实测教训：控件栏在指针静止后会自动收回，不先唤出时普查会打印 0 候选
     （`shots/disney-next-advance.log`）；唤出后同一次运行就能看到真实控件。
  B. ``--click-next``：唤出控件栏 → 用生产函数找「下一集」→ 原生鼠标点它 →
     采样 URL / 视频源 / 位置，观察落点与换源；
  C. ``--advance``：直接跑 ``disneyplus_episodes.advance_episode``（暂停在起点），
     验证生产路径而不是另写一套。

判据全部走 DOM 属性与 CDP 数值（DRM 画面是黑帧），不截图、不做像素比对；
不修改页面源码、不注入行为脚本。

用法：
  python tools/probe_disney_next.py                       # 默认只读普查（会移动指针唤出控件栏）
  python tools/probe_disney_next.py "<play url>"          # 指定播放页
  python tools/probe_disney_next.py "<play url>" --advance
  python tools/probe_disney_next.py "<play url>" --click-next --wait 120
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

from disneyplus_episodes import (
    advance_episode,
    click_next_control,
    locate_next_control,
    page_url,
    play_id,
    ranked_candidates,
    read_next_controls,
)
from playback_errors import CommandError
from providers import EpisodeControls, get_provider, hover_visible_player
from pv_browser import launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# 本机 profile 历史里实测在播放的播放页（只作为默认值，可用参数覆盖）
PLAY_URL = "https://www.disneyplus.com/es-es/play/e3da4ea9-8fc6-498c-b47a-197e52e1cb98"
# 落地观察窗口：换源 + 起播实测要几秒到十几秒
LANDING_OBSERVE_SECONDS = 40
# 控制栏在视口下半区；普查只打印这块，避免整页回显
BOTTOM_REGION = 0.5


def controls_for(provider: Any) -> EpisodeControls:
    """用 provider 的公开能力拼出切集需要的控制（worker 里是同一套实现）。"""

    def state(page: Page) -> dict[str, Any] | None:
        return provider.read_state(page)

    def pause(page: Page) -> float | None:
        if not provider.ensure_paused(page):
            raise RuntimeError("pause was not confirmed")
        return provider.time_of(state(page))

    def wait_advance(page: Page, **_kwargs: Any) -> dict[str, Any]:
        # 与 worker 同一判据：非单调站点（Disney+）按「比见过的最好位置多走
        # progress_min_seconds」算推进，不能按严格递增（内容时间会小幅倒退）。
        best: float | None = None
        for _ in range(20):
            position = provider.time_of(state(page))
            if position is not None:
                if best is None:
                    best = position
                elif position >= best + provider.progress_min_seconds:
                    return {"position": position}
                elif position > best:
                    best = position
            page.wait_for_timeout(3_000)
        raise RuntimeError("the next episode did not advance")

    return EpisodeControls(
        playing=lambda page: (lambda feature: feature if feature and not feature.get("paused")
                              else None)(provider.feature_state(state(page))),
        pause=pause,
        close_player=lambda _page: None,  # Disney+ 换集不需要先关播放器
        wait_advance=wait_advance,
        reveal=hover_visible_player,
    )


def census(page: Page) -> dict[str, Any]:
    """只读普查：集身份、视频源、下半区控件与按生产函数打分后的候选。"""
    scan = read_next_controls(page)
    viewport = scan.get("viewport") or {}
    height = float(viewport.get("h") or 0)
    bottom = [item for item in scan.get("candidates") or []
              if height and float(item.get("y") or 0) >= height * BOTTOM_REGION]
    return {
        "url": page_url(page),
        "title": scan.get("title"),
        "play_id": play_id(page_url(page)),
        "viewport": viewport,
        "videos": scan.get("videos"),
        "bottom_controls": len(bottom),
        "ranked": ranked_candidates(scan)[:6],
        "_bottom": bottom,
    }


def print_census(info: dict[str, Any]) -> None:
    print(f"[INFO] url={info['url']}", flush=True)
    print(f"[INFO] title={info['title']!r} play_id={info['play_id']}", flush=True)
    print(f"[INFO] viewport={info['viewport']} videos="
          f"{json.dumps(info['videos'], ensure_ascii=False)}", flush=True)
    print(f"[INFO] ranked next-episode candidates ({len(info['ranked'])}):", flush=True)
    for item in info["ranked"]:
        print(f"    score={item['score']:3d} {item['tag']:7s} y={item['y']:4d} x={item['x']:4d} "
              f"{item['w']:4d}x{item['h']:3d} shadow={item['inShadow']} "
              f"attrs={json.dumps(item['attrs'], ensure_ascii=False)} "
              f"cls={item['cls'][:40]!r} label={item['label'][:50]!r}", flush=True)
    print(f"[INFO] 下半区可见控件（前 20，校准关键词/选择器用）:", flush=True)
    for item in info["_bottom"][:20]:
        print(f"    {item['tag']:8s} y={item['y']:4d} x={item['x']:4d} {item['w']:4d}x{item['h']:3d} "
              f"testid={json.dumps(item['attrs'], ensure_ascii=False)[:60]:60s} "
              f"text={(item['text'] or item['aria'])[:50]!r}", flush=True)


def video_feature(provider: Any, page: Page) -> dict[str, Any] | None:
    """读正片（与 worker 同源：provider 的 feature_state）。"""
    return provider.feature_state(provider.read_state(page))


def observe_landing(provider: Any, page: Page, *, seconds: int) -> list[dict[str, Any]]:
    """采样 URL 与正片位置：换集时 URL/换源/位置都会变，逐拍打出来当证据。"""
    samples: list[dict[str, Any]] = []
    started = time.monotonic()
    while time.monotonic() - started < seconds:
        scan = read_next_controls(page)
        videos = [video for video in scan.get("videos") or []
                  if not str(video.get("size") or "0x0").startswith("0x")]
        largest = max(videos, key=lambda video: (video.get("w") or 0) * (video.get("h") or 0),
                      default={})
        sample = {
            "at": round(time.monotonic() - started, 1),
            "play_id": play_id(page_url(page)),
            "src": largest.get("src"),
            "t": provider.time_of(provider.read_state(page)),
            "paused": largest.get("paused"),
        }
        samples.append(sample)
        print(f"[SAMPLE] {json.dumps(sample, ensure_ascii=False)}", flush=True)
        page.wait_for_timeout(2_000)
    return samples


def main() -> int:
    parser = argparse.ArgumentParser(description="Disney+「下一集」控件与切集实机验证")
    parser.add_argument("url", nargs="?", default=PLAY_URL)
    parser.add_argument("--browser", default="chrome",
                        help="Disney+ 在 Edge 上实测不真正播放，默认 chrome")
    parser.add_argument("--wait", type=int, default=120, help="等待起播的秒数")
    parser.add_argument("--click-next", action="store_true", help="原生点一次「下一集」并观察落点")
    parser.add_argument("--advance", action="store_true", help="跑生产函数 advance_episode")
    parser.add_argument("--observe", type=int, default=LANDING_OBSERVE_SECONDS,
                        help="落地观察秒数")
    args = parser.parse_args()

    provider = get_provider("disneyplus")
    controls = controls_for(provider)
    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            deadline = time.monotonic() + args.wait
            feature: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                feature = video_feature(provider, page)
                if feature is not None and not feature.get("paused"):
                    break
                page.wait_for_timeout(3_000)
            # 控件栏在指针静止后会收回：先做一次真实位移（不点击），否则普查会打印 0 候选
            controls.reveal(page)
            print_census(census(page))
            if feature is None:
                print("[FAIL] no feature player before the wait expired", flush=True)
                return 1

            current = play_id(page_url(page))
            print(f"[INFO] current play_id={current} "
                  f"feature={json.dumps(feature, ensure_ascii=False)[:200]}", flush=True)

            if args.click_next:
                located = locate_next_control(page, controls)
                print(f"[INFO] located attempts={located['attempts']} "
                      f"button={json.dumps(located['button'], ensure_ascii=False)[:300]}",
                      flush=True)
                if located["button"] is None:
                    print("[RESULT-NO-NEXT] 没有命中任何「下一集」候选："
                          "用上面的下半区控件清单校准关键词/选择器", flush=True)
                    return 1
                clicked = click_next_control(page, located["button"])
                print(f"[CLICK] {json.dumps(clicked, ensure_ascii=False)}", flush=True)
                observe_landing(provider, page, seconds=args.observe)
                print(f"[SUMMARY] click_next play_id {current} -> {play_id(page_url(page))}",
                      flush=True)
                return 0

            if args.advance:
                try:
                    result = advance_episode(page, controls, pause=True,
                                             previous_id=current)
                except CommandError as exc:
                    print(f"[RESULT-ERROR] code={exc.code} "
                          f"details={json.dumps(exc.details, ensure_ascii=False)[:400]}",
                          flush=True)
                    # 季末/电影：no_next_episode 是预期结果，不是探针失败
                    return 0 if exc.code == "no_next_episode" else 1
                print(f"[RESULT] {json.dumps(result, ensure_ascii=False)}", flush=True)
                landed = play_id(page_url(page))
                after = video_feature(provider, page)
                ok = bool(result.get("anchor", {}).get("detail_id") == landed
                          and after is not None and after.get("paused") is True)
                print(f"[SUMMARY] ok={ok} play_id {current} -> {landed} "
                      f"mechanism={result.get('mechanism')} "
                      f"evidence={result.get('landing', {}).get('evidence')} "
                      f"paused={after.get('paused') if after else None} "
                      f"t={provider.time_of(provider.read_state(page))}", flush=True)
                return 0 if ok else 1
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
