"""Disney+ 的 VOD 播放信息获取（``read_vod``：默认零动作，只 ``page.evaluate``）。

来源按置信级合并（契约见 ``vod_info``）：

1. ``content_id``：播放页 URL 的 id 段（``/[locale/]play/<uuid>``，旧形态 ``/video/<id>``），
   复用 ``disneyplus_episodes.play_id``（切集实测 URL 真的会换，见该模块取证）。
2. **标题栏 ``title-bug``（现行唯一有效的坐标来源）**：播放器信息栏里的
   ``[data-qa="title-bug.subtitle"]``（在 open shadow root 内）。实测文案是
   ``T1:E4 La bella cara de chimpancé`` —— 季/集号与集标题都在这一行
   （2026-11-22，Chrome，``The Beauty``，证据 ``shots/disney-vod.json``）。
   三个必须照做的约束：

   - **它随控件淡出而整条消失**（不是 ``opacity:0``）：控件收回时该元素不在 DOM 里。
     所以需要动作的场合由调用方传 ``reveal``（一次真实指针位移），零动作读取只拿
     控件恰好还在的画面。默认 ``reveal=None``，监控逐拍读取不调用它。
   - **绝不能拿整页文案当坐标**：控件收回后仍留在 DOM 里的季集文案是相邻的
     「下一集」卡片（``[data-qa="pivot-tray-tile.episodeTitle"]``，实测
     ``T1:E5 Hermosos multimillonarios``、rect ``0x0`` + ``opacity:0``）——
     它在播 E4 时报 E5。因此这里只认 ``title-bug.*`` 且要求**有效可见性**
     （祖先链上无 ``display:none`` / ``visibility:hidden`` / ``opacity:0``）。
   - **站点还有省略季号前缀的形态**：实测 ``13: E11 El final feliz de Madison``
     （2026-11-22，Chrome，American Horror Story）。那个裸数字 13 也是季号（AHS 第 13 季
     第 11 集，集名与 32 分钟时长都与剧集库一致），但按用户决定（2026-11-22）
     **不解析**：只取集号，季号由 worker 在事件载荷里兜底 1 作录制文件命名标签
     （``playback_worker.EPISODE_NAMING_SEASON_FALLBACK``）。要改成 T13 就同时去掉
     那边的兜底，否则两套规则会给出不同文件名。
3. fiber 播放器对象：定位方式与旧 ``providers.DISNEYPLUS_PLAYER_JS`` 同构——
   ``<video>`` 上方 React fiber 逐层上爬，找形状为 ``seek/scrub/play/pause`` 的对象。
   **2026-11-15 播放器换代（pbx）后此来源已死**：控制面搬出 React（``<video>`` 上
   没有 fiber、整树无控制对象，见 ``tools/probe_disney_inject.py``；2026-11-22 复测同样
   ``found=false``）；探针保留在这里是因为它失败时自动退到来源 4，不阻断。命中时仍记
   ``source="player_api"``（最高置信）；``timeline.info.playheadPositionMs`` 只是
   播放位置，**只进 evidence**，不参与坐标/时长。
4. DOM 文本：``document.title`` + 播放器附近可见文本里命中多语言季集模式的节点
   （繁/简「第 N 季 第 N 集」、``S1 E3``/``T1E6`` 家族、``Season/Temporada + Episode/
   Episodio/Capítulo`` 全词族、``1x03``/``2 × 5`` 编号族）**只进 evidence，不给坐标**：
   实测控件收回后仍留在播放器区域里的季集文案是相邻的「下一集」卡片
   （``pivot-tray-tile.episodeTitle``）与片尾 postplay，拿它们当当前集就是跳集错误；
   而标题栏可见时来源 2 已经拿到更准的同一行。

**已排除的零动作来源（2026-11-22 实测，别再重复普查）**：``mediaSession.metadata``
为 null、页面没有 ``og:*`` / ``link[rel=canonical]`` / JSON-LD、``window`` 上没有任何带
季集字段的状态对象（只有 ``dataLayer`` 与广告同意相关全局），``pbx-*`` 自定义元素实例
上也没有。所以坐标只能来自标题栏，或者根本读不到。

边界：

- ``read_vod`` 默认是零动作读取（契约规则 1）：不移动指针、不唤出控件栏、不点击。
  Disney+ 的控件栏在指针静止后会收回，此时播放器 overlay 上的季集文案不在 DOM 里
  是**预期内的空结果**（readable=True + 字段 None），不是读取失败。
- 传入 ``reveal``（调用方给的动作预算）时，只有在**所有零动作来源都没读到坐标**而
  且还有剩余轮次时才调用它：每轮一次真实位移 + ``TITLE_BUG_POLL_MS`` 等待，然后重读
  标题栏与可见文本。目前只有切集落地（``disneyplus_episodes.advance_episode``）传，
  监控逐拍与 ``monitor/start`` 基线都不传（后者的坐标靠零动作读取，读到就带）。
- 需要动作才读得到的来源（剧集面板/详情页清单）属于 ``read_vod_deep`` 的职责，
  本模块**不实现** ``read_vod_deep``（尚无实机取证，先不承诺形状）。
- 任一 evaluate 抛 ``PlaywrightError``（页面关闭/上下文销毁）→ 整次读取
  ``readable=False``，字段一律 None，不保留另一半来源的半填结果（契约规则 5）。
- 时长：正片是 MSE 流，``<video>.duration`` 实测恒为 null/Infinity，不作为来源；
  只采 fiber 元数据里的有限时长（键名带 ``Ms`` 后缀按毫秒换算），再经
  ``vod_info.duration_usable`` 剔除占位值。

实机取证（``tools/probe_disney_vod.py``，证据 ``shots/disney-vod.json`` 与
``shots/disney-vod-probe.log``）：a. 零输入状态下没有任何可用季集标记（标题栏元素
不在 DOM）；b. 唤出控件后 `title-bug.subtitle` 给出正确坐标；c. 端口切走后再静置，
该元素又消失，只剩相邻卡片的 `T1:E5`（因此本模块不能靠「整页有季集文案」判定）。
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from typing import Any

from disneyplus_episodes import page_url, play_id
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page
from vod_info import VodInfo, duration_usable

# ── 证据体积上限（契约规则 6）───────────────────────────────────────────
EVIDENCE_TEXT_LIMIT = 120   # 每条命中字符串截 ~120 字符
EVIDENCE_HITS_LIMIT = 8     # DOM 命中片段最多保留条数
KEY_LIST_LIMIT = 80         # evidence 里 player 键名清单上限（普查本身记录 200 个）
# 标题栏读取轮次与轮间等待：唤出控件后 title-bug 有时要一拍才挂上（实测 1s 内就有）
TITLE_BUG_ATTEMPTS = 3
TITLE_BUG_POLL_MS = 600
TITLE_BUG_EVIDENCE_LIMIT = 4   # evidence 里保留的 title-bug 原始条目上限
# fiber 普查树在 JS 侧已有界（3 层/每层 80 键/数组 8 项），Python 侧再设总节点保险
_CENSUS_WALK_LIMIT = 5_000
# fiber 时长合理性窗口（秒）：正片不可能短于半分钟、长于 6 小时；越界视为单位误读
_MIN_DURATION_SECONDS = 30.0
_MAX_DURATION_SECONDS = 21_600.0

# ── 来源 b：fiber 播放器对象的有界只读普查 ─────────────────────────────
# 定位逻辑与 providers.DISNEYPLUS_PLAYER_JS 保持同构（同一棵 fiber、同一个形状判据），
# 区别只在拿到 player 之后：那边只读 playheadPositionMs，这边做有界普查找元数据。
PLAYER_CENSUS_JS = r"""() => {
  const isPlayer = (value) => value && typeof value === 'object'
    && typeof value.seek === 'function' && typeof value.scrub === 'function'
    && typeof value.play === 'function' && typeof value.pause === 'function';
  const fromObject = (value) => {
    if (!value || typeof value !== 'object') return undefined;
    let keys;
    try { keys = Object.keys(value); } catch (error) { return undefined; }
    for (const key of keys.slice(0, 60)) {
      let candidate;
      try { candidate = value[key]; } catch (error) { continue; }
      if (isPlayer(candidate)) return candidate;
    }
    return undefined;
  };
  const fiberOf = (element) => {
    let node = element;
    while (node) {
      const key = Object.keys(node).find(
        (item) => item.startsWith('__reactFiber$') || item.startsWith('__reactInternalInstance$'));
      if (key) return node[key];
      node = node.parentElement;
    }
    return null;
  };
  const climb = (fiber, visit) => {
    let steps = 0;
    while (fiber && steps < 400) {
      steps++;
      const hit = visit(fiber);
      if (hit) return hit;
      fiber = fiber.return;
    }
    return null;
  };
  const playerInFiber = (fiber) => {
    let found = fromObject(fiber.memoizedProps);
    let hook = fiber.memoizedState;
    let hookSteps = 0;
    while (hook && hookSteps < 20 && !found) {
      found = fromObject(hook.memoizedState);
      hook = hook.next;
      hookSteps++;
    }
    if (!found && fiber.stateNode && typeof fiber.stateNode === 'object') {
      found = fromObject(fiber.stateNode);
    }
    return found;
  };
  let player = null;
  for (const video of document.querySelectorAll('video')) {
    player = climb(fiberOf(video), playerInFiber);
    if (player) break;
  }
  if (!player) {
    return {found: false, videos: document.querySelectorAll('video').length};
  }
  // 有界普查：player 自身记全键名；值按类型裁剪——函数只留名字、字符串截 120、
  // 数组截 8 项、嵌套对象再下探最多 2 层（更深的只留占位标记，不递归）。
  const STR = 120, ARR = 8, KEYS = 80, DEPTH = 3;
  const describe = (value, depth) => {
    const type = typeof value;
    if (type === 'function') return '<fn:' + (value.name || 'anonymous') + '>';
    if (type === 'string') {
      const text = value.replace(/\s+/g, ' ').trim();
      return text.length > STR ? text.slice(0, STR) + '…' : text;
    }
    if (type === 'number' || type === 'boolean' || value === null) return value;
    if (type !== 'object') return String(value).slice(0, STR);
    if (depth <= 0) return Array.isArray(value) ? '<array:' + value.length + '>' : '<object>';
    if (Array.isArray(value)) {
      return value.slice(0, ARR).map((item) => describe(item, depth - 1));
    }
    const out = {};
    for (const key of Object.keys(value).slice(0, KEYS)) {
      try { out[key] = describe(value[key], depth - 1); } catch (error) { out[key] = '<inaccessible>'; }
    }
    return out;
  };
  let keys = [];
  try { keys = Object.keys(player); } catch (error) { keys = []; }
  let playheadMs = null;
  try {
    const raw = player.timeline?.info?.playheadPositionMs;
    if (typeof raw === 'number' && isFinite(raw)) playheadMs = raw;
  } catch (error) { playheadMs = null; }
  return {
    found: true,
    videoCount: document.querySelectorAll('video').length,
    keyCount: keys.length,
    playerKeys: keys.slice(0, 200),
    playheadPositionMs: playheadMs,
    tree: describe(player, DEPTH),
  };
}"""

# ── 来源 b：播放器标题栏（title-bug，坐标的唯一有效来源）────────────────
TITLE_BUG_JS = r"""() => {
  const QA = ['title-bug.subtitle', 'title-bug.titleButton', 'title-bug.container'];
  const LIMIT = 12;
  const roots = [document];
  for (let index = 0; index < roots.length; index += 1) {
    for (const el of roots[index].querySelectorAll('*')) {
      if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
    }
  }
  const clean = (value) => String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
  // 有效可见性：祖先链任一 display:none / visibility:hidden / opacity:0 即不可用。
  // 只判元素自己的话，会把「容器已淡出、子节点仍在」和 rect 0x0 的相邻卡片读成当前集。
  const blocker = (node) => {
    let el = node;
    for (let step = 0; el && step < 12; step += 1) {
      let style;
      try { style = getComputedStyle(el); } catch (error) { style = null; }
      if (style) {
        if (style.display === 'none') return 'display:none';
        if (style.visibility === 'hidden') return 'visibility:hidden';
        if (Number(style.opacity) === 0) return 'opacity:0';
      }
      el = el.parentElement || (el.parentNode && el.parentNode.host) || null;
    }
    return null;
  };
  const entries = [];
  let hostSeen = false;
  for (const root of roots) {
    if (!hostSeen && root.querySelector('title-bug')) hostSeen = true;
    for (const el of root.querySelectorAll('*')) {
      const qa = clean(el.getAttribute('data-qa'));
      if (!qa || QA.indexOf(qa) < 0) continue;
      const rect = el.getBoundingClientRect();
      entries.push({
        qa,
        tag: el.tagName.toLowerCase(),
        text: clean(el.textContent).slice(0, 160),
        rect: [Math.round(rect.x), Math.round(rect.y),
               Math.round(rect.width), Math.round(rect.height)],
        hidden: blocker(el),
        inShadow: root !== document,
      });
      if (entries.length >= LIMIT) break;
    }
    if (entries.length >= LIMIT) break;
  }
  const pick = (qa) => {
    for (const item of entries) {
      if (item.qa === qa && !item.hidden && item.text) return item.text;
    }
    return null;
  };
  return {
    found: hostSeen || entries.length > 0,
    shadowRoots: roots.length - 1,
    subtitle: pick('title-bug.subtitle'),
    title: pick('title-bug.titleButton'),
    entries,
  };
}"""


def read_title_bug(page: Page) -> dict[str, Any] | None:
    """读播放器标题栏（只读；页面导航/关闭时返回 None）。"""
    try:
        result = page.evaluate(TITLE_BUG_JS)
    except PlaywrightError:
        return None
    return result if isinstance(result, dict) else None


def title_bug_coordinates(report: dict[str, Any] | None) -> tuple[int | None, int | None] | None:
    """标题栏文本 → (季, 集)；字幕行优先（实测 ``T1:E4 La bella cara …``）。

    站点可能省略季号的 ``T`` 前缀（实测 ``13: E11 …``，那个裸数字 13 是季号）：
    只读到集号时返回 ``(None, 集)``，两轴都没有才返回 ``None``。季号的兜底不在
    这里做 —— 它是命名标签，由 worker 在事件载荷里填 1（见 ``playback_worker``）。
    """
    if not isinstance(report, dict):
        return None
    for key in ("subtitle", "title"):
        text = report.get(key)
        coordinates = parse_coordinates(text)
        if coordinates is not None:
            return coordinates
        episode = parse_episode_number(text)
        if episode is not None:
            return (None, episode)
    return None


def title_bug_settled(report: dict[str, Any] | None) -> bool:
    """标题栏是否已经给出可判断的一行（字幕行在且有文本）。

    用来区分两种读不到坐标的情形：字幕行**不在**（控件已收回 / 标题栏刚挂载、
    子行还没填）值得再动一次指针；字幕行**在**但解析不出季集（电影片名、
    ``13: E11 …`` 这种半坐标）再动指针也只会读到同一行。
    """
    if not isinstance(report, dict):
        return False
    subtitle = report.get("subtitle")
    return isinstance(subtitle, str) and bool(subtitle.strip())


def title_bug_episode_title(report: dict[str, Any] | None) -> str | None:
    """标题栏文本里季集标记**之后**的部分（站点原文，只作描述字段）。

    ``title-bug.subtitle`` = ``T1:E4 La bella cara de chimpancé`` →
    ``La bella cara de chimpancé``；没有标记或标记后为空 → None（不猜）。
    省略季号前缀的形态（``13: E11 El final feliz de Madison``）同样取 ``E11`` 之后那段。
    """
    if not isinstance(report, dict):
        return None
    for key in ("subtitle", "title"):
        text = report.get(key)
        if isinstance(text, str):
            title = _text_after_marker(text)
            if title:
                return title
    return None


# ``document.title`` 在播放页是「剧名 | Disney+」（实测 ``The Beauty | Disney+``、
# ``Sherlock | Disney+``），剥掉站点后缀就是剧名。2026-11-22 起它也是**剧级身份**
# 的唯一可靠来源（季集号随控件淡出，标题不）：`Provider.series_identity` 下只做
# 相等性比较（``playback_transitions.series_relation``），不做任何语义解析。
_DISNEY_PLUS_TITLE_SUFFIX = re.compile(r"\s*\|\s*Disney\+.*$", re.IGNORECASE)
# 裸站点名不是剧名（导航瞬间可能只读到它）：当未知处理，避免把「读不到」当「换剧」。
_DISNEY_PLUS_BARE_TITLES = {"disney+", "disney"}


def series_title_from_document(title: str | None) -> str | None:
    """页面标题 → 剧名（剥站点后缀）；剥不干净就整串返回（原文仍在 display_title）。

    裸站点名（``Disney+`` / ``Disney``）与空串一律 ``None``：那是导航中的占位标题，
    不是剧名；剧级身份比较（``series_relation``）把 None 当未知，不判换剧。
    """
    if not isinstance(title, str):
        return None
    text = _DISNEY_PLUS_TITLE_SUFFIX.sub("", title).strip()
    if not text or text.casefold() in _DISNEY_PLUS_BARE_TITLES:
        return None
    return text


# ── 来源 c：播放器附近可见文本（零动作，不唤出控件栏）──────────────────
DOM_TEXT_JS = r"""() => {
  const NODES = 60, CHARS = 200;
  const texts = [];
  const seen = new Set();
  const push = (where, value) => {
    const text = String(value == null ? '' : value).replace(/\s+/g, ' ').trim();
    if (text.length < 2 || seen.has(text) || texts.length >= NODES) return;
    seen.add(text);
    texts.push({where: where, text: text.slice(0, CHARS)});
  };
  push('title', document.title);
  // 「播放器附近」= <video> 向上第一个盖住大半个视口的祖先；拿不到就退回 body。
  let container = document.body;
  for (const video of document.querySelectorAll('video')) {
    let node = video.parentElement;
    while (node && node !== document.body) {
      const rect = node.getBoundingClientRect();
      if (rect.width >= window.innerWidth * 0.6
          && rect.height >= window.innerHeight * 0.5) { container = node; break; }
      node = node.parentElement;
    }
    if (container !== document.body) break;
  }
  // Disney+ 的控件/标题可能落在 open shadow root 里（disneyplus_episodes 实测），
  // 不穿透就会漏掉控制栏上的季集文案。
  const roots = [container];
  for (let index = 0; index < roots.length; index += 1) {
    for (const el of roots[index].querySelectorAll('*')) {
      if (el.shadowRoot && !roots.includes(el.shadowRoot)) roots.push(el.shadowRoot);
    }
  }
  for (const root of roots) {
    if (texts.length >= NODES) break;
    for (const el of root.querySelectorAll(
        'h1,h2,h3,h4,p,span,div,button,a,[aria-label],[title]')) {
      if (texts.length >= NODES) break;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) continue;
      const style = getComputedStyle(el);
      if (style.visibility === 'hidden' || style.display === 'none'
          || style.opacity === '0') continue;
      // 只收元素自身的直接文本，不拼整棵子树的 innerText（避免整页长文当一条证据）
      let own = '';
      for (const node of el.childNodes) {
        if (node.nodeType === Node.TEXT_NODE) own += node.textContent;
      }
      if (own) push(el.tagName.toLowerCase(), own);
      const label = el.getAttribute('aria-label') || el.getAttribute('title');
      if (label) push(el.tagName.toLowerCase() + '@label', label);
    }
  }
  return {
    url: location.href,
    title: document.title,
    container: container === document.body ? 'body' : container.tagName.toLowerCase(),
    shadowRoots: roots.length - 1,
    texts: texts,
  };
}"""

# ── 来源 c 的解析模式（纯函数，供单测）─────────────────────────────────
# 两轴同现才算**坐标**；单独的「第 N 集」/「Episode N」/「Capítulo N」/裸集号 ``E11`` 只算单轴：
# ``parse_episode_number`` 用它填事件里的集号（半坐标不参与坐标比对，另有用例把它当证据）。
COMBINED_PATTERNS = (
    # S1 E3 / S1:E6 / S1E6 / T1 E3 / T1E6 / S02E07（en/es 缩写同形）
    re.compile(r"\b[ST](\d{1,2})\s*[:·.]?\s*E(\d{1,3})\b", re.IGNORECASE),
    # 1x03 / 2 × 5 / T1x3（节目编号族；分辨率串 1920x1080 因词边界不会误命中）
    re.compile(r"\bT?(\d{1,2})\s*[x×]\s*(\d{1,3})\b", re.IGNORECASE),
    # Season 2, Episode 4 / Temporada 3, Episodio 1 / Temporada 1, Capítulo 2
    re.compile(r"\b(?:season|temporada)\s+(\d{1,2})\D{1,4}"
               r"(?:episode|episod[íi]o|cap[íi]tulo)\s+(\d{1,3})\b", re.IGNORECASE),
    # 第 2 季 · 第 7 集 / 第2季：第7集（繁/简在「第N季/第N集」上同形）
    re.compile(r"第\s*(\d{1,3})\s*季[^第]{0,12}第\s*(\d{1,3})\s*集"),
)
# 播放器标题栏的**裸集号**：实测形态 ``13: E11 El final feliz de Madison``
# （2026-11-22，Chrome，American Horror Story）。这一行里集号带 ``E`` 前缀，而季号的
# ``T`` 前缀被站点省略了 —— **那个裸数字 13 就是季号**（AHS 第 13 季第 11 集，集标题
# 与 32 分钟时长都与剧集库一致）。按用户决定（2026-11-22）这里**不解析**它：季号由
# ``playback_worker._episode_payload`` 在事件载荷里兜底 1（只作录制文件命名标签）。
# 若将来要改成 T13，需要同时去掉那里的兜底，否则两套规则会给出不同的文件名。
EPISODE_ONLY_PATTERNS = (
    re.compile(r"\bE(\d{1,3})\b"),
    re.compile(r"\bepisode\s+(\d{1,4})\b", re.IGNORECASE),
    re.compile(r"\bepisod[íi]o\s+(\d{1,4})\b", re.IGNORECASE),
    re.compile(r"\bcap[íi]tulo\s+(\d{1,4})\b", re.IGNORECASE),
    re.compile(r"第\s*(\d{1,4})\s*集"),
)


def parse_coordinates(text: str | None) -> tuple[int, int] | None:
    """从一段文本解析 (季, 集)；只有两轴同现的模式命中才返回坐标，否则 None。"""
    if not isinstance(text, str):
        return None
    for pattern in COMBINED_PATTERNS:
        matched = pattern.search(text)
        if matched:
            return int(matched.group(1)), int(matched.group(2))
    return None


def parse_episode_number(text: str | None) -> int | None:
    """从一段文本取**集号**（可以只有单轴）：``13: E11 …`` → 11，``Coco`` → None。

    只给集号是因为站点的标题栏可能省略季号的 ``T`` 前缀（见 ``EPISODE_ONLY_PATTERNS``）；
    两轴齐全时与 ``parse_coordinates`` 的集号一致。坐标比对仍要用
    ``parse_coordinates``（两轴都要），这个函数只填事件里的集号。
    """
    if not isinstance(text, str):
        return None
    coordinates = parse_coordinates(text)
    if coordinates is not None:
        return coordinates[1]
    for pattern in EPISODE_ONLY_PATTERNS:
        matched = pattern.search(text)
        if matched:
            return int(matched.group(1))
    return None


def _first_marker(text: str) -> re.Match[str] | None:
    """文本里第一个季集标记（两轴或单轴都算）：给证据片段定窗口用。"""
    for pattern in (*COMBINED_PATTERNS, *EPISODE_ONLY_PATTERNS):
        matched = pattern.search(text)
        if matched:
            return matched
    return None


def _text_after_marker(text: str) -> str | None:
    """季集标记之后剩下的原文（集标题）；没有标记或后续为空 → None。"""
    matched = _first_marker(text)
    if matched is None:
        return None
    rest = text[matched.end():].strip(" -–—:·|,.")
    return rest or None


def dom_marker_fragments(texts) -> list[str]:
    """挑出命中季集模式的文本片段（围绕命中点截 120、去重、封顶）。

    单轴命中也收：它是「文案存在但缺一轴」的证据，坐标判定不经过这里。
    """
    fragments: list[str] = []
    for value in texts:
        if not isinstance(value, str) or not value.strip():
            continue
        matched = _first_marker(value)
        if matched is None:
            continue
        start = max(0, matched.start() - 40)
        fragment = value[start:start + EVIDENCE_TEXT_LIMIT].strip()
        if start > 0:
            fragment = "…" + fragment
        if fragment not in fragments:
            fragments.append(fragment)
        if len(fragments) >= EVIDENCE_HITS_LIMIT:
            break
    return fragments


# ── 只读 readers：evaluate 抛 PlaywrightError → None（规则 5 的「读取失败」）──


def read_player_census(page: Page) -> dict[str, Any] | None:
    """有界普查 fiber 播放器对象；页面在导航/关闭时返回 None。"""
    try:
        result = page.evaluate(PLAYER_CENSUS_JS)
    except PlaywrightError:
        return None
    return result if isinstance(result, dict) else None


def read_dom_text(page: Page) -> dict[str, Any] | None:
    """读 ``document.title`` + 播放器附近可见文本；页面在导航/关闭时返回 None。"""
    try:
        result = page.evaluate(DOM_TEXT_JS)
    except PlaywrightError:
        return None
    return result if isinstance(result, dict) else None


# ── 来源 b 的字段提取（普查树 → 结构化元数据）─────────────────────────
# 键名归一（去非字母）后精确匹配白名单：排除 episodeId/seasonId 这类内部 id
# （它们是数字但不是集号），也不接受裸 title/name（无法区分剧名与集名，宁缺毋滥）。
_SEASON_KEYS = {"season", "seasonno", "seasonnumber", "seasonnum", "seasonindex"}
_EPISODE_KEYS = {"episode", "episodeno", "episodenumber", "episodenum",
                 "episodeindex", "episodenumberwithinseason"}
_SERIES_KEYS = {"series", "seriestitle", "seriesname", "showname", "showtitle"}
_EPISODE_TITLE_KEYS = {"episodetitle", "episodename"}
_DURATION_KEYS = {"duration", "durationms", "durationseconds", "durationsecs",
                  "contentduration", "contentdurationms"}
# 季/集号合理区间：超出按「不是集号」（内部 id、时间戳）丢弃
_SEASON_MAX = 99
_EPISODE_MAX = 999


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z]", "", str(key).lower())


def _classify(key: str, value: Any) -> str | None:
    """普查树的一个 (键, 值) → 字段类别；形状不符返回 None（不猜）。"""
    normalized = _normalize_key(key)
    if isinstance(value, str):
        if not value.strip():
            return None
        if normalized in _SERIES_KEYS:
            return "series_title"
        if normalized in _EPISODE_TITLE_KEYS:
            return "episode_title"
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    if normalized in _SEASON_KEYS and 0 <= value <= _SEASON_MAX:
        return "season"
    if normalized in _EPISODE_KEYS and 0 <= value <= _EPISODE_MAX:
        return "episode"
    if normalized in _DURATION_KEYS:
        return "duration_raw"
    return None


def _collect_fields(tree: Any) -> dict[str, list[tuple[str, Any]]]:
    """深度优先走普查树，按类别收集 (path, value)；path 用点号记轨迹便于复核。"""
    found: dict[str, list[tuple[str, Any]]] = {}

    def visit(node: Any, path: str, budget: list[int]) -> None:
        budget[0] -= 1
        if budget[0] < 0:
            return
        if isinstance(node, dict):
            for key, value in node.items():
                child = f"{path}.{key}" if path else str(key)
                category = _classify(key, value)
                if category:
                    found.setdefault(category, []).append((child, value))
                visit(value, child, budget)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                visit(value, f"{path}[{index}]", budget)

    visit(tree, "", [_CENSUS_WALK_LIMIT])
    return found


def _consensus(hits: list[tuple[str, Any]]) -> Any | None:
    """多个命中值完全一致才采信；不一致 = 歧义 = None（未知即 None，不猜）。"""
    if not hits:
        return None
    values = {value for _, value in hits}
    return values.pop() if len(values) == 1 else None


def _duration_seconds(hits: list[tuple[str, Any]]) -> float | None:
    """fiber 时长命中 → 秒：键名带 ``ms`` 后缀按毫秒换算，裸 ``duration`` 按秒
    （``<video>.duration`` 的 web 惯例；换算结果超出合理性窗口即视为单位误读丢弃），
    最后经 ``duration_usable`` 剔除占位值/非有限值。
    """
    if not hits:
        return None
    seconds: set[float] = set()
    for path, value in hits:
        normalized = _normalize_key(path.rsplit(".", 1)[-1].split("[", 1)[0])
        number = float(value)
        seconds.add(number / 1000.0 if normalized.endswith("ms") else number)
    if len(seconds) != 1:
        return None
    candidate = seconds.pop()
    if not _MIN_DURATION_SECONDS <= candidate <= _MAX_DURATION_SECONDS:
        return None
    return duration_usable(candidate)


def extract_player_metadata(census: dict[str, Any] | None) -> dict[str, Any]:
    """普查结果 → 结构化元数据。

    返回 ``{"coordinates", "series_title", "episode_title", "duration_seconds",
    "evidence"}``；找不到的字段就是 None。坐标同样要求两轴齐全（与 DOM 来源
    同一规矩），单轴命中只留在 evidence 里。
    """
    result: dict[str, Any] = {"coordinates": None, "series_title": None,
                              "episode_title": None, "duration_seconds": None,
                              "evidence": {}}
    if not isinstance(census, dict) or not census.get("found"):
        result["evidence"] = {
            "found": bool(isinstance(census, dict) and census.get("found")),
            "video_count": census.get("videos") if isinstance(census, dict) else None,
        }
        return result
    fields = _collect_fields(census.get("tree"))
    season = _consensus(fields.get("season") or [])
    episode = _consensus(fields.get("episode") or [])
    evidence: dict[str, Any] = {
        "found": True,
        "key_count": census.get("keyCount"),
        "keys": [str(key)[:40] for key in (census.get("playerKeys") or [])][:KEY_LIST_LIMIT],
        "season_hits": dict(fields.get("season") or []),
        "episode_hits": dict(fields.get("episode") or []),
        "series_hits": {path: str(value)[:EVIDENCE_TEXT_LIMIT]
                        for path, value in (fields.get("series_title") or [])},
        "episode_title_hits": {path: str(value)[:EVIDENCE_TEXT_LIMIT]
                               for path, value in (fields.get("episode_title") or [])},
        "duration_hits": dict(fields.get("duration_raw") or []),
    }
    playhead = census.get("playheadPositionMs")
    if isinstance(playhead, (int, float)) and not isinstance(playhead, bool):
        evidence["playhead_position_ms"] = playhead
    result["coordinates"] = (int(season), int(episode)) \
        if season is not None and episode is not None else None
    result["series_title"] = _consensus(fields.get("series_title") or [])
    result["episode_title"] = _consensus(fields.get("episode_title") or [])
    result["duration_seconds"] = _duration_seconds(fields.get("duration_raw") or [])
    result["evidence"] = evidence
    return result


def _dom_fragments(dom: dict[str, Any]) -> list[str]:
    """播放器区域里的季集标记片段（**只作 evidence**，不参与坐标判定）。

    实测控件收回后这片区域里剩下的季集文案是相邻的「下一集」卡片
    （``pivot-tray-tile.episodeTitle``）与片尾 postplay——在播 E4 时报 E5。
    坐标只认标题栏（来源 2），这里只把原文带出去供人工复核。
    """
    texts: list[str | None] = [dom.get("title") if isinstance(dom.get("title"), str) else None]
    for item in dom.get("texts") or []:
        if isinstance(item, dict):
            texts.append(item.get("text"))
        elif isinstance(item, str):
            texts.append(item)
    return dom_marker_fragments(texts)


def read_vod(page: Page, *, reveal: Callable[[], None] | None = None,
             attempts: int = TITLE_BUG_ATTEMPTS) -> VodInfo:
    """读 Disney+ 播放信息（契约规则 1-6 全部适用）。

    来源合并顺序：fiber 结构化季集（player_api）> 标题栏 ``title-bug``
    （dom_video_title，**可能是只有集号的半坐标**，见 ``title_bug_coordinates``）
    > URL uuid（url，身份兜底、无坐标）。播放器区域里的其它季集文案只进 evidence
    （理由见 ``_dom_fragments``）。

    ``reveal`` 是调用方的**动作预算**（一次真实指针位移，不点击不按键）：
    Disney+ 的季集文案随控件一起淡出，零动作读不到时只有唤出控件才能读。
    不传时为完全零动作（契约规则 1），监控逐拍读取与 ``monitor/start`` 基线都走这条路。
    给了 ``reveal`` 也只在所有零动作来源都空手时才调用，最多 ``attempts-1`` 次；读到
    任意一轴、或字幕行已挂上（解析不出季集）就停手——再动指针只会读到同一行。
    """
    census = read_player_census(page)
    dom = read_dom_text(page)
    if census is None or dom is None:
        # 规则 5：任一 evaluate 抛错 = 本次读取本身失败；不保留另一半的半填结果
        return VodInfo(readable=False, source="url",
                       evidence={"read_error": {"player_census": census is None,
                                                "dom_text": dom is None}})
    meta = extract_player_metadata(census)
    title_bug = read_title_bug(page)
    fragments = _dom_fragments(dom)
    reveal_calls = 0
    budget = max(0, int(attempts) - 1) if reveal is not None else 0
    while (meta["coordinates"] is None
           and title_bug_coordinates(title_bug) is None
           and not title_bug_settled(title_bug)
           and reveal_calls < budget):
        try:
            reveal()
            reveal_calls += 1
            page.wait_for_timeout(TITLE_BUG_POLL_MS)
        except PlaywrightError:
            break                    # 页面已关闭/正在导航：不再重试，按已读到的收口
        title_bug = read_title_bug(page) or title_bug
        refreshed = read_dom_text(page)
        if refreshed is not None:
            dom = refreshed
            fragments = _dom_fragments(dom)
    season: int | None = None
    episode: int | None = None
    source = "player_api" if meta["coordinates"] is not None else None
    if meta["coordinates"] is not None:
        season, episode = meta["coordinates"]
    else:
        title_coordinates = title_bug_coordinates(title_bug)
        if title_coordinates is not None:
            season, episode = title_coordinates
            source = "dom_video_title"
    content_id = play_id(page_url(page))
    if source is None:
        source = "url"
    return VodInfo(
        readable=True,
        source=source,
        content_id=content_id,
        series_title=meta["series_title"] or series_title_from_document(dom.get("title")),
        season=season,
        episode=episode,
        episode_title=meta["episode_title"] or title_bug_episode_title(title_bug),
        duration_seconds=meta["duration_seconds"],
        evidence={
            "player_api": meta["evidence"],
            "title_bug": {
                "found": bool((title_bug or {}).get("found")),
                "subtitle": (title_bug or {}).get("subtitle"),
                "title": (title_bug or {}).get("title"),
                "reveal_calls": reveal_calls,
                "entry_count": len((title_bug or {}).get("entries") or []),
                # 事件/日志体积有界：只留前几条原文（含被可见性否决的候选）
                "entries": [entry for entry in ((title_bug or {}).get("entries") or [])
                            if isinstance(entry, dict)][:TITLE_BUG_EVIDENCE_LIMIT],
            },
            "dom_video_title": {
                "container": dom.get("container"),
                "shadow_roots": dom.get("shadowRoots"),
                "hit_count": len(fragments),
                "fragments": fragments,
            },
            "url": {"play_id": content_id},
        },
    )
