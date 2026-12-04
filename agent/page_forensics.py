"""片尾取证：只读采集「站点为什么没有连播下一集」需要的现场事实。

背景（2026-12，`C:/Users/admin/Downloads/aws` 五次 `playback_interrupted`）：Prime
播完一集后偶尔不把详情页 hero 主按钮（`[data-testid="dp-atf-play-button"]`）翻到下一集，
于是「播完」既没被站点证实、也没被我们最后 1 秒的采样逮到，正常片尾被判成停滞。
当时的日志只够证明「hero 没翻」，不够证明「为什么没翻」——缺页面可见性/焦点、
hero 文案的时间序列，以及塌缩前后发起过哪些请求。

本模块只负责采集这些事实，不参与任何判定：取不到就记 ``ok=false`` 与原因，
绝不抛给调用方（探针失败不得打断监控拍）。
"""

from __future__ import annotations

from collections import deque
from typing import Any
from urllib.parse import urlsplit

# 只读：页面级事实 + hero 主按钮 + 每个 <video> 的播放/缓冲/可寻址读数。
# ``buffered_end`` / ``seekable_end`` 用来区分「真的播到了 EOF」与「流被提前收掉」。
FORENSICS_JS = r"""() => {
  const trim = (v) => String(v || '').replace(/\s+/g, ' ').trim();
  const edge = (el, name) => {
    try {
      const ranges = el[name];
      if (!ranges || !ranges.length) return null;
      return Math.round(ranges.end(ranges.length - 1) * 100) / 100;
    } catch (e) { return null; }
  };
  const describe = (el) => ({
    size: `${el.clientWidth}x${el.clientHeight}`,
    t: Math.round((el.currentTime || 0) * 100) / 100,
    dur: el.duration && isFinite(el.duration) ? Math.round(el.duration * 100) / 100 : null,
    paused: el.paused, ended: el.ended, ready: el.readyState, network: el.networkState,
    muted: el.muted,
    buffered_end: edge(el, 'buffered'), seekable_end: edge(el, 'seekable'),
    error: el.error ? `${el.error.code}:${el.error.message}` : null,
  });
  const heroEl = document.querySelector('[data-testid="dp-atf-play-button"]');
  const nextup = [];
  const seen = new Set();
  for (const el of document.querySelectorAll('button,[role=button],a')) {
    const text = trim(el.getAttribute('aria-label') || el.innerText || '');
    if (!text || text.length > 120) continue;
    if (!/siguiente|continuaci|next episode|pr\u00f3ximo|proximo/i.test(text)) continue;
    if (seen.has(text)) continue;
    seen.add(text);
    nextup.push(text);
    if (nextup.length >= 5) break;
  }
  const focus = document.activeElement;
  return {
    url: location.href,
    visibility: document.visibilityState,
    hidden: document.hidden,
    has_focus: document.hasFocus(),
    focus_element: focus ? `${focus.tagName}#${focus.id}`.slice(0, 80) : null,
    hero: {
      found: !!heroEl,
      label: heroEl
        ? trim(heroEl.getAttribute('aria-label') || heroEl.innerText).slice(0, 120)
        : null,
    },
    videos: [...document.querySelectorAll('video')].slice(0, 4).map(describe),
    nextup,
  };
}"""

_MAX_SEGMENTS = 4
_MAX_SEGMENT_CHARS = 24
_MAX_REQUESTS = 120
_REQUEST_WINDOW_SECONDS = 90.0
_PAYLOAD_REQUEST_LIMIT = 40
_PAYLOAD_REQUEST_WINDOW_SECONDS = 45.0


def path_hint(url: str) -> str | None:
    """把 URL 压成可读路径：去 query/fragment，超长段一律替换成 ``*``。

    媒体分片的路径里带不透明令牌，整段原样落盘等于把签名字串写进日志，所以
    超过 ``_MAX_SEGMENT_CHARS`` 的段只留掩码；主机名单独带出，足以判断
    「站点有没有请求下一集的分片/清单」。
    """
    try:
        parts = urlsplit(url)
    except (ValueError, AttributeError):
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    segments = [item for item in parts.path.split("/") if item][:_MAX_SEGMENTS]
    if not segments:
        return "/"
    return "/" + "/".join("*" if len(item) > _MAX_SEGMENT_CHARS else item for item in segments)


def request_hint(*, method: str | None, url: str,
                 resource_type: str | None) -> dict[str, Any] | None:
    """一条请求的可落盘摘要；非 http(s) 或解析不出主机时返回 None（不记）。"""
    hint = path_hint(url)
    if hint is None:
        return None
    try:
        host = urlsplit(url).hostname or ""
    except (ValueError, AttributeError):
        return None
    return {
        "method": (method or "").upper()[:8],
        "host": host[:80],
        "path": hint,
        "type": (resource_type or "")[:20],
    }


def read_forensics(page: Any) -> dict[str, Any]:
    """读一次页面取证；任何失败都折叠成 ``{"ok": false, "error": <类名>}``。

    调用点在监控拍内（片尾候选与收口），所以这里**不能**让异常冒出去：
    一次失败的取证不得打断判定，也不得把日志写成两种形状。
    """
    try:
        state = page.evaluate(FORENSICS_JS)
    except Exception as exc:  # noqa: BLE001 - 只读取证：失败只记原因
        return {"ok": False, "error": exc.__class__.__name__}
    if not isinstance(state, dict):
        return {"ok": False, "error": "unexpected_probe_result"}
    state["ok"] = True
    return state


class RecentRequests:
    """按监控时钟（``time.monotonic()`` 秒）保留最近的请求摘要。

    ``page.on('request')`` 每拍可能来几十条，所以只留摘要与固定上限；
    取用方（片尾取证）再按时间窗与条数裁一次，避免调试日志被请求列表撑大。
    """

    def __init__(self, maxlen: int = _MAX_REQUESTS,
                 window_seconds: float = _REQUEST_WINDOW_SECONDS) -> None:
        self._items: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._window = window_seconds

    def record(self, *, at: float, method: str | None, url: str,
               resource_type: str | None) -> None:
        """追加一条请求摘要（非 http(s) 直接跳过）。"""
        hint = request_hint(method=method, url=url, resource_type=resource_type)
        if hint is None:
            return
        hint["at"] = round(float(at), 3)
        self._items.append(hint)

    def snapshot(self, now: float, *, seconds: float = _PAYLOAD_REQUEST_WINDOW_SECONDS,
                 limit: int = _PAYLOAD_REQUEST_LIMIT) -> list[dict[str, Any]]:
        """取 ``now - seconds`` 之内的最后 ``limit`` 条（时间升序）。"""
        cutoff = float(now) - seconds
        recent = [item for item in self._items if item["at"] >= cutoff]
        return recent[-limit:]

    def __len__(self) -> int:
        return len(self._items)


__all__ = ["FORENSICS_JS", "RecentRequests", "path_hint", "read_forensics", "request_hint"]
