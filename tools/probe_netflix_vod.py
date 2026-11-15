"""实机取证：Netflix VOD 三路只读来源在真机上各能拿到什么（为 agent/netflix_vod.py 定音）。

``netflix_vod.read_vod`` 合并三条来源，其中两条的判据还停在推断上，本探针逐路验证：

  1. 「video-title 文本」：``[data-uia="video-title"]`` 的 innerText 在静止与唤出
     控件栏两种状态下各是什么（实测线索：控件栏收回时该元素不在 DOM）——多语言
     解析模式（第 N 集 / Episode N / Capítulo N / T1 E6 / S1:E6 …）是否覆盖真机文案；
  2. 「appContext 元数据」：``window.netflix.appContext.state.playerApp`` →
     ``getVideoPlayerBySessionId``（会话 id 形如 ``watch-9c7192d0-…``）拿到的 player
     对象上到底有没有 season/episode/title 元数据字段（有界普查：自身属性一层、
     函数只记名字、字符串截 120、数组截 8）；``getMovieId()`` 与 URL id 是否一致；
  3. 「URL id」：``/watch/<id>`` 的内容 id（原生事实），作为另两路的身份基准。

只读取证（``page.evaluate`` + 一次真实指针位移唤出控件栏；不点、不导航、不 seek）。
DRM 画面是黑帧，判据全走 DOM 文本与 JS 对象，不截图。证据（三来源原始输出 +
解析结果 + ``read_vod`` 载荷）落 ``shots/netflix-vod.json``。

用法：
  python tools/probe_netflix_vod.py [--url "https://www.netflix.com/watch/<id>"]
                                    [--browser edge] [--wait 120]
                                    [--timeout 60000] [--json shots/netflix-vod.json]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import netflix_vod  # noqa: E402
from media_probe import feature_video, identify, read_player  # noqa: E402
from netflix_episodes import watch_id  # noqa: E402
from pv_browser import launch  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WATCH_URL = "https://www.netflix.com/watch/81023598"
# 正片时长门槛：postplay 推荐预览只有约 65 秒，不拿它当被测对象
FEATURE_MIN_SECONDS = 300.0


def wait_for_playback(page: Any, seconds: int) -> dict[str, Any] | None:
    """等正片可测（时长 > 门槛）；等不到返回 None（取证仍继续，只是标注未起播）。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        feature = feature_video(read_player(page))
        if feature is not None and (feature.get("duration") or 0) > FEATURE_MIN_SECONDS:
            return feature
        time.sleep(3)
    return None


def main() -> int:
    """打开播放页 → 三路来源原始读取与解析 → read_vod 载荷 → 证据落盘。"""
    parser = argparse.ArgumentParser(description="Netflix VOD 三路来源实机取证")
    parser.add_argument("--url", default=WATCH_URL,
                        help="播放页；/watch/<id> 形态，打开即自动播放")
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--wait", type=int, default=120, help="等待正片起播的秒数")
    parser.add_argument("--timeout", type=int, default=60_000, help="goto 超时（毫秒）")
    parser.add_argument("--json", default="shots/netflix-vod.json", help="证据 JSON 落盘路径")
    args = parser.parse_args()

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser, native_window=True)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=args.timeout)
            feature = wait_for_playback(page, args.wait)
            if feature is None:
                print("[WARN] 等待窗口内没有正片在播，仍继续只读取证", flush=True)
            else:
                print(f"[INFO] playing {identify(read_player(page))}", flush=True)

            # 三路来源，原始输出（零动作：不动鼠标，先记录静止状态）
            url_id = watch_id(page.url)
            print(f"[url] {page.url} id={url_id!r}", flush=True)
            idle_title = page.evaluate(netflix_vod.TITLE_READ_JS)
            print(f"[idle-title] {idle_title!r}", flush=True)
            census = page.evaluate(netflix_vod.PLAYER_CENSUS_JS)
            print(f"[player-api] {json.dumps(census, ensure_ascii=False)[:6000]}", flush=True)
            metadata = page.evaluate(netflix_vod.METADATA_JS)
            print(f"[player-metadata] {json.dumps(metadata, ensure_ascii=False)[:4000]}",
                  flush=True)
            duration_raw = page.evaluate(netflix_vod.DURATION_JS)
            print(f"[duration] {json.dumps(duration_raw, ensure_ascii=False)}", flush=True)

            # 解析结果（与 read_vod 用同一批纯函数，不另写一份判据）
            parsed_title = netflix_vod.parse_video_title(idle_title)
            api_coords = netflix_vod.coords_from_census(census)
            meta_coords = netflix_vod.coords_from_metadata(metadata)
            print(f"[parse video-title] {json.dumps(parsed_title, ensure_ascii=False)}",
                  flush=True)
            print(f"[parse player-api] {json.dumps(api_coords, ensure_ascii=False)}",
                  flush=True)
            print(f"[parse player-metadata] {json.dumps(meta_coords, ensure_ascii=False)}",
                  flush=True)

            # 唤出控件栏再读一次标题：实测控件收回时 video-title 不在 DOM——
            # 「静止读不到、唤出后读得到」正是零动作 read_vod 的能力边界证据
            metrics = page.evaluate("() => ({w: innerWidth, h: innerHeight})")
            page.mouse.move(metrics["w"] / 2, metrics["h"] / 2)
            page.wait_for_timeout(800)
            revealed_title = page.evaluate(netflix_vod.TITLE_READ_JS)
            print(f"[revealed-title] {revealed_title!r}", flush=True)
            if revealed_title != idle_title:
                print("[parse revealed-title] "
                      f"{json.dumps(netflix_vod.parse_video_title(revealed_title), ensure_ascii=False)}",
                      flush=True)

            # 生产函数本体（唤出后读取，代表最佳零动作状态）
            info = netflix_vod.read_vod(page)
            print(f"[read_vod] {json.dumps(info.to_payload(), ensure_ascii=False)}", flush=True)
            print(f"[read_vod.evidence] "
                  f"{json.dumps(info.evidence, ensure_ascii=False)[:4000]}", flush=True)
            print(f"[SUMMARY] readable={info.readable} source={info.source} "
                  f"coordinates={info.coordinates} content_id={info.content_id} "
                  f"duration={info.duration_seconds}", flush=True)

            report = {
                "url": page.url,
                "url_id": url_id,
                "playing": feature is not None,
                "sources": {
                    "video_title_idle": idle_title,
                    "video_title_revealed": revealed_title,
                    "player_api": census,
                    "player_metadata": metadata,
                    "duration": duration_raw,
                },
                "parsed": {
                    "video_title": parsed_title,
                    "player_api": api_coords,
                    "player_metadata": meta_coords,
                },
                "read_vod": info.to_payload(),
                "read_vod_evidence": info.evidence,
            }
            path = Path(args.json)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                            encoding="utf-8")
            print(f"[INFO] evidence written to {path}", flush=True)
            return 0 if info.readable else 1
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
