"""实测 Prime 的「Escape 关播放器覆盖层」在**程序自己刚起播→静默暂停**那一刻是否生效。

背景（2026-11-14 `Downloads/look` 一轮连续单集实测）：第 4 次 `monitor/start` 报
`422 player_not_closed` —— `_close_player` 连按两次 Escape、每次等 2.5 秒，正片仍
`size=1920x1080`，于是按契约硬失败。当时的状态是本项目自己刚把下一集备好：
`goto` 集入口 `?autoplay=1` → 等正片推进 → `media_element` 静默暂停在 4.46 秒 →
发 `next_episode_ready` → MFC 1.06 秒后发 `start`。前 3 次同样的 1 秒节奏都过了，
所以「发得太早」不是判别条件；缺的是**那一下 Escape 有没有送到播放器**。

现有日志一个字都没记（失败时 `details: {}`，没有 activeElement / 焦点 / 覆盖层状态），
四次里只错一次又推不出差别。本探针就是补这个观测缺口：复刻那一刻的状态，然后做对照。

三组对照（每组 N 轮，每轮都重新 `goto` 入口起播并静默暂停，与生产同一条路径）：

  A 基线       只按 1 次 Escape —— 生产代码就是这一下。
  B 焦点假设   先把指针真实位移到画面中心，再按 1 次 Escape。
  C 事件到达   先按 1 次 Space（若 `paused` 翻转，说明键盘事件能进播放器），再按 Escape。
  D 焦点修法   真实点击画面中心再按 1 次 Escape（把输入交给播放器的候选修法）。
  P 产线函数   直接调 `PlaybackWorker._close_player`（改后版本），验证修复在真实页面上真生效。
  PB 同上+失去焦点  先 `blur()` 把焦点打回 `BODY`（失败现场的 `activeElement`），再跑产线函数。

每次按键前后都采：`featurePlayer{size,t,paused,ready}`、`#dv-web-player` 数量与矩形、
`document.activeElement`、`document.hasFocus()`、各 frame 的 `hasFocus()`、可见进度条数量。
判据全部走 CDP 数值与 DOM 属性（DRM 画面是黑帧，不做像素比对）；不改页面源码、
不注入监听、不点站点控件。

判定表（预先写死，避免事后找解释）：

  A 全成功                  → 复现不出，属低频竞态：修法是别依赖它（身份已知就跳过）
  A 有失败、B 全成功        → 焦点/指针是变量：按键前先真实位移
  C 里 paused 翻转但 Escape 不关 → 键盘能到播放器，是覆盖层不响应 Escape：换关闭入口
  C 里 paused 也不翻转      → 键盘没进播放器：先聚焦再按（必要时 `deep_key`）
  A 能关但耗时 >2.5s        → 预算太短：改轮询到截止时间

用法：
  python tools/probe_escape_close.py                       # 默认 6 轮/组
  python tools/probe_escape_close.py --trials 4 --url "<集入口 url>"
  python tools/probe_escape_close.py --trials 3 --groups P  # 只验产线函数
"""

from __future__ import annotations

import argparse
import io
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import launch  # noqa: E402
from providers import get_provider  # noqa: E402

# 失败现场那一集的入口（`Downloads/look` 2026-11-14 03:54:29 的 next_episode_ready）
DEFAULT_ENTRY = "https://www.primevideo.com/detail/0QIKFDQAYMKQQWNM6WJREVNWB3"
SHOTS = Path(__file__).resolve().parents[1] / "shots"

# 与 `_close_player` 同额：一次按键之后等多久判「没关掉」
PRESS_WAIT_SECONDS = 2.5
# 观察上限：覆盖层真正消失的耗时（区分「事件被吞」与「关得慢」）
CLOSE_DEADLINE_SECONDS = 10.0
SAMPLE_MS = 250

# 纯 DOM 判据：零鼠标输入、零页面修改
CLASSIFY_JS = r"""() => {
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)];
  };
  const roots = Array.from(document.querySelectorAll('#dv-web-player'));
  const ae = document.activeElement;
  const bars = Array.from(document.querySelectorAll('input')).filter((el) => {
    const r = el.getBoundingClientRect();
    return r.height > 0 && r.height <= 16 && r.width >= 200;
  });
  return {
    url: location.href,
    overlayRoots: roots.length,
    overlayBoxes: roots.map(box),
    activeElement: ae ? {tag: ae.tagName, id: ae.id, cls: String(ae.className).slice(0, 60)} : null,
    hasFocus: document.hasFocus(),
    visibility: document.visibilityState,
    visibleBars: bars.length,
  };
}"""


def classify(page: Page) -> dict[str, Any]:
    try:
        return page.evaluate(CLASSIFY_JS)
    except Exception as exc:  # noqa: BLE001 - 导航/上下文销毁时如实记下来
        return {"error": exc.__class__.__name__}


def frame_focus(page: Page) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for frame in page.frames:
        try:
            out.append({"url": (frame.url or "")[:70],
                        "focused": bool(frame.evaluate("() => document.hasFocus()"))})
        except Exception as exc:  # noqa: BLE001
            out.append({"url": (frame.url or "")[:70], "error": exc.__class__.__name__})
    return out


def sample(page: Page, provider: Any) -> dict[str, Any]:
    state = provider.read_state(page)
    feature = provider.feature_state(state)
    return {
        "at": round(time.monotonic(), 3),
        "feature": feature,
        "videoCount": len((state or {}).get("videos") or []),
        "dom": classify(page),
    }


def closed(sample_of: dict[str, Any]) -> bool:
    feature = sample_of.get("feature")
    return feature is None or feature.get("size") == "0x0"


def goto_entry(page: Page, url: str) -> dict[str, Any]:
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    return {"url": classify(page).get("url")}


def wait_for_advance(page: Page, provider: Any, *, attempts: int = 20,
                     interval_ms: int = 3_000) -> dict[str, Any]:
    """等正片推进（与 `_wait_for_advance` 同一判据：有画面、未静音、位置真的变大）。"""
    previous: float | None = None
    latest: dict[str, Any] | None = None
    for attempt in range(attempts):
        state = provider.read_state(page)
        feature = provider.feature_state(state)
        latest = feature
        position = provider.time_of(state)
        if (feature is not None and feature.get("size") != "0x0"
                and not feature.get("paused") and position is not None):
            if previous is not None and position > previous + 0.2:
                return {"ok": True, "attempt": attempt + 1, "feature": feature}
            previous = position
        page.wait_for_timeout(interval_ms)
    return {"ok": False, "attempt": attempts, "feature": latest}


def enter_paused_player(page: Page, provider: Any, entry_url: str) -> dict[str, Any]:
    """复刻 `next_episode_ready` 那一刻：入口自起播 → 静默暂停（media_element）。"""
    goto_entry(page, entry_url)
    advanced = wait_for_advance(page, provider)
    if not advanced["ok"]:
        return {"ok": False, "stage": "wait_advance", "advanced": advanced}
    pause = provider.set_playing_quiet(page, False)
    if not pause.get("ok"):
        return {"ok": False, "stage": "quiet_pause", "pause": pause}
    return {"ok": True, "pause": pause, "feature": advanced["feature"]}


def hover_center(page: Page, *, offset: float) -> None:
    """真实位移到画面中心（每次偏一点，避免「指针已停在该点」不算活动）。"""
    metrics = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
    width = metrics.get("w") or 1600
    height = metrics.get("h") or 900
    page.mouse.move(width / 2 + offset, height / 2)


def production_worker(provider: Any) -> Any:
    """只带 provider 的 worker 实例：`_close_player` 只用这两个成员。"""
    import playback_worker

    worker = playback_worker.PlaybackWorker.__new__(playback_worker.PlaybackWorker)
    worker.provider = provider
    return worker


def run_trial(page: Page, provider: Any, *, kind: str, entry_url: str,
              index: int) -> dict[str, Any]:
    entered = enter_paused_player(page, provider, entry_url)
    if not entered["ok"]:
        return {"trial": index, "kind": kind, "ok": False, "entered": entered}
    # 对齐 MFC 的 1.06 秒：下一页 step 就是按 Escape
    page.wait_for_timeout(1_000)
    before = sample(page, provider)
    frames_before = frame_focus(page)

    if kind in ("P", "PB"):
        if kind == "PB":
            page.evaluate("() => { const el = document.activeElement; if (el \u0026\u0026 el.blur) el.blur(); }")
            page.wait_for_timeout(300)
            blurred = sample(page, provider)
            actions_note = blurred["dom"].get("activeElement")
        else:
            actions_note = None
        started = time.monotonic()
        try:
            production_worker(provider)._close_player(page)
            outcome: dict[str, Any] = {"ok": True}
        except Exception as exc:  # noqa: BLE001 - 失败时把 error.code/details 全带出去
            outcome = {"ok": False, "error": getattr(exc, "code", exc.__class__.__name__),
                       "message": str(exc),
                       "details": getattr(exc, "details", None)}
        elapsed = round(time.monotonic() - started, 2)
        after = sample(page, provider)
        return {
            "trial": index, "kind": kind, "ok": True,
            "entered_feature": entered["feature"], "pause": entered["pause"],
            "before": {"feature": before["feature"], "dom": before["dom"],
                       "frames": frames_before},
            "actions": [{"action": "production_close_player", "seconds": elapsed,
                         "active_before": actions_note, **outcome}],
            "closed": closed(after), "closedAt": elapsed,
            "closedWithinBudget": outcome["ok"],
            "samples": [],
        }

    actions: list[dict[str, Any]] = []
    started = time.monotonic()
    if kind == "A":
        page.keyboard.press("Escape")
        actions.append({"action": "escape"})
    elif kind == "B":
        hover_center(page, offset=24 * (index % 3))
        page.wait_for_timeout(400)
        page.keyboard.press("Escape")
        actions.append({"action": "hover+escape"})
    elif kind == "C":
        page.keyboard.press("Space")
        page.wait_for_timeout(700)
        after_space = sample(page, provider)
        actions.append({"action": "space",
                        "paused_after": (after_space.get("feature") or {}).get("paused"),
                        "key_reached": (after_space.get("feature") or {}).get("paused") is False})
        page.keyboard.press("Escape")
        actions.append({"action": "escape"})
    elif kind == "D":
        # 真实点击画面：验证「点击是否能把焦点交给播放器」——这是焦点假设的直接修法
        metrics = page.evaluate("() => ({w: window.innerWidth, h: window.innerHeight})")
        page.mouse.click((metrics.get("w") or 1600) / 2,
                         (metrics.get("h") or 900) / 2, **{})
        page.wait_for_timeout(600)
        after_click = sample(page, provider)
        actions.append({"action": "click", "active": after_click["dom"].get("activeElement"),
                        "paused_after": (after_click.get("feature") or {}).get("paused")})
        page.keyboard.press("Escape")
        actions.append({"action": "escape"})
    else:  # pragma: no cover - 参数由常量约束
        raise ValueError(kind)

    samples: list[dict[str, Any]] = []
    closed_at: float | None = None
    while time.monotonic() - started < CLOSE_DEADLINE_SECONDS:
        page.wait_for_timeout(SAMPLE_MS)
        current = sample(page, provider)
        samples.append({"elapsed": round(time.monotonic() - started, 2),
                        "feature": current["feature"],
                        "overlayRoots": current["dom"].get("overlayRoots"),
                        "activeElement": current["dom"].get("activeElement")})
        if closed(current):
            closed_at = round(time.monotonic() - started, 2)
            break
    if closed_at is None:
        # 收尾再读一次：导航/上下文销毁造成的「读不到」不能算关掉
        final = sample(page, provider)
        closed_at = round(time.monotonic() - started, 2) if closed(final) else None

    return {
        "trial": index,
        "kind": kind,
        "ok": True,
        "entered_feature": entered["feature"],
        "pause": entered["pause"],
        "before": {"feature": before["feature"], "dom": before["dom"],
                   "frames": frames_before},
        "actions": actions,
        "closed": closed_at is not None,
        "closedAt": closed_at,
        "closedWithinBudget": closed_at is not None and closed_at <= PRESS_WAIT_SECONDS,
        "samples": samples,
    }


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for kind, label in (("A", "baseline_escape"), ("B", "hover_then_escape"),
                        ("C", "space_then_escape"), ("D", "click_then_escape"),
                        ("P", "production_close_player"), ("PB", "production_close_player_blurred")):
        rows = [row for row in results if row["kind"] == kind and row.get("ok")]
        closes = [row["closedAt"] for row in rows if row["closed"]]
        key_reached = [row["actions"][0].get("key_reached") for row in rows
                       if kind == "C" and row.get("actions")]
        summary[label] = {
            "trials": len(rows),
            "failed_to_enter": len([r for r in results
                                    if r["kind"] == kind and not r.get("ok")]),
            "closed": len(closes),
            "closed_within_2_5s": len([row for row in rows if row.get("closedWithinBudget")]),
            "closed_seconds": closes,
            "median_seconds": round(statistics.median(closes), 2) if closes else None,
            "key_reached_player": (sum(1 for flag in key_reached if flag),
                                   len(key_reached)) if kind == "C" else None,
        }
    return summary


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=6, help="每组轮数（默认 6）")
    parser.add_argument("--url", default=DEFAULT_ENTRY, help="集入口 URL（末尾会换 ?autoplay=1）")
    parser.add_argument("--browser", default="edge", help="浏览器渠道（默认 edge，与生产 aws app 一致）")
    parser.add_argument("--groups", default="A,B,C,D", help="只跑指定组，逗号分隔")
    parser.add_argument("--out", default=str(SHOTS / "escape-close-probe.json"))
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "buffer"):
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    entry_url = args.url.split("?")[0] + "?autoplay=1"
    groups = [part.strip().upper() for part in args.groups.split(",") if part.strip()]
    provider = get_provider("aws")
    results: list[dict[str, Any]] = []

    with sync_playwright() as playwright:
        context = launch(playwright, browser=args.browser,
                         native_window=True, app_url=entry_url)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            print(f"[probe] browser={args.browser} entry={entry_url} groups={groups} "
                  f"trials={args.trials}")
            for kind in groups:
                for index in range(1, args.trials + 1):
                    row = run_trial(page, provider, kind=kind, entry_url=entry_url,
                                    index=index)
                    results.append(row)
                    if not row.get("ok"):
                        print(f"[{kind}{index}] 未能进入「已暂停的正片」: "
                              f"{json.dumps(row.get('entered'), ensure_ascii=False)[:300]}")
                        continue
                    extra = ""
                    if kind == "C":
                        extra = f" key_reached={row['actions'][0].get('key_reached')}"
                    if kind == "D":
                        extra = f" active_after_click={json.dumps(row['actions'][0].get('active'), ensure_ascii=False)}"
                    if kind in ("P", "PB"):
                        extra = f" {json.dumps(row['actions'][0], ensure_ascii=False)[:240]}"
                    print(f"[{kind}{index}] closed={row['closed']} "
                          f"within2.5s={row['closedWithinBudget']} "
                          f"t={row['closedAt']}{extra} "
                          f"active={json.dumps(row['before']['dom'].get('activeElement'), ensure_ascii=False)}"
                          f" overlayRoots={row['before']['dom'].get('overlayRoots')}"
                          f" focused={row['before']['dom'].get('hasFocus')}"
                          f" bars={row['before']['dom'].get('visibleBars')}")
        finally:
            context.close()

    summary = summarize(results)
    record = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "entry_url": entry_url,
              "browser": args.browser, "press_wait_seconds": PRESS_WAIT_SECONDS,
              "close_deadline_seconds": CLOSE_DEADLINE_SECONDS,
              "summary": summary, "trials": results}
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n=== 汇总 ===")
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    print(f"\n证据落盘: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
