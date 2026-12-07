"""播放记录状态（状态机重构第二步）：一条内容从起播到转移的全部记录状态。

monitor_tick 里原本散落在 worker 实例属性上的记录状态（content_id /
last_position / last_duration / stall_samples / paused_head_samples …）收编到
这里，与推导表（``playback_transitions.derive``）配合构成纯函数层：

- worker 持有一份 ``PlaybackRecord``，每拍把它与 ``TickObservation`` 一起交给
  ``derive``；``derive`` 返回**更新完毕的新副本**，本实例只由调用方（或对副本）更新；
- 换内容后的基线重置统一走 ``reset_for_content``，推导层绝不猜新基线；
- 本模块不 import playwright、不读时钟（monotonic 值由调用方传入）、不做任何 I/O。

aws 片尾候选机制（end_candidate_attempts）不在这里：那是 worker 的动作编排
状态，不属于「内容身份与位置」的记录。
"""

from __future__ import annotations

from dataclasses import dataclass

from vod_info import VodInfo, duration_usable


@dataclass
class PlaybackRecord:
    """一集内容从起播到转移的记录状态（可变；derive 只改副本，不改入参）。"""

    content_id: str | None = None
    """内容身份基线：``provider.content_identity`` 在起播快照上的值。

    只有 ``reset_for_content`` 会改它；推导层（identity 轴）只读它与新拍读数
    比对。None = 该站没有身份读数（aws 详情页 URL 不随集变化），内容变化
    只能走时长轴。
    """

    vod: VodInfo | None = None
    """起播基线的结构化坐标（``VodInfo``，frozen，副本间共享安全）。

    转移判定时「旧内容坐标」的唯一来源；derive 不更新它——换内容落定后由
    ``reset_for_content`` 换成新内容的起播读取结果。None = 起播时没读到
    （坐标轴证据就此不可用，不猜）。
    """

    last_position: float | None = None
    """本内容最近一次可信位置（秒）。

    更新规则（derive 内）：same_playing 的推进/「在走但不足步长」分支写、
    seek_back 重锚；transition_pending / same_paused / stalled_window /
    player_missing / navigating 等一律不动——暂停与读数空档不是位置证据。
    """

    last_duration: float | None = None
    """稳定时长基线（秒）：时长轴换内容判定的比对基准。

    只在 same_*（内容未变）且本拍时长可用（``duration_usable`` 剔 None /
    360000 / Inf）时刷新；内容变化拍与去抖拍**绝不**刷新——刷了就去掉了下一拍
    的漂移证据（aws「暂停 + 换时长」双拍去抖依赖连续两拍看到同一漂移）。
    起播与换内容时由 ``reset_for_content`` 建立。
    """

    best_position: float | None = None
    """见过的最好位置（秒）：非单调站点（monotonic_position=False）门控推进
    判定的基准（position ≥ best + progress_min_seconds）。

    用历史最好值而非 last_position：站点内容时间会小幅倒退（Disney+ 实测
    227.04 → 223.03），以 last_position 为门会把倒退后的回爬反复判成「推进」。
    seek_back 时与新 last_position 一起重锚——否则回看后永远够不着门槛，
    会被误报停滞（现行 monitor_tick 以 last_position 为门、靠重锚避开这点，
    这里以 best 为门、同样靠重锚保持等价）。单调站点不参与判定，仅随推进维护。
    """

    last_advance_at: float | None = None
    """最近一次判为「推进 / 合法暂停 / seek」的 monotonic 时钟值（调用方传入的轴）。

    None = 时钟未建立（首拍 / 重置后），窗口判定按「在窗口内」处理（与现行
    monitor_tick 的 within_window 语义一致）。stalled_window 的窗口起点；
    暂停也刷它（暂停是合法状态，不能当停滞累计）。
    """

    stall_samples: int = 0
    """连续「无法判在播」的拍数：navigating / player_missing / player_invisible /
    stalled_window 各 +1；推进、seek、合法暂停清零。

    是否升级 playback_stalled（STALL_SAMPLE_LIMIT / 窗口复核）由 worker 的
    既有路径决定，这里只计数。
    """

    paused_head_samples: int = 0
    """「暂停 + 换内容」双拍去抖计数（收编 monitor_tick paused 分支，实测 Prime
    片尾 autoplay 有时不起：下一集 paused t=0 停 4 分钟，而有的站点挂载后
    ~10 秒才自己起播，单拍不能下结论）。

    推导层规则：时长轴内容变化 + paused（正片可见）时 +1，≥2 才出转移结论
    （结论消耗时清零）；换内容证据消失（same_paused 且无变化）时清零。
    """

    media_position: float | None = None
    """上一拍元素时钟（秒）。只给「进度条属性钉住、元素时钟仍在走」的活性否决用。

    不是内容位置：Disney+ 的 ``currentTime`` 是当前 MSE 分段自己的钟，跳转后会从
    二十多秒重计，不能拿来判断片尾或恢复点。``None`` = 本拍没有单独的元素时钟
    （进度条没盖住内容位置，或该站不读进度条）。换内容时清掉。
    """

    paused_since: float | None = None
    """本次暂停首次被观测到的 monotonic 时钟值（与 last_advance_at 同一轴）。

    None = 当前不在暂停。**不能拿 last_advance_at 兼任**：暂停是合法状态，它在
    暂停期间每拍都被刷新，差值恒为 0。推导层只负责记账并在 same_paused 拍给出
    ``paused_seconds`` 证据；阈值（长暂停上报/中断）在 worker，纯层不读钟也不判时长。

    离开暂停拍清零（下一段暂停重新计时），``reset_for_content`` 同样清零——
    换了内容就无从判断「暂停多久」。
    """

    def reset_for_content(self, content_id: str | None, vod: VodInfo | None,
                          duration: float | None) -> None:
        """换内容后的基线重置（起播或转移接管落定后调用，就地修改）。

        位置 / 门控 / 时钟全部回到「未建立」：新内容的任何位置都不能沿用旧
        内容的基线，否则位置重置到 0 会被判成大回退（seek_back）或停滞。
        时长基线只接受可用值——占位 360000 / 非有限 / None 经
        ``duration_usable`` 归一为 None，起播读不到就先空着，绝不猜。
        """
        self.content_id = content_id
        self.vod = vod
        self.last_duration = duration_usable(duration)
        self.last_position = None
        self.best_position = None
        self.last_advance_at = None
        self.stall_samples = 0
        self.paused_head_samples = 0
        self.media_position = None
        self.paused_since = None
