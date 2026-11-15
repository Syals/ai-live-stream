"""实机圈定 Netflix 控件浮层的最小隐藏选择器，并验证 ``opacity:0`` 方案可行。

目标（为「播放器层面关闭控件浮层展示」打底）：

  1. **找最小容器**：进度条/控制栅所在的、尽量小的祖先容器，选择器要稳定
     （优先 ``data-uia`` 或稳定的 class 前缀，不用 React 生成序号）；
  2. **不误伤**：字幕（``timed-text``）、片尾「下一集」浮层（``SeamlessControls``）、
     错误提示都不在该容器的子树里；
  3. **用 ``opacity:0`` 而不是 ``display:none``**：
     - 几何不消失 → ``find_scrubber_deep`` / ``controls_visible`` 探针照常工作
       （仍能读到站点的真实显示/收回状态，撤除时机有依据，无「弹回」竞态）；
     - 命中测试不消失 → ``opacity:0`` 的元素仍可被 ``elementFromPoint`` 命中，
       原生点击/拖动在注入期间照常可用（``control-next`` 切集不受影响）。
  4. 注入与撤除可逆（撤除后 opacity 恢复 1）。

判据全走 CDP 数值与 DOM 计算（DRM 画面截图是黑帧，不做截图/像素判断）。
只注入一段样式（无任何 JS 行为注入），结果如实记录；这不是生产路径，
采纳与否由后续 worker/provider 改造决定。

用法：
  python tools/probe_netflix_overlay_hide.py [--url "https://www.netflix.com/watch/<id>"]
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

STYLE_ID = "pv-controls-transparent-probe"
FEATURE_MIN_SECONDS = 300.0

# 控件浮层容器的候选普查：控制栅元素的祖先链（class / data-uia / 尺寸）
CENSUS_JS = r"""() => {
  const out = {controls: [], subtitles: [], seamless: [], sliders: []};
  const brief = (el) => {
    const r = el.getBoundingClientRect();
    return {
      tag: el.tagName.toLowerCase(),
      id: el.id || null,
      classes: (el.className && typeof el.className === 'string')
        ? el.className.split(/\s+/).slice(0, 6) : [],
      uia: el.getAttribute('data-uia'),
      rect: {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
             h: Math.round(r.height)},
      visible: r.width > 0 && r.height > 0,
    };
  };
  // 控制栅元素（按钮带 data-uia=control-*）与手柄
  const controls = [...document.querySelectorAll('[data-uia^="control-"]')]
    .filter((el) => el.getBoundingClientRect().width > 0);
  out.controls = controls.slice(0, 12).map(brief);
  out.sliders = [...document.querySelectorAll('[role=slider]')].map(brief);
  // 手柄的祖先链：底部控制栏容器从这里找（控制栅可能分散在多个子容器，
  // 「包住全部 control-*」的最近公共祖先就是整个 player，太大不能用）
  const slider = document.querySelector('[role=slider]');
  if (slider) {
    let node = slider;
    for (let depth = 0; node && depth < 20; depth++) {
      const box = node.getBoundingClientRect();
      out.sliderChain = out.sliderChain || [];
      out.sliderChain.push({...brief(node),
        wrapsControls: `${controls.filter((el) => node.contains(el)).length}/${controls.length}`,
        bottomAligned: box.y > (innerHeight || 1080) * 0.5});
      node = node.parentElement;
    }
  }
  out.subtitles = [...document.querySelectorAll('[class*="timed-text"], [data-uia*="timed-text"]')]
    .filter((el) => el.textContent && el.textContent.trim()).slice(0, 3).map(brief);
  out.seamless = [...document.querySelectorAll('[class*="Seamless"], [data-uia*="next-episode"]')]
    .slice(0, 4).map(brief);
  return out;
}"""


def inject(page: Page, selector: str) -> None:
    """注入 opacity:0 样式（可撤除：固定 style id）。"""
    css = f"{selector} {{ opacity: 0 !important; }}"
    page.evaluate(
        "([css, id]) => {"
        "  let el = document.getElementById(id);"
        "  if (!el) { el = document.createElement('style'); el.id = id; }"
        "  el.textContent = css; document.head.appendChild(el);"
        "}",
        [css, STYLE_ID])


def remove(page: Page) -> None:
    """撤除注入的样式。"""
    page.evaluate(
        "(id) => { const el = document.getElementById(id); if (el) el.remove(); }", STYLE_ID)


def computed(page: Page, selector: str) -> dict[str, Any] | None:
    """读选择器首个命中元素的计算样式与几何（验证 opacity 生效且几何保留）。"""
    return page.evaluate(
        "(sel) => {"
        "  const el = document.querySelector(sel);"
        "  if (!el) return null;"
        "  const cs = getComputedStyle(el);"
        "  const r = el.getBoundingClientRect();"
        "  return {opacity: cs.opacity, display: cs.display, pointerEvents: cs.pointerEvents,"
        "          rect: {x: Math.round(r.x), y: Math.round(r.y),"
        "                 w: Math.round(r.width), h: Math.round(r.height)}};"
        "}", selector)


def hit_test(page: Page) -> dict[str, Any]:
    """命中测试：指针位置落点是控制栅/手柄自身（opacity:0 不影响 hit-test 的证据）。"""
    return page.evaluate(
        "() => {"
        "  const btn = document.querySelector('[data-uia=\"control-play\"]')"
        "    || document.querySelector('[data-uia^=\"control-\"]');"
        "  const slider = document.querySelector('[role=slider]');"
        "  const probe = (el) => {"
        "    if (!el) return null;"
        "    const r = el.getBoundingClientRect();"
        "    const x = r.x + r.width / 2, y = r.y + r.height / 2;"
        "    const top = document.elementFromPoint(x, y);"
        "    return {target: (el.getAttribute('data-uia') || el.getAttribute('role')),"
        "            hitSelf: Boolean(top && (top === el || el.contains(top))),"
        "            hitTop: top ? (top.getAttribute('data-uia')"
        "                         || top.getAttribute('role') || top.tagName) : null};"
        "  };"
        "  return {control: probe(btn), slider: probe(slider)};"
        "}")


def wait_feature(page: Page, wait_seconds: int) -> bool:
    """等正片可测。"""
    provider = get_provider("netflix")
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        state = provider.read_state(page)
        if state is not None and provider.is_signed_out(state):
            print("[FAIL] profile 未登录 Netflix。")
            return False
        feature = feature_video(read_player(page))
        if feature is not None and (feature.get("duration") or 0) > FEATURE_MIN_SECONDS \
                and (feature.get("ready") or 0) >= 2:
            return True
        time.sleep(5)
    return False


def main() -> int:
    """入口：普查 → 唤出控件 → 注入 → 验证 → 撤除 → 复验。"""
    parser = argparse.ArgumentParser(description="Netflix 控件浮层 opacity 方案验证")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--browser", default="edge", choices=["edge", "chrome"])
    parser.add_argument("--wait-feature", type=int, default=90)
    parser.add_argument("--selector", default="", help="指定选择器（默认自动从普查里挑）")
    parser.add_argument("--json", default="")
    args = parser.parse_args()

    provider = get_provider("netflix")
    report: dict[str, Any] = {}
    with sync_playwright() as p:
        context = launch(p, browser=args.browser, native_window=True)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=60_000)
            if not wait_feature(page, args.wait_feature):
                print("[FAIL] 没有可测正片")
                return 1
            print(f"[INFO] 正片：{identify(read_player(page))}")

            # 1) 唤出控件（一次真实位移）后做普查
            metrics = page.evaluate("() => ({w: innerWidth, h: innerHeight})")
            page.mouse.move(metrics["w"] / 2, metrics["h"] / 2 - 60)
            page.wait_for_timeout(500)
            census = page.evaluate(CENSUS_JS)
            report["census"] = census
            print(f"[CENSUS] 可见 control-* 元素 {len(census['controls'])} 个；"
                  f"手柄 {len(census['sliders'])} 个；字幕 {len(census['subtitles'])} 个")
            for row in (census.get("sliderChain") or []):
                print(f"[SCHAIN] {row['tag']}.{(row['classes'] or [''])[0]} "
                      f"uia={row['uia']} {row['rect']} wraps={row['wrapsControls']} "
                      f"bottom={row['bottomAligned']}")

            # 2) 选定选择器：手柄祖先链里「底部对齐、宽度近全幅」的最深容器
            selector = args.selector
            if not selector:
                chain = census.get("sliderChain") or []
                target = None
                for row in chain:  # 自底向上：第一个「底部对齐且较宽」的祖先即控制栏容器
                    if (row["visible"] and row["bottomAligned"]
                            and row["rect"]["w"] > 600 and row["rect"]["h"] <= 260):
                        if row["uia"]:
                            target = f'[data-uia="{row["uia"]}"]'
                            break
                        if row["classes"] and row["classes"][0]:
                            target = f'.{row["classes"][0]}'
                            break
                selector = target or ""
            print(f"[PICK] 选择器：{selector or '<未找到>（用 --selector 指定后重跑）'}")
            report["selector"] = selector
            if not selector:
                return 2

            # 3) 注入前基线
            before = {"computed": computed(page, selector), "hit": hit_test(page),
                      "controls_visible": provider.controls_visible(page),
                      "playback": read_playback(page)}
            print(f"[BASE] computed={before['computed']}")
            print(f"[BASE] hit={before['hit']}")

            # 4) 注入 opacity:0 并验证
            inject(page, selector)
            page.wait_for_timeout(200)
            during = {"computed": computed(page, selector), "hit": hit_test(page),
                      "controls_visible": provider.controls_visible(page)}
            print(f"[HIDE] computed={during['computed']}")
            print(f"[HIDE] hit={during['hit']}")
            print(f"[HIDE] controls_visible(探针仍读站点真实状态)={during['controls_visible']}")
            sub = page.evaluate(
                "() => [...document.querySelectorAll('[class*=\"timed-text\"]')]"
                ".filter((el) => el.textContent && el.textContent.trim()).length")
            sub_opacity = page.evaluate(
                "() => { const el = document.querySelector('[class*=\"timed-text\"]')"
                " || document.querySelector('[class*=\"text-player\"]')"
                " || document.querySelector('[data-uia*=\"subtitle\"]');"
                " return el ? getComputedStyle(el).opacity : null; }")
            print(f"[HIDE] 字幕元素 {sub} 个，opacity={sub_opacity}（必须不受影响）")
            report.update({"before": before, "during": during,
                           "subtitles_during": {"count": sub, "opacity": sub_opacity}})

            # 5) 一次真实位移验证：站点照样「显示/收回」控件（逻辑不受影响），只是看不见
            page.mouse.move(metrics["w"] / 2 + 40, metrics["h"] / 2 - 60)
            page.wait_for_timeout(300)
            reveal_visible = provider.controls_visible(page)
            fade = wait_controls(page, provider, want_visible=False, timeout_seconds=15.0)
            print(f"[LOGIC] 注入期间位移后站点仍显示控件（探针）={reveal_visible}；"
                  f"自然收回 ok={fade['ok']} seconds={fade['seconds']}")
            report["logic_during_injection"] = {"revealed": reveal_visible, "fade": fade}

            # 6) 撤除并复验
            remove(page)
            page.wait_for_timeout(200)
            after = {"computed": computed(page, selector)}
            print(f"[RESTORE] computed={after['computed']}")
            report["after"] = after
        finally:
            context.close()

    ok_geometry = bool(during["computed"] and float(during["computed"]["opacity"]) == 0.0
                       and during["computed"]["rect"]["w"] > 0)
    ok_hit = bool(during["hit"]["control"] and during["hit"]["control"]["hitSelf"])
    ok_probe = during["controls_visible"] is True
    ok_sub = report["subtitles_during"]["opacity"] in (None, "1")
    ok_restore = bool(after["computed"] and float(after["computed"]["opacity"]) == 1.0)
    print("\n=== 结论 ===")
    print(f"opacity:0 生效且几何保留 : {ok_geometry}")
    print(f"命中测试不受影响         : {ok_hit}")
    print(f"探针仍读站点真实状态     : {ok_probe}")
    print(f"字幕不受影响             : {ok_sub}")
    print(f"撤除后恢复 opacity 1     : {ok_restore}")
    if args.json:
        path = Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[INFO] 结果已写入 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
