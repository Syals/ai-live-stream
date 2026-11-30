"""AWS episode-boundary evidence from the confirmed feature's CDN stream.

This fingerprint is private to one monitor run, not a catalog ID. The caller
supplies monotonic times and playback observations; no browser IO happens here.
"""

from __future__ import annotations

import math
import re
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
from typing import NamedTuple
from urllib.parse import urlsplit

from vod_info import duration_usable

_SUFFIX = ".ta.vod-dash.main.amazon.pv-cdn.net"
_TOKEN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_SEGMENT = re.compile(r"/dm/.+\.(?:mp4|m4a|m4s)\Z")
_CONFIRM_SECONDS = 10.0
_MAX_RESPONSES = 512


def _media(url: str) -> tuple[bytes, bytes, bytes] | None:
    try:
        parts = urlsplit(url)
        host = parts.hostname
        if (parts.scheme != "https" or not host or parts.netloc != host
                or not host.endswith(_SUFFIX) or not _SEGMENT.fullmatch(parts.path)):
            return None
        token = host[:-len(_SUFFIX)]
        if not _TOKEN.fullmatch(token):
            return None
        # The asset directory is stable across the observed same-episode paths
        # and provides a check independent of which CDN host served them.
        directory = parts.path.rpartition("/")[0]
        return (sha256(token.encode("ascii")).digest(), sha256(directory.encode()).digest(),
                sha256(parts.path.encode()).digest())
    except (ValueError, UnicodeError):
        return None


class _Response(NamedTuple):
    requested_at: float
    arrived_at: float
    host: bytes
    asset: bytes
    segment: bytes


class _Position(NamedTuple):
    seconds: float
    duration: float


@dataclass
class _Boundary:
    tail: _Position
    opened_at: float
    head: _Position | None = None


class AwsMediaIdentity:
    """Seal one startup baseline and confirm at most one episode boundary."""

    def __init__(self, started_at: float) -> None:
        self._started_at = started_at
        self._events: deque[_Response] = deque(maxlen=_MAX_RESPONSES)
        self._sealed = False
        self._baseline: tuple[bytes, bytes] | None = None
        self._playing: _Position | None = None
        self._pending: _Boundary | None = None
        self._confirmed = False

    @property
    def pending_until(self) -> float | None:
        return None if self._pending is None else self._pending.opened_at + _CONFIRM_SECONDS

    def record_response(self, url: str, status: int, *, requested_at: float, now: float) -> None:
        if self._confirmed or (self._sealed and self._baseline is None):
            return
        if (status not in (200, 206) or not self._started_at <= requested_at <= now
                or now - requested_at > _CONFIRM_SECONDS):
            return
        media = _media(url)
        if media is not None:
            self._events.append(_Response(requested_at, now, *media))

    def seal_start(self) -> None:
        """Trust a single stream with distinct paths from the verified startup."""
        if self._sealed:
            return
        self._sealed = True
        streams = {(event.host, event.asset) for event in self._events}
        if len(streams) == 1 and len({event.segment for event in self._events}) >= 2:
            self._baseline = next(iter(streams))
        self._events.clear()

    def discard_boundary(self, now: float) -> None:
        """Keep the startup identity on a commanded seek, but discard its tail and traffic."""
        self._started_at = now
        self._events.clear()
        self._playing = None
        self._pending = None

    def observe(self, *, now: float, position: float | None, duration: float | None,
                healthy: bool, tail_ratio: float, head_window: float) -> dict | None:
        if self._baseline is None or self._confirmed:
            return None
        length = duration_usable(duration)
        sample = None if (position is None or not math.isfinite(position) or position < 0
                          or length is None or length <= 300) else _Position(position, length)
        previous = self._playing
        if healthy and sample is not None:
            self._playing = sample

        pending = self._pending
        if pending is None:
            if (previous is not None and previous.seconds >= previous.duration * tail_ratio
                    and self._at_head(sample, previous, head_window)):
                self._pending = _Boundary(previous, now, sample if healthy else None)
            return None

        if now >= pending.opened_at + _CONFIRM_SECONDS:
            self._pending = None
            self._playing = sample if healthy else None
            return None
        if not healthy or sample is None:
            return None
        if not self._at_head(sample, pending.tail, head_window):
            self._pending = None
            return None

        previous_head = pending.head
        pending.head = sample
        if previous_head is None or sample.seconds <= previous_head.seconds + 0.1:
            return None
        evidence = self._new_stream(pending, now, self._baseline)
        if evidence is None:
            return None
        self._confirmed = True
        self._pending = None
        return {"media_path_count": evidence, "tail_position": pending.tail.seconds,
                "tail_duration": pending.tail.duration, "landing_position": sample.seconds,
                "landing_duration": sample.duration, "elapsed_seconds": round(now - pending.opened_at, 3)}

    @staticmethod
    def _at_head(sample: _Position | None, tail: _Position, head_window: float) -> bool:
        return bool(sample is not None and sample.seconds <= head_window
                    and tail.seconds > head_window
                    and max(sample.duration, tail.duration) <= 2 * min(sample.duration, tail.duration))

    def _new_stream(self, pending: _Boundary, now: float,
                    baseline: tuple[bytes, bytes]) -> int | None:
        old_host, old_asset = baseline
        groups: dict[tuple[bytes, bytes], set[bytes]] = {}
        old_segments: set[bytes] = set()
        for event in self._events:
            # Count distinct requests begun after observing the reset, not late
            # responses or retries from the preload just before it.
            if not pending.opened_at <= event.requested_at <= event.arrived_at <= now:
                continue
            if event.asset == old_asset:
                old_segments.add(event.segment)  # includes the same asset routed to another host
            elif event.host != old_host:
                groups.setdefault((event.host, event.asset), set()).add(event.segment)
        if len(old_segments) >= 2 or len(groups) != 1:
            return None
        count = len(next(iter(groups.values())))
        return count if count >= 2 else None
