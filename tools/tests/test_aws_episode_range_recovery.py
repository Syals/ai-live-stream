"""AWS 片尾切段确认与下一集入口读取之间的回退回归。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "agent"))

import pv_episodes
from playback_errors import CommandError, OperationCancelled
from playwright.sync_api import TimeoutError as PlaywrightTimeout

SEASON_URL = "https://www.primevideo.com/detail/E98"
NEXT_URL = "https://www.primevideo.com/detail/E99?autoplay=1"
DEFAULT = ("1-24", (1, 24), 1000)
WITHOUT_TARGET = ("97-120", (97, 98, 111), 1000)
WITH_TARGET = ("97-120", (97, 98, 99, 111), 1000)
OTHER_URL = "https://www.primevideo.com/detail/unrelated"
Reading = tuple[str, tuple[int, ...], int]


class RangeLocator:
    def __init__(self, page: RangePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> RangeLocator:
        return self

    def is_visible(self) -> bool:
        if self.page.change_route_at_reselection and self.page.first_poll:
            self.page.url = OTHER_URL
        return self.page.opened

    def click(self, *, timeout: int) -> None:
        if self.selector.startswith("label"):
            self.page.trigger_clicks += 1
            self.page.opened = True
        else:
            assert self.selector == 'a[aria-label="Episodios 97-120"]'
            assert self.page.opened
            self.page.option_timeouts.append(timeout)
            if self.page.fail_retry_by_timeout and len(self.page.option_timeouts) == 2:
                self.page.elapsed += timeout / 1000
                raise PlaywrightTimeout("expected reselection timeout")
            self.page.readings = iter(next(self.page.switches))
            self.page.opened = False


class RangePage:
    def __init__(self, *switches: list[Reading]) -> None:
        self.switches = iter(switches)
        self.readings = iter(())
        self.current = DEFAULT
        self.url = SEASON_URL
        self.navigated: list[str] = []
        self.option_timeouts: list[int] = []
        self.trigger_clicks = 0
        self.opened = False
        self.elapsed = 0.0
        self.first_poll = False
        self.change_route_on_poll = False
        self.change_route_on_read = False
        self.foreign_document_at_poll = False
        self.change_route_at_reselection = False
        self.fail_retry_by_timeout = False

    def locator(self, selector: str) -> RangeLocator:
        return RangeLocator(self, selector)

    def evaluate(self, _script: str) -> dict[str, Any]:
        if self.change_route_on_read:
            self.url = OTHER_URL
        self.current = next(self.readings, self.current)
        span, episodes, document_origin = self.current
        return {
            "heroLabel": "Reanudar T1 E98",
            "rangeInputId": "av-droplist-pagination-droplist",
            "rangeInputLabel": f"Episodios {span}",
            "ranges": ["Episodios 1-24", "Episodios 97-120"],
            "documentTimeOrigin": document_origin,
            "documentRoute": OTHER_URL if self.first_poll and self.foreign_document_at_poll
            else self.url,
            "entries": [
                {"label": f"Reproducir T1 E{episode}",
                 "href": f"https://www.primevideo.com/detail/E{episode}?ref=episode_card"}
                for episode in episodes
            ],
        }

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.elapsed += milliseconds / 1000
        if milliseconds == 1000:
            self.first_poll = True
            if self.change_route_on_poll:
                self.url = OTHER_URL

    def title(self) -> str:
        return "Prime Video: Love Is In The Air"

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.navigated.append(url)
        self.url = url


class Controls:
    def __init__(self, *, cancel_on_poll: RangePage | None = None) -> None:
        self.cancel_on_poll = cancel_on_poll

    def cancelled(self) -> bool:
        return self.cancel_on_poll is not None and self.cancel_on_poll.first_poll

    def playing(self, _page: RangePage) -> None:
        return None

    def close_player(self, _page: RangePage) -> None:
        pass

    def wait_advance(self, _page: RangePage) -> None:
        pass

    def pause(self, _page: RangePage) -> float:
        return 0.0


def advance(page: RangePage, controls: Controls | None = None) -> dict[str, Any]:
    with patch.object(pv_episodes.time, "monotonic", side_effect=lambda: page.elapsed):
        return pv_episodes.advance_episode(
            page, controls or Controls(), pause=True, season_url=SEASON_URL,
            started_label="Reanudar T1 E98")


def test_freezes_entry_from_the_same_snapshot_that_confirmed_switch() -> None:
    page = RangePage([WITH_TARGET, DEFAULT])

    result = advance(page)

    assert result["anchor"]["episode"] == 99
    assert page.navigated == [NEXT_URL]
    assert page.option_timeouts == [pv_episodes.RANGE_CLICK_TIMEOUT_MS]
    note = result["range_note"]
    assert note["polls"] == 0
    assert note["applied_snapshot"]["target_present"] is True
    assert note["applied_snapshot"]["document_time_origin"] == 1000
    assert "first_reread" not in note
    assert "episode_card" not in json.dumps(note)


def test_freezes_verified_target_when_widget_has_already_reverted() -> None:
    page = RangePage([("1-24", (1, 24, 99), 1000), DEFAULT])

    result = advance(page)

    assert page.navigated == [NEXT_URL]
    note = result["range_note"]
    assert note["polls"] == 0
    assert note["applied_snapshot"]["selected"] == [1, 24]
    assert note["applied_snapshot"]["target_present"] is True


def test_reselects_once_when_controls_and_cards_return_to_default() -> None:
    # Same route; different document identity is auditable, not silently mistaken for
    # a DOM-only re-render. The reselect still targets the original range and episode.
    page = RangePage([WITHOUT_TARGET, ("1-24", (1, 24), 2000)], [WITH_TARGET])

    result = advance(page)

    assert page.navigated == [NEXT_URL]
    assert len(page.option_timeouts) == 2
    note = result["range_note"]
    assert note["polls"] == 1
    assert note["applied_snapshot"]["target_present"] is False
    assert note["first_reread"]["selected"] == [1, 24]
    assert note["first_reread"]["document_time_origin"] == 2000
    assert note["reselect"]["applied_snapshot"]["target_present"] is True


def test_repeated_revert_preserves_incomplete_error_and_does_not_guess() -> None:
    page = RangePage([WITHOUT_TARGET, DEFAULT], [WITHOUT_TARGET, DEFAULT])

    with pytest.raises(CommandError) as caught:
        advance(page)

    assert caught.value.code == "inventory_incomplete"
    assert len(page.option_timeouts) == 2
    assert not page.navigated
    assert caught.value.details["range_note"]["polls"] == 2


def test_keeps_polling_when_only_the_target_entry_is_slow() -> None:
    page = RangePage([WITHOUT_TARGET, WITHOUT_TARGET, WITH_TARGET])

    result = advance(page)

    assert page.navigated == [NEXT_URL]
    assert len(page.option_timeouts) == 1
    note = result["range_note"]
    assert note["polls"] == 2
    assert note["first_reread"]["target_present"] is False
    assert "reselect" not in note


def test_cancellation_while_waiting_prevents_reselection_and_navigation() -> None:
    page = RangePage([WITHOUT_TARGET, DEFAULT])

    with pytest.raises(OperationCancelled):
        advance(page, Controls(cancel_on_poll=page))

    assert len(page.option_timeouts) == 1
    assert not page.navigated


def test_reselection_uses_remaining_time_without_restarting_budget() -> None:
    page = RangePage([WITHOUT_TARGET, DEFAULT])
    page.fail_retry_by_timeout = True

    with patch.object(pv_episodes, "RANGE_TARGET_POLLS", 2), pytest.raises(CommandError) as caught:
        advance(page)

    assert caught.value.code == "inventory_incomplete"
    assert len(page.option_timeouts) == 2
    assert 0 < page.option_timeouts[1] <= 650  # 2s budget minus first poll and trigger settle.
    assert page.elapsed <= 2.35 + 1e-9  # Initial selection is outside the target wait window.
    assert not page.navigated


def test_does_not_reselect_on_an_unrelated_page() -> None:
    page = RangePage([WITHOUT_TARGET, DEFAULT])
    page.change_route_on_poll = True

    with pytest.raises(CommandError) as caught:
        advance(page)

    assert caught.value.code == "inventory_incomplete"
    assert caught.value.details["range_note"]["reason"] == "page_changed"
    assert len(page.option_timeouts) == 1
    assert not page.navigated


def test_does_not_accept_initial_target_after_leaving_the_expected_season_page() -> None:
    page = RangePage()
    page.current = WITH_TARGET
    page.change_route_on_read = True

    with pytest.raises(CommandError) as caught:
        advance(page)

    assert caught.value.code == "inventory_unreadable"
    assert caught.value.details["reason"] == "page_changed"
    assert not page.option_timeouts
    assert not page.navigated


def test_does_not_freeze_target_read_from_a_different_document_route() -> None:
    page = RangePage([WITHOUT_TARGET, WITH_TARGET])
    page.foreign_document_at_poll = True

    with pytest.raises(CommandError) as caught:
        advance(page)

    assert caught.value.code == "inventory_incomplete"
    assert caught.value.details["range_note"]["reason"] == "page_changed"
    assert not page.navigated


def test_does_not_click_retry_if_page_changes_during_locator_lookup() -> None:
    page = RangePage([WITHOUT_TARGET, DEFAULT])
    page.change_route_at_reselection = True

    with pytest.raises(CommandError) as caught:
        advance(page)

    assert caught.value.code == "inventory_incomplete"
    assert caught.value.details["range_note"]["reselect"]["reason"] == "page_changed"
    assert page.trigger_clicks == 1
    assert not page.navigated
