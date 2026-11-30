"""Build the playback agent into a standalone Windows exe (PyInstaller one-dir).

Run from the repo root:
    python tools/build_agent_exe.py

Output: build/dist/playback_http_service/playback_http_service.exe

The build exits 2 when the running interpreter lacks playwright or PyInstaller: PyInstaller
skips modules it cannot resolve without failing, so a missing playwright still produces a
"successful" bundle whose exe dies with ModuleNotFoundError on startup. It also refuses to
run on a Python version other than BUILD_PYTHON, because the deployed _internal directory is
only replaced together with the whole dist; swapping just the exe across minor versions
fails with "Failed to load Python DLL".

Smoke test:
    build/dist/playback_http_service/playback_http_service.exe --port 43182
    curl http://127.0.0.1:43182/v1/health   (expect ok=true, playwright_ready=true)
    curl -X POST http://127.0.0.1:43182/v1/shutdown
"""

from __future__ import annotations

import importlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENTRY = ROOT / "agent" / "playback_http_service.py"
BUILD = ROOT / "build"
DIST = BUILD / "dist" / "playback_http_service"
INTERNAL = DIST / "_internal"

PYINSTALLER_ARGS = [
    "--noconfirm",
    "--clean",
    "--name",
    "playback_http_service",
    "--specpath",
    str(BUILD),
    "--workpath",
    str(BUILD / "pyinstaller"),
    "--distpath",
    str(BUILD / "dist"),
    "--paths",
    "agent",
    "--collect-all",
    "playwright",
    str(ENTRY),
]

# The deployed bundle in D:\look ships python314.dll (its _internal is only replaced when
# the whole dist is copied), so a build from another minor version produces an exe that
# cannot start next to it: "Failed to load Python DLL '...\python312.dll'".
BUILD_PYTHON = (3, 14)

# PyInstaller only warns about modules the build interpreter cannot resolve, so a missing
# runtime dependency yields a bundle that starts and immediately dies on import (seen: no
# playwright -> 21MB bundle -> ModuleNotFoundError at playback_http_service.py:30).
REQUIRED_MODULES = ("playwright.sync_api", "PyInstaller")

# Only relevant when building with a conda interpreter (its OpenSSL DLLs in Library\\bin are
# what _ssl.pyd binds against); a python.org venv statically links its own copies, so this
# is a no-op there.
OPENSSL_DLLS = ("libcrypto-3-x64.dll", "libssl-3-x64.dll")


def missing_requirements() -> list[str]:
    """Return the build/runtime modules this interpreter cannot import."""
    missing = []
    for name in REQUIRED_MODULES:
        try:
            importlib.import_module(name)
        except ImportError:
            missing.append(name)
    return missing


def unsupported_python() -> str | None:
    """Return an explanation when this interpreter cannot produce a deployable exe."""
    current = sys.version_info[:2]
    if current == BUILD_PYTHON:
        return None
    expected = ".".join(str(part) for part in BUILD_PYTHON)
    return f"this build needs Python {expected}.x, got {sys.version.split()[0]} ({sys.executable})"


def fix_openssl_dlls() -> list[str]:
    """Overwrite the collected OpenSSL DLLs with the ones the live interpreter uses."""
    source_dir = Path(sys.base_prefix) / "Library" / "bin"
    if not source_dir.is_dir():
        return []
    fixed = []
    for name in OPENSSL_DLLS:
        source = source_dir / name
        target = INTERNAL / name
        if source.is_file() and target.is_file() and source.read_bytes() != target.read_bytes():
            shutil.copy2(source, target)
            fixed.append(name)
    return fixed


def main() -> int:
    if sys.platform != "win32":
        print("This build targets Windows only.", file=sys.stderr)
        return 2
    missing = missing_requirements()
    if missing:
        print(f"missing dependency: {', '.join(missing)}", file=sys.stderr)
        print(f"interpreter: {sys.executable}", file=sys.stderr)
        print(
            f'fix: "{sys.executable}" -m pip install -r requirements-dev.txt',
            file=sys.stderr,
        )
        return 2
    version_problem = unsupported_python()
    if version_problem:
        print(version_problem, file=sys.stderr)
        print(f"BUILD_PYTHON in {Path(__file__).name} or the deployed _internal must change.",
              file=sys.stderr)
        return 2
    BUILD.mkdir(exist_ok=True)
    completed = subprocess.run(
        [sys.executable, "-m", "PyInstaller", *PYINSTALLER_ARGS], cwd=ROOT
    )
    if completed.returncode != 0:
        return completed.returncode
    fixed = fix_openssl_dlls()
    print(f"exe: {DIST / 'playback_http_service.exe'}")
    print(f"openssl dlls overwritten: {fixed or 'none (already current)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
