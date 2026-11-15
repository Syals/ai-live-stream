"""Prime Video 长季「集区间」翻页实机探针（只诊断，不改页面源码、不注入行为脚本）。

背景（2026-11-14，Downloads/failed-log）：S3 共 33 集、集清单按 24 集一段渲染
（1-24 / 25-33）。上一集（E24）播完切集时，``select_episode_range`` 点了
``label[for=av-droplist-pagination-droplist]`` 与 ``a[aria-label="Episodios 25-33"]``
却没切过去（``range_selected`` 仍是 [1,24]、``listed=false``），
最终报 ``inventory_incomplete``；而 11:19:17 同一机制曾成功切到 25-33。
同一序列既成功又失败 ⇒ 需要区分「点击真的生效」与「点了但浮层没开/被关」。

探针做四件事（每步都留证据）：
1. 普查区间下拉的 DOM：input/label/浮层容器/段项坐标、可见性、``elementFromPoint`` 命中；
2. 实测订单个策略能否切段（impl/wait/mouse/keyboard/js），每次从同一初始状态起跑；
3. 切段成功后打印目标集（默认 E25）的入口 URL；
4. ``--play`` 时用该入口 ``?autoplay=1`` 起播并报正片时长/暂停态，证明续集路径可用。

用法：
  python tools/probe_aws_episode_range.py "<detail url>" [--browser chrome] [--target 25]
  python tools/probe_aws_episode_range.py "<detail url>" --play
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import SHOTS_DIR, launch  # noqa: E402
from pv_episodes import (  # noqa: E402
    EPISODE_INVENTORY_POLL_MS,
    EPISODE_INVENTORY_POLLS,
    advance_episode,
    canonical_entry_url,
    parse_inventory,
    select_episode_range,
)
from media_probe import set_media_playing  # noqa: E402
from playback_errors import CommandError  # noqa: E402
from pv_page import dismiss_consent, feature_state  # noqa: E402

RANGE_DUMP_JS = r"""() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const desc = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return {
      tag: el.tagName,
      id: el.id || null,
      cls: (el.className || '').toString().slice(0, 110),
      testid: el.getAttribute('data-testid'),
      role: el.getAttribute('role'),
      aria: clean(el.getAttribute('aria-label')) || null,
      text: clean(el.innerText).slice(0, 90),
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      display: cs.display, visibility: cs.visibility, opacity: cs.opacity,
      offsetParent: !!el.offsetParent,
      ariaExpanded: el.getAttribute('aria-expanded'),
      ariaHidden: el.getAttribute('aria-hidden'),
    };
  };
  const isRange = (s) => /^(?:Episodios?|Episodes?)\s+\d+\s*[-\u2013]\s*\d+$/i.test(clean(s));
  const inputs = [...document.querySelectorAll('input')]
    .filter((el) => /pagination/i.test(el.id || '') || isRange(el.getAttribute('aria-label')));
  const out = {
    url: location.href,
    viewport: [innerWidth, innerHeight],
    inputs: inputs.map((el) => ({
      ...desc(el), value: el.value,
      type: el.getAttribute('type'),
      ariaControls: el.getAttribute('aria-controls'),
      ancestors: (() => {
        const chain = [];
        let p = el;
        for (let i = 0; i < 5 && p; i += 1, p = p.parentElement) chain.push(desc(p));
        return chain;
      })(),
      labels: [...document.querySelectorAll('label[for="' + el.id + '"]')].map(desc),
    })),
  };
  out.rangeLinks = [...document.querySelectorAll('a[aria-label]')]
    .filter((a) => isRange(a.getAttribute('aria-label')))
    .map((a) => {
      const d = desc(a);
      const r = a.getBoundingClientRect();
      const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
      d.href = a.getAttribute('href');
      d.parent = desc(a.parentElement);
      d.grandparent = desc(a.parentElement && a.parentElement.parentElement);
      d.hitAtCenter = (cx >= 0 && cy >= 0 && cx < innerWidth && cy < innerHeight)
        ? desc(document.elementFromPoint(cx, cy)) : null;
      return d;
    });
  out.listboxes = [...document.querySelectorAll('[role="listbox"],[role="option"]')].map(desc);
  out.seasonInputs = [...document.querySelectorAll('input')]
    .filter((el) => /temporada|season/i.test(el.getAttribute('aria-label') || ''))
    .map((el) => ({...desc(el), value: el.value,
      labels: [...document.querySelectorAll('label[for="' + el.id + '"]')].map(desc)}));
  out.seasonSelector = (() => {
    const el = document.querySelector('[data-testid="dp-season-selector"]');
    if (!el) return null;
    return {
      html: el.outerHTML.slice(0, 1200),
      inputs: [...el.querySelectorAll('input')].map((i) => ({...desc(i), value: i.value})),
      labels: [...el.querySelectorAll('label')].map(desc),
    };
  })();
  out.triggerCandidates = [...document.querySelectorAll('label,button,[role="button"]')]
    .filter((el) => /intervalo de episodios|episode range|select episode range/i
      .test(clean(el.innerText || el.getAttribute('aria-label'))))
    .map((el) => ({...desc(el), for: el.getAttribute('for')}));
  const seen = new Set();
  out.episodes = [];
  for (const a of document.querySelectorAll('a[data-testid="episodes-playbutton"]')) {
    const href = a.href || '';
    if (!href || seen.has(href)) continue;
    seen.add(href);
    const r = a.getBoundingClientRect();
    out.episodes.push({
      aria: clean(a.getAttribute('aria-label')), href,
      title: clean(a.getAttribute('title')) || null,
      rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      offsetParent: !!a.offsetParent,
      innerText: clean(a.innerText).slice(0, 160),
      hrefIndex: href.match(/t1BD[^&]*$/)?.[0] || null,
    });
  }
  // 卡片外层：集号/标题可能挂在 anchor 之外（anchor 自身只有 Play 图标）
  const firstCard = document.querySelector('a[data-testid="episodes-playbutton"]');
  out.cardAncestors = firstCard ? (() => {
    const chain = [];
    let p = firstCard.parentElement;
    for (let i = 0; i < 6 && p; i += 1, p = p.parentElement) {
      const d = desc(p);
      d.text = clean(p.innerText).slice(0, 200);
      d.childCount = p.children.length;
      chain.push(d);
    }
    return chain;
  })() : [];
  out.episodeTexts = [...document.querySelectorAll('span,div,h3,h4,p,li')]
    .filter((el) => /^(?:Episod|Cap[\u00ed\u00ed]tulo|Episode)\s+\d+/i.test(clean(el.textContent))
      || /^\d{1,2}\.\s*\S/.test(clean(el.textContent)))
    .map((el) => ({...desc(el), text: clean(el.textContent).slice(0, 120)}))
    .slice(0, 40);
  return out;
}"""


def dump(page: Page) -> dict:
    """区间下拉的完整 DOM 现场（只读）。"""
    return page.evaluate(RANGE_DUMP_JS)


def read_inventory(page: Page) -> dict:
    """复用生产清单解析，拿到「当前选中段 / 已渲染集 / 目标集是否有入口」。"""
    return parse_inventory(page.evaluate(
        __import__("pv_episodes").EPISODE_INVENTORY_JS))


CARDS_JS = r"""() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  return [...document.querySelectorAll('li[data-testid="episode-list-item"]')].map((li) => {
    const a = li.querySelector('a[data-testid="episodes-playbutton"]');
    const h3 = li.querySelector('h3');
    return {
      title: clean(h3 ? h3.innerText : li.innerText).slice(0, 120),
      aria: clean(a ? a.getAttribute('aria-label') : ''),
      href: a ? a.href : null,
      visible: !!(a && a.offsetParent),
    };
  });
}"""


def cards(page: Page) -> list[dict]:
    """卡片级清单：集号在卡片 H3 标题（``25. ...``）里，不在播放 anchor 的 aria-label。"""
    return page.evaluate(CARDS_JS)


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def shot(page: Page, name: str) -> str:
    SHOTS_DIR.mkdir(exist_ok=True)
    path = SHOTS_DIR / f"{int(time.time())}_{name}.png"
    page.screenshot(path=str(path))
    log(f"[SHOT] {path.name}")
    return path.name


def settle(page: Page, target: int) -> dict:
    """等集清单注水（锚点 href 渐进注入，实测最多 15s）。"""
    inventory = read_inventory(page)
    polls = 0
    while not inventory["entries"] and polls < EPISODE_INVENTORY_POLLS:
        polls += 1
        page.wait_for_timeout(EPISODE_INVENTORY_POLL_MS)
        inventory = read_inventory(page)
    log(f"[INFO] inventory settled: entries={sorted(f'T{key[0]}E{key[1]}' for key in inventory['entries'])} "
        f"selected={inventory.get('range_selected')} ranges={inventory['ranges']} "
        f"target_entry={target in {ep for _s, ep in inventory['entries']}}")
    return inventory


def range_label(inventory: dict, span: tuple[int, int]) -> str | None:
    return (inventory.get("range_labels") or {}).get(span)


def option_selector(label: str) -> str:
    return f'a[aria-label="{label}"]'


def wait_switched(page: Page, span: tuple[int, int], target: int,
                  timeout_ms: int = 12_000) -> dict:
    """轮询「选中段真的变了 + 目标集入口出现」，返回最后一轮读数。"""
    started = time.time()
    last = {}
    while (time.time() - started) * 1000 < timeout_ms:
        inv = read_inventory(page)
        last = {"selected": inv.get("range_selected"),
                "entries": sorted(f"T{key[0]}E{key[1]}" for key in inv["entries"]),
                "listed": target in {ep for _s, ep in inv["entries"]},
                "ranges": inv["ranges"]}
        if inv.get("range_selected") == span and inv.get("range_selected") is not None:
            return {**last, "switched": True, "seconds": round(time.time() - started, 2)}
        page.wait_for_timeout(400)
    return {**last, "switched": False, "seconds": round(time.time() - started, 2)}


def reload_base(page: Page, url: str) -> dict:
    page.goto(url, wait_until="domcontentloaded", timeout=90_000)
    dismiss_consent(page)
    page.wait_for_timeout(2_000)
    return settle(page, -1)


def attempt(page: Page, strategy: str, inventory: dict, span: tuple[int, int],
            target: int) -> dict:
    """按策略点一次区间下拉；返回点击序列 + 切段结果 + 关键 DOM。"""
    label = range_label(inventory, span)
    input_id = inventory.get("range_input_id")
    result: dict = {"strategy": strategy, "option_label": label,
                    "range_input_id": input_id, "clicks": []}
    if label is None or not input_id:
        result["error"] = "range_control_missing"
        return result
    trigger = f'label[for="{input_id}"]'
    opt = option_selector(label)
    try:
        if strategy == "impl":
            page.locator(trigger).first.click(timeout=5_000)
            result["clicks"].append({"what": "trigger", "by": "locator"})
            page.locator(opt).first.click(timeout=5_000)
            result["clicks"].append({"what": "option", "by": "locator"})
        elif strategy == "wait":
            page.locator(trigger).first.click(timeout=5_000)
            result["clicks"].append({"what": "trigger", "by": "locator"})
            page.wait_for_timeout(800)
            result["after_trigger"] = {
                "expanded": page.evaluate(
                    """(sel) => [...document.querySelectorAll(sel)].map((el) => ({
                        ariaExpanded: el.getAttribute('aria-expanded'),
                        ariaHidden: el.getAttribute('aria-hidden'),
                        offsetParent: !!el.offsetParent,
                    }))""", trigger),
                "option_visible": page.locator(opt).first.is_visible(),
                "option_bbox": page.locator(opt).first.bounding_box(),
            }
            page.locator(opt).first.click(timeout=5_000)
            result["clicks"].append({"what": "option", "by": "locator"})
        elif strategy == "mouse":
            page.locator(trigger).first.click(timeout=5_000)
            result["clicks"].append({"what": "trigger", "by": "locator"})
            page.wait_for_timeout(600)
            box = page.locator(opt).first.bounding_box()
            result["option_bbox"] = box
            if not box:
                result["error"] = "option_no_bbox"
                return result
            cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            result["hit_before_click"] = page.evaluate(
                "([x, y]) => { const el = document.elementFromPoint(x, y);"
                " return el ? {tag: el.tagName, aria: el.getAttribute('aria-label'),"
                " cls: (el.className||'').toString().slice(0,80)} : null; }",
                [cx, cy])
            page.mouse.move(cx, cy, steps=4)
            page.mouse.down()
            page.mouse.up()
            result["clicks"].append({"what": "option", "by": "mouse", "at": [cx, cy]})
        elif strategy == "keyboard":
            page.locator(trigger).first.click(timeout=5_000)
            result["clicks"].append({"what": "trigger", "by": "locator"})
            page.wait_for_timeout(500)
            for key in ("ArrowDown", "ArrowDown", "Enter"):
                page.keyboard.press(key)
                page.wait_for_timeout(250)
            result["clicks"].append({"what": "option", "by": "keyboard"})
        elif strategy == "js":
            result["js_click"] = page.evaluate(
                """(label) => {
                    const a = [...document.querySelectorAll('a[aria-label]')]
                      .find((el) => (el.getAttribute('aria-label') || '').trim() === label);
                    if (!a) return 'missing';
                    a.click();
                    return 'clicked';
                }""", label)
        else:
            result["error"] = f"unknown strategy {strategy}"
            return result
    except Exception as exc:  # noqa: BLE001 - 探针要把失败类型完整带出
        result["error"] = f"{exc.__class__.__name__}: {exc}"
        return result
    result.update(wait_switched(page, span, target))
    return result


def play_entry(page: Page, entry_url: str, target: int) -> dict:
    """从目标集入口自起播，读正片落地身份（时长/暂停态），再静默暂停。"""
    url = canonical_entry_url(entry_url)
    log(f"[PLAY] goto {url}")
    page.goto(url, wait_until="domcontentloaded", timeout=90_000)
    started = time.time()
    state: dict = {}
    while time.time() - started < 60:
        page.wait_for_timeout(1_500)
        state = page_probe_state(page)
        feature = state.get("featurePlayer") if state else None
        if feature and feature.get("dur") and feature.get("ready", 0) >= 2:
            break
    return {"entry_url": url, "state": state,
            "seconds": round(time.time() - started, 2)}


def page_probe_state(page: Page) -> dict | None:
    try:
        return page.evaluate(__import__("pv_page").PROBE_JS)
    except Exception:  # noqa: BLE001 - 导航中读不到就重试
        return None


class ProbeControls:
    """``advance_episode`` 需要的 EpisodeControls 替身（本探针专用）。

    只做“暂停/等推进/读在播”的最小实现：暂停对正片元素调 pause()（与产线
    ``set_playing_quiet`` 同一机制），关播放器不做任何事（本探针从详情页起跑）。
    """

    def playing(self, page: Page) -> dict | None:
        feature = feature_state(page_probe_state(page))
        if feature and not feature["paused"] and feature["size"] != "0x0" \
                and (feature["dur"] or 0) > 300:
            return feature
        return None

    def pause(self, page: Page) -> float | None:
        feature = feature_state(page_probe_state(page)) or {}
        if feature.get("paused"):
            return feature.get("t")
        set_media_playing(page, feature, False)
        for _ in range(8):
            page.wait_for_timeout(300)
            feature = feature_state(page_probe_state(page)) or {}
            if feature.get("paused"):
                return feature.get("t")
        return feature.get("t")

    def close_player(self, page: Page) -> None:
        """详情页上没有播放器覆盖层：不按键（Escape 会干扰下拉/滚动）。"""

    def wait_advance(self, page: Page) -> dict:
        deadline = time.time() + 90
        while time.time() < deadline:
            page.wait_for_timeout(1_500)
            feature = feature_state(page_probe_state(page))
            if feature and feature.get("ready", 0) >= 2 and (feature.get("dur") or 0) > 300:
                return feature
        raise CommandError("playback_did_not_advance",
                           "the feature player never reached ready after the entry goto")

    def cancelled(self) -> bool:
        return False


def run_advance(page: Page, inventory: dict, target: int) -> dict:
    """跑产线 ``advance_episode``：模拟「刚播完 E(target-1)、下一集在别的段」。"""
    season = inventory.get("season") or 1
    result = advance_episode(
        page, ProbeControls(), pause=True,
        season_url=page.url, started_label=f"T{season} E{target - 1}",
    )
    return {"season": season, "result": result}


def run_leave_open(page: Page, inventory: dict, span: tuple[int, int]) -> dict:
    """先把区间下拉展开（模拟被取消的切集留下来的浮层），再跑产线切段函数。"""
    input_id = inventory.get("range_input_id")
    label = (inventory.get("range_labels") or {}).get(span)
    opened: dict = {"input_id": input_id, "option_label": label}
    if input_id:
        page.locator(f'label[for="{input_id}"]').first.click(timeout=5_000)
        page.wait_for_timeout(700)
        opened["after_open"] = page.evaluate(
            """(label) => {
                const a = [...document.querySelectorAll('a[aria-label]')]
                  .find((el) => (el.getAttribute('aria-label') || '').trim() === label);
                return a ? {offsetParent: !!a.offsetParent,
                             rect: (() => {const r = a.getBoundingClientRect();
                               return [r.x, r.y, r.width, r.height];})(),
                             visible: a.checkVisibility ? a.checkVisibility() : null} : null;
            }""", label)
        log(f"[INFO] dropdown left open: {json.dumps(opened, ensure_ascii=False)}")
    selected = select_episode_range(page, inventory, span)
    return {"opened": opened, "select": selected}


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("url", help="Prime Video 详情页/集入口 URL")
    parser.add_argument("--browser", default="edge", choices=["chrome", "edge"])
    parser.add_argument("--target", type=int, default=25, help="要取入口的集号")
    parser.add_argument("--strategies", default="impl,wait,mouse,keyboard,js")
    parser.add_argument("--play", action="store_true", help="切段后从目标集入口起播验证")
    parser.add_argument("--advance", action="store_true",
                        help="跑产线 advance_episode（模拟 E(target-1) 刚播完）")
    parser.add_argument("--leave-open", action="store_true",
                        help="先把下拉展开，再跑产线 select_episode_range（验证重试）")
    args = parser.parse_args()

    span = None
    report: dict = {"url": args.url, "target": args.target, "attempts": []}
    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        inventory = reload_base(page, args.url)
        span = next((s for s in inventory["ranges"]
                     if s[0] <= args.target <= s[1]), None)
        if span is None:
            log(f"[FAIL] no declared range covers E{args.target}: {inventory['ranges']}")
            report["error"] = "no_range_covers_target"
            ctx.close()
            return 2
        report["span"] = list(span)
        report["dom"] = dump(page)
        shot(page, "aws-range-base")
        log(f"[INFO] target span {span}, current selected {inventory.get('range_selected')}")
        if args.leave_open:
            report["leave_open"] = run_leave_open(page, inventory, span)
            log(f"[LEAVE-OPEN] {json.dumps(report['leave_open'], ensure_ascii=False)[:900]}")
            shot(page, "aws-range-leave-open")
            after = read_inventory(page)
            report["entries_after"] = sorted(f"T{season}E{episode}"
                                             for season, episode in after["entries"])
            log(f"[LEAVE-OPEN] selected={after.get('range_selected')} "
                f"entries={report['entries_after']}")
            ctx.close()
            return finish(report)
        if args.advance:
            try:
                report["advance"] = run_advance(page, inventory, args.target)
                log(f"[ADVANCE] {json.dumps(report['advance']['result'], ensure_ascii=False)[:500]}")
            except CommandError as exc:
                report["advance"] = {"error": exc.code, "details": exc.details}
                log(f"[ADVANCE FAILED] {exc.code} {json.dumps(exc.details, ensure_ascii=False)[:800]}")
            shot(page, "aws-range-advance")
            state = page_probe_state(page)
            report["landed_state"] = state
            log(f"[ADVANCE STATE] {json.dumps(feature_state(state), ensure_ascii=False)}")
            ctx.close()
            return finish(report)
        entry_url = None
        for strategy in args.strategies.split(","):
            if strategy.strip() in ("", "impl"):
                inv = inventory
            else:
                inv = reload_base(page, args.url)
            if inv.get("range_selected") == span and args.target in {
                    ep for _s, ep in inv["entries"]}:
                log(f"[INFO] {strategy}: already on target span, reloading baseline")
                inv = reload_base(page, args.url)
            result = attempt(page, strategy.strip(), inv, span, args.target)
            report["attempts"].append(result)
            log(f"[RESULT {strategy}] {json.dumps(result, ensure_ascii=False)[:900]}")
            shot(page, f"aws-range-{strategy}")
            if result.get("switched"):
                after = read_inventory(page)
                after_cards = cards(page)
                report["cards_after_switch"] = after_cards
                for card in after_cards:
                    log(f"[CARD] {card['title'][:50]!r} aria={card['aria']!r} "
                        f"href={(card['href'] or '')[:90]}")
                key = next((k for k in after["entries"] if k[1] == args.target), None)
                if key is None:
                    result["target_missing_from_parse"] = True
                    log(f"[WARN] E{args.target} 不在解析出的 entries 里；卡片清单见上")
                else:
                    entry_url = after["entries"][key]
                    log(f"[OK] E{args.target} entry = {entry_url}")
                    report["entry_url"] = entry_url
                break
        if args.play and entry_url:
            report["play"] = play_entry(page, entry_url, args.target)
            log(f"[PLAY RESULT] {json.dumps(report['play']['state'], ensure_ascii=False)[:400]}")
        ctx.close()
    return finish(report)


def finish(report: dict) -> int:
    SHOTS_DIR.mkdir(exist_ok=True)
    out = SHOTS_DIR / f"aws-episode-range-{int(time.time())}.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"[DONE] evidence -> {out}")
    done = (report.get("entry_url") or report.get("advance", {}).get("result")
            or report.get("leave_open", {}).get("select", {}).get("clicked"))
    return 0 if done else 1


if __name__ == "__main__":
    raise SystemExit(main())
