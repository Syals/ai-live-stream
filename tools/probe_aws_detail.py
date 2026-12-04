"""诊断：Prime Video 详情页到底能读到哪些「集信息」（只读，不点击、不改页面）。

要回答的问题（靠猜没有意义，只能实机普查）：

  1. 详情页 hero 元数据区有哪些字段：剧名、季集号、时长、分级、**上线日期**？
  2. 集卡片（``li[data-testid=episode-list-item]``）的全文里除了标题还有什么
     —— 简介、单集时长、播出日期？
  3. 有没有结构化来源（``meta`` / JSON-LD）能直接给出 ``datePublished``？
  4. 现有 ``pv_episodes.EPISODE_INVENTORY_JS`` 是否漏读了这些节点
     （它只取 label / title / href / 季 / 段）。

判据全部是 DOM 文本与属性，不截图做视觉判断。输出一份 JSON 证据到 ``shots/``，
屏幕上只打印结论要点。

用法：
    python tools/probe_aws_detail.py "https://www.primevideo.com/detail/<id>"
    python tools/probe_aws_detail.py --browser chrome "<集入口 url>" --settle 25
    python tools/probe_aws_detail.py                 # 省略 url 时开首页（只列控件）
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import launch
from pv_page import dismiss_consent, shot

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SHOTS = Path(__file__).resolve().parents[1] / "shots"

# 只读普查：所有文本都带位置与 testid，便于判断「这行字属于哪一块」
INSPECT_JS = r"""() => {
  const clean = (t) => (t || '').replace(/\s+/g, ' ').trim();
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && s.opacity !== '0';
  };
  // 1) 可见叶子文本：直接文本节点非空，避免把整块容器的拼接文本当成一行
  const texts = [];
  const seen = new Set();
  for (const el of document.querySelectorAll(
      'span, div, p, h1, h2, h3, h4, h5, li, dd, dt, a, button, time')) {
    if (!visible(el)) continue;
    const own = [...el.childNodes].filter((n) => n.nodeType === 3)
      .map((n) => n.textContent).join(' ');
    const text = clean(own);
    if (!text) continue;
    const key = el.tagName + '|' + text;
    if (seen.has(key)) continue;
    seen.add(key);
    const r = el.getBoundingClientRect();
    texts.push({
      text: text.slice(0, 240),
      tag: el.tagName.toLowerCase(),
      testid: el.getAttribute('data-testid') || '',
      itemprop: el.getAttribute('itemprop') || '',
      cls: (typeof el.className === 'string' ? el.className : '').slice(0, 70),
      datetime: el.getAttribute('datetime') || '',
      x: Math.round(r.x), y: Math.round(r.y),
      w: Math.round(r.width), h: Math.round(r.height),
    });
  }
  // 2) 关键词命中（日期/年份/时长/分级）—— 日期模式覆盖西语与 ISO
  const patterns = {
    date: /\b\d{1,2}\s+(?:de\s+)?(?:ene|feb|mar|abr|may|jun|jul|ago|sept?|oct|nov|dic)[a-z]*\.?\s+(?:de\s+)?\d{4}\b|\b\d{4}-\d{2}-\d{2}\b|\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4}\b/i,
    year: /\b(?:19|20)\d{2}\b/,
    duration: /\b\d+\s*(?:min|mins|minutos?|h|horas?)\b/i,
    rating: /^\s*(?:TP|APTA|7\+|12\+|13\+|16\+|18\+|Todos|All)\b/i,
    seasonish: /temporada|season|episodio|episode/i,
    released: /estren|estreno|release|disponible|año|year|fecha/i,
  };
  const matches = {};
  for (const [name, re] of Object.entries(patterns)) {
    matches[name] = texts.filter((t) => re.test(t.text)).slice(0, 60);
  }
  // 3) 结构化来源
  const meta = [...document.querySelectorAll('meta')].map((m) => ({
    key: m.getAttribute('name') || m.getAttribute('property') || m.getAttribute('itemprop') || '',
    content: (m.getAttribute('content') || '').slice(0, 240),
  })).filter((m) => m.key && m.content);
  const jsonld = [...document.querySelectorAll('script[type="application/ld+json"]')]
    .map((s) => (s.textContent || '').slice(0, 6000));
  // 4) 集卡片全文（现有清单探针只取 h3 与 aria-label，这里把整卡文本也带出）
  const cards = [...document.querySelectorAll('li[data-testid="episode-list-item"]')]
    .slice(0, 12).map((li) => {
      const h3 = li.querySelector('h3');
      const a = li.querySelector('a[data-testid="episodes-playbutton"]');
      return {
        title: clean(h3 ? h3.textContent : '').slice(0, 200),
        aria: clean(a ? a.getAttribute('aria-label') : '').slice(0, 200),
        href: a ? a.href : null,
        text: clean(li.innerText || '').slice(0, 700),
      };
    });
  // 5) 长文本（简介/说明段落）与 testid 普查
  const longTexts = texts.filter((t) => t.text.length >= 60).slice(0, 25);
  const testids = {};
  for (const el of document.querySelectorAll('[data-testid]')) {
    if (!visible(el)) continue;
    const key = el.getAttribute('data-testid') || '';
    testids[key] = (testids[key] || 0) + 1;
  }
  return {
    url: location.href,
    title: document.title,
    texts,
    matches,
    meta,
    jsonld,
    cards,
    longTexts,
    testids: Object.entries(testids).sort((a, b) => b[1] - a[1]).slice(0, 80),
  };
}"""


# 逐集结构化读取（候选产线实现）：每张卡的标题 / 简介 / 分级 / 单集时长 / 上线日期
CARDS_JS = r"""() => {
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
    // 简介：卡片内最长的叶子文本（站点没有给它 testid，只能按长度挑）
    let synopsis = null;
    for (const el of li.querySelectorAll('div, p, span')) {
      const own = [...el.childNodes].filter((n) => n.nodeType === 3)
        .map((n) => n.textContent).join(' ');
      const text = clean(own);
      if (text.length >= 40 && (!synopsis || text.length > synopsis.length)) synopsis = text;
    }
    const testids = {};
    for (const el of li.querySelectorAll('[data-testid]')) {
      if (!visible(el)) continue;
      const key = el.getAttribute('data-testid') || '';
      testids[key] = (testids[key] || 0) + 1;
    }
    cards.push({
      title: textOf(li, 'h3'),
      synopsis: synopsis,
      rating: textOf(li, '[data-testid="rating-badge"]')
        || textOf(li, '[class*="rating"]'),
      runtime: textOf(li, '[data-testid="episode-runtime"]'),
      release_date: textOf(li, '[data-testid="episode-release-date"]'),
      aria: a ? clean(a.getAttribute('aria-label')) : null,
      href: a ? a.href : null,
      testids,
    });
  }
  const heroRows = [...document.querySelectorAll('[data-testid="metadata-row"]')]
    .filter(visible).map((row) => clean(row.innerText || row.textContent)).slice(0, 8);
  const heroBadges = [...document.querySelectorAll('[data-testid="metadata-badge"]')]
    .filter(visible).map((el) => clean(el.textContent)).slice(0, 10);
  const hero = {
    title: clean((document.querySelector('h1') || {}).textContent || ''),
    metadataRows: heroRows,
    badges: heroBadges,
    releaseDate: textOf(document, '[data-testid="episode-release-date"]'),
    runtime: textOf(document, '[data-testid="runtime"]'),
  };
  return {url: location.href, title: document.title, hero, cards};
}"""


def _dump(census: dict, label: str) -> Path:
    """写一份原始证据（含全部叶子文本），便于事后复核而不是只看结论。"""
    SHOTS.mkdir(exist_ok=True)
    path = SHOTS / f"aws-detail-{label}-{int(time.time())}.json"
    path.write_text(json.dumps(census, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _report(census: dict) -> None:
    """屏幕上只打印结论要点：日期/年份/时长命中 + 集卡片全文 + 长文本。"""
    print(f"[INFO] url={census['url']}")
    print(f"[INFO] title={census['title']!r} texts={len(census['texts'])} "
          f"cards={len(census['cards'])} jsonld={len(census['jsonld'])}")
    for name in ("date", "year", "duration", "rating", "released"):
        hits = census["matches"][name]
        if not hits:
            print(f"[DATE?] {name}: 无命中")
            continue
        print(f"[DATE?] {name}: {len(hits)} 条")
        for hit in hits[:12]:
            print(f"    y={hit['y']:4d} {hit['tag']:6s} "
                  f"testid={hit['testid'][:34]:34s} "
                  f"itemprop={hit['itemprop'][:14]:14s} {hit['text']!r}")
    dates = [m for m in census["meta"] if re.search(
        r"date|release|year|published", m["key"], re.I)]
    print(f"[META] 日期相关 meta={json.dumps(dates, ensure_ascii=False)}")
    keys = [m["key"] for m in census["meta"]]
    print(f"[META] 全部 meta 键={keys[:40]}")
    if census["jsonld"]:
        print(f"[JSONLD] {len(census['jsonld'])} 块，首块前 400 字符：")
        print("   " + census["jsonld"][0][:400].replace("\n", " "))
    else:
        print("[JSONLD] 无")
    print("[CARDS] 集卡片全文（前 6 张）：")
    for card in census["cards"][:6]:
        print(f"  title={card['title']!r} aria={card['aria']!r}")
        print(f"    text={card['text']!r}")
    print("[LONG] 长文本（>=60 字符，可能是简介）：")
    for item in census["longTexts"][:12]:
        print(f"  y={item['y']:4d} testid={item['testid'][:30]:30s} {item['text'][:180]!r}")
    print("[TESTID] 可见 testid 计数（前 40）：")
    print("   " + json.dumps(census["testids"][:40], ensure_ascii=False))


def main() -> int:
    parser = argparse.ArgumentParser(description="Prime Video 详情页集信息只读普查")
    parser.add_argument("url", nargs="?", default="https://www.primevideo.com/")
    parser.add_argument("--browser", default="edge", choices=("edge", "chrome"))
    parser.add_argument("--settle", type=int, default=20, help="等 SPA 渲染的秒数")
    parser.add_argument("--tag", default="probe", help="证据文件名标签")
    parser.add_argument("--cards", action="store_true", help="逐集结构化读取（标题/简介/分级/时长/上线日期）")
    args = parser.parse_args()

    with sync_playwright() as pw:
        ctx = launch(pw, browser=args.browser)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(args.url, wait_until="domcontentloaded", timeout=90_000)
            page.wait_for_timeout(3_000)
            dismiss_consent(page)
            page.wait_for_timeout(max(0, args.settle - 3) * 1000)
            census = page.evaluate(INSPECT_JS)
            _report(census)
            if args.cards:
                cards = page.evaluate(CARDS_JS)
                print("[CARDS+HERO] 结构化读取：")
                print("  hero=" + json.dumps(cards["hero"], ensure_ascii=False))
                for card in cards["cards"][:12]:
                    print("  " + json.dumps(card, ensure_ascii=False))
                census["cards_structured"] = cards
            path = _dump(census, args.tag)
            shot(page, "aws_detail_probe")
            print(f"[EVIDENCE] {path}")
        finally:
            ctx.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
