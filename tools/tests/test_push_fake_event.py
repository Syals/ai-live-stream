"""验证宿主回执判读；HTTP 和外连采样均使用替身。"""

import io
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import MagicMock, patch

from tools import push_fake_event as probe


class CallbackReceiptTest(unittest.TestCase):
    def test_episode_boundary_receipts(self):
        for receipt, expected, attempted in [
            ("OK notice: recording already stopped", "补告警已处理", True),
            ("OK duplicate", "去重", False),
            ("OK no-op: event already handled", "未重复执行", False),
            ("OK no-op: session mismatch", "会话不匹配", False),
            ("OK no-op: not recording", "没在录制", False),
        ]:
            with self.subTest(receipt=receipt):
                response = MagicMock(status=200)
                response.read.return_value = receipt.encode()
                response.__enter__.return_value = response
                output = io.StringIO()
                args = ["probe", "--event", "next_episode_missing", "--session-id", "test",
                        "--watch-pid", "123", "--watch-seconds", "0"]
                with patch.object(sys, "argv", args), redirect_stdout(output), \
                        patch.object(probe.urllib.request, "urlopen", return_value=response), \
                        patch.object(probe, "TcpWatcher") as watcher, patch.object(probe.time, "sleep"):
                    watcher.return_value.seen = {}
                    self.assertEqual(probe.main(), 0)
                self.assertIn(expected, output.getvalue())
                self.assertEqual("未采到 443 外连" in output.getvalue(), attempted)

    def test_watcher_can_join(self):
        with patch.object(probe, "tcp_connections", return_value=[]):
            watcher = probe.TcpWatcher(pid=123, seconds=1)
            watcher.start()
            watcher.stop()
            watcher.join(timeout=2)
            self.assertFalse(watcher.is_alive())
