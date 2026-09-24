"""定位 Prime Video 登录态存在于哪个 profile，以及 cookie 加密版本。

只读诊断，不解密、不打印任何 cookie 值（只打印名称与前缀）。
"""

import io
import json
import sqlite3
import sys
from pathlib import Path

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from pv_browser import PROFILE_DIR

SRC = Path.home() / "AppData/Local/Google/Chrome/User Data"
AUTH = ("at-main", "session-id", "session-token", "x-main", "sess-at-main")


def inspect(db: Path, ro_uri: bool) -> None:
    """只读统计单个 Cookies 库：总数、primevideo 域 cookie 数及认证 cookie 的加密版本前缀。

    ``ro_uri=True`` 时用 SQLite 只读 URI 打开（针对源 profile，避免任何写风险）；
    失败仅打印错误并返回，不中断后续 profile 的检查。
    """
    if not db.exists():
        print(f"  [MISS] {db}")
        return
    uri = f"file:{db.as_posix()}?mode=ro" if ro_uri else str(db)
    try:
        con = sqlite3.connect(uri, uri=ro_uri)
        con.execute("PRAGMA query_only=1")
        total = con.execute("SELECT COUNT(*) FROM cookies").fetchone()[0]
        rows = con.execute(
            "SELECT name, host_key, length(encrypted_value), hex(substr(encrypted_value,1,3)) "
            "FROM cookies WHERE host_key LIKE '%primevideo%' OR name IN "
            "('at-main','session-id','session-token','x-main')"
        ).fetchall()
        con.close()
    except Exception as exc:  # noqa: BLE001 - 诊断脚本：单库读取失败仅报告并继续下一个
        print(f"  [ERR] {db}: {exc.__class__.__name__}: {exc}")
        return
    prime = [r for r in rows if "primevideo" in r[1]]
    auth = [r for r in rows if r[0] in AUTH]
    print(f"  total_cookies={total} primevideo_cookies={len(prime)}")
    for name, host, _ln, prefix in auth[:12]:
        tag = {"7632": "v20/AppBound", "7631": "v10/DPAPI"}.get(prefix, f"pref={prefix}")
        print(f"    auth_cookie {name:16s} host={host:28s} {tag}")


def main() -> int:
    """打印 Local State 的 profile 清单，再逐个检查复制 profile 与源 profile 的 cookie 库。"""
    local_state = SRC / "Local State"
    if local_state.exists():
        try:
            data = json.loads(local_state.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError) as exc:
            print(f"[Local State] unreadable: {exc.__class__.__name__}: {exc}")
            data = {}
        cache = data.get("profile", {}).get("info_cache", {})
        print("[Local State] profiles:")
        for name, info in cache.items():
            print(f"    {name:16s} name={info.get('name','?')!r} "
                  f"gaia={info.get('gaia_id','-')} signed_in={info.get('is_using_default_name')}")
        print(f"    last_used={data.get('profile',{}).get('last_used')} "
              f"last_active={data.get('profile',{}).get('last_active_profiles')}")
        print(f"    os_crypt keys={sorted(data.get('os_crypt', {}).keys())}")

    print(f"\n[copied profile] {PROFILE_DIR / 'Default'}")
    inspect(PROFILE_DIR / "Default/Network/Cookies", ro_uri=False)

    print("\n[source profiles]")
    for prof in sorted(SRC.iterdir()):
        if not prof.is_dir():
            continue
        cookies = prof / "Network/Cookies"
        if cookies.exists():
            print(f"  {prof.name}:")
            inspect(cookies, ro_uri=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
