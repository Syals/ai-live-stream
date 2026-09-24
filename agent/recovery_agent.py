"""Bounded playback recovery agent; never accesses Playwright outside the worker thread."""

from __future__ import annotations

import queue
import re
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from playback_recovery import RecoveryStore
from providers import get_provider
from recovery_model import ModelError, decision_from_response

Command = Callable[[str, dict[str, Any], float], dict[str, Any]]


class DecisionModel(Protocol):
    """决策模型接口：输入净化后的上下文 dict，返回模型给出的决策 dict。"""
    def decide(self, context: dict) -> dict:
        """给定净化上下文，返回模型决策 dict（见 recovery_model.Decision 的字段）。"""
        ...


class RecoveryAgent:
    def __init__(self, model: DecisionModel, command: Command, store: RecoveryStore,
                 *, allow_from_start: bool = False, max_attempts: int = 3,
                 verify_seconds: float = 30.0, sleep: Callable[[float], None] = time.sleep,
                 on_status: Callable[[dict[str, Any]], None] | None = None) -> None:
        """保存依赖并初始化后台线程与同步原语；不启动线程（调 start()）。

        ``allow_from_start`` 控制是否允许模型选 retry_from_start；
        ``sleep`` 可注入以便测试；``on_status`` 是状态广播回调。
        """
        self.model = model
        self.command = command
        self.store = store
        self.allow_from_start = allow_from_start
        self.max_attempts = max_attempts
        self.verify_seconds = verify_seconds
        self.sleep = sleep
        self.on_status = on_status
        self._active_session: str | None = None
        self._inbox: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._cancel = threading.Event()
        self._thread = threading.Thread(target=self._run, name="playback-recovery-agent", daemon=True)
        self._incident_id: str | None = None
        self._queued_id: str | None = None
        self._queued_session: str | None = None
        self._lock = threading.Lock()

    @property
    def busy(self) -> bool:
        """是否有正在处理或已排队的事件（用于外部判断 agent 是否空闲）。"""
        with self._lock:
            return self._incident_id is not None or self._queued_id is not None

    def start(self) -> None:
        """启动后台恢复线程（daemon，随主进程退出）。"""
        self._thread.start()

    def close(self) -> None:
        """置停止/取消标志并等线程收尾；超时取 185s（覆盖最长重试周期的收尾）。"""
        self._stop.set()
        self._cancel.set()
        if self._thread.is_alive():
            self._thread.join(timeout=185)

    def cancel_session(self, session_id: str) -> None:
        """用户主动取消：若该会话正在处理或已排队，置取消标志让循环退出并报 needs_human。"""
        with self._lock:
            if (self._incident_id and self._active_session == session_id) or self._queued_session == session_id:
                self._cancel.set()

    def publish(self, event: dict[str, Any]) -> None:
        """Worker 回调：接收 playback_interrupted 事件并入队。

        过滤规则：非中断事件、agent 已停止、重复 incident、或恢复存储里
        该事件已终结（recovered/needs_human）时直接忽略。队列容量为 1，
        放不下时把事件降级为 needs_human 并通知回调。
        """
        if event.get("event") != "playback_interrupted" or self._stop.is_set():
            return
        incident_id = event.get("incident_id")
        if not isinstance(incident_id, str):
            return
        with self._lock:
            if incident_id in (self._incident_id, self._queued_id):
                return
            latest = self.store.load().get("last_interruption") or {}
            if latest.get("incident_id") != incident_id or latest.get("agent_status") in ("recovered", "needs_human"):
                return
            try:
                self._inbox.put_nowait(event)
                self._queued_id = incident_id
                self._queued_session = event.get("session_id")
            except queue.Full:
                self.store.agent_update(incident_id, "needs_human", {"error": "agent_queue_full"})
                if self.on_status is not None:
                    self.on_status({"type": "event", "event": "agent_recovery_status",
                                    "session_id": event.get("session_id"), "incident_id": incident_id,
                                    "status": "needs_human", "detail": {"error": "agent_queue_full"}})
                return

    def _run(self) -> None:
        """后台线程主循环：从 inbox 取事件逐个 handle；单事件异常只降级为
        needs_human，绝不杀死线程（agent 存活优先于单次恢复）。"""
        while not self._stop.is_set():
            try:
                event = self._inbox.get(timeout=0.2)
            except queue.Empty:
                continue
            if event is None:
                return
            with self._lock:
                self._incident_id = event["incident_id"]
                self._queued_id = None
                self._queued_session = None
            try:
                self.handle(event)
            except Exception:  # noqa: BLE001 - never let one incident kill the agent thread.
                self._report(event["incident_id"], "needs_human", {"error": "agent_internal_error"})
            finally:
                with self._lock:
                    self._incident_id = None
                    self._cancel.clear()
                self._inbox.task_done()

    def _report(self, incident_id: str, status: str, detail: dict[str, Any]) -> None:
        """把恢复状态写入存储；写入成功再触发 on_status 回调对外广播。"""
        if not self.store.agent_update(incident_id, status, detail):
            return
        if self.on_status is not None:
            self.on_status({"type": "event", "event": "agent_recovery_status",
                            "session_id": self._active_session, "incident_id": incident_id,
                            "status": status, "detail": detail})

    def _call(self, method: str, session_id: str, timeout: float = 10, **params: Any) -> dict[str, Any]:
        """经 command 回调调 Worker 方法；agent 已停止/被取消时短路返回失败，不再打扰 Worker。"""
        if self._stop.is_set() or self._cancel.is_set():
            return {"ok": False, "error": {"code": "agent_stopped"}}
        return self.command(method, {"session_id": session_id, **params}, timeout)

    def _identity(self, session_id: str, provider: str, profile: str | None) -> bool:
        """会话身份校验：session/provider/观看档案未变且浏览器仍开着，才允许继续操作。"""
        result = self._call("get_browser_state", session_id)
        state = result.get("data") or {}
        return bool(result.get("ok") and state.get("session_id") == session_id
                    and state.get("provider") == provider and state.get("viewing_profile") == profile
                    and state.get("browser_open"))

    @staticmethod
    def _safe_message(value: Any) -> str | None:
        """把任意错误文案归一化成安全枚举，避免把站点原文传给模型或日志。

        中/英/西语关键字分别映射到 subtitle_notice、sign_in_required、
        content_unavailable、network_error、decode_or_drm_error；
        都不命中则返回 other_message，非字符串返回 None。
        """
        if not isinstance(value, str):
            return None
        text = value.casefold()
        if re.search(r"subt[ií]t|caption", text):
            return "subtitle_notice"
        if re.search(r"sign.?in|log.?in|iniciar sesi[oó]n", text):
            return "sign_in_required"
        if re.search(r"not available|no disponible|unavailable", text):
            return "content_unavailable"
        if re.search(r"network|red|connection|conexi[oó]n", text):
            return "network_error"
        if re.search(r"decode|codec|drm|widevine", text):
            return "decode_or_drm_error"
        return "other_message"

    @classmethod
    def _context(cls, event: dict[str, Any], attempts: list[dict[str, Any]]) -> dict[str, Any]:
        """把事件裁剪成给模型的安全上下文：只留判别字段，错误文案先过 _safe_message，
        网络失败只取最近 5 条且去掉 URL 等敏感字段，并附上允许的动作列表。"""
        evidence = event.get("evidence") or {}
        failures = evidence.get("network_failures") or []
        return {
            "provider": event.get("provider"), "classification": event.get("classification"),
            "position_seconds": (event.get("resume_target") or {}).get("position_seconds"),
            "evidence": {"paused": evidence.get("paused"), "ready_state": evidence.get("ready_state"),
                         "network_state": evidence.get("network_state"),
                         "media_error": cls._safe_message(evidence.get("media_error")),
                         "player_message": cls._safe_message(evidence.get("player_message")),
                         "stall_samples": evidence.get("stall_samples")},
            "media_network_failures": [
                {"status": item.get("status"), "resource_type": item.get("resource_type"),
                 "media_related": item.get("media_related")}
                for item in failures[-5:] if isinstance(item, dict)
            ],
            "attempts": attempts,
            "allowed_actions": ["observe_again", "wait_then_retry_resume", "request_human"],
        }

    def _verify(self, session_id: str, provider_id: str) -> bool:
        """重试后验证播放是否真的恢复：在 verify_seconds 预算内轮询播放状态。

        通过条件：处于 monitoring、无 paused/媒体/内容错误，且位置较首次读数
        前进了至少阈值（单调站点 0.1s，非单调站点用 progress_min_seconds）。
        任一硬失败（读不到、身份变化、暂停、报错）立即返回 False。
        """
        provider = get_provider(provider_id)
        end = time.monotonic() + self.verify_seconds
        first: float | None = None
        best: float | None = None
        advanced = False
        while time.monotonic() < end and not self._stop.is_set() and not self._cancel.is_set():
            result = self._call("get_playback_state", session_id)
            state = result.get("data") or {}
            snapshot = state.get("snapshot")
            if not result.get("ok") or state.get("state") != "monitoring" or state.get("provider") != provider_id:
                return False
            feature = provider.feature_state(snapshot)
            if not feature or feature.get("paused") or provider.player_error(snapshot) or provider.content_error(snapshot):
                return False
            position = provider.time_of(snapshot)
            if position is not None:
                if first is None:
                    first = position
                if best is None or position > best:
                    best = position
                threshold = 0.1 if provider.monotonic_position else provider.progress_min_seconds
                if best is not None and first is not None and best >= first + threshold:
                    advanced = True
            self.sleep(min(5.0, max(0, end - time.monotonic())))
        return advanced and not self._stop.is_set() and not self._cancel.is_set()

    def handle(self, event: dict[str, Any]) -> None:
        """处理一次播放中断事件：诊断 →（模型决策的动作）→ 重试 → 验证循环。

        主流程：先校验会话身份，字幕类提示（subtitle_notice）无媒体/网络证据时
        直接转人工；随后在 600s 预算内循环——每轮重查 incident 归属与身份，
        调模型拿决策，按动作分支：request_human 终止；observe_again 最多 2 次；
        wait_then_retry_resume/retry_from_start 受 max_attempts 与 provider.seek
        约束，重试前先停监控（保留浏览器），延迟后重启监控并 _verify。
        明确不可恢复的错误码（signed_out 等）直接跳出转人工；循环耗尽后
        按是否被用户取消报告相应 error。
        """
        incident_id = event["incident_id"]
        session_id = event.get("session_id")
        self._active_session = session_id if isinstance(session_id, str) else None
        provider_id = event.get("provider")
        profile = event.get("viewing_profile")
        if not isinstance(session_id, str) or not isinstance(provider_id, str):
            self._report(incident_id, "needs_human", {"error": "missing_identity"})
            return
        attempts: list[dict[str, Any]] = []
        observed = 0
        deadline = time.monotonic() + 600
        self._report(incident_id, "diagnosing", {"attempts": attempts})
        evidence = event.get("evidence") or {}
        if (event.get("classification") == "content_or_player_error"
                and self._safe_message(evidence.get("player_message")) == "subtitle_notice"
                and not evidence.get("media_error") and not evidence.get("network_failures")):
            self._report(incident_id, "needs_human", {"error": "subtitle_notice_unverified"})
            return
        while not self._stop.is_set() and not self._cancel.is_set() and time.monotonic() < deadline:
            if self.store.load().get("last_interruption", {}).get("incident_id") != incident_id:
                return
            if not self._identity(session_id, provider_id, profile):
                self._report(incident_id, "needs_human", {"error": "session_identity_changed",
                                                            "attempts": attempts})
                return
            context = self._context(event, attempts)
            if self.allow_from_start:
                context["allowed_actions"].append("retry_from_start")
            try:
                decision = decision_from_response(self.model.decide(context))
            except (ModelError, TypeError, ValueError):
                self._report(incident_id, "needs_human", {"error": "model_unavailable_or_invalid",
                                                            "attempts": attempts})
                return
            action = decision.action
            if action == "request_human":
                self._report(incident_id, "needs_human", {"diagnosis": decision.diagnosis,
                                                            "attempts": attempts})
                return
            if action == "observe_again":
                observed += 1
                if observed > 2:
                    break
                self.sleep(3)
                result = self._call("get_playback_state", session_id)
                observation: dict[str, Any] = {"action": action,
                                                "result": "observed" if result.get("ok") else "unreadable"}
                if result.get("ok"):
                    provider = get_provider(provider_id)
                    snapshot = (result.get("data") or {}).get("snapshot")
                    feature = provider.feature_state(snapshot)
                    observation.update({"position_seconds": provider.time_of(snapshot),
                                        "paused": feature.get("paused") if feature else None,
                                        "media_error": self._safe_message(provider.player_error(snapshot)),
                                        "player_message": self._safe_message(provider.content_error(snapshot))})
                attempts.append(observation)
                self._report(incident_id, "diagnosing", {"attempts": attempts})
                continue
            if action == "retry_from_start" and not self.allow_from_start:
                self._report(incident_id, "needs_human", {"error": "action_not_allowed",
                                                            "attempts": attempts})
                return
            retry_count = sum(item["action"] in ("wait_then_retry_resume", "retry_from_start")
                              for item in attempts)
            if action not in ("wait_then_retry_resume", "retry_from_start") or retry_count >= self.max_attempts:
                break
            if action == "retry_from_start" and not get_provider(provider_id).seek:
                break
            stopped = self._call("stop_monitor", session_id, keep_browser_open=True)
            if not stopped.get("ok"):
                attempts.append({"action": "stop_monitor", "result": (stopped.get("error") or {}).get("code")})
                break
            self.sleep(decision.delay_seconds)
            if self.store.load().get("last_interruption", {}).get("incident_id") != incident_id:
                return
            if not self._identity(session_id, provider_id, profile):
                break
            self._report(incident_id, "acting", {"attempts": attempts})
            started = self._call("start_playback_monitor", session_id, 180,
                                 start_mode="from_start" if action == "retry_from_start" else "resume")
            code = (started.get("error") or {}).get("code")
            entry = {"action": action, "diagnosis": decision.diagnosis,
                     "result": "started" if started.get("ok") else str(code or "failed")}
            attempts.append(entry)
            self._report(incident_id, "verifying" if started.get("ok") else "diagnosing", {"attempts": attempts})
            if started.get("ok") and self._verify(session_id, provider_id):
                self._report(incident_id, "recovered", {"attempts": attempts})
                return
            if code in ("signed_out", "manual_selection_required", "play_trigger_not_found",
                        "url_not_for_provider", "invalid_url"):
                break
            entry["result"] = str(code or "playback_not_stable")
            self._report(incident_id, "diagnosing", {"attempts": attempts})
        self._report(incident_id, "needs_human", {"attempts": attempts,
                                                   "error": ("cancelled_by_user" if self._cancel.is_set() else
                                                             "retry_limit_or_unrecoverable")})
