"""AWS CDN evidence regressions; no browser, profile or network required."""

from __future__ import annotations

import io
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent"))

from aws_media_identity import AwsMediaIdentity
from playback_worker import PlaybackWorker, WorkerState
from pv_episodes import compute_next, entry_detail_id, identify_episode

OLD = "https://www.primevideo.com/detail/0Q9970MUCMCEL1ON8QA67SXKJI"
NEXT = "https://www.primevideo.com/detail/0U4MBXTXNPRHO39B8GP4QDDXDZ"
OLD_DURATION = 2700.93
NEW_DURATION = 2707.71
DISNEY_PLAYLIST = (
    "https://vod-akc-eu-west-2.media.dssott.com/ps01/disney/13360e4c/r/"
    "composite_400k_CENC_CTR_FHD_SDR_89d79bdc.m3u8"
)


def url(host, path, asset=None):
    return f"https://{host}.ta.vod-dash.main.amazon.pv-cdn.net/dm/{asset or host}/{path}"


def response(tracker, host, path, at, *, requested=None, status=200, asset=None):
    tracker.record_response(url(host, path, asset), status, now=at,
                            requested_at=at if requested is None else requested)


def observe(tracker, now, position, duration=NEW_DURATION, *, healthy=True):
    return tracker.observe(now=now, position=position, duration=duration, healthy=healthy,
                           tail_ratio=0.9, head_window=60)


def baseline():
    tracker = AwsMediaIdentity(0)
    response(tracker, "alpha", "a.mp4", 1)
    response(tracker, "alpha", "b.mp4", 2)
    tracker.seal_start()
    return tracker


def boundary(tracker, duration=NEW_DURATION):
    observe(tracker, 10, 2600.78, OLD_DURATION)
    observe(tracker, 11, 0, duration, healthy=False)
    observe(tracker, 12, 0.2, duration)


class IdentityTests(unittest.TestCase):
    def test_incident_and_equal_duration(self):
        for duration in (NEW_DURATION, OLD_DURATION):
            with self.subTest(duration=duration):
                tracker = baseline()
                boundary(tracker, duration)
                self.assertIsNotNone(tracker.pending_until)
                response(tracker, "beta", "one.mp4", 12.2)
                response(tracker, "beta", "two.mp4", 12.3, status=206)
                result = observe(tracker, 13, 1.2, duration)
                self.assertEqual(result["tail_position"], 2600.78)
                self.assertEqual(result["media_path_count"], 2)
                self.assertIsNone(observe(tracker, 14, 2, duration))

    def test_new_cdn_without_position_reset_does_not_create_candidate(self):
        tracker = baseline()
        observe(tracker, 10, 2600.78, OLD_DURATION)
        response(tracker, "beta", "one.mp4", 11)
        response(tracker, "beta", "two.mp4", 11.1)
        self.assertIsNone(observe(tracker, 12, 2602, OLD_DURATION))
        self.assertIsNone(tracker.pending_until)

    def test_rerouting_same_asset_during_rewind_does_not_change_content(self):
        tracker = baseline()
        boundary(tracker, OLD_DURATION)
        response(tracker, "beta", "one.mp4", 12.1, asset="alpha")
        response(tracker, "beta", "two.mp4", 12.2, asset="alpha")
        self.assertIsNone(observe(tracker, 13, 1, OLD_DURATION))

    def test_prefetch_before_reset_cannot_supply_distinct_paths_after_reset(self):
        tracker = baseline()
        boundary(tracker)
        response(tracker, "beta", "one.mp4", 12.1, requested=10.5)
        response(tracker, "beta", "two.mp4", 12.2, requested=10.6)
        response(tracker, "beta", "one.mp4", 12.3)
        self.assertIsNone(observe(tracker, 13, 1))

    def test_insufficient_duplicate_or_ambiguous_evidence(self):
        for candidates in (("alpha", "alpha"), ("beta", "beta"), ("beta", "gamma")):
            with self.subTest(candidates=candidates):
                tracker = baseline()
                boundary(tracker)
                response(tracker, candidates[0], "same.mp4?x=1", 12.1)
                response(tracker, candidates[1], "same.mp4?x=2", 12.2)
                self.assertIsNone(observe(tracker, 13, 1))

    def test_invalid_media_cannot_confirm(self):
        for bad, status in ((url("beta", "a.mp4").replace("https:", "http:"), 200),
                            (url("beta", "a.mpd"), 200), (url("beta", "a.mp4"), 403),
                            (url("beta", "a.mp4").replace(".net/", ".net.invalid/"), 200)):
            with self.subTest(bad=bad, status=status):
                tracker = baseline()
                boundary(tracker)
                tracker.record_response(bad, status, requested_at=12.1, now=12.1)
                response(tracker, "beta", "valid.mp4", 12.2)
                self.assertIsNone(observe(tracker, 13, 1))

    def test_ambiguous_startup_cannot_be_reseeded_after_playback_starts(self):
        tracker = AwsMediaIdentity(0)
        response(tracker, "alpha", "a.mp4", 1)
        response(tracker, "beta", "b.mp4", 2)
        tracker.seal_start()
        boundary(tracker)
        response(tracker, "gamma", "a.mp4", 12.1)
        response(tracker, "gamma", "b.mp4", 12.2)
        self.assertIsNone(observe(tracker, 13, 1))
        self.assertIsNone(tracker.pending_until)

    def test_does_not_reopen_an_expired_boundary(self):
        tracker = baseline()
        boundary(tracker)
        response(tracker, "beta", "a.mp4", 12.1)
        response(tracker, "beta", "b.mp4", 12.2)
        self.assertIsNone(observe(tracker, 21, 0, healthy=False))
        self.assertIsNone(observe(tracker, 22, 1))
        self.assertIsNone(tracker.pending_until)

    def test_discard_boundary_rejects_in_flight_seek_responses_but_keeps_baseline(self):
        tracker = baseline()
        boundary(tracker)
        tracker.discard_boundary(now=12.5)
        self.assertIsNone(tracker.pending_until)
        response(tracker, "gamma", "stale.mp4", 14, requested=12.4)
        observe(tracker, 20, 2600.78, OLD_DURATION)
        observe(tracker, 21, 0, healthy=False)
        observe(tracker, 22, 0.2)
        response(tracker, "beta", "a.mp4", 22.1)
        response(tracker, "beta", "b.mp4", 22.2)
        self.assertIsNotNone(observe(tracker, 23, 1))


class MonitorTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        runtime = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {"LOCALAPPDATA": runtime}))
        worker = PlaybackWorker(None, io.StringIO())
        self.worker = worker
        self.page = Mock(url=OLD)
        self.page.is_closed.return_value = False
        worker.page = self.page
        worker.context = Mock()
        worker.monitoring = True
        worker.state = WorkerState.MONITORING
        worker.target_url = worker.detail_url = worker.started_episode_entry_url = OLD
        worker._attach_network_observers(self.page)
        worker._aws_media_identity = baseline()
        self.read_state = Mock()
        self.advance = Mock(side_effect=self._prepare_next)
        worker.provider = replace(worker.provider, read_state=self.read_state,
                                  episodes=replace(worker.provider.episodes, advance=self.advance))
        self.event = stack.enter_context(patch.object(worker, "event"))
        stack.enter_context(patch.object(worker, "_monitor_record"))

    @staticmethod
    def _prepare_next(page, _controls, *, current_entry_url, **_kwargs):
        # Stub browser actions only; run the same inventory inference on the old anchor.
        entries = {(1, 55): OLD, (1, 56): NEXT}
        current = identify_episode({"entries": entries}, current_entry_url, hero_fallback=False)
        season, episode, entry = compute_next(current, entries, {})["entry"]
        page.url = entry
        return {"anchor": {"season": season, "episode": episode, "detail_id": entry_detail_id(entry),
                           "entry_url": entry}, "position_seconds": 0, "duration_seconds": NEW_DURATION}

    def _tick(self, now, position, duration=NEW_DURATION, *, ready=4, paused=False):
        self.read_state.return_value = {"url": self.page.url, "featurePlayer": {
            "size": "1920x1080", "t": position, "dur": duration, "ready": ready,
            "paused": paused, "ended": False}}
        with patch("playback_worker.time.monotonic", return_value=now):
            self.worker.monitor_tick()

    def _receive(self, path, *, at, started, page=None, status=206):
        reply = SimpleNamespace(status=status, url=url("beta", path), request=SimpleNamespace(
            method="GET", resource_type="xhr", timing={"startTime": (1_000 + started) * 1_000}))
        with (patch("playback_worker.time.monotonic", return_value=at),
              patch("playback_worker.time.time", return_value=1_000 + at)):
            self.worker._observe_response(reply, page=self.page if page is None else page)

    def _open_boundary(self):
        self._tick(205.73, 2600.78, OLD_DURATION)
        self._tick(211.0, 0, ready=0, paused=True)
        self.assertEqual(self.worker.next_sample_at, 212.0)
        self._tick(213.62, 0.01)

    def test_e55_ends_once_and_existing_cut_prepares_e56(self):
        self._open_boundary()
        self._receive("a.mp4", at=213.7, started=211.05)
        self._receive("b.mp4", at=214, started=211.2)
        self._tick(214.69, 1.03)
        self._tick(216.78, 3.13)
        names = [c.args[0] for c in self.event.call_args_list]
        self.assertEqual([n for n in names if n in ("playback_ended", "next_episode_ready")],
                         ["playback_ended", "next_episode_ready"])
        ready = next(c.kwargs for c in self.event.call_args_list if c.args[0] == "next_episode_ready")
        self.assertEqual(ready["episode"], {"season": 1, "episode": 56,
                                           "detail_id": entry_detail_id(NEXT)})
        self.advance.assert_called_once()
        self.assertEqual(self.advance.call_args.kwargs["current_entry_url"], OLD)

    def test_ignores_success_responses_from_another_page_or_before_reset(self):
        self._open_boundary()
        self._receive("a.mp4", at=213.7, started=211.05, page=Mock())
        self._receive("b.mp4", at=214, started=210.9)
        self._tick(214.69, 1.03)
        self.advance.assert_not_called()
        self.assertTrue(self.worker.monitoring)

    def test_network_interruption_still_takes_priority(self):
        self._open_boundary()
        self._receive("a.mp4", at=213.7, started=211.05)
        self._receive("b.mp4", at=214, started=211.2)
        self._receive("failure.m4s", at=214.1, started=214.0, status=500)
        with patch.object(self.worker, "_escalate") as escalate:
            self._tick(214.69, 1.03)
        self.assertEqual(escalate.call_args.args[0], "network_http_error")
        self.advance.assert_not_called()

    def _fail_request(self, target: str, failure: str, resource_type: str = "xhr") -> None:
        self.worker._observe_request_failed(SimpleNamespace(
            url=target, resource_type=resource_type, failure=failure))

    def test_aborted_playlist_is_recorded_but_playback_continues(self):
        # Disney+ 换档会取消备用 m3u8（net::ERR_ABORTED）。播放器仍在推进时不得停录。
        self.worker._aws_media_identity = None
        self._fail_request(DISNEY_PLAYLIST, "net::ERR_ABORTED")
        recorded = self.worker.network_failures[-1]
        self.assertTrue(recorded["media_related"])
        self.assertEqual(recorded["failure"], "net::ERR_ABORTED")
        with patch.object(self.worker, "_escalate") as escalate:
            self._tick(30, 1046.86, OLD_DURATION)
        escalate.assert_not_called()
        self.assertTrue(self.worker.monitoring)
        self.assertFalse(self.worker._has_media_network_failure())

    def test_cancelled_spelling_does_not_block(self):
        self._fail_request(DISNEY_PLAYLIST, "net::ERR_CANCELED")
        self._fail_request(DISNEY_PLAYLIST, "net::ERR_CANCELLED")
        self.assertTrue(all(item["media_related"] for item in self.worker.network_failures))
        self.assertFalse(self.worker._has_media_network_failure())

    def test_connection_reset_on_playlist_still_interrupts(self):
        self._fail_request(DISNEY_PLAYLIST, "net::ERR_CONNECTION_RESET")
        with patch.object(self.worker, "_escalate") as escalate:
            self._tick(30, 1046.86, OLD_DURATION)
        self.assertEqual(escalate.call_args.args[0], "network_http_error")

    def test_connection_aborted_still_interrupts(self):
        # net::ERR_CONNECTION_ABORTED 含 aborted，但不是客户端取消，必须仍打断。
        self._fail_request(DISNEY_PLAYLIST, "net::ERR_CONNECTION_ABORTED")
        with patch.object(self.worker, "_escalate") as escalate:
            self._tick(30, 1046.86, OLD_DURATION)
        self.assertEqual(escalate.call_args.args[0], "network_http_error")

    def test_later_aborts_cannot_hide_a_blocking_failure(self):
        self._fail_request(DISNEY_PLAYLIST, "net::ERR_CONNECTION_RESET")
        for _ in range(20):
            self._fail_request(DISNEY_PLAYLIST, "net::ERR_ABORTED")
        self.assertFalse(any(
            item.get("failure") == "net::ERR_CONNECTION_RESET"
            for item in self.worker.network_failures))
        with patch.object(self.worker, "_escalate") as escalate:
            self._tick(30, 1046.86, OLD_DURATION)
        self.assertEqual(escalate.call_args.args[0], "network_http_error")

    def test_clearing_network_failures_drops_the_blocking_flag(self):
        self._fail_request(DISNEY_PLAYLIST, "net::ERR_CONNECTION_RESET")
        self.assertTrue(self.worker._has_media_network_failure())
        self.worker._clear_network_failures()
        self.assertFalse(self.worker._has_media_network_failure())
        self.assertEqual(self.worker.network_failures, [])

    def test_aborted_mp4_segment_is_not_media_related(self):
        self._fail_request(url("beta", "pts_49719670.mp4"), "net::ERR_ABORTED")
        self.assertFalse(self.worker.network_failures[-1]["media_related"])
        self.assertFalse(self.worker._has_media_network_failure())


if __name__ == "__main__":
    unittest.main()
