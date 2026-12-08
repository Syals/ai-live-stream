"""Exercise monitor/stop on a local Chrome page, without a streaming account."""
import io
import sys
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'agent'))
from playback_worker import PlaybackWorker, WorkerState
from providers import get_provider


@pytest.mark.parametrize(('site', 'markup'), [
    ('netflix', '<div data-uia="controls-standard">Progress</div>'),
    ('aws', '<div class="atvwebplayersdk-player-container">Progress</div>'),
])
def test_monitor_stop_restores_native_controls(site, markup, tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    worker = PlaybackWorker(io.StringIO(), io.StringIO(), lambda _: None)
    worker.provider = get_provider(site)
    assert not worker.provider.suppress_overlay_from_open
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel='chrome', headless=True)
        try:
            worker.context = browser.new_context()
            worker.page = worker.context.new_page()
            worker.page.set_content(markup)
            controls = worker.page.locator('div')
            for _ in range(2):
                assert controls.evaluate('el => getComputedStyle(el).opacity') == '1'
                worker.state = WorkerState.MONITORING
                worker.monitoring = True
                assert worker._set_overlay_hidden(worker.page, True)['ok']
                assert controls.evaluate('el => getComputedStyle(el).opacity') == '0'
                assert worker.stop_monitor({})['was_monitoring']
                assert controls.evaluate('el => getComputedStyle(el).opacity') == '1'
        finally:
            browser.close()
