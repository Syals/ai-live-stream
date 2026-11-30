"""验证打包前置校验：缺依赖时必须在调用 PyInstaller 之前失败。"""

import io
import sys
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from tools import build_agent_exe as build


class MissingRequirementsTest(unittest.TestCase):
    def test_reports_module_that_cannot_be_imported(self):
        real_import = build.importlib.import_module

        def fake_import(name):
            if name == "playwright.sync_api":
                raise ImportError("No module named 'playwright'")
            return real_import(name)

        with patch.object(build.importlib, "import_module", side_effect=fake_import):
            self.assertEqual(build.missing_requirements(), ["playwright.sync_api"])

    def test_reports_nothing_when_both_import(self):
        self.assertEqual(build.missing_requirements(), [])

    def test_main_fails_before_pyinstaller_runs(self):
        error = io.StringIO()
        with patch.object(
            build, "missing_requirements", return_value=["playwright.sync_api"]
        ), patch.object(build.subprocess, "run") as run, redirect_stderr(error):
            self.assertEqual(build.main(), 2)
        run.assert_not_called()
        self.assertIn("playwright.sync_api", error.getvalue())
        self.assertIn("requirements-dev.txt", error.getvalue())
        self.assertIn(sys.executable, error.getvalue())

    def test_rejects_other_python_minor_version(self):
        expected = ".".join(str(part) for part in build.BUILD_PYTHON)
        self.assertIsNone(build.unsupported_python())
        wrong = (build.BUILD_PYTHON[0], build.BUILD_PYTHON[1] + 1, 0)
        with patch.object(build.sys, "version_info", wrong):
            problem = build.unsupported_python()
        self.assertIn(f"Python {expected}.x", problem)
        self.assertIn(sys.executable, problem)

    def test_main_fails_before_pyinstaller_on_wrong_version(self):
        wrong = (build.BUILD_PYTHON[0], build.BUILD_PYTHON[1] + 1, 0)
        error = io.StringIO()
        with patch.object(build, "missing_requirements", return_value=[]), \
                patch.object(build.sys, "version_info", wrong), \
                patch.object(build.subprocess, "run") as run, redirect_stderr(error):
            self.assertEqual(build.main(), 2)
        run.assert_not_called()
        self.assertIn("BUILD_PYTHON", error.getvalue())


if __name__ == "__main__":
    unittest.main()
