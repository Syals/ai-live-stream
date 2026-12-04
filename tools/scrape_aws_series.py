"""抓取 Prime Video 一部剧的全部集信息（只读，写入 JSON + CSV）。

用 2026-11 实测到的三个站点字段：
    ``[data-testid="episode-release-date"]``  上线（播出）日期，如 ``21 oct 2026``
    ``[data-testid="episode-runtime"]``       单集时长，如 ``52 min`` / ``1 h``
    ``[data-testid="rating-badge"]``          分级，如 ``16+``

集标题取卡片 ``h3``（``25. Capítulo 25: …``），简介取卡片内最长的叶子文本
（站点没给它 testid）。长季的集卡片按 24 集一段渲染，所以这里复用生产代码
``pv_episodes.select_episode_range`` 逐段切换（原生鼠标，不注入脚本），
每段读完后按自增集号校验卡片确实换了段。

用法：
    python tools/scrape_aws_series.py "<detail url>"
    python tools/scrape_aws_series.py "<detail url>" --browser chrome --expect 85
    python tools/scrape_aws_series.py "<detail url>" --dry-run     # 只读第一段
    python tools/scrape_aws_series.py "<detail url>" --jsonl       # 只写 jsonl（一行一集卡片）
多季剧按季选择器逐个 goto 季页读取；长季（>24 集）逐段切换。
输出：
    shots/aws-series-<series id>-<时间戳>.json / .csv（默认）或 .jsonl（--jsonl）
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import launch
from pv_episodes import (
    entry_detail_id,
    read_inventory,
    select_episode_range,
    wait_for_inventory_entries,
)
from pv_page import dismiss_consent, shot

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SHOTS = Path(__file__).resolve().parents[1] / "shots"

# 只读：返回剧名 + 每张集卡片的标题/简介/分级/时长/上线日期/入口
SERIES_CARDS_JS = r"""() => {
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  const textOf = (root, selector) => {
    const el = root.querySelector(selector);
    return el ? clean(el.textContent) : null;
  };
  const cards = [];
  for (const li of document.querySelectorAll('li[data-testid="episode-list-item"]')) {
    const a = li.querySelector('a[data-testid="episodes-playbutton"]');
    // 简介：卡片内最长的叶子文本（站点未给 testid，只能按长度挑）
    let synopsis = null;
    for (const el of li.querySelectorAll('div, p, span')) {
      const own = [...el.childNodes].filter((n) => n.nodeType === 3)
        .map((n) => n.textContent).join(' ');
      const text = clean(own);
      if (text.length >= 40 && (!synopsis || text.length > synopsis.length)) synopsis = text;
    }
    const meta = li.querySelector('[data-testid="episode-metadata"]');
    cards.push({
      title: textOf(li, 'h3'),
      synopsis,
      rating: textOf(li, '[data-testid="rating-badge"]'),
      runtime: textOf(li, '[data-testid="episode-runtime"]'),
      release_date: textOf(li, '[data-testid="episode-release-date"]'),
      metadata_text: meta ? clean(meta.innerText || meta.textContent) : null,
      aria: a ? clean(a.getAttribute('aria-label')) : null,
      href: a ? a.href : null,
      visible: visible(li),
    });
  }
  return {url: location.href, title: document.title, cards};
}"""

_LEADING_NUMBER = re.compile(r"^\s*(\d{1,4})\s*[.)]")

# 西语月份缩写（站点实测输出：ene feb mar abr may jun jul ago sept oct nov dic）
_MONTHS_ES = {
    "ene": 1, "feb": 2, "mar": 3, "abr": 4, "may": 5, "jun": 6,
    "jul": 7, "ago": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dic": 12,
}


def release_date_iso(text: str | None) -> str | None:
    """把 ``21 oct 2026`` / ``2 sept 2026`` 转成 ``2026-10-21``；认不出返回 None。

    只支持实测见过的西语形态（账号市场 es）。界面语言变化时这里返回 None，
    原文仍保留在 ``release_date`` 字段里，不丢数据。
    """
    if not text:
        return None
    match = re.search(r"\b(\d{1,2})\s+([a-záéíóú]{3,5})\.?\s+(\d{4})\b", text.strip(), re.I)
    if match is None:
        return None
    month = _MONTHS_ES.get(match.group(2).lower().rstrip("."))
    if month is None:
        return None
    return f"{int(match.group(3)):04d}-{month:02d}-{int(match.group(1)):02d}"


def runtime_seconds(text: str | None) -> int | None:
    """``52 min`` / ``1 h`` / ``1 h 5 min`` → 秒；认不出返回 None（原文另存）。"""
    if not text:
        return None
    hours = re.search(r"(\d+)\s*h\b", text, re.I)
    minutes = re.search(r"(\d+)\s*min\b", text, re.I)
    if hours is None and minutes is None:
        return None
    return (int(hours.group(1)) * 3600 if hours else 0) + \
           (int(minutes.group(1)) * 60 if minutes else 0)


def episode_number(title: str | None) -> int | None:
    """卡片标题的集号（``25. Capítulo 25: …`` / ``1. ROMULUS``）；认不出 None。"""
    match = _LEADING_NUMBER.match(title or "")
    return int(match.group(1)) if match else None


def read_cards(page: Any) -> dict[str, Any]:
    """一次只读读取：剧名 + 当前渲染段的所有集卡片。"""
    return page.evaluate(SERIES_CARDS_JS)


def wait_for_range(page: Any, span: tuple[int, int], *, polls: int = 24,
                   poll_ms: int = 750) -> dict[str, Any]:
    """轮询到卡片全部落在目标段内（长季切段后卡片是异步重渲染的）。"""
    last: dict[str, Any] = {}
    for attempt in range(1, polls + 1):
        last = read_cards(page)
        numbers = [n for n in (episode_number(c.get("title")) for c in last["cards"])
                   if n is not None]
        if numbers and all(span[0] <= n <= span[1] for n in numbers):
            return {**last, "attempts": attempt, "numbers": numbers}
        page.wait_for_timeout(poll_ms)
    numbers = [n for n in (episode_number(c.get("title")) for c in last.get("cards", []))
               if n is not None]
    return {**last, "attempts": polls, "numbers": numbers, "range_not_applied": True}


def collect_season(page: Any, *, settle_ms: int, dry_run: bool,
                   inventory: dict[str, Any] | None = None) -> dict[str, Any]:
    """读一个季页：按需切段并收集全部集卡片（去重后按集号排序）。"""
    inventory = inventory or read_inventory(page)
    season = inventory.get("season")
    spans: list[tuple[int, int] | None] = list(inventory.get("ranges") or []) or [None]
    collected: dict[str, dict[str, Any]] = {}
    segments: list[dict[str, Any]] = []
    for index, span in enumerate(spans):
        if dry_run and index > 0:
            break
        click: dict[str, Any] | None = None
        if span is not None and inventory.get("range_selected") != span:
            click = select_episode_range(page, inventory, span)
            print(f"[RANGE] {span} click={json.dumps(click, ensure_ascii=False)}")
            page.wait_for_timeout(1_200)
            inventory = read_inventory(page)
        result = wait_for_range(page, span) if span is not None else \
            {**read_cards(page), "attempts": 0}
        numbers = result.get("numbers") or [
            n for n in (episode_number(c.get("title")) for c in result.get("cards", []))
            if n is not None]
        print(f"[SEGMENT] season={season} range={span} "
              f"cards={len(result.get('cards', []))} episodes={numbers[0] if numbers else None}"
              f"..{numbers[-1] if numbers else None} attempts={result.get('attempts')}")
        missing = [c for c in result.get("cards", []) if not c.get("release_date")]
        if missing:
            print(f"[WARN] {len(missing)} 张卡片没有 episode-release-date（可能未上线/形态不同）")
        segments.append({"range": list(span) if span else None,
                         "cards": len(result.get("cards", [])),
                         "click": click, "numbers": numbers,
                         "range_not_applied": bool(result.get("range_not_applied"))})
        for card in result.get("cards", []):
            number = episode_number(card.get("title"))
            detail_id = entry_detail_id(card.get("href") or "")
            key = detail_id or f"{season}-{number}"
            card = dict(card)
            card.update(season=season, episode=number, detail_id=detail_id,
                        release_date_iso=release_date_iso(card.get("release_date")),
                        runtime_seconds=runtime_seconds(card.get("runtime")))
            collected.setdefault(key, card)
        page.wait_for_timeout(settle_ms)
    episodes = sorted(collected.values(),
                      key=lambda c: (c.get("season") or 0, c.get("episode") or 0))
    return {"season": season,
            "ranges": [list(s) for s in inventory.get("ranges") or []],
            "segments": segments,
            "episodes": episodes}


# 季链接：原始枚举（**不**按季号去重）。实测这部剧的选择器里有两个「Temporada 4」，
# 其中一个页面自己的 aria 写的是 temporada 3 —— 链接文案会错位（AGENTS：可见 label 不可当季号），
# 所以季号只读页面自己的 ``seasonInputLabel``，链接只用来拿到各季的 detail id。
SEASON_ENTRIES_JS = r"""() => [...document.querySelectorAll('[data-testid="dp-season-selector"] a')]
  .map((a) => ({label: (a.innerText || '').replace(/\s+/g, ' ').trim(),
                href: a.href || ''}))"""


def season_entries(page: Any) -> list[dict[str, str]]:
    """只读：季选择器里的全部链接（保序、保重复），失败返回空表。"""
    try:
        raw = page.evaluate(SEASON_ENTRIES_JS)
    except Exception:  # noqa: BLE001 - 没有季选择器/页面重渲染，当作单季
        return []
    return [item for item in raw or []
            if isinstance(item.get("href"), str) and "/detail/" in item["href"]]


def goto_season(page: Any, href: str) -> dict[str, Any]:
    """导航到季页的 detail id（不去点季下拉：实测点季链接会得到旧季的内容）。"""
    page.goto(href, wait_until="domcontentloaded", timeout=90_000)
    page.wait_for_timeout(2_500)
    dismiss_consent(page)
    inventory, _note = wait_for_inventory_entries(page, polls=20, poll_ms=750)
    return inventory


def scrape_series(page: Any, *, settle_ms: int, dry_run: bool) -> list[dict[str, Any]]:
    """遍历全剧：先读当前页，再按季选择器里的每个 detail id 导航后读（按页面去重）。

    站点事实（2026-11 实测，Aquí no hay quien viva）：URL 的 detail id 不一定等于
    页面默认展示的季——带某个「Temporada 4」id 的页面默认渲染 temporada 3，而真正的
    第 4 季是另一个 id。因此每个页面的季号一律取 ``seasonInputLabel``，不信任链接文案；
    同一页面只收一次（按 URL 的 detail id 去重）。
    """
    current_id = entry_detail_id(page.url) or "current"
    results: list[dict[str, Any]] = []
    visited: dict[str, dict[str, Any]] = {}
    first = collect_season(page, settle_ms=settle_ms, dry_run=dry_run)
    first.update(page_detail_id=current_id)
    visited[current_id] = first
    results.append(first)
    for entry in season_entries(page):
        page_id = entry_detail_id(entry["href"]) or entry["href"]
        if page_id in visited:
            continue
        print(f"[SEASON] goto {entry['label']!r} -> {page_id}")
        inventory = goto_season(page, entry["href"])
        report = collect_season(page, settle_ms=settle_ms, dry_run=dry_run,
                                inventory=inventory)
        report.update(page_detail_id=page_id, selector_label=entry["label"])
        visited[page_id] = report
        results.append(report)
    seasons = [item.get("season") for item in results]
    if len(set(seasons)) != len(seasons):
        print(f"[WARN] 两个不同页面报同一个季号（站点数据）：{seasons}")
    return results


def write_outputs(payload: dict[str, Any], tag: str) -> tuple[Path, Path]:
    """写 JSON（完整）+ CSV（表格式，utf-8-sig 便于 Excel 直接打开）。"""
    SHOTS.mkdir(exist_ok=True)
    stamp = int(time.time())
    json_path = SHOTS / f"aws-series-{tag}-{stamp}.json"
    csv_path = SHOTS / f"aws-series-{tag}-{stamp}.csv"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    columns = ["season", "episode", "title", "release_date", "release_date_iso",
               "runtime", "runtime_seconds", "rating", "synopsis", "detail_id", "href"]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        for episode in payload["episodes"]:
            writer.writerow(episode)
    return json_path, csv_path


# JSONL 只写「每张集卡片自己的字段」：不带切段证据、aria、可见性、页面标题等过程数据
JSONL_FIELDS = ("season", "episode", "title", "synopsis", "rating", "runtime",
                "runtime_seconds", "release_date", "release_date_iso", "detail_id", "url")


def write_jsonl(payload: dict[str, Any], tag: str) -> Path:
    """一行一集（纯卡片字段）；宿主/下游直接按行解析，不必拆嵌套结构。"""
    SHOTS.mkdir(exist_ok=True)
    path = SHOTS / f"aws-series-{tag}-{int(time.time())}.jsonl"
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for episode in payload["episodes"]:
            row = {field: (episode.get("href") if field == "url" else episode.get(field))
                   for field in JSONL_FIELDS}
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="抓取 Prime Video 一部剧的全部集信息（只读）")
    parser.add_argument("url")
    parser.add_argument("--browser", default="edge", choices=("edge", "chrome"))
    parser.add_argument("--settle", type=int, default=15, help="首次渲染等待秒数")
    parser.add_argument("--expect", type=int, default=None, help="期望集数，用于自检")
    parser.add_argument("--dry-run", action="store_true", help="只读第一段（不切段）")
    parser.add_argument("--tag", default=None, help="输出文件名标签（默认取 detail id）")
    parser.add_argument("--jsonl", action="store_true",
                        help="只写 jsonl（一行一集的卡片字段，不写 json/csv）")
    args = parser.parse_args()

    tag = args.tag or (entry_detail_id(args.url) or "series")[:24]
    started = time.time()
    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(3_000)
            dismiss_consent(page)
            page.wait_for_timeout(max(0, args.settle - 3) * 1000)
            season_pages = scrape_series(page, settle_ms=1_000, dry_run=args.dry_run)
            episodes = sorted({e["detail_id"] or f"{e['season']}-{e['episode']}": e
                               for page_result in season_pages
                               for e in page_result["episodes"]}.values(),
                              key=lambda c: (c.get("season") or 0, c.get("episode") or 0))
            first_title = episodes[0].get("title") if episodes else ""
            payload = {
                "source_url": args.url,
                "page_url": page.url,
                "document_title": page.title(),
                "scraped_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "elapsed_seconds": round(time.time() - started, 1),
                "seasons": season_pages,
                "episodes": episodes,
                "totals": {"episodes": len(episodes),
                           "seasons": len(season_pages),
                           "with_release_date": sum(1 for e in episodes
                                                    if e.get("release_date")),
                           "with_runtime": sum(1 for e in episodes if e.get("runtime"))},
                "first_title_sample": first_title,
            }
            if args.jsonl:
                jsonl_path = write_jsonl(payload, tag)
                json_path = csv_path = None
            else:
                json_path, csv_path = write_outputs(payload, tag)
                jsonl_path = None
            shot(page, "aws_series_scrape")
            print(f"[RESULT] {json.dumps(payload['totals'], ensure_ascii=False)}")
            if args.expect is not None:
                status = "OK" if len(episodes) == args.expect else "MISMATCH"
                print(f"[CHECK] expect={args.expect} got={len(episodes)} -> {status}")
            for episode in episodes[:3] + episodes[-2:]:
                print(f"[EP] {episode['season']}x{episode['episode']:02d} "
                      f"{episode.get('release_date')!r} {episode.get('runtime')!r} "
                      f"{episode.get('rating')!r} {str(episode.get('title'))[:60]!r}")
            if jsonl_path is not None:
                print(f"[JSONL] {jsonl_path}")
            else:
                print(f"[JSON] {json_path}")
                print(f"[CSV]  {csv_path}")
        finally:
            ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
