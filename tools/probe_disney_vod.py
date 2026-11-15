"""实机取证：Disney+ 播放页的 VOD 三来源读取（只读，用户自己跑）。

取证要回答的两个问题（``agent/disneyplus_vod.py`` 的判据靠它校准）：

  1. **fiber 播放器对象里到底有没有 (季, 集)/剧名元数据？** 普查树全量打印
     （player 一层键名 + 有界三层值），人工确认哪些键是结构化季集字段、
     时长字段叫什么/什么单位；``player_api`` 能不能当最高置信坐标来源由此定。
  2. **DOM 文本里有没有可解析的季集标记？** 控件栏收回（零动作、不移动指针）
     与唤出两种状态下的可见文本不同；这里零动作读取，逐条打印命中
     ``disneyplus_vod`` 多语言模式的片段与解析出的 (季, 集)，校准模式表。

正片是 MSE 流（duration 恒 null），时长只能来自 fiber 元数据——探针会把
普查树里的 duration 命中与换算结果一并打出。

用法：
  python tools/probe_disney_vod.py --url "https://www.disneyplus.com/es-es/play/<uuid>"
  python tools/probe_disney_vod.py --url "<play url>" --browser chrome --settle 30

播放页形态是 ``/[locale/]play/<uuid>``（uuid 随集变化）；省略 ``--url`` 时
探针只打印形态说明并退出（首页/详情页不是 VOD 读取的目标页）。
``--browser`` 默认 chrome：Disney+ 在 Edge 上不真正播放是仓库实测结论。
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import disneyplus_vod
from disneyplus_episodes import play_id
from disneyplus_vod import (
    extract_player_metadata,
    parse_coordinates,
    read_dom_text,
    read_player_census,
    read_vod,
)
from pv_browser import SHOTS_DIR, launch

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

EVIDENCE_JSON = "disney-vod.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="Disney+ VOD 三来源只读取证")
    parser.add_argument("--url", default=None,
                        help="播放页 /[locale/]play/<uuid>；省略则打印形态说明后退出")
    parser.add_argument("--browser", default="chrome",
                        help="默认 chrome：Disney+ 在 Edge 上不真正播放（仓库实测）")
    parser.add_argument("--settle", type=int, default=20, help="等 SPA 渲染/起播的秒数")
    args = parser.parse_args()

    if not args.url:
        print("[INFO] 需要 Disney+ 播放页 URL：形态 /[locale/]play/<uuid>"
              "（例 https://www.disneyplus.com/es-es/play/<uuid>，uuid 随集变化）。"
              "首页/详情页不是 VOD 读取的目标页。")
        return 2

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(args.settle * 1000)
            print(f"[INFO] url={page.url}")

            # 来源 a：URL uuid（content_id）
            content_id = play_id(page.url)
            print(f"[SOURCE-A url] content_id={content_id!r}")

            # 来源 b：fiber 播放器普查（原始输出全量打印，人工找季集/剧名/时长键）
            census = read_player_census(page)
            print(f"[SOURCE-B census-raw] {json.dumps(census, ensure_ascii=False)}")
            meta = extract_player_metadata(census)
            print(f"[SOURCE-B parsed] coordinates={meta['coordinates']} "
                  f"series={meta['series_title']!r} episode_title={meta['episode_title']!r} "
                  f"duration_seconds={meta['duration_seconds']} "
                  f"evidence={json.dumps(meta['evidence'], ensure_ascii=False)}")

            # 来源 c：DOM 文本（原始清单 + 逐条解析，校准多语言模式表）
            dom = read_dom_text(page)
            print(f"[SOURCE-C dom-raw] container={dom and dom.get('container')} "
                  f"shadow_roots={dom and dom.get('shadowRoots')} "
                  f"title={dom and dom.get('title')!r}")
            for item in (dom or {}).get("texts") or []:
                text = item.get("text") if isinstance(item, dict) else str(item)
                print(f"[SOURCE-C text] {json.dumps(item, ensure_ascii=False)} "
                      f"-> coordinates={parse_coordinates(text)}")

            # 三来源合并后的生产结果
            info = read_vod(page)
            print(f"[VOD] readable={info.readable} source={info.source}")
            print(f"[VOD payload] {json.dumps(info.to_payload(), ensure_ascii=False)}")
            print(f"[VOD evidence] {json.dumps(info.evidence, ensure_ascii=False)}")

            SHOTS_DIR.mkdir(exist_ok=True)
            path = SHOTS_DIR / EVIDENCE_JSON
            path.write_text(json.dumps({
                "url": page.url,
                "census_raw": census,
                "player_metadata": meta,
                "dom_raw": dom,
                "vod_payload": info.to_payload(),
                "vod_evidence": info.evidence,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"[INFO] evidence json -> {path}")
            if not info.readable:
                print("[WARN] readable=False：evaluate 抛错（页面导航/关闭），"
                      "重跑或延长 --settle")
                return 1
            return 0
        finally:
            ctx.close()


if __name__ == "__main__":
    sys.exit(main())
