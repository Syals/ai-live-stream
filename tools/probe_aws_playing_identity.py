"""Prime Video「当前在播」身份线索实机探针（只读观测 + 原生输入；不改页面、不注入行为）。

背景（2026-11-26 事故，Downloads/2026-11-27_00-25-54_manual_intervention_required_aws-6d5a9218）：
S1E55→E56 站点连播时两集时长只差 7 秒（2701→2708），没过 ``DURATION_DRIFT_SECONDS``(10s)，
监控把整次连播当成同一集：``playback_ended`` 迟到 45 分钟（到 E56→E57 才发），下一集仍按
E55 推 ⇒ E56 被整集重录。aws 的播放页 URL 不随集变（或迟到），hero 是「最近观看」指针，
都不是「正在播」真值，所以要先找出**随正片实际切换才变**的线索。

四个阶段（每 0.5s 一拍 + 网络事件 + 阶段末深普查），比较 A vs B（应变）与 A vs C/D（应不变）：
  A ``<集入口>?autoplay=1`` 起播约 40s（基线）；
  S 原生拖进度条到约 92%，等站点**自然连播**到下一集（事故路径），检测到后转 B 再采 60s；
  C 重新 ``goto`` 同一集入口 ``?autoplay=1`` 约 40s（同集重播对照）；
  D 同集内拖回开头 + 元素接口暂停/恢复（回拖/暂停对照）。
观测面：成功的媒体请求路径、xhr/fetch 的路径与请求体/响应体里的目录 ID、window 全局、
播放器 React fiber 上的 id 类字段、播放器内文案、hero 按钮、``<video>`` 属性与文字轨。

脱敏：URL 只留主机与路径（query 只留键名，长段哈希），请求体/响应体只提取命中的目录 ID
与键名；不落任何 token。证据：``shots/aws-playing-identity.json``。

用法：
  python tools/probe_aws_playing_identity.py [--browser edge] [--url "<detail url>"]
         [--seek-fraction 0.92] [--skip-controls] [--known E57=<id>]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Error as PlaywrightError, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from media_probe import set_media_playing  # noqa: E402
from pv_browser import SHOTS_DIR, launch, viewing_profile  # noqa: E402
from pv_episodes import canonical_entry_url  # noqa: E402
from pv_page import dismiss_consent, feature_state, read_state, signed_out  # noqa: E402
from pv_seek import drag_to_start, find_scrubber  # noqa: E402

DEFAULT_URL = "https://www.primevideo.com/detail/0Q9970MUCMCEL1ON8QA67SXKJI"
# 事故日志里出现过的目录 ID（playback-events.log / playback-faults.log），只用于给命中项贴标签
KNOWN_IDS = {
    "E53": "0IPPKM33NP0JY7AS9MM1HTV0OX",
    "E54": "0O161TGOW8E52MEBH3O01E7K7R",
    "E55": "0Q9970MUCMCEL1ON8QA67SXKJI",
    "E56": "0U4MBXTXNPRHO39B8GP4QDDXDZ",
    "X_0K2X": "0K2XMCZHZNJ0MS2TMQDC7UU3AX",
}
MEDIA_EXT = (".mpd", ".m3u8", ".ism", ".m4s", ".mp4", ".m4a", ".webm", ".ts")
# Prime 目录 ID 的形态（/detail/<id> 的 id 段，事故日志里全是 26 位大写字母数字）；ASIN 是 10 位，别混用
CONTENT_ID_RE = re.compile(r"^[A-Z0-9]{26}$")
KNOWN_ID_RE = re.compile(r"^[A-Z0-9]{10,40}$")
SECRET_KEY_RE = re.compile(
    r"token|session|device|cookie|auth|sig|secret|passw|csrf|customer|macadam|ubit|ubid|kid|"
    r"drm|license|bearer|jwt|ssid|email|sign|cert|credential", re.I)
TICK_MS = 500
PHASES = ("A", "B", "C", "D")

TICK_JS = r"""() => {
  const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
  const vids = [...document.querySelectorAll('video')];
  const long = vids.filter((v) => (v.duration || 0) > 300);
  const pool = long.length ? long : vids.filter((v) => !v.muted && (v.duration || 0) > 0);
  const feat = pool.slice().sort((a, b) => (b.duration || 0) - (a.duration || 0))[0] || null;
  const describe = (v) => ({
    size: v.clientWidth + 'x' + v.clientHeight,
    dur: isFinite(v.duration) ? Math.round(v.duration * 100) / 100 : null,
    t: Math.round(v.currentTime * 100) / 100, paused: v.paused, ended: v.ended,
    ready: v.readyState, net: v.networkState, muted: v.muted,
    bufferedEnd: (() => { try { const b = v.buffered; return b.length ? Math.round(b.end(b.length - 1)) : null; } catch (e) { return null; } })(),
  });
  const visible = (el) => el.offsetParent !== null || el.getClientRects().length > 0;
  const hero = [...document.querySelectorAll('[data-testid="dp-atf-play-button"],[data-testid="dp-atf-play-button-spinner"]')]
    .map((el) => clean(el.getAttribute('aria-label') || el.innerText).slice(0, 140));
  const EP_RE = /episodio|episode|cap[ií]tulo|reanudar|reproducir|ver de nuevo|temporada/i;
  const epButtons = [];
  const seenBtn = new Set();
  for (const el of document.querySelectorAll('button,[role=button],a')) {
    if (!visible(el)) continue;
    const text = clean(el.getAttribute('aria-label') || el.innerText);
    if (!text || !EP_RE.test(text) || seenBtn.has(text)) continue;
    seenBtn.add(text); epButtons.push(text.slice(0, 140));
    if (epButtons.length >= 30) break;
  }
  const TEXT_RE = /episod|cap[ií]tulo|temporada|\bT\d+\s*[:.]?\s*E\d+/i;
  const playerText = [];
  const seenText = new Set();
  for (const el of document.querySelectorAll('#dv-web-player *, [class*="webPlayer"] *')) {
    if (el.children.length || !visible(el)) continue;
    const text = clean(el.textContent);
    if (!text || text.length > 160 || !TEXT_RE.test(text) || seenText.has(text)) continue;
    seenText.add(text); playerText.push(text);
    if (playerText.length >= 12) break;
  }
  return {
    url: location.href, title: document.title, visibility: document.visibilityState,
    videos: vids.map(describe), feat: feat ? describe(feat) : null,
    errors: vids.map((v) => (v.error ? v.error.code + ':' + (v.error.message || '') : null)),
    hero, epButtons, playerText,
    activeEl: document.activeElement ? document.activeElement.tagName + '#' + document.activeElement.id : null,
    playerRoots: document.querySelectorAll('#dv-web-player,[class*=webPlayer]').length,
  };
}"""

# window 全局的有界遍历：只记录命中已知目录 ID 的「路径」，不落任何原值
WINDOW_CENSUS_JS = r"""([knownIds]) => {
  const out = {keys: 0, scanned: 0, skipped: 0, leaves: 0, objects: 0, hits: []};
  const isDomLike = (v) => {
    try {
      return v instanceof Element || v instanceof Window || v instanceof Node
        || (typeof HTMLCollection !== 'undefined' && (v instanceof HTMLCollection || v instanceof NodeList));
    } catch (e) { return true; }
  };
  const check = (value, path) => {
    for (const id of knownIds) {
      const at = value.indexOf(id);
      if (at !== -1 && out.hits.length < 150) out.hits.push({id, path, len: value.length, at});
    }
  };
  const scanObject = (root, base) => {
    const stack = [[root, base]];
    const seen = new WeakSet ? new WeakSet() : null;
    while (stack.length && out.leaves < 60000 && out.objects < 12000) {
      const [node, path] = stack.pop();
      let keys;
      try { keys = Object.keys(node).slice(0, 500); } catch (e) { continue; }
      for (const k of keys) {
        let v;
        try { v = node[k]; } catch (e) { continue; }
        const t = typeof v;
        if (v == null || t === 'function') continue;
        const ref = path + '.' + k;
        if (t === 'string' || t === 'number' || t === 'boolean') {
          out.leaves += 1;
          if (t === 'string' && v.length >= 10 && v.length <= 500000) check(v, ref);
          continue;
        }
        if (isDomLike(v)) { out.skipped += 1; continue; }
        if (seen && seen.has(v)) continue;
        if (ref.length > 220 || ref.split('.').length > 9) { out.skipped += 1; continue; }
        if (seen) seen.add(v);
        out.objects += 1;
        stack.push([v, ref]);
      }
    }
  };
  let names = [];
  try { names = Object.getOwnPropertyNames(window); } catch (e) {}
  out.keys = names.length;
  for (const key of names) {
    let v;
    try { v = window[key]; } catch (e) { continue; }
    if (v == null || v === window) continue;
    const t = typeof v;
    if (t === 'function') continue;
    if (t === 'string') { out.scanned += 1; check(v, key); continue; }
    if (t !== 'object' || isDomLike(v)) { out.skipped += 1; continue; }
    out.scanned += 1;
    try { scanObject(v, key); } catch (e) {}
  }
  return out;
}"""

# 播放器 React fiber 上的 id 类字段：沿 video / #dv-web-player 的 return 链走，
# 只收「值是目录 ID 形态」或「键名含 title/entity/content/catalog/episode/asin/season」的原始值；
# 疑似敏感键（token/session/device/…）一律不读
FIBER_CENSUS_JS = r"""([knownIds]) => {
  const ID_RE = /^[A-Z0-9]{26}$/;
  const SECRET_RE = /token|session|device|cookie|auth|sig|secret|passw|csrf|customer|macadam|ubit|ubid|kid|drm|license|bearer|jwt|ssid|email|sign|cert|credential|fingerprint/i;
  const NAMED_RE = /title|entity|content|catalog|episode|asin|season/i;
  const out = {roots: [], ids: [], named: [], hits: [], budget: 60000};
  const seenPair = new Set();
  const add = (bucket, pair) => {
    const k = JSON.stringify(pair);
    if (seenPair.has(k)) return;
    seenPair.add(k);
    if (bucket.length < 150) bucket.push(pair);
  };
  const scanValue = (bucket, tag, value, depth) => {
    const stack = [[value, '', depth]];
    const seen = new WeakSet ? new WeakSet() : null;
    while (stack.length && out.budget > 0) {
      const [node, path, left] = stack.pop();
      const t = typeof node;
      if (node == null || t === 'function') continue;
      if (t === 'string' || t === 'number' || t === 'boolean') {
        if (t === 'string' && node.length >= 10 && node.length <= 300000) {
          if (ID_RE.test(node)) add(out.ids, {tag, path, value: node});
          for (const id of knownIds) if (node.indexOf(id) !== -1) add(out.hits, {tag, path, id, len: node.length});
        }
        continue;
      }
      if (t !== 'object' || left <= 0) continue;
      try { if (node instanceof Element || node instanceof Window || node instanceof Node) continue; } catch (e) { continue; }
      if (seen && seen.has(node)) continue;
      if (seen) seen.add(node);
      out.budget -= 1;
      let keys;
      try { keys = Object.keys(node).slice(0, 200); } catch (e) { continue; }
      for (const k of keys) {
        if (SECRET_RE.test(k)) continue;
        let v;
        try { v = node[k]; } catch (e) { continue; }
        const vt = typeof v;
        if (v == null || vt === 'function') continue;
        const ref = path ? path + '.' + k : k;
        if (vt === 'string' || vt === 'number' || vt === 'boolean') {
          if (vt === 'string' && ID_RE.test(v) && v.length >= 10) add(out.ids, {tag, path: ref, value: v});
          if (NAMED_RE.test(k) && (vt !== 'string' || (v.length <= 80 && !/[A-Za-z0-9+/=_-]{28,}/.test(v)))) {
            add(out.named, {tag, path: ref, value: String(v), type: vt});
          }
          if (vt === 'string' && v.length >= 10 && v.length <= 300000) {
            for (const id of knownIds) if (v.indexOf(id) !== -1) add(out.hits, {tag, path: ref, id, len: v.length});
          }
          continue;
        }
        if (ref.length > 200) continue;
        stack.push([v, ref, left - 1]);
      }
    }
  };
  const roots = [];
  const vids = [...document.querySelectorAll('video')].filter((v) => (v.duration || 0) > 300);
  if (vids[0]) roots.push(['video', vids[0]]);
  for (const sel of ['#dv-web-player', '[data-testid="dv-web-player"]', '[class*="webPlayerSDK"]']) {
    const el = document.querySelector(sel);
    if (el) roots.push([sel, el]);
  }
  for (const [name, el] of roots) {
    const key = Object.keys(el).find((k) => k.startsWith('__reactFiber$'));
    if (!key) { out.roots.push({root: name, fiber: false}); continue; }
    let node = el[key], depth = 0;
    while (node && depth < 120 && out.budget > 0) {
      const type = node.type;
      const tag = (typeof type === 'string' ? type : (type && (type.displayName || type.name)) || 'anon') + '@' + depth;
      if (node.memoizedProps && typeof node.memoizedProps === 'object') scanValue(out.named, tag, node.memoizedProps, 4);
      let hook = node.memoizedState, h = 0;
      while (hook && typeof hook === 'object' && 'memoizedState' in hook && h < 60) {
        const st = hook.memoizedState;
        if (st != null && typeof st === 'object') scanValue(out.named, tag + '#h' + h, st, 3);
        hook = hook.next; h += 1;
      }
      node = node.return; depth += 1;
    }
    out.roots.push({root: name, fiber: true, chain: depth});
  }
  return out;
}"""

DOM_CENSUS_JS = r"""() => {
  const out = {url: location.href, title: document.title, videoAttrs: [], tracks: [],
               metas: [], resources: []};
  const vids = [...document.querySelectorAll('video')];
  const video = vids.filter((v) => (v.duration || 0) > 300).sort((a, b) => (b.duration || 0) - (a.duration || 0))[0] || vids[0] || null;
  if (video) {
    for (const a of Array.from(video.attributes)) {
      out.videoAttrs.push([a.name, a.value.length <= 80 ? a.value : '<' + a.value.length + ' chars>']);
    }
    for (const t of Array.from(video.querySelectorAll('track,source'))) {
      out.tracks.push({tag: t.tagName, kind: t.kind || t.getAttribute('kind'), label: t.label || null,
                       lang: t.srclang || null, src: t.getAttribute('src') || t.src || ''});
    }
    try {
      for (const tt of Array.from(video.textTracks)) out.tracks.push({live: true, kind: tt.kind, label: tt.label, lang: tt.language, src: ''});
    } catch (e) {}
  }
  for (const m of Array.from(document.querySelectorAll('meta[property],meta[name],link[rel=canonical],script[type="application/ld+json"]'))) {
    const v = m.getAttribute('content') || m.getAttribute('href') || m.textContent || '';
    if (!v) continue;
    out.metas.push({name: m.getAttribute('property') || m.getAttribute('name') || m.getAttribute('rel') || m.getAttribute('type'), value: v.slice(0, 4000)});
  }
  try {
    const entries = performance.getEntriesByType('resource');
    for (const e of entries.slice(-4000)) {
      const name = e.name || '';
      const base = name.split('?')[0].toLowerCase();
      if (e.initiatorType === 'xmlhttprequest' || e.initiatorType === 'fetch' || MEDIA.some((x) => base.endsWith(x))) {
        out.resources.push([name, e.initiatorType, Math.round(e.startTime)]);
      }
    }
  } catch (e) {}
  return out;
}"""


def _sha8(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:8]


def sanitize_url(url: str) -> dict[str, Any]:
    """URL → 主机 + 路径（目录 ID 与短小写段保留，其余段哈希）+ query 键名；不落 query 值。"""
    parts = urlsplit(url)
    tokens: list[str] = []
    segs: list[str] = []
    for seg in parts.path.split("/"):
        if not seg:
            continue
        stem, dot, ext = seg.rpartition(".")
        ext = ext if dot and 0 < len(ext) <= 5 and ext.isalnum() else ""
        if CONTENT_ID_RE.match(seg) or re.fullmatch(r"[a-z]{1,14}", seg) or re.fullmatch(r"v?\d{1,4}", seg):
            segs.append(seg)
            continue
        token = "h:" + _sha8(seg)
        tokens.append(token)
        segs.append(token + (f".{ext}" if ext else ""))
    path = "/".join(segs)
    return {
        "host": parts.netloc.lower(),
        "path": path,
        "tpl": re.sub(r"h:[0-9a-f]{8}", "*", path),
        "query_keys": sorted(parse_qs(parts.query, keep_blank_values=True).keys())[:30],
        "tokens": tokens,
    }


def _owner_key(body: str, idx: int) -> str | None:
    """命中 ID 前最近的 JSON 键名 / XML 属性名（只回名字，不回原文片段）。"""
    back = body[max(0, idx - 200):idx]
    match = re.search(r'"([A-Za-z_][A-Za-z0-9_.]{0,48})"\s*:\s*[\[{]?\s*"?$', back)
    if match:
        return match.group(1)
    attr = re.search(r'\s([A-Za-z:]{1,40})="\s*$', back)
    if attr:
        return "@" + attr.group(1)
    tags = re.findall(r"<([A-Za-z][A-Za-z0-9:]{0,40})", back)
    return f"<{tags[-1]}>" if tags else None


class NetworkLog:
    """成功的媒体 / xhr / fetch 请求（脱敏）；xhr/fetch 的请求体与文本响应体只提取目录 ID。"""

    def __init__(self, known: dict[str, str]) -> None:
        self.known = known
        self.by_id = {cid: label for label, cid in known.items()}
        self.phase = "pre"
        self.abs0 = time.monotonic()
        self.entries: list[dict[str, Any]] = []
        self.pending: list[tuple[dict[str, Any], Any]] = []
        self.failed: Counter[str] = Counter()

    def abs(self) -> float:
        return round(time.monotonic() - self.abs0, 2)

    def attach(self, page: Any) -> None:
        page.on("response", self._on_response)
        page.on("requestfailed", self._on_failed)

    def _ids_in(self, text: str) -> list[str]:
        return [label for label, cid in self.known.items() if cid in text]

    def _on_failed(self, request: Any) -> None:
        self.failed[f"{self.phase}:{request.resource_type}:{str(request.failure or '')[:40]}"] += 1

    def _on_response(self, response: Any) -> None:
        try:
            rtype = response.request.resource_type
            if rtype in ("xhr", "fetch", "media"):
                kind = rtype
            elif response.url.lower().split("?", 1)[0].endswith(MEDIA_EXT):
                kind = "media"
            else:
                return
            entry: dict[str, Any] = {
                "phase": self.phase, "abs": self.abs(), "kind": kind,
                "method": response.request.method, "status": response.status,
                **sanitize_url(response.url),
            }
            if kind in ("xhr", "fetch"):
                post = response.request.post_data
                if post:
                    entry["post_ids"] = self._ids_in(post)
                    try:
                        body = json.loads(post)
                        entry["post_keys"] = (sorted(str(k) for k in body)[:40]
                                              if isinstance(body, dict) else [type(body).__name__])
                    except ValueError:
                        entry["post_keys"] = ["<non-json>"]
                self.pending.append((entry, response))
            self.entries.append(entry)
        except PlaywrightError:
            self.failed[f"{self.phase}:response_unreadable"] += 1

    def drain(self, limit: int = 12) -> None:
        """在主流程里读响应体（事件回调内不发 CDP 往返）。"""
        batch, self.pending = self.pending[:limit], self.pending[limit:]
        for entry, response in batch:
            info: dict[str, Any] = {}
            try:
                ctype = (response.headers.get("content-type") or "").lower()
                if not any(part in ctype for part in ("json", "text", "xml", "javascript")):
                    info["skipped"] = ctype[:40] or "no-content-type"
                else:
                    self._scan_body(info, response.text())
            except PlaywrightError as exc:
                info["error"] = exc.__class__.__name__
            entry["body"] = info

    def _scan_body(self, info: dict[str, Any], body: str) -> None:
        info["bytes"] = len(body)
        info["sha8"] = _sha8(body)
        owners: list[dict[str, Any]] = []
        for label, cid in self.known.items():
            start = 0
            while len(owners) < 12:
                idx = body.find(cid, start)
                if idx == -1:
                    break
                owners.append({"id": label, "owner": _owner_key(body, idx)})
                start = idx + len(cid)
        info["id_owners"] = owners
        pairs: set[tuple[str, str]] = set()
        for key, value in re.findall(r'"([A-Za-z_][A-Za-z0-9_.]{0,48})"\s*:\s*"([A-Z0-9]{26})"', body):
            if not SECRET_KEY_RE.search(key):
                pairs.add((key, self.by_id.get(value, value)))
        info["id_pairs"] = sorted(pairs)[:60]
        text = body.lstrip()
        if text.startswith("<"):
            info["tags"] = sorted(set(re.findall(r"<([A-Za-z][A-Za-z0-9:]{0,40})", text)))[:40]
        else:
            try:
                top = json.loads(body)
            except ValueError:
                top = None
            if isinstance(top, dict):
                info["top_keys"] = sorted(str(k) for k in top)[:40]


def note(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def tick(page: Any) -> dict[str, Any]:
    try:
        return page.evaluate(TICK_JS)
    except PlaywrightError as exc:
        return {"error": exc.__class__.__name__}


def feat_of(sample: dict[str, Any]) -> dict[str, Any] | None:
    feat = sample.get("feat")
    return feat if isinstance(feat, dict) else None


def url_id(sample: dict[str, Any]) -> str | None:
    url = sample.get("url") or ""
    tail = url.split("?", 1)[0].rsplit("/", 1)[-1]
    return tail or None


def brief(sample: dict[str, Any]) -> str:
    feat = feat_of(sample)
    if not feat:
        return f"feat=None videos={len(sample.get('videos') or [])} err={sample.get('error')}"
    hero = sample.get("hero") or []
    return (f"t={feat.get('t')} dur={feat.get('dur')} paused={feat.get('paused')} "
            f"ready={feat.get('ready')} size={feat.get('size')} url={url_id(sample)} hero={hero}")


def wait_playing(page: Any, budget_s: float = 75.0) -> dict[str, Any]:
    end = time.monotonic() + budget_s
    state: dict[str, Any] | None = None
    while time.monotonic() < end:
        dismiss_consent(page)
        state = read_state(page)
        if state is not None:
            if signed_out(state):
                return {"signed_out": True, "url": state.get("url")}
            fp = feature_state(state)
            if (fp and (fp.get("ready") or 0) >= 2 and (fp.get("t") or 0) > 0
                    and fp.get("size") != "0x0"):
                return {"signed_out": False, "feature": fp, "url": state.get("url"),
                        "playerMessage": state.get("playerMessage")}
        page.wait_for_timeout(1500)
    return {"signed_out": bool(state and signed_out(state)), "timeout": True,
            "url": (state or {}).get("url", page.url),
            "playerMessage": (state or {}).get("playerMessage")}


def sample_loop(page: Any, net: NetworkLog, report: dict[str, Any], phase: str, seconds: float,
                *, until: Any = None, announce_s: float = 10.0) -> Any:
    """每 TICK_MS 一拍直到 ``until`` 命中（返回其结果）或预算用尽（返回 None）。"""
    end = time.monotonic() + seconds
    next_announce = time.monotonic() + announce_s
    prev_buttons: list[str] | None = None
    while time.monotonic() < end:
        sample = tick(page)
        sample["phase"] = phase
        sample["abs"] = net.abs()
        buttons = sample.pop("epButtons", [])
        if buttons != prev_buttons:
            sample["epButtons"] = buttons
            prev_buttons = buttons
        report["samples"].append(sample)
        net.drain()
        if until is not None:
            hit = until(sample)
            if hit:
                return hit
        if time.monotonic() >= next_announce:
            note(f"[{phase}] abs={sample['abs']} {brief(sample)}")
            next_announce = time.monotonic() + announce_s
        page.wait_for_timeout(TICK_MS)
    return None


def deep_census(page: Any, known: dict[str, str], phase: str, net: NetworkLog) -> dict[str, Any]:
    out: dict[str, Any] = {"phase": phase, "abs": net.abs()}
    for name, script, arg in (("window", WINDOW_CENSUS_JS, list(known.values())),
                              ("fiber", FIBER_CENSUS_JS, list(known.values()))):
        try:
            out[name] = page.evaluate(script, arg)
        except PlaywrightError as exc:
            out[name] = {"error": exc.__class__.__name__}
    try:
        dom = page.evaluate(DOM_CENSUS_JS.replace("MEDIA", json.dumps(list(MEDIA_EXT))))
    except PlaywrightError as exc:
        dom = {"error": exc.__class__.__name__}
    for track in dom.get("tracks") or []:
        src = track.pop("src", "") or ""
        track["src"] = sanitize_url(src) if src else ""
    for meta in dom.get("metas") or []:
        value = meta.pop("value", "") or ""
        meta["ids"] = [label for label, cid in known.items() if cid in value]
        meta["sha8"] = _sha8(value)
        meta["len"] = len(value)
        meta["text"] = value if len(value) <= 160 else None
    counts: Counter[str] = Counter()
    for name, initiator, started in dom.pop("resources") or []:
        info = sanitize_url(name)
        counts[f"{initiator}|{info['host']}{info['tpl']}"] += 1
    dom["resource_templates"] = counts.most_common(40)
    out["dom"] = dom
    return out


def seek_to_fraction(page: Any, fraction: float) -> dict[str, Any]:
    """原生输入把进度条拖到 ``fraction``：优先在目标点按下并小幅拖动后松手，
    落点不在目标窗时退回「中点按下、目标点松手」（probe_episode_flow 用过的形态）。"""
    scrubber = find_scrubber(page)
    bar = scrubber["bar"]
    if bar is None:
        return {"ok": False, "reason": "scrubber_not_found", "attempt": scrubber.get("attempt"),
                "candidates": (scrubber.get("candidates") or [])[:6]}
    before = feat_of(tick(page)) or {}
    low, high = fraction - 0.05, fraction + 0.025

    def press_at(x: float) -> dict[str, Any]:
        y = bar["y"] + bar["h"] / 2
        page.mouse.move(x, y)
        page.wait_for_timeout(250)
        page.mouse.down()
        for step in (1, 2, 3):
            page.mouse.move(x + step, y)
            page.wait_for_timeout(60)
        page.wait_for_timeout(350)
        page.mouse.up()
        return {"press": [round(x), round(y)], "release": [round(x + 3), round(y)]}

    def landing() -> dict[str, Any] | None:
        for _ in range(24):
            page.wait_for_timeout(500)
            feat = feat_of(tick(page))
            if (feat and isinstance(feat.get("t"), (int, float))
                    and isinstance(feat.get("dur"), (int, float)) and feat["dur"]
                    and feat["t"] > before.get("t", 0) + 300):
                return feat
        return None

    result: dict[str, Any] = {"ok": True, "fraction": fraction, "bar": bar, "before": before,
                              "window": [low, high]}
    result["attempt1"] = press_at(bar["x"] + bar["w"] * fraction)
    result["landed1"] = landing()
    landed = result["landed1"]
    if landed is None or not (low <= landed["t"] / landed["dur"] <= high):
        drag = drag_to_start(page, bar, from_fraction=0.5,
                             release_x=bar["x"] + bar["w"] * fraction)
        result["attempt2"] = {"press": drag["press"], "release": drag["release"]}
        result["landed2"] = landing()
    return result


def make_switch_detector() -> tuple[dict[str, Any], Any]:
    """换集检测：位置相对起播后的峰值大幅回退（>600s）。时长差不是前提。"""
    state: dict[str, Any] = {"peak": None}

    def check(sample: dict[str, Any]) -> dict[str, Any] | None:
        feat = feat_of(sample)
        if not feat:
            return None
        t, dur = feat.get("t"), feat.get("dur")
        if not isinstance(t, (int, float)) or not isinstance(dur, (int, float)) or not dur:
            return None
        if state["peak"] is None:
            state["peak"] = t
            return None
        state["peak"] = max(state["peak"], t)
        if t <= state["peak"] - 600:
            return {"peak": state["peak"], "t": t, "dur": dur, "abs": sample["abs"]}
        return None

    return state, check


def timeline_around(report: dict[str, Any], switch: dict[str, Any] | None, span: float = 25.0) -> list[str]:
    if not switch:
        return []
    rows: list[str] = []
    last_t: float | None = None
    for sample in report["samples"]:
        feat = feat_of(sample)
        if not feat or not sample["phase"] in ("S", "B"):
            continue
        if abs(sample["abs"] - switch["abs"]) > span:
            continue
        if last_t is not None and feat.get("t") == last_t and sample["abs"] % 2 >= 1:
            continue
        last_t = feat.get("t")
        rows.append(f"abs={sample['abs']:>7} [{sample['phase']}] t={feat.get('t')} dur={feat.get('dur')} "
                    f"paused={feat.get('paused')} ready={feat.get('ready')} size={feat.get('size')} "
                    f"url={url_id(sample)} hero={sample.get('hero')}")
    return rows


def summarize(report: dict[str, Any], net: NetworkLog) -> dict[str, Any]:
    tokens = {p: Counter() for p in PHASES}
    templates = {p: Counter() for p in PHASES}
    xhr: dict[str, list[dict[str, Any]]] = {p: [] for p in PHASES}
    for entry in net.entries:
        phase = entry["phase"]
        if phase not in PHASES:
            continue
        if entry["kind"] == "media" and 200 <= (entry.get("status") or 0) < 300:
            tokens[phase].update(entry["tokens"])
            templates[phase][f"{entry['host']}{entry['tpl']}"] += 1
        elif entry["kind"] in ("xhr", "fetch"):
            body = entry.get("body") or {}
            xhr[phase].append({
                **{k: entry.get(k) for k in ("abs", "method", "status", "host", "path", "query_keys",
                                             "post_keys", "post_ids")},
                "body": {k: body.get(k) for k in ("id_owners", "id_pairs", "top_keys", "tags", "sha8",
                                                   "bytes", "skipped", "error")},
            })
    out: dict[str, Any] = {"phases": {}}
    for phase in PHASES:
        out["phases"][phase] = {
            "samples": sum(1 for s in report["samples"] if s["phase"] == phase),
            "media_requests": sum(templates[phase].values()),
            "media_templates": templates[phase].most_common(8),
            "media_tokens": tokens[phase].most_common(14),
            "xhr": xhr[phase][:40],
        }
    sets = {p: set(tokens[p]) for p in PHASES}
    out["tokens"] = {
        "same_episode_only(A&C not B)": sorted((sets["A"] & sets["C"]) - sets["B"]),
        "next_episode_only(B not A|C|D)": sorted(sets["B"] - sets["A"] - sets["C"] - sets["D"]),
        "shared_by_A_and_B": sorted(sets["A"] & sets["B"]),
        "all_phases": sorted(set.intersection(*sets.values())),
    }
    return out


def print_summary(summary: dict[str, Any], report: dict[str, Any]) -> None:
    for phase in PHASES:
        info = summary["phases"][phase]
        print(f"\n=== phase {phase}: samples={info['samples']} media_requests={info['media_requests']}")
        for tpl, count in info["media_templates"]:
            print(f"  media x{count:<4} {tpl}")
        print(f"  media tokens: {info['media_tokens']}")
        for item in info["xhr"][:25]:
            ids = item["body"].get("id_owners") or []
            pairs = item["body"].get("id_pairs") or []
            print(f"  {item['method']} {item['status']} abs={item['abs']} {item['host']}{item['path']}"
                  + (f" post_ids={item['post_ids']}" if item.get("post_ids") else "")
                  + (f" body_ids={ids}" if ids else "") + (f" body_pairs={pairs[:8]}" if pairs else ""))
        census = report["census"].get(phase)
        if census:
            fiber = census.get("fiber") or {}
            window = census.get("window") or {}
            print(f"  fiber roots={fiber.get('roots')}")
            for pair in (fiber.get("ids") or [])[:20]:
                print(f"    fiber id   {pair}")
            for pair in (fiber.get("named") or [])[:24]:
                print(f"    fiber name {pair}")
            print(f"  fiber hits={fiber.get('hits')} window hits={window.get('hits')} "
                  f"(window scanned={window.get('scanned')} leaves={window.get('leaves')})")
    print("\n=== tokens")
    for key, values in summary["tokens"].items():
        print(f"  {key}: {values}")


def parse_known(values: list[str]) -> dict[str, str]:
    known = dict(KNOWN_IDS)
    for item in values:
        label, _, cid = item.partition("=")
        if KNOWN_ID_RE.match(cid):
            known[label or cid] = cid
    return known


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--browser", default="edge", choices=("chrome", "edge"))
    parser.add_argument("--url", default=DEFAULT_URL, help="集入口 /detail/<id>（程序自起播 ?autoplay=1）")
    parser.add_argument("--seek-fraction", type=float, default=0.92)
    parser.add_argument("--switch-budget", type=float, default=390.0, help="等站点自然连播的秒数")
    parser.add_argument("--skip-controls", action="store_true", help="跳过 C/D 两个同集对照阶段")
    parser.add_argument("--known", action="append", default=[], help="额外已知目录 ID：E57=<id>")
    parser.add_argument("--out", default=str(SHOTS_DIR / "aws-playing-identity.json"))
    args = parser.parse_args()

    known = parse_known(args.known)
    entry = canonical_entry_url(args.url)
    report: dict[str, Any] = {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "args": {**vars(args), "url": entry},
        "known_ids": known, "samples": [], "census": {}, "notes": [], "seek": None, "switch": None,
    }
    net = NetworkLog(known)
    with sync_playwright() as p:
        ctx = launch(p, browser=args.browser, app_url=entry)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            net.attach(page)
            report["viewing_profile"] = viewing_profile(ctx)
            note(f"launched browser={args.browser} entry={entry} profile={report['viewing_profile']}")
            ready = wait_playing(page)
            report["phaseA_ready"] = ready
            if ready.get("signed_out") or "feature" not in ready:
                report["notes"].append(f"playback not started: {ready}")
                note(f"playback not started: {ready}")
                return 2
            note(f"playing: {ready['feature']} url={ready.get('url')}")

            # A：基线
            net.phase = "A"
            sample_loop(page, net, report, "A", 40)
            report["census"]["A"] = deep_census(page, known, "A", net)

            # S：原生拖到尾段前，等站点自然连播
            net.phase = "S"
            report["seek"] = seek_to_fraction(page, args.seek_fraction)
            note(f"seek: {json.dumps({k: v for k, v in report['seek'].items() if k != 'bar'}, ensure_ascii=False)}")
            detector_state, detect = make_switch_detector()
            switch = sample_loop(page, net, report, "S", args.switch_budget, until=detect)
            report["switch"] = switch
            if switch:
                note(f"SWITCH detected at abs={switch['abs']}: {switch}")
                net.phase = "B"
                sample_loop(page, net, report, "B", 60)
                report["census"]["B"] = deep_census(page, known, "B", net)
            else:
                note("no natural switch within budget; phase B skipped")

            if not args.skip_controls:
                # C：同一集入口重新起播（身份应与 A 相同）
                net.phase = "C"
                page.goto(entry, wait_until="domcontentloaded", timeout=60_000)
                ready = wait_playing(page)
                report["phaseC_ready"] = ready
                if "feature" in ready:
                    sample_loop(page, net, report, "C", 40)
                    report["census"]["C"] = deep_census(page, known, "C", net)
                else:
                    report["notes"].append(f"phase C playback not started: {ready}")

                # D：同集回拖 + 元素接口暂停/恢复（身份应不变）
                net.phase = "D"
                scrubber = find_scrubber(page)
                if scrubber["bar"] is not None:
                    report["drag_to_start"] = drag_to_start(page, scrubber["bar"])
                else:
                    report["notes"].append(f"drag_to_start: no scrubber ({scrubber.get('attempt')})")
                sample_loop(page, net, report, "D", 12)
                feat = feat_of(tick(page)) or report["samples"][-1].get("feat")
                if feat:
                    report["pause"] = set_media_playing(page, feat, False)
                    page.wait_for_timeout(3000)
                    report["resume"] = set_media_playing(page, feat, True)
                sample_loop(page, net, report, "D", 12)
                report["census"]["D"] = deep_census(page, known, "D", net)
        finally:
            report["network"] = net.entries
            report["request_failures"] = dict(net.failed)
            try:
                ctx.close()
            except PlaywrightError:
                pass

    summary = summarize(report, net)
    report["summary"] = summary
    rows = timeline_around(report, report.get("switch"))
    report["switch_timeline"] = rows
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    if rows:
        print("\n=== timeline around switch")
        for row in rows:
            print(row)
    print_summary(summary, report)
    note(f"evidence: {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
