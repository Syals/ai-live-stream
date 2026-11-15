"""连续单集：片尾切集的状态机（站点无关，Prime / Netflix 共用）。

不是对外接口，也不是 HTTP 层概念。它由 ``PlaybackWorker`` 持有，而 worker 跑在
exe 进程内（exe 入口是 ``agent/playback_http_service.py``），所以片尾采样里直接
推进，调用方不需要发任何命令。

页面动作（暂停、关播放器、点「下一集」、从集入口起播）留在站点模块
（``pv_episodes`` / ``netflix_episodes``）与 worker；这里只放能离线回归的部分：
状态迁移。

实测依据（Reacher，2026-11）：

- 人工在季页点集后 URL 不变（``/detail/<季 id>``），标题只有季号，所以 URL 本身
  不能直接反推集号；但集入口锚点 ``a[data-testid=episodes-playbutton]`` 的 ``href``
  就是该集 ``/detail/<集 id>``，因此「程序自己导航/落地的集 ID」是权威锚点；
- 顶部主按钮 ``[data-testid=dp-atf-play-button]`` 跟随「最近观看」变成
  ``Reanudar T1 E6``（实测 E4 已有进度时点 E6 仍正确），只能当回退判据；
- 入口的 ``t`` 查询参数与暂停位置对不上（``t=0`` vs 暂停 4.43s），不得拿它对账。

集身份识别规则在 ``pv_episodes.identify_episode``（Prime）与 URL 集 ID（Netflix）。
"""

from __future__ import annotations

from typing import Any


class EpisodeContinuity:
    """片尾切集的状态机：``ended`` → ``prepared``（就绪并暂停）或 ``blocked``（人工处理）。

    ``blocked`` 会保留到下一次 ``monitor/start`` 起播成功为止：切集失败后如果直接
    起播，就等于静默重播刚播完的那一集，比报错更糟。
    """

    def __init__(self) -> None:
        """初始态：没有集锚点，也没有待处理的片尾。"""
        self.anchor: dict[str, Any] | None = None
        self.ended = False
        self.prepared = False
        self.blocked: dict[str, Any] | None = None

    def note_episode_ended(self) -> None:
        """片尾被监控确认：下一次 monitor/start 前必须先切集。"""
        self.ended = True

    def note_advanced(self, anchor: dict[str, Any], *, paused: bool) -> None:
        """下一集已起播，本轮片尾的「必须先切集」需求就此收口。

        paused 表示已暂停在起点、等宿主下一次 ``monitor/start`` 续播；
        ``paused=False`` 是 start 内补做的切集（本次 start 会接着起播）。两种都清
        ``ended``：切集已经发生过，再留着它的话，这次 start 在切集之后失败
        （``page_navigating`` / 推进未确认等）时，宿主重试 start 会再切一集——静默跳集
        （disneyplus 没有 ``page_identity`` 的复位保护，挡不住）。
        """
        self.anchor = anchor
        self.prepared = paused
        self.ended = False
        self.blocked = None

    def note_blocked(self, code: str, details: dict[str, Any] | None = None) -> None:
        """切集失败：错误码原样带到下一次 monitor/start（人工事件由 worker 发）。"""
        self.blocked = {"code": code, "details": details or {}}

    def note_started(self) -> None:
        """monitor/start 已起播：本轮片尾切集收口。"""
        self.ended = False
        self.prepared = False
        self.blocked = None

    def reset(self) -> None:
        """会话关闭：清空全部切集状态。"""
        self.anchor = None
        self.ended = False
        self.prepared = False
        self.blocked = None

    def needs_advance(self) -> bool:
        """片尾已确认但下一集还没备好（被 stop 打断，或宿主直接 start）。"""
        return self.ended and not self.prepared

    def blocked_error(self) -> tuple[str, dict[str, Any]] | None:
        """上次切集的错误码；已经发过人工事件，这里只负责不静默重播本集。"""
        if self.blocked is None:
            return None
        return self.blocked["code"], self.blocked["details"]
