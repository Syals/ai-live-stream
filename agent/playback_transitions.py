"""播放转移推导表（状态机重构第二步核心）：PlaybackRecord + TickObservation → Derivation。

把 monitor_tick 里散装的事后特判（_episode_replaced / _content_swap / 暂停去抖 /
seek 重锚 / 门控推进 / 停滞窗口）收编为一张封闭推导表。本模块是纯函数层：

- 不 import playwright、不读时钟（``obs.now`` 由调用方传入）、不做任何 I/O；
- ``derive`` 不修改入参 record，``Derivation.record`` 是本拍更新完毕的**新副本**
  （``dataclasses.replace``），因此「无 vod 快判 → 待定再补 vod_now 重判」的
  两阶段调用不会重复累计任何计数；
- 判据未知即 None，绝不猜：新内容事实读不到时返回 transition_pending，
  由调用方补读（重读 vod / 下一拍）后再判。

推导顺序（每步证据进 evidence，先命中先出，详见 ``derive``）：
  1 host_ok=False → page_left_domain（记录原样）；
  2 readable=False 且无换内容证据 → navigating（stall_samples+1）；
  3 内容变化检测（``content_changed``：identity 轴优先，时长轴次之）；
  4 内容变化：新内容事实读不到 → transition_pending；否则 paused 双拍去抖
    （仅时长轴语义、正片可见）→ 坐标证据 → 身份变化即换集（disneyplus）→
    完成证据 → 片头接管 → 兜底 content_replaced_mid；
    「换了另一部剧 + 旧内容已到片尾」判 series_changed_at_end（本剧没有下一集，
    站点播的是别的剧；只有剧级身份能力位打开的站点装配，见 series_identity）；
  5 内容未变：promo_playing（有限短时长，仅装配时长帽的站点）→
    episode_complete → player_missing → player_invisible →
    same_paused → seek_back / 推进判定（单调或门控）/ 窗口内 same_playing /
    stalled_window。

与现行 monitor_tick 的两处**有意**差异（详见各分支注释）：
- 片头接管的「旧集已播到中途」门槛由「位置 > 起播窗（60s）」放宽为「确实起播过
  （last_position > 0）」：2026-11-14 Netflix 实机事故里旧集只播到 30.78s，平台
  即自动切下一集——按 60s 门槛会把这次事故原样判回 content_replaced_mid，
  head_start_takeover=True 就失去意义；
- 门控推进的基准由 last_position 换成 best_position（见 PlaybackRecord 字段
  注释），seek_back 时一并重锚，判定只会更严不会更松。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

from playback_record import PlaybackRecord
from vod_info import VodInfo, duration_usable

# ---------------------------------------------------------------------------
# 常量：从 playback_worker 迁移语义、数值不变（注释为迁移依据的摘要）。
# ---------------------------------------------------------------------------

# 「站点自己切了集」的容差（秒）：Netflix 无缝连播实测在片尾前约 25 秒就切走，
# 所以「上一拍位置已接近片尾」要留余地，否则用户中途换片会被误判成切集。
EPISODE_END_WINDOW_SECONDS = 30.0
# 元素时钟比上一拍至少多走这么多，才算「还在播」。低于它的抖动不能推翻停滞。
# 与 worker 停滞复核的 0.5 秒同量级：5 秒采样下 1 倍播放大约走 5 秒，0.5 秒只排除噪声。
MEDIA_LIVENESS_SECONDS = 0.5
# 「换了一条内容、且新内容从片头起播」的位置门槛（秒）。
EPISODE_START_WINDOW_SECONDS = 60.0
# 时长变化超过这个量（秒）才算「换了内容」：播放器元数据会小幅收敛（旧值 1s 误报），
# 而相邻集时长差远大于 10 秒。
DURATION_DRIFT_SECONDS = 10.0
# 换集的长短约束：同剧相邻集时长相仿；HBO 起播瞬间的 360000s 占位元数据交它拦
# （2872 → 65 的 postplay 预览 ratio≈44 也被它拦下，预览护盾不在推导层另做）。
EPISODE_DURATION_MAX_RATIO = 2.0
# 位置回退超过这个量（秒）就算 seek/换源，必须重锚基线；Disney+ 实测内容时间
# 小幅倒退（303.01 → 300.0），jitter 不该重锚，而拖动/回开头都在几十秒以上。
POSITION_REWIND_SECONDS = 5.0

# ---------------------------------------------------------------------------
# Verdict 封闭集：derive 只可能返回这些字符串之一。
# ---------------------------------------------------------------------------

VERDICT_PAGE_LEFT_DOMAIN = "page_left_domain"
VERDICT_NAVIGATING = "navigating"
VERDICT_PLAYER_MISSING = "player_missing"
VERDICT_PLAYER_INVISIBLE = "player_invisible"
VERDICT_EPISODE_COMPLETE = "episode_complete"
VERDICT_EPISODE_ADVANCED = "episode_advanced"
VERDICT_SERIES_CHANGED_AT_END = "series_changed_at_end"
VERDICT_EPISODE_ADVANCED_BY_COORDINATES = "episode_advanced_by_coordinates"
VERDICT_EPISODE_REPLACED_HEAD = "episode_replaced_head"
VERDICT_CONTENT_REPLACED_MID = "content_replaced_mid"
VERDICT_TRANSITION_PENDING = "transition_pending"
VERDICT_PROMO_PLAYING = "promo_playing"
VERDICT_SAME_PLAYING = "same_playing"
VERDICT_SAME_PAUSED = "same_paused"
VERDICT_SEEK_BACK = "seek_back"
VERDICT_STALLED_WINDOW = "stalled_window"

VERDICTS = (
    VERDICT_PAGE_LEFT_DOMAIN,
    VERDICT_NAVIGATING,
    VERDICT_PLAYER_MISSING,
    VERDICT_PLAYER_INVISIBLE,
    VERDICT_EPISODE_COMPLETE,
    VERDICT_EPISODE_ADVANCED,
    VERDICT_SERIES_CHANGED_AT_END,
    VERDICT_EPISODE_ADVANCED_BY_COORDINATES,
    VERDICT_EPISODE_REPLACED_HEAD,
    VERDICT_CONTENT_REPLACED_MID,
    VERDICT_TRANSITION_PENDING,
    VERDICT_PROMO_PLAYING,
    VERDICT_SAME_PLAYING,
    VERDICT_SAME_PAUSED,
    VERDICT_SEEK_BACK,
    VERDICT_STALLED_WINDOW,
)


@dataclass(frozen=True)
class TransitionCaps:
    """站点差异入参（worker 从 ``Provider`` 装配），推导表的全部可调门槛。"""

    has_identity: bool
    """provider 是否装配 content_identity。推导本身看的是 record.content_id /
    obs.identity 的**值**（None 即不可用）；本字段只描述装配，供 worker/日志。"""

    monotonic_position: bool
    """位置读数是否单调可信（True=严格递增判推进；False=门控判推进）。"""

    head_start_takeover: bool
    """窗口外换内容接管：新内容从片头起播时按切集接管而非判中断
    （netflix / disneyplus True，aws False——它有季页清单确认链，语义更强）。"""

    end_window: float = EPISODE_END_WINDOW_SECONDS
    """片尾窗口（秒）：上一拍位置进入该窗口后的换内容算「播完切集」。"""

    start_window: float = EPISODE_START_WINDOW_SECONDS
    """片头窗口（秒）：新内容位置 ≤ 此值视为「从片头起播」。"""

    drift_seconds: float = DURATION_DRIFT_SECONDS
    """时长漂移门槛（秒）：|新时长 − 基线| > 此值才构成时长轴换内容证据。"""

    duration_ratio_cap: float = EPISODE_DURATION_MAX_RATIO
    """时长比值帽：max/min > 此值不算换内容（占位元数据 / postplay 预览护盾）。"""

    rewind_seconds: float = POSITION_REWIND_SECONDS
    """位置回退门槛（秒）：超过即 seek_back 并重锚，jitter 不重锚。"""

    progress_min_seconds: float = 2.0
    """非单调站点判定推进所需的最小前进量（秒），基准是 best_position。"""

    stall_window_seconds: float = 30.0
    """停滞判定时间窗（秒）：last_advance_at 距 now 超过它且无推进 → stalled_window。"""

    promo_max_duration_seconds: float | None = None
    """非正片时长帽（秒）：feature 时长有限且低于它 ⇒ 在播的是预告/广告拼播
    （verdict=promo_playing，交人工）。**Disney+ 不装配**（2026-11-22 重新取证）：
    它的元素 ``duration`` 是 MSE 分段（25-68 秒、随分段增长），不是整集；
    整集时长在站点进度条 ``aria-valuemax``。None = 不启用。"""

    identity_change_confirms_advance: bool = False
    """身份轴变化本身即换集（disneyplus：播放页 URL 的 uuid 就是集身份）。

    True 时 identity 变化直接判 ``episode_advanced``，不再等位置/时长读完——站点
    换集时新内容可能还没挂上播放器（位置/时长都读不到），而 URL 在同一拍就变了。
    坐标证据（vod_reader）仍优先：它能区分「邻接的下一集」与「换了另一部剧」。
    代价：用户手动切到另一部剧也会被当成切集接管（与 head_start_takeover 同一取舍）。
    """

    series_identity: bool = False
    """``vod_reader`` 的 ``series_title`` 可当剧级身份判据（disneyplus 实机）。

    Disney+ 的季/集号只在播放器标题栏里，换内容那一刻控件常已收起；而
    ``document.title`` 在同一拍就是新剧名（2026-11-22 ``D:/look``：站点从
    ``The Beauty`` S1E11 自动跳到 ``American Horror Story``）。开启后：
    - 坐标不可用时用剧名区分「同剧下一集」与「换剧」（``series_relation``）；
    - 换剧且旧内容已到片尾 → ``series_changed_at_end``（不是切集，是剧到此为止）。
    aws/netflix 不装配：前者走季页清单确认链，后者的标题原文含集号（不能整串比）。
    """

    end_tail_ratio: float | None = None
    """时长轴换内容且新内容从片头起播时，允许旧集以播放比例补足完成证据。"""


@dataclass(frozen=True)
class TickObservation:
    """一拍监控的全部观测输入：快照的纯数据投影（worker 从 provider 读出填入）。

    readable=False 只表示「本次读取本身失败」（导航/上下文销毁）；
    「读到了但字段未知」是 readable=True + 字段 None，两者严格区分（vod_info 规矩 5）。
    """

    host_ok: bool
    """页面是否仍在 provider 域名内（host_belongs_to）。"""

    readable: bool
    """快照是否可读（provider.snapshot_unreadable 的反义）。"""

    identity: str | None = None
    """本拍 content_identity 读数（None = 无读数或该站不支持）。"""

    position: float | None = None
    """本拍位置（provider.time_of），未知即 None。"""

    duration: float | None = None
    """本拍正片时长（provider.duration_of）；占位 360000 / Inf 由推导层归一剔除。"""

    paused: bool = False
    ended: bool = False
    size: str | None = None
    """正片 DOM 尺寸标记："0x0" 表示正片已被收起（Prime 实测）；None=无标记。"""

    feature_present: bool = True
    """feature_state 是否非 None（正片播放器 DOM 是否在）。"""

    media_position: float | None = None
    """元素时钟（秒）。仅当内容位置被站点进度条替换时填写，供活性否决。

    进度条的 ``aria-valuenow`` 可以钉在拖动落点上，而 ``<video>.currentTime``
    仍按 1 倍前进。这个字段不参与片尾、回退或恢复点，只用来判断「是不是还在播」。
    """

    now: float = 0.0
    """本拍 monotonic 时钟值——调用方传入，本层绝不自己读钟。"""

    vod_now: VodInfo | None = None
    """转移判定时重读的结构化播放信息（两阶段用法：快判可缺省 None）。"""


@dataclass
class Derivation:
    """单拍推导结果：verdict + 有界证据 + 更新完毕的记录副本。"""

    verdict: str
    """VERDICTS 之一（封闭集）。"""

    record: PlaybackRecord
    """本拍后的 PlaybackRecord（新副本，入参未被修改）：位置/基线/计数已更新完。
    转移类 verdict（episode_advanced 等）**不**重置基线——旧内容事实保留给
    worker 收口，换内容由 worker 调 reset_for_content 重建。"""

    evidence: dict[str, Any] = field(default_factory=dict)
    """判据证据：命中的窗口值 / 坐标关系 / 时长漂移量 / 回退量等，体积有界
    （每条只有标量，无对象树）。"""


def content_changed(record: PlaybackRecord, obs: TickObservation,
                    caps: TransitionCaps) -> tuple[bool, dict[str, Any]]:
    """内容变化检测（推导步骤 3，单独可测）：identity 轴优先，时长轴次之。

    - identity 轴：record.content_id 与 obs.identity 均非 None 且不等（收编
      monitor_tick 的 current_id != content_id 判据）；
    - 时长轴（identity 轴未触发时）：两侧时长均可用（duration_usable 剔
      None/360000/Inf）、漂移 > drift_seconds、且 max/min ≤ duration_ratio_cap
      （收编 _content_swap 三态判据的检测部分）。

    返回 (是否变化, 证据片段)；比值帽拦下的漂移会带 blocked="ratio_cap" 片段
    （postplay 预览 2872→65 的实测形态，feature 播放门槛在 worker 拦，不在这处理）。
    """
    if (record.content_id is not None and obs.identity is not None
            and obs.identity != record.content_id):
        return True, {"axis": "identity", "was": record.content_id, "now": obs.identity}
    new_duration = duration_usable(obs.duration)
    base_duration = duration_usable(record.last_duration)
    if new_duration is not None and base_duration is not None:
        drift = abs(new_duration - base_duration)
        if drift > caps.drift_seconds:
            smaller = max(1.0, min(new_duration, base_duration))
            ratio = max(new_duration, base_duration) / smaller
            fragment = {"axis": "duration", "was": base_duration, "now": new_duration,
                        "drift": round(drift, 3), "ratio": round(ratio, 3)}
            if ratio <= caps.duration_ratio_cap:
                return True, fragment
            return False, {**fragment, "blocked": "ratio_cap"}
    return False, {}


def completion_evidence(record: PlaybackRecord,
                        caps: TransitionCaps) -> dict[str, Any] | None:
    """完结证据（旧基线自比）：上一拍内容位置已进入片尾窗口。

    收编 ``_episode_replaced`` 的 near_end / ``_content_swap`` 的 "ended"：
    ``last_position ≥ last_duration − end_window``。位置或时长读不到时返回
    None（不猜）；返回片段只含标量，可直接进 evidence。
    """
    if record.last_position is None or record.last_duration is None:
        return None
    if record.last_position < record.last_duration - caps.end_window:
        return None
    return {"last_position": record.last_position,
            "last_duration": record.last_duration,
            "end_window": caps.end_window}


def coordinates_adjacent(old_season: int | None, old_episode: int | None,
                         new_season: int | None, new_episode: int | None) -> bool | None:
    """两套坐标是否「同剧邻接」（同季 E+1 或跨季首集）。

    返回 True/False；任一坐标缺失返回 None（未知，不猜）。
    坐标邻接是「这是下一集」的强证据：worker 的落地剧名校验用它排除
    剧名装饰差异造成的误判（同季 E+1 / 跨季首集不比较剧名）。
    """
    if None in (old_season, old_episode, new_season, new_episode):
        return None
    return bool(
        (new_season == old_season and new_episode == old_episode + 1)
        or (new_season == old_season + 1 and new_episode == 1))


def series_relation(old: VodInfo | None,
                    new: VodInfo | None) -> dict[str, Any] | None:
    """剧级关系（只比剧名）：坐标不可用时识别「换剧」的唯一手段。

    Disney+ 的季/集号只在播放器标题栏里，换集/换剧那一刻控件常已收起
    （2026-11-22 ``D:/look``：The Beauty S1E11 → American Horror Story 时
    ``coordinates_known()=False``），而 ``document.title`` 在同一拍就是新剧名。
    因此这里只做**相等性**比较、不做语义解析：任一侧剧名为空就返回 None
    （与 vod_info 规矩 5 一致，不把未知当同剧）。
    """
    if old is None or new is None:
        return None
    if not old.series_title or not new.series_title:
        return None
    different = old.series_title != new.series_title
    return {"old_series": old.series_title, "new_series": new.series_title,
            "relation": "different_series" if different else "same_series",
            "different": different}


def coordinate_relation(old: VodInfo | None,
                        new: VodInfo | None) -> dict[str, Any] | None:
    """结构化坐标比对：可判定时返回关系证据；坐标或剧名不完整返回 None（不猜）。

    剧名未知（None/空串）不能当「同剧」——与 vod_info 的规矩一致：文案缺失
    不做身份判据。返回片段含 relation 与 adjacent（邻接 = 同季集号+1，或
    跨季 season+1 且 episode=1）。
    """
    if old is None or new is None:
        return None
    if not old.coordinates_known() or not new.coordinates_known():
        return None
    if not old.series_title or not new.series_title:
        return None
    payload: dict[str, Any] = {
        "old": {"series": old.series_title, "season": old.season, "episode": old.episode},
        "new": {"series": new.series_title, "season": new.season, "episode": new.episode},
    }
    if old.series_title != new.series_title:
        payload.update(relation="different_series", adjacent=False)
    elif coordinates_adjacent(old.season, old.episode, new.season, new.episode):
        relation = "next_episode" if new.season == old.season \
            else "next_season_first_episode"
        payload.update(relation=relation, adjacent=True)
    else:
        payload.update(relation="non_adjacent_same_series", adjacent=False)
    return payload


def derive(record: PlaybackRecord, obs: TickObservation,
           caps: TransitionCaps) -> Derivation:
    """单拍推导（纯函数，不改入参 record）。顺序与语义见模块 docstring。"""
    if not obs.host_ok:
        # 步骤 1：页面已离开 provider 域名——记录原样返回（worker 走 page_navigated）。
        return Derivation(VERDICT_PAGE_LEFT_DOMAIN, replace(record),
                          {"host_ok": False})

    changed, fragment = content_changed(record, obs, caps)
    if not obs.readable and not changed:
        # 步骤 2：读取本身失败（导航/上下文销毁）。identity 读不到不算变——
        # 换内容证据只认 identity 轴的差异或时长轴的漂移，两者都需要可读读数。
        rec = replace(record)
        rec.stall_samples += 1
        return Derivation(VERDICT_NAVIGATING, rec,
                          {"readable": False, "stall_samples": rec.stall_samples})

    if not changed:
        return _derive_unchanged_content(record, obs, caps)

    evidence: dict[str, Any] = {"content_change": fragment}
    relation = coordinate_relation(record.vod, obs.vod_now)
    # 剧级关系（只比剧名）：只有声明了 series_identity 的站点参与——它与坐标证据
    # 是两条独立来源，坐标读不到时它仍能区分「同剧下一集」与「换了另一部剧」。
    series = series_relation(record.vod, obs.vod_now) if caps.series_identity else None
    # a0. 身份即集身份（disneyplus）：播放页 URL 的 uuid 变了就确认换集，
    # 不再等位置/时长补齐（站点换集瞬间新内容常常还挂不上播放器）。
    # 坐标证据可用时不抢判（relation 交给后面的坐标分支，它能区分邻集与换剧）。
    if (caps.identity_change_confirms_advance and fragment.get("axis") == "identity"
            and relation is None):
        evidence["identity_change"] = {"was": record.content_id, "now": obs.identity}
        if series is not None and series["different"]:
            # 换了另一部剧：已到片尾 ⇒ 本剧到此为止（站点在季末自动播推荐剧）；
            # 没到片尾 ⇒ 人工换片/异常，按换片中断交 worker 处理。
            evidence["series"] = series
            completion = completion_evidence(record, caps)
            if completion is not None:
                evidence["completion"] = completion
                return Derivation(VERDICT_SERIES_CHANGED_AT_END, replace(record), evidence)
            evidence["fallback"] = "different_series_before_the_end"
            return Derivation(VERDICT_CONTENT_REPLACED_MID, replace(record), evidence)
        return Derivation(VERDICT_EPISODE_ADVANCED, replace(record), evidence)
    # 步骤 4 前置：新内容事实一条都读不到（位置/时长 None 且坐标不可比对）时
    # 绝不下结论——transition_pending，不动基线，worker 补读 vod/下一拍再判。
    if (obs.position is None and obs.duration is None and relation is None):
        missing = [name for name, value in (("position", obs.position),
                                            ("duration", obs.duration)) if value is None]
        missing.append("vod_now")
        evidence["missing"] = missing
        return Derivation(VERDICT_TRANSITION_PENDING, replace(record),
                          evidence)

    rec = replace(record)
    # 暂停去抖（收编 monitor_tick paused 分支）：只对时长轴证据 + 正片可见 +
    # paused 生效——identity 轴在现行代码里先于 feature 检查、立即出结论；
    # 0x0 分支（正片被收起）也不去抖。连续两拍才动，否则 same_paused 收拍。
    if (obs.paused and obs.feature_present and obs.size != "0x0"
            and fragment.get("axis") == "duration"):
        rec.paused_head_samples += 1
        if rec.paused_head_samples < 2:
            rec.stall_samples = 0
            rec.last_advance_at = obs.now
            evidence["paused_debounce"] = {"samples": rec.paused_head_samples}
            return Derivation(VERDICT_SAME_PAUSED, rec, evidence)
        rec.paused_head_samples = 0
        evidence["paused_debounce"] = {"samples": 2, "concluded": True}

    # a. 坐标证据（最高）：压倒完成证据与片头接管——同剧但集号不邻接（跳集）或
    # 不同剧，即使新内容在片头也判换片；邻接（同季+1 / 跨季首集）判切集。
    if relation is not None:
        evidence["coordinates"] = relation
        if caps.series_identity and relation["relation"] == "different_series":
            # 坐标已证明换剧；旧内容在片尾窗口内 ⇒ 季末/剧末（否则按换片中断）。
            completion = completion_evidence(record, caps)
            if completion is not None:
                evidence["completion"] = completion
                return Derivation(VERDICT_SERIES_CHANGED_AT_END, rec, evidence)
        verdict = (VERDICT_EPISODE_ADVANCED_BY_COORDINATES if relation["adjacent"]
                   else VERDICT_CONTENT_REPLACED_MID)
        return Derivation(verdict, rec, evidence)

    # b. 完成证据（收编 _episode_replaced 的 near_end / _content_swap 的 "ended"：
    # 均为旧基线自比——last_position ≥ last_duration − end_window）。
    completion = completion_evidence(record, caps)
    if completion is not None:
        evidence["completion"] = completion
        return Derivation(VERDICT_EPISODE_ADVANCED, rec, evidence)

    # Prime 的时长轴换集可能早于固定窗口。旧集在尾部且新内容从片头起播时，
    # 不让详情页可能仍指向旧集的 hero 覆盖这组播放侧证据。
    if fragment["axis"] == "duration" and caps.end_tail_ratio is not None:
        old_duration = fragment["was"]  # content_changed 已排除未知时长及占位值
        if (record.last_position is not None
                and record.last_position >= old_duration * caps.end_tail_ratio
                and obs.position is not None and 0 <= obs.position <= caps.start_window):
            evidence["completion"] = {
                "last_position": record.last_position, "last_duration": old_duration,
                "end_tail_ratio": caps.end_tail_ratio,
                "position": obs.position, "start_window": caps.start_window,
            }
            return Derivation(VERDICT_EPISODE_ADVANCED, rec, evidence)

    # c. 片头接管（caps.head_start_takeover 且旧集无完成证据——b 已先判）。
    # 「本集确实起播过」的门槛取 last_position > 0 而非 > start_window：
    # 2026-11-14 Netflix 实机事故旧集只播到 30.78s 平台即切集，60s 门槛会把
    # 该事故判回中断（head_start_takeover 的立项目的就是它），见模块 docstring。
    if (caps.head_start_takeover and obs.position is not None
            and obs.position <= caps.start_window
            and record.last_position is not None and record.last_position > 0):
        evidence["head_start"] = {"position": obs.position,
                                  "start_window": caps.start_window,
                                  "last_position": record.last_position}
        return Derivation(VERDICT_EPISODE_REPLACED_HEAD, rec, evidence)

    # d. 兜底：换了内容但没有任何强证据——按换片交给 worker（aws 走清单确认链）。
    evidence["fallback"] = "no_coordinates_no_completion_no_head_evidence"
    return Derivation(VERDICT_CONTENT_REPLACED_MID, rec, evidence)


def _media_clock_advanced(record: PlaybackRecord, obs: TickObservation) -> bool:
    """元素时钟相对上一拍是否真的往前走。

    用入参 ``record`` 的旧值，不用本拍副本：副本在进入推导时已经写下新读数。
    倒退（MSE 换源后从二十多秒重计）不是在播证据，不刷新停滞窗口。
    """
    previous = record.media_position
    current = obs.media_position
    if previous is None or current is None or obs.paused:
        return False
    return current >= previous + MEDIA_LIVENESS_SECONDS


def _derive_unchanged_content(record: PlaybackRecord, obs: TickObservation,
                              caps: TransitionCaps) -> Derivation:
    """步骤 5：内容没变——播放器状态与位置推导（收编 monitor_tick 后半段）。"""
    evidence: dict[str, Any] = {}
    rec = replace(record)
    if obs.media_position is not None:
        rec.media_position = obs.media_position
    if not obs.paused:
        # 离开暂停：暂停时钟归零（下一段暂停重新计时）。不能拿 last_advance_at 兼任——
        # 它在暂停期间每拍都被刷新（暂停是合法状态，不计停滞），差值恒为 0。
        rec.paused_since = None

    if caps.promo_max_duration_seconds is not None:
        usable = duration_usable(obs.duration)
        if usable is not None and usable < caps.promo_max_duration_seconds:
            # 在播的不是正片：有限短时长只在装配了该帽的站点上判（Disney+ 已撤销，
            # 元素 duration 是 MSE 分段）。优先于完成/推进判定——预告播到自己的末尾
            # 不能当本集片尾（episode_complete），它的位置推进也不能当正常在播。
            # 记录不动基线，终态处置（人工介入）由 worker 收口。
            evidence["promo"] = {"duration": usable,
                                 "threshold": caps.promo_max_duration_seconds,
                                 "paused": obs.paused}
            return Derivation(VERDICT_PROMO_PLAYING, rec, evidence)

    # 播完：ended 标记，或位置到达时长（duration>0 防除零/占位）。按任务书顺序
    # 先于 player_missing / paused 判（现行 paused 分支不查位置到尾，属有意差异）。
    reached_end = obs.ended
    if (not reached_end and obs.position is not None and obs.duration is not None
            and obs.duration > 0 and obs.position >= obs.duration - 1):
        reached_end = True
        evidence["position_at_duration"] = {"position": obs.position,
                                            "duration": obs.duration}
    if reached_end:
        evidence["ended"] = obs.ended
        return Derivation(VERDICT_EPISODE_COMPLETE, rec, evidence)

    if not obs.feature_present:
        # 正片 DOM 不在：只计停滞拍，是否升级留给 worker（收编 feature None 分支）。
        rec.stall_samples += 1
        evidence["feature_present"] = False
        return Derivation(VERDICT_PLAYER_MISSING, rec, evidence)
    if obs.size == "0x0":
        # 正片被收起（Prime 片尾外观）：只计停滞拍（收编 0x0 分支的收尾计数）。
        rec.stall_samples += 1
        evidence["size"] = "0x0"
        return Derivation(VERDICT_PLAYER_INVISIBLE, rec, evidence)

    usable_duration = duration_usable(obs.duration)
    if obs.paused:
        # 暂停是合法状态：清停滞、刷时钟（否则用户暂停超窗会被误报 interrupted，
        # Chrome 上 paused 实测可靠）。换内容证据消失时同步清去抖计数（收编现行）。
        rec.stall_samples = 0
        rec.last_advance_at = obs.now
        rec.paused_head_samples = 0
        if usable_duration is not None:
            rec.last_duration = usable_duration
        # 暂停起点只记第一次：paused_seconds 是「已经暂停多久」，阈值判据在 worker。
        if rec.paused_since is None:
            rec.paused_since = obs.now
        evidence["paused"] = True
        evidence["paused_seconds"] = round(max(0.0, obs.now - rec.paused_since), 3)
        return Derivation(VERDICT_SAME_PAUSED, rec, evidence)

    position, now = obs.position, obs.now
    if (position is not None and rec.last_position is not None
            and position < rec.last_position - caps.rewind_seconds):
        # 明显回退 = 同一条内容上的 seek：重锚 last_position 与 best_position、
        # 清停滞、仍算推进，否则「回退后正常播放」会被一路逼成假 stalled
        # （收编现行；best 一并重锚的原因见 PlaybackRecord.best_position 注释）。
        evidence["seek_back"] = {"position": position,
                                 "last_position": rec.last_position,
                                 "rewind_seconds": caps.rewind_seconds}
        rec.last_position = position
        rec.best_position = position
        rec.last_advance_at = now
        rec.stall_samples = 0
        return Derivation(VERDICT_SEEK_BACK, rec, evidence)

    # 推进判定：单调站点严格递增（> last + 0.1）；门控站点比历史最好多走一步
    # （≥ best + progress_min_seconds）。首见位置（基线 None）即算推进（收编现行）。
    if position is None:
        advanced = False
    elif caps.monotonic_position:
        advanced = rec.last_position is None or position > rec.last_position + 0.1
    else:
        advanced = (rec.best_position is None
                    or position >= rec.best_position + caps.progress_min_seconds)
    within_window = rec.last_advance_at is None or (
        now - rec.last_advance_at < caps.stall_window_seconds)

    if advanced:
        verdict = VERDICT_SAME_PLAYING
        evidence["advanced"] = {"mode": "monotonic" if caps.monotonic_position else "gated",
                                "position": position}
        rec.last_position = position
        rec.last_advance_at = now
        rec.stall_samples = 0
    elif position is not None and (rec.last_position is None or position > rec.last_position):
        # 在走但不够一个判定步长：更新记录值，仍算在播（收编现行）。
        verdict = VERDICT_SAME_PLAYING
        evidence["moving_below_step"] = {"position": position}
        rec.last_position = position
    elif within_window:
        verdict = VERDICT_SAME_PLAYING
        evidence["within_window"] = True
    else:
        verdict = VERDICT_STALLED_WINDOW
        rec.stall_samples += 1
        evidence["stalled_window"] = {
            "since_advance": now - rec.last_advance_at,
            "stall_window_seconds": caps.stall_window_seconds,
            "stall_samples": rec.stall_samples}
    if _media_clock_advanced(record, obs):
        # 内容位置仍是进度条属性。元素时钟连续往前走只说明还在播，把停滞窗口
        # 重新锚到这一拍，避免属性钉死时把正常播放报成 playback_stalled。
        evidence["media_liveness"] = {
            "media_position": obs.media_position,
            "previous": record.media_position,
        }
        rec.last_advance_at = now
        rec.stall_samples = 0
        verdict = VERDICT_SAME_PLAYING
    if position is not None and (rec.best_position is None or position > rec.best_position):
        rec.best_position = position

    # 时长基线只在 same_* 刷新（收编现行 playing 分支的 if duration is not None；
    # 变化拍/去抖拍在上面就 return 了，不会把漂移证据刷掉）。
    if verdict == VERDICT_SAME_PLAYING and usable_duration is not None:
        rec.last_duration = usable_duration
    return Derivation(verdict, rec, evidence)


__all__ = [
    "EPISODE_END_WINDOW_SECONDS", "EPISODE_START_WINDOW_SECONDS",
    "MEDIA_LIVENESS_SECONDS",
    "DURATION_DRIFT_SECONDS", "EPISODE_DURATION_MAX_RATIO",
    "POSITION_REWIND_SECONDS", "VERDICTS",
    "PlaybackRecord", "TransitionCaps", "TickObservation", "Derivation",
    "completion_evidence", "coordinates_adjacent", "series_relation",
    "content_changed", "coordinate_relation", "derive",
]
