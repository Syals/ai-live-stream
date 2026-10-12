"""Build the playback agent into a standalone Windows exe (PyInstaller one-dir).

Run from the repo root:
    python tools/build_agent_exe.py

Output: build/dist/playback_http_service/playback_http_service.exe
Smoke test:
    build/dist/playback_http_service/playback_http_service.exe --port 43182
    curl http://127.0.0.1:43182/v1/health   (expect ok=true, playwright_ready=true)
    curl -X POST http://127.0.0.1:43182/v1/shutdown
"""

from __future__ import annotations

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

# This miniconda's DLLs\\ OpenSSL copies are stale relative to the build _ssl.pyd
# binds against at runtime (Library\\bin); the mismatch surfaces as
# "DLL load failed while importing _ssl: 找不到指定的程序" only in the frozen app.
OPENSSL_DLLS = ("libcrypto-3-x64.dll", "libssl-3-x64.dll")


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
