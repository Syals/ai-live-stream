"""aws 片尾切集闭环实机取证：复刻宿主「playback_ended → monitor/stop → next_episode_ready → monitor/start」。

进程内直接驱动 PlaybackWorker（不经 HTTP，事件走 on_event 回调）；
片尾用**原生拖动进度条到轨道右端**触发（与站点真实片尾同一条路径，不改页面）。
拖动在 worker 线程的事件回调里执行（sync Playwright 只允许它自己的线程碰页面），
stop/start 从主线程提交（submit 在回调里会死锁：同一线程要消费自己的回执）。

用法：python tools/probe_episode_flow.py ["<detail url>"]
"""

from __future__ import annotations

import io
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

from playback_worker import PlaybackWorker  # noqa: E402

DEFAULT_URL = "https://www.primevideo.com/detail/0OHZJ90LNM4KVKJXM4K15HDQJR"

EVENTS: list[dict] = []
LOG: list[str] = []


def note(message: str) -> None:
    stamp = time.strftime("%H:%M:%S")
    line = f"[{stamp}] {message}"
    print(line, flush=True)
    LOG.append(line)


def main() -> int:
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    state = {"dragged": False, "stopped": False, "started_next": False}

    def drag_to_end(worker: PlaybackWorker) -> None:
        from pv_seek import drag_to_start, find_scrubber

        scrubber = find_scrubber(worker.page)
        bar = scrubber["bar"]
        if bar is None:
            note(f"drag failed: no scrubber (candidates={scrubber.get('candidates')})")
            return
        release_x = bar["x"] + bar["w"] - 2
        drag = drag_to_start(worker.page, bar, from_fraction=0.5, release_x=release_x)
        note(f"dragged to end: press={drag['press']} release={drag['release']}")

    def on_event(event: dict) -> None:
        name = event.get("event")
        EVENTS.append(event)
        if name == "playback_heartbeat":
            detail = f" status={event.get('status')} stall={event.get('stall_samples')}"
        elif name in ("manual_intervention_required", "next_episode_missing"):
            detail = f" {json.dumps(event, ensure_ascii=False)[:800]}"
        elif name == "next_episode_ready":
            detail = (f" episode={json.dumps(event.get('episode'), ensure_ascii=False)}"
                      f" media={json.dumps(event.get('media'), ensure_ascii=False)}"
                      f" position={event.get('position_seconds')}")
        else:
            detail = ""
        note(f"EVENT {name}{detail}")
        if name == "playback_heartbeat" and not state["dragged"]:
            state["dragged"] = True
            drag_to_end(worker_ref[0])

    worker_ref: list[PlaybackWorker] = []
    worker = PlaybackWorker(stdout=None, stderr=sys.stderr, on_event=on_event)
    worker.debug_enabled = True
    worker.debug_log_path = Path(__file__).resolve().parents[1] / "shots" / "episode-flow-debug.jsonl"
    worker.debug_log_path.parent.mkdir(parents=True, exist_ok=True)
    if worker.debug_log_path.exists():
        worker.debug_log_path.unlink()
    worker.debug("debug_mode_changed", enabled=True)
    worker_ref.append(worker)
    threading.Thread(target=worker.run, kwargs={"read_stdin": False}, daemon=True).start()
    if not worker.runtime_ready.wait(20):
        note("playwright runtime not ready")
        return 1

    def send(request_id: str, method: str, params: dict, budget: float) -> dict:
        note(f">> {method} {json.dumps(params, ensure_ascii=False)}")
        response = worker.submit(
            {"request_id": request_id, "method": method, "params": params}, budget)
        ok = response.get("ok")
        error = response.get("error")
        note(f"<< {method} ok={ok}" + ("" if ok else f" error={json.dumps(error, ensure_ascii=False)[:400]}"))
        return response

    opened = send("open", "open_browser", {"provider": "aws", "url": url}, 75)
    if not opened.get("ok"):
        return 1
    started = send("start", "start_playback_monitor", {"start_mode": "resume"}, 75)
    if not started.get("ok"):
        send("close", "close_browser", {}, 15)
        return 1

    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        names = [event.get("event") for event in EVENTS]
        if "manual_intervention_required" in names or "next_episode_missing" in names:
            break
        if "playback_ended" in names and not state["stopped"]:
            state["stopped"] = True
            send("stop", "stop_monitor", {}, 80)
            continue
        if "next_episode_ready" in names and not state["started_next"]:
            state["started_next"] = True
            send("start2", "start_playback_monitor",
                 {"start_mode": "from_start"}, 75)
            time.sleep(10)
            break
        if "playback_interrupted" in names:
            note("unexpected playback_interrupted -- flow broken")
            break
        time.sleep(0.5)

    send("stop2", "stop_monitor", {}, 45)
    send("close", "close_browser", {}, 15)
    worker.submit({"request_id": "bye", "method": "shutdown", "params": {}}, 5)
    note("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
