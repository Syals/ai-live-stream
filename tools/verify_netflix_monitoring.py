"""实机验收：Netflix 播放监控在生产 worker 上跑完整生命周期（第三步）。

进程内直接驱动 ``PlaybackWorker``（与 HTTP 服务同一构造：核心线程 + ``submit``
命令队列 + ``on_event`` 旁路），因此验收的是**生产监控循环本身**，不是替身。
断言的事件链（2026-11 状态机重构后的契约）：

  监控起播（monitor_started 带坐标基线 vod）
    → 心跳 playing
    → 片尾/换集（playback_ended）
    → 下一集就绪（next_episode_ready：media 带季/集坐标与剧名）
    → 宿主生命周期（monitor/stop → monitor/start：新一集 monitor_started.vod
      坐标与 next_episode_ready 一致）
  全程不允许出现 playback_interrupted(page_navigated)——那是重构前的旧行为。

两种场景（--scenario）：

  end（全自动）：``/watch/<id>?t=<秒>`` 让起播点落在片尾前 ~75 秒，
    start_mode=resume（不做 from_start seek）。实测 2026-11-15：站点会忽略
    ``?t=``（从 t≈3 起播），自然片尾需要正片全长——该场景适合账号在该集已有
    片尾附近进度时使用，否则请用 --timeout 给足全长预算。
  switch（半自动，复演 2026-11-14 事故）：from_start 起播后由人在播放器上点
    「下一集」（或等平台自动切）；窗口外换集 + 新内容片头 ⇒ 必须接管为切集。

用法：
  python tools/verify_netflix_monitoring.py [--url "https://www.netflix.com/watch/<id>"]
                                            [--scenario end|switch] [--timeout 360]
                                            [--json shots/netflix-monitoring-verify.json]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from playback_worker import PlaybackWorker  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

WATCH_URL = "https://www.netflix.com/watch/81023598"
# 81023598 实测时长 4077.5s（S2E1）；?t= 起播点取片尾前 ~75 秒
NEAR_END_OFFSET_SECONDS = 75


class Recorder:
    """收集全部事件并按名索引（后写的覆盖先写的，同拍列表追加）。"""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.by_name: dict[str, list[dict[str, Any]]] = {}
        self.lock = threading.Lock()

    def __call__(self, message: dict[str, Any]) -> None:
        name = message.get("event")
        if name == "playback_heartbeat":
            # 事件载荷是顶层展开（{event, **data}），不是 data 包一层
            print(f"[heartbeat] status={message.get('status')} "
                  f"stall={message.get('stall_samples')}", flush=True)
            return
        summary = {key: value for key, value in message.items()
                   if key not in ("protocol", "at", "type", "session_id", "state")}
        print(f"[event] {name} {json.dumps(summary, ensure_ascii=False)[:240]}", flush=True)
        with self.lock:
            self.events.append(message)
            self.by_name.setdefault(str(name), []).append(message)

    def names(self) -> list[str]:
        with self.lock:
            return [str(e.get("event")) for e in self.events]

    def last(self, name: str) -> dict[str, Any] | None:
        with self.lock:
            hits = self.by_name.get(name) or []
            return hits[-1] if hits else None

    def count(self, name: str) -> int:
        with self.lock:
            return len(self.by_name.get(name) or [])


class Checker:
    """断言收集器：全部跑完再汇总，退出码取决于有没有失败项。"""

    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, ok: bool, label: str) -> None:
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {label}", flush=True)
        if not ok:
            self.failures.append(label)


def submit(worker: PlaybackWorker, method: str, params: dict[str, Any] | None = None,
           timeout_seconds: float = 120.0) -> dict[str, Any]:
    """一条命令（走 worker 的 submit 队列，与 HTTP 适配器同一条执行路径）。"""
    result = worker.submit({"method": method, "params": params or {},
                            "request_id": f"verify-{method}-{time.monotonic()}"},
                           timeout_seconds=timeout_seconds)
    ok = result.get("ok")
    error = result.get("error") or {}
    print(f"[cmd] {method} ok={ok}"
          + (f" error={error.get('code')}" if not ok else ""), flush=True)
    return result


def _event_data(message: dict[str, Any] | None) -> dict[str, Any]:
    """事件的有效载荷（顶层展开，剔协议元字段）。"""
    if not isinstance(message, dict):
        return {}
    return {key: value for key, value in message.items()
            if key not in ("protocol", "at", "type", "session_id", "state",
                           "event")}


def wait_for(recorder: Recorder, name: str, timeout: float) -> dict[str, Any] | None:
    """等某事件出现（事件到达由 on_event 回调线程异步登记）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        hit = recorder.last(name)
        if hit is not None:
            return hit
        time.sleep(1.0)
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Netflix 播放监控实机验收")
    parser.add_argument("--url", default=WATCH_URL)
    parser.add_argument("--scenario", choices=["end", "switch"], default="end")
    parser.add_argument("--timeout", type=float, default=360.0,
                        help="等片尾/换集事件链的总秒数")
    parser.add_argument("--json", default="shots/netflix-monitoring-verify.json")
    args = parser.parse_args()

    recorder = Recorder()
    checker = Checker()
    worker = PlaybackWorker(None, sys.stderr, on_event=recorder)
    thread = threading.Thread(target=lambda: worker.run(read_stdin=False),
                              name="verify-worker-core", daemon=True)
    thread.start()
    if not worker.runtime_ready.wait(timeout=30):
        print("[FAIL] Playwright runtime 未就绪", flush=True)
        return 1

    try:
        start_url = args.url
        start_mode = "resume"
        if args.scenario == "end":
            # ?t=<秒> 把起播点钉在片尾前；resume 不做 seek，保留该位置
            start_url = f"{args.url}?t={4077 - NEAR_END_OFFSET_SECONDS}"
        else:
            start_mode = "from_start"

        opened = submit(worker, "open_browser", {
            "provider": "netflix", "launch_mode": "web",
            "url": start_url, "fullscreen": False,
        }, timeout_seconds=120)
        checker.check(bool(opened.get("ok")), "open_browser 成功")
        if not opened.get("ok"):
            return 1

        started = submit(worker, "start_playback_monitor",
                         {"start_mode": start_mode}, timeout_seconds=180)
        checker.check(bool(started.get("ok")), f"start_playback_monitor({start_mode}) 成功")
        if not started.get("ok"):
            return 1
        started_event = wait_for(recorder, "monitor_started", 15)
        vod0 = ((_event_data(started_event).get("metadata") or {}).get("vod") or {})
        checker.check(vod0.get("season") is not None and vod0.get("episode") is not None,
                      f"monitor_started 带坐标基线 vod={vod0.get('season')}x"
                      f"{vod0.get('episode')} ({vod0.get('source')})")

        if args.scenario == "switch":
            print("[提示] 请在浏览器窗口的播放器上点「下一集」（或等平台自动切集），"
                  f"最长等 {args.timeout:.0f} 秒……", flush=True)

        ended = wait_for(recorder, "next_episode_ready", args.timeout)
        checker.check(ended is not None,
                      f"{args.timeout:.0f}s 内出现 next_episode_ready（事件链："
                      f"{'>'.join(recorder.names()) or '无'}）")
        interrupted = recorder.count("playback_interrupted")
        checker.check(interrupted == 0,
                      f"全程无 playback_interrupted（实际 {interrupted} 次，"
                      "旧行为 page_navigated 不得再出现）")
        checker.check(recorder.count("playback_ended") >= 1,
                      "playback_ended 已发出（接管判据成立）")

        if ended is not None:
            data = _event_data(ended)
            media = data.get("media") or {}
            episode = data.get("episode") or {}
            checker.check(episode.get("detail_id") not in (None, vod0.get("content_id")),
                          f"新一集身份已换（detail_id={episode.get('detail_id')}）")
            checker.check(media.get("season") is not None and media.get("episode") is not None,
                          f"next_episode_ready.media 带坐标 "
                          f"{media.get('season')}x{media.get('episode')} "
                          f"series={media.get('series_title')!r}")
            checker.check(media.get("series_title") is not None,
                          "media.series_title 来自元数据树（不再是 display_title-only）")

            submit(worker, "stop_monitor", {}, timeout_seconds=60)
            restarted = submit(worker, "start_playback_monitor",
                               {"start_mode": "resume"}, timeout_seconds=180)
            checker.check(bool(restarted.get("ok")), "宿主生命周期 stop → start 成功")
            restarted_event = wait_for(recorder, "monitor_started", 15)
            # 第二次 monitor_started 是重启后那条；坐标应与 next_episode_ready 一致
            all_started = recorder.by_name.get("monitor_started") or []
            vod1 = {}
            for message in all_started:
                vod1 = ((_event_data(message).get("metadata") or {}).get("vod")
                        or vod1)
            checker.check(
                vod1.get("season") == media.get("season")
                and vod1.get("episode") == media.get("episode")
                and vod1.get("content_id") == episode.get("detail_id"),
                f"重启后坐标基线一致（vod={vod1.get('season')}x{vod1.get('episode')} "
                f"id={vod1.get('content_id')}）")

        submit(worker, "close_browser", {}, timeout_seconds=60)
    finally:
        submit(worker, "shutdown", {}, timeout_seconds=60)
        thread.join(timeout=30)
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(
            json.dumps({"scenario": args.scenario, "events": recorder.events,
                        "failures": checker.failures},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[INFO] 证据已写入 {args.json}", flush=True)

    print("=" * 60, flush=True)
    if checker.failures:
        print(f"[结果] 失败 {len(checker.failures)} 项：", flush=True)
        for item in checker.failures:
            print(f"  - {item}", flush=True)
        return 1
    print("[结果] 全部通过：Netflix 播放监控（监控→片尾/换集→接管→重启生命周期）"
          "在生产 worker 上验收成功", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
