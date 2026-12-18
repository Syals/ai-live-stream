"""本地回调接收器：归档归属、业务回执、异步投递失败均不依赖真实宿主。"""
import io
import json
import os
import sys
import threading
from http.client import BadStatusLine
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'agent'))

import playback_worker
from playback_audit import append_callback_record
from playback_http_service import EventCallbackDispatcher
from playback_worker import PlaybackWorker


def test_delayed_callback_uses_actual_archive(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setattr(playback_worker, 'beijing_stamp', lambda: '2026-12-18_11-58-03')
    received = []
    release = threading.Event()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
            release.wait(3)
            self.send_response(204)
            self.send_header('X-Playback-Outcome', 'notice_only' if len(received) == 1 else 'private text')
            self.end_headers()

    with HTTPServer(('127.0.0.1', 0), Receiver) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        dispatcher = EventCallbackDispatcher(io.StringIO())
        try:
            dispatcher.configure(f'http://127.0.0.1:{server.server_port}/session/status')
            worker = PlaybackWorker(io.StringIO(), io.StringIO(), dispatcher.publish)
            worker.session_id = 'netflix-abc'
            worker.event('manual_intervention_required')
            first = worker.log_root / worker.last_event['log_archive_dir']
            worker.event('monitor_reset')
            assert 'log_archive_dir' not in worker.last_event
            worker.event('manual_intervention_required')
            second = worker.log_root / worker.last_event['log_archive_dir']
            assert second.name == first.name + '-2'
            worker.context = Mock()
            worker._close_browser(reason='test', emit_event=True)
        finally:
            release.set()
            dispatcher.close()
            server.shutdown()
            thread.join(5)
    assert received[0]['log_archive_dir'] == first.name
    assert received[-1]['event'] == 'browser_closed'
    assert received[-1]['log_archive_dir'] == second.name
    row = json.loads((first / 'playback-callback.log').read_text(encoding='utf-8'))
    assert (row['host_outcome'], row['http_status'], row['event_id']) == ('notice_only', 204, 1)
    raw = (second / 'playback-callback.log').read_text(encoding='utf-8')
    assert 'private text' not in raw
    assert [json.loads(line)['callback_event'] for line in raw.splitlines()] == [
        'manual_intervention_required', 'browser_closed']


def test_failed_archive_does_not_reuse_previous_directory(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    events = []
    worker = PlaybackWorker(io.StringIO(), io.StringIO(), events.append)
    worker.event('worker_error')
    assert worker.last_event['log_archive_dir']
    worker.event('monitor_started')
    monkeypatch.setattr(playback_worker, 'archive_current_segment', Mock(side_effect=OSError()))
    worker.event('playback_interrupted')
    assert events[-1]['log_archive_dir'] is None
    for name in (None, '../outside', '2026-12-18_11-58-03_missing'):
        append_callback_record(worker.log_root / 'current', {'log_archive_dir': name}, {'event_id': 3})
    fallback = worker.log_root / 'playback-callback-fallback.log'
    assert len(fallback.read_text(encoding='utf-8').splitlines()) == 3
    assert not list(tmp_path.rglob('playback-callback.log'))


@pytest.mark.parametrize('segment', ['current', '2026-12-18_11-58-03_worker_error_aws-abc', None])
def test_callback_never_appends_through_hard_link(tmp_path, segment):
    root = tmp_path / 'debug-log'
    directory = root / segment if segment else root
    directory.mkdir(parents=True)
    outside = tmp_path / 'outside.txt'
    outside.write_bytes(b'unchanged')
    os.link(outside, directory / ('playback-callback.log' if segment else 'playback-callback-fallback.log'))
    payload = {} if segment == 'current' else {'log_archive_dir': segment}
    if segment:
        append_callback_record(root / 'current', payload, {'event_id': 3})
        assert (root / 'playback-callback-fallback.log').is_file()
    else:
        with pytest.raises(OSError):
            append_callback_record(root / 'current', payload, {'event_id': 3})
    assert outside.read_bytes() == b'unchanged'


def test_bad_status_line_is_not_logged(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setattr('playback_http_service.CALLBACK_RETRY_DELAYS', ())
    connection = Mock()
    connection.getresponse.side_effect = BadStatusLine('private response')
    monkeypatch.setattr('playback_http_service.HTTPConnection', Mock(return_value=connection))
    dispatcher = EventCallbackDispatcher(io.StringIO())
    try:
        dispatcher.configure('http://127.0.0.1:12345/session/status')
        for event in ('next_episode_ready', 'fullscreen_unrecoverable'):
            dispatcher.publish({'event': event})
    finally:
        dispatcher.close()
    for path in (dispatcher._fault_log_path, dispatcher._attempt_log_path.with_name('playback-callback.log')):
        raw = path.read_text(encoding='utf-8')
        assert 'BadStatusLine' in raw and 'private response' not in raw


def test_callback_failure_and_host_file_stay_in_incident(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    monkeypatch.setattr('playback_http_service.CALLBACK_RETRY_DELAYS', (0, 0))
    connection = Mock()
    connection.getresponse.side_effect = TimeoutError('private detail')
    monkeypatch.setattr('playback_http_service.HTTPConnection', Mock(return_value=connection))
    dispatcher = EventCallbackDispatcher(io.StringIO())
    try:
        dispatcher.configure('http://127.0.0.1:12345/session/status')
        worker = PlaybackWorker(io.StringIO(), io.StringIO(), dispatcher.publish)
        worker.session_id = 'netflix-abc'
        worker.event('playback_ended')
        dispatcher._deliveries.join()
        host = worker.log_root / 'current' / 'mfc-events.log'
        host.write_text('{}\n', encoding='utf-8')
        worker.event('manual_intervention_required')
        archive = worker.log_root / worker.last_event['log_archive_dir']
    finally:
        dispatcher.close()
    assert (archive / host.name).is_file()
    raw = (archive / 'playback-callback.log').read_text(encoding='utf-8')
    assert 'private detail' not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    assert [(row['event_id'], row['attempt']) for row in rows] == [
        (event_id, attempt) for event_id in (1, 2) for attempt in (1, 2, 3)]
    assert all(row['outcome'] == 'timeout' for row in rows)
