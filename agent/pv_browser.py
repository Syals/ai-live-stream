"""浏览器启动参数与浏览器侧探查的唯一来源。

必须显式传 --profile-directory=Default：Playwright 只压 --user-data-dir，
Chrome 会按 Local State 的 profile.last_used 选择 profile。复制来的用户数据
落在 Default，而 last_used 指向另一个空壳 profile 时，Chrome 会启动那个空壳，
登录态根本不被加载（曾实测：Default 5021 个 cookie，空壳 Profile 1 只有 18 个）。

Profile 放在项目目录之外：它是 700MB+ 的运行时数据（含数千个扩展文件），
放在源码树里会污染搜索与诊断扫描。
"""

import base64
import hashlib
import sys
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, Playwright
from playwright.sync_api import Error as PlaywrightError

PROFILE_DIR = Path.home() / "pv-profile"
# 冻结成 exe（PyInstaller）后 __file__ 指向解包临时目录，截图要落到 exe 同级的 shots/
if getattr(sys, "frozen", False):
    SHOTS_DIR = Path(sys.executable).resolve().parent / "shots"
else:
    SHOTS_DIR = Path(__file__).resolve().parent.parent / "shots"  # 项目根 shots/，位于 agent/ 上一层
PROFILE_NAME = "Default"
DRM_COMPONENTS = ("WidevineCdm", "MediaFoundationWidevineCdm")

# 浏览器渠道 -> (Playwright channel, 独立 profile 目录)。
# Edge 的 cookie 同样是 App-Bound 加密（其 Local State 里也有 app_bound_encrypted_key），
# 因此不能复用 Chrome 的 profile，每个浏览器在各自目录里登录一次。
BROWSERS: dict[str, tuple[str, Path]] = {
    "chrome": ("chrome", PROFILE_DIR),
    "edge": ("msedge", Path.home() / "pv-profile-edge"),
}
BROWSER_CHOICES = tuple(BROWSERS)


def profile_dir(browser: str = "chrome") -> Path:
    """返回指定浏览器渠道的独立 profile 目录（Chrome 与 Edge 不共用）。"""
    return BROWSERS[browser][1]

ARGS = [
    f"--profile-directory={PROFILE_NAME}",
    "--disable-gpu",
    # 绕过自动播放限制：仅浏览器启动参数，不修改网页
    "--autoplay-policy=no-user-gesture-required",
]

# Playwright 默认参数里必须剔除的项。
# --disable-component-update 会让 Widevine CDM 不被注册，DRM 视频直接报
# 「Vídeo no disponible」（实测：手动启动有 Widevine 4.10.3050.0，Playwright 启动
# 时 chrome://components 无条目且 requestMediaKeySystemAccess 抛 NotSupportedError）。
# --enable-automation 会暴露自动化特征且无必要。
DEFAULT_ARGS_TO_DROP = ["--enable-automation", "--disable-component-update", "--no-sandbox"]

# 只读能力探测：询问 Chrome 是否具备 Widevine 解密能力，不涉及播放、不改 DOM
DRM_JS = """async () => {
  const mk = (robustness) => [{
    initDataTypes: ['cenc'],
    videoCapabilities: [{
      contentType: 'video/mp4;codecs="avc1.42E01E"',
      ...(robustness ? { robustness } : {}),
    }],
  }];
  const out = {};
  for (const level of ['SW_SECURE_DECODE', null]) {
    const key = level || 'default';
    try {
      const access = await navigator.requestMediaKeySystemAccess('com.widevine.alpha', mk(level));
      out[key] = access.keySystem;
    } catch (e) {
      out[key] = 'FAILED: ' + String(e).slice(0, 80);
    }
  }
  return out;
}"""


def _av_profile_fields(value: str) -> dict[str, str]:
    """av-profile 是 base64 的 `k=v&...`，取其中可判别档案的字段哈希。

    解不开就返回空：畸形 cookie 只该让指纹退化，不该让整轮测试失败。
    """
    try:
        decoded = base64.b64decode(value + "=" * (-len(value) % 4)).decode("utf-8", "replace")
    except ValueError:
        return {}
    return {
        k: hashlib.sha256(val.encode()).hexdigest()[:6]
        for part in decoded.split("&")
        for k, _, val in [part.partition("=")]
        if k in ("pid", "timestamp")
    }


def viewing_profile(ctx: BrowserContext) -> str:
    """当前 Prime Video 观看档案（角色）的指纹。

    测试播放会写进观看记录，用它确认跑的是测试档案而不是在线档案。
    av-profile 的长度与前缀在不同档案间完全相同（实测都是 len=193 / 'cGlkPWFt'），
    只报这两项无法区分档案，因此额外解码出 pid / timestamp 的哈希作为判别属性；
    只输出哈希，不落 cookie 原文。
    """
    for c in ctx.cookies():
        if c.get("name") == "av-profile":
            v = c.get("value") or ""
            fields = _av_profile_fields(v)
            return (
                f"len={len(v)} sha8={hashlib.sha256(v.encode()).hexdigest()[:8]} "
                f"pid_sha6={fields.get('pid', '?')} ts={fields.get('timestamp', '?')}"
            )
    return "absent"


def drm_components(browser: str = "chrome") -> dict[str, str]:
    """检查 profile 目录下 Widevine CDM 组件目录是否存在（present/MISSING）。"""
    root = profile_dir(browser)
    return {
        name: ("present" if (root / name).exists() else "MISSING")
        for name in DRM_COMPONENTS
    }


def widevine_report(page: Page) -> dict:
    """Widevine 能力探测；页面正在导航时返回错误标记而不中断调用方。"""
    try:
        return page.evaluate(DRM_JS)
    except PlaywrightError as exc:
        return {"error": exc.__class__.__name__}


def launch(
    p: Playwright,
    *,
    browser: str = "chrome",
    profile_dir: Path | None = None,
    native_window: bool = False,
    app_url: str | None = None,
) -> BrowserContext:
    """启动固定 viewport 的常规测试或可测量浏览器 UI 的原生窗口测试。

    app_url 非空时用 --app= 打开无标签页/无地址栏的应用窗口：Store 版
    「Prime Video for Windows」就是这个形态（该包是 Edge 的 hosted PWA，
    运行时由 Edge 的 Default profile 承载，不产生独立进程），窗口外观因此与
    app 对齐，CDP 能力与普通窗口完全一致。
    """
    channel, default_dir = BROWSERS[browser]
    args = [*ARGS, *([f"--app={app_url}"] if app_url else [])]
    common = {
        "user_data_dir": str(profile_dir or default_dir),
        "channel": channel,
        "headless": False,
        "ignore_default_args": DEFAULT_ARGS_TO_DROP,
    }
    if native_window:
        # F11 隐藏浏览器 UI 后必须看到真实 client-area 高度变化；固定 viewport 会掩盖它。
        return p.chromium.launch_persistent_context(
            **common,
            args=[*args, "--window-size=1600,900"],
            no_viewport=True,
        )
    return p.chromium.launch_persistent_context(
        **common,
        args=args,
        viewport={"width": 1600, "height": 900},
    )
