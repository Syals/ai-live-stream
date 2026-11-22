"""实机取证：Netflix 的剧名（``series_title``）在连续集之间是否稳定。

为什么需要这一步（2026-11-22）：Disney+ 已按剧名识别「季末换到另一部剧」，
但还没有给 Netflix 开同一道保护。开之前必须先证明两件事：

1. **同一部剧的连续集**里，``netflix_vod.read_vod`` 返回的 ``series_title`` 逐字一致
   （启动基线/换集落地都是同一个值）；
2. 它有两个来源——元数据树的 ``video.title`` 与 ``[data-uia=video-title]`` 文本前缀——
   在**控件收回**（零动作，监控逐拍/转移拍）与**唤出控件**两种状态下是否给出同一串。
   两次读数来源不同时若带不同装饰（季标记、分隔符），整串比较就会误判「换剧」，
   进而误发 ``next_episode_missing`` 停掉整轮录制。

做法：同一部剧上连续走 N 集，每集在两种状态下各读一次，并记录原始
``document.title`` / video-title 文本 / 元数据 ``video.title``；只读 + 原生点
「下一集」推进（不 seek、不改页面）。证据落 ``shots/netflix-series-title.json``。

用法：
  python tools/probe_netflix_series_title.py [--url "https://www.netflix.com/watch/<id>"]
      [--episodes 3] [--browser edge] [--wait 120] [--json shots/netflix-series-title.json]
      [--other-url "https://www.netflix.com/watch/<另一部剧>"]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import netflix_vod  # noqa: E402
from media_probe import feature_video, read_player  # noqa: E402
from netflix_episodes import (  # noqa: E402
    click_next_control,
    locate_next_control,
    page_url,
    watch_id,
)
from providers import hover_visible_player  # noqa: E402
from pv_browser import launch  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WATCH_URL = "https://www.netflix.com/watch/81023598"
# 正片时长门槛：postplay 推荐预览只有约 65 秒，不拿它当被测对象
FEATURE_MIN_SECONDS = 300.0
# 零动作读数的轮数/间隔：确认控件收回后剧名仍稳定（不是只读到一次）
ZERO_ACTION_READS = 3
ZERO_ACTION_GAP_MS = 2_000
# 换集后等新一集元数据挂上的预算：实测「首探针→读到正片」6.1-18.1 秒
NEXT_EPISODE_READY_SECONDS = 30


def _clip(value: Any, limit: int = 160) -> str | None:
    if not isinstance(value, str):
        return None
    return value[:limit]


def _document_title(page: Any) -> str | None:
    try:
        return _clip(page.title())
    except PlaywrightError:
        return None


def read_snapshot(page: Any, *, reveal: bool) -> dict[str, Any]:
    """一次只读取证：read_vod 载荷 + 两路原始标题（来源可复核）。"""
    if reveal:
        hover_visible_player(page, settle_ms=300)
        page.wait_for_timeout(700)
    vod = netflix_vod.read_vod(page)
    try:
        raw_video_title = page.evaluate(netflix_vod.TITLE_READ_JS)
    except PlaywrightError:
        raw_video_title = None
    try:
        metadata = page.evaluate(netflix_vod.METADATA_JS)
    except PlaywrightError:
        metadata = None
    api = netflix_vod.coords_from_metadata(metadata) \
        if isinstance(metadata, dict) else netflix_vod.coords_from_metadata(None)
    parsed = netflix_vod.parse_video_title(raw_video_title)
    return {
        "revealed": reveal,
        "document_title": _document_title(page),
        "raw_video_title": _clip(raw_video_title),
        "dom_series_title": parsed["series_title"],
        "dom_coordinates": [parsed["season"], parsed["episode"]],
        "api_series_title": api["series_title"],
        "api_coordinates": [api["season"], api["episode"]],
        "api_found": bool((metadata or {}).get("found")) if isinstance(metadata, dict) else False,
        "readable": vod.readable,
        "source": vod.source,
        "series_title": vod.series_title,
        "coordinates": list(vod.coordinates),
        "duration_seconds": vod.duration_seconds,
        "url": page_url(page),
        "watch_id": watch_id(page_url(page)),
    }


def wait_for_playback(page: Any, seconds: int) -> dict[str, Any] | None:
    """等正片可测（时长 > 门槛）；等不到返回 None（取证继续，只是标注未起播）。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        feature = feature_video(read_player(page))
        if feature is not None and (feature.get("duration") or 0) > FEATURE_MIN_SECONDS:
            return feature
        page.wait_for_timeout(2_000)
    return None


def wait_for_next_episode(page: Any, previous_id: str | None,
                          seconds: int = NEXT_EPISODE_READY_SECONDS) -> dict[str, Any]:
    """等换集落地并让元数据挂上；返回 waited_seconds 与最终 watch id。"""
    started = time.monotonic()
    deadline = started + seconds
    latest: dict[str, Any] = {}
    while time.monotonic() < deadline:
        page.wait_for_timeout(1_000)
        current = watch_id(page_url(page))
        vod = netflix_vod.read_vod(page)
        latest = {"watch_id": current, "readable": vod.readable,
                  "coordinates": list(vod.coordinates),
                  "series_title": vod.series_title, "source": vod.source}
        if current and previous_id and current != previous_id \
                and (vod.coordinates_known() or vod.series_title):
            break
    latest["waited_seconds"] = round(time.monotonic() - started, 2)
    return latest


def read_episode(page: Any, index: int) -> dict[str, Any]:
    """一集的完整读数：零动作 × N（控件收回）→ 唤出后再读一次。"""
    zero_action: list[dict[str, Any]] = []
    for step in range(ZERO_ACTION_READS):
        if step:
            page.wait_for_timeout(ZERO_ACTION_GAP_MS)
        zero_action.append(read_snapshot(page, reveal=False))
    revealed = read_snapshot(page, reveal=True)
    return {"index": index, "zero_action": zero_action, "revealed": revealed}


def verdict(episodes: list[dict[str, Any]],
            other: dict[str, Any] | None) -> dict[str, Any]:
    """把逐集读数归并成「能不能开整串比较」的结论。"""
    per_episode_titles = []
    for item in episodes:
        reads = [*item["zero_action"], item["revealed"]]
        titles = {read["series_title"] for read in reads if read["series_title"]}
        per_episode_titles.append(sorted(titles))
    all_titles = {title for titles in per_episode_titles for title in titles}
    api_titles = {read["api_series_title"] for item in episodes
                  for read in [*item["zero_action"], item["revealed"]]
                  if read["api_series_title"]}
    dom_titles = {read["dom_series_title"] for item in episodes
                  for read in [*item["zero_action"], item["revealed"]]
                  if read["dom_series_title"]}
    sources = sorted({read["source"] for item in episodes
                      for read in [*item["zero_action"], item["revealed"]]})
    zero_action_missing = sum(
        1 for item in episodes for read in item["zero_action"]
        if not read["series_title"])
    zero_action_reads = sum(len(item["zero_action"]) for item in episodes)
    api_dom_pairs = [(read["api_series_title"], read["dom_series_title"])
                     for item in episodes
                     for read in [*item["zero_action"], item["revealed"]]
                     if read["api_series_title"] and read["dom_series_title"]]
    return {
        "episodes_seen": len(episodes),
        "titles_by_episode": per_episode_titles,
        "all_titles": sorted(all_titles),
        "same_series_stable": len(all_titles) <= 1,
        "api_titles": sorted(api_titles),
        "dom_titles": sorted(dom_titles),
        "api_dom_identical": (None if not api_dom_pairs
                              else all(api == dom for api, dom in api_dom_pairs)),
        "api_dom_pairs": api_dom_pairs,
        "sources": sources,
        "zero_action_missing": zero_action_missing,
        "zero_action_reads": zero_action_reads,
        "zero_action_always_titled": zero_action_missing == 0 and zero_action_reads > 0,
        "other_series_title": None if other is None else other["series_title"],
        "other_series_differs": (None if other is None or not other["series_title"]
                                 or len(all_titles) != 1
                                 else other["series_title"] not in all_titles),
    }


def run(args: argparse.Namespace) -> int:
    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        evidence: dict[str, Any] = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "browser": args.browser,
            "requested_url": args.url,
            "episodes": [],
            "other": None,
            "errors": [],
        }
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            if "/login" in page_url(page):
                evidence["errors"].append("signed_out")
                print("[FAIL] Netflix 未登录（落到 /login）；先在 pv-profile-edge 里登录后重跑")
                return 2
            feature = wait_for_playback(page, args.wait)
            if feature is None:
                evidence["errors"].append("feature_not_playing")
                print("[WARN] 等待窗口内没有正片在播（时长 > 300s），仍继续只读取证")
            previous_id = watch_id(page_url(page))
            for index in range(args.episodes):
                episode = read_episode(page, index + 1)
                evidence["episodes"].append(episode)
                print(f"[EP {index + 1}] zero-action="
                      f"{[read['series_title'] for read in episode['zero_action']]} "
                      f"revealed={episode['revealed']['series_title']!r} "
                      f"source={episode['revealed']['source']} "
                      f"coords={episode['revealed']['coordinates']}", flush=True)
                if index + 1 >= args.episodes:
                    break
                controls = SimpleNamespace(reveal=hover_visible_player)
                located = locate_next_control(page, controls)
                button = located["button"]
                if button is None:
                    evidence["errors"].append({
                        "where": f"episode {index + 1}",
                        "error": "no_next_episode",
                        "attempts": located["attempts"],
                        "candidates": located["candidates"],
                    })
                    print("[WARN] 没有「下一集」控件，停止推进（季末/单选/电影）")
                    break
                clicked = click_next_control(page, button)
                landed = wait_for_next_episode(page, previous_id)
                evidence.setdefault("advances", []).append(
                    {"from": previous_id, "mechanism": located["mechanism"],
                     "clicked": clicked, "landed": landed})
                print(f"[NEXT] {previous_id} -> {landed['watch_id']} "
                      f"(waited {landed['waited_seconds']}s)", flush=True)
                previous_id = landed["watch_id"]
            if args.other_url:
                page.goto(args.other_url, wait_until="domcontentloaded", timeout=60_000)
                deadline = time.monotonic() + 20
                other = read_snapshot(page, reveal=False)
                while time.monotonic() < deadline and not (
                        other["series_title"] or other["coordinates"][0] is not None):
                    page.wait_for_timeout(1_500)
                    other = read_snapshot(page, reveal=False)
                evidence["other"] = other
                print(f"[OTHER] {other['url']} -> series_title={other['series_title']!r} "
                      f"source={other['source']} coords={other['coordinates']}")
        except Exception as exc:  # noqa: BLE001 - 探针要把失败现场落盘再退出
            evidence["errors"].append(
                {"where": "run", "error": type(exc).__name__, "message": str(exc)[:300]})
            print(f"[FAIL] {type(exc).__name__}: {exc}", flush=True)
        finally:
            evidence["verdict"] = verdict(evidence["episodes"], evidence["other"])
            path = Path(args.json)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                            encoding="utf-8")
            print(f"[VERDICT] {json.dumps(evidence['verdict'], ensure_ascii=False)}")
            print(f"[EVIDENCE] {path.resolve()}")
            ctx.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Netflix 剧名稳定性实机取证")
    parser.add_argument("--url", default=WATCH_URL,
                        help="播放页；/watch/<id> 形态，打开即自动播放")
    parser.add_argument("--episodes", type=int, default=3, help="连续读几集（默认 3）")
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--wait", type=int, default=120, help="等待正片起播的秒数")
    parser.add_argument("--json", default="shots/netflix-series-title.json")
    parser.add_argument("--other-url", default=None,
                        help="可选：另一部剧的播放页，用于正向对照（剧名应不同）")
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
