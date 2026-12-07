"""第二段：把散落的事件归并成「一次操作批次」。

单条日志看不出问题。真正值得报的形态都是**成串**的：

    09:12:03  删除教练：#90
    09:12:41  删除教练：#91
    09:13:10  删除教练：#92
    09:13:55  删除教练：#93

四条分开看，每条都合法（管理员本来就有删除权限）；连起来看，这是
「有人在清表」。所以异常判定必须在「批次」这一层做，而不是逐行。

归并规则刻意简单、可解释：

* 同一个操作人，按时间排序；
* 相邻两条间隔超过 ``BURST_GAP_MINUTES`` 就切开 —— 中午删一个、下午删一个
  是两件事，不该被算成「连续删除」；
* 一个批次最长 ``BURST_MAX_SPAN_MINUTES``，超了就另起一批。防止一个人
  一整天每隔 9 分钟操作一次，最后被攒成一个「超大批次」。

阈值写在这里而不是做成配置项：它们要和测试里的用例对得上，
一旦可配置，回归就变成「改配置就绿」。真要调，改常量并同步用例。

这一层**不判断好坏**，也不碰数据库 —— 纯函数，输入输出都是普通对象，
所以可以用一段构造好的事件直接断言批次边界，不需要起服务。
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .events import target_text

BURST_GAP_MINUTES = 10
BURST_MAX_SPAN_MINUTES = 60


@dataclass
class Burst:
    """一个操作人在一段时间内的连续操作。"""

    actor: str
    role: str
    start: datetime
    end: datetime
    events: list = field(default_factory=list)

    @property
    def actions(self) -> set:
        return {event.action for event in self.events}

    @property
    def targets(self) -> list:
        """批次里被点名的对象，形如 ``教练#90``。去重后保持出现顺序。

        没有编号的对象（比如「修改教练：第二」只有名字）不进这个列表：
        写 ``教练#`` 只会让人以为编号丢了。
        """
        seen = []
        for event in self.events:
            if not event.target_id:
                continue
            key = target_text(event.target_type, event.target_id)
            if key and key not in seen:
                seen.append(key)
        return seen

    @property
    def minutes(self) -> int:
        return max(0, int((self.end - self.start).total_seconds() // 60))

    def count(self, *actions: str) -> int:
        return sum(1 for event in self.events if event.action in actions)

    def denied(self) -> list:
        return [event for event in self.events if event.result == "denied"]

    def as_dict(self) -> dict:
        return {
            "actor": self.actor,
            "role": self.role,
            "start": self.start.strftime("%Y-%m-%d %H:%M:%S"),
            "end": self.end.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(self.events),
            "actions": sorted(self.actions),
            "targets": self.targets,
        }


def correlate(
    events: list,
    gap_minutes: int = BURST_GAP_MINUTES,
    max_span_minutes: int = BURST_MAX_SPAN_MINUTES,
) -> list:
    """事件 → 操作批次。按操作人分组、按时间切段。

    返回的批次按开始时间正序，方便报告从头读到尾。
    """
    if not events:
        return []

    gap = timedelta(minutes=gap_minutes)
    max_span = timedelta(minutes=max_span_minutes)

    by_actor: dict[str, list] = {}
    for event in events:
        if not event.actor:
            # 认不出操作人的行（历史数据里 role 为空的那些）不参与批次归并：
            # 塞给任何人都可能造成冤案，留给覆盖度去说明。
            continue
        by_actor.setdefault(event.actor, []).append(event)

    bursts: list[Burst] = []
    for actor, items in by_actor.items():
        items.sort(key=lambda e: (e.at or datetime.min, e.log_id))
        current: Optional[Burst] = None
        for event in items:
            at = event.at or datetime.min
            if current is None:
                current = Burst(actor=actor, role=event.role, start=at, end=at, events=[event])
                continue

            too_far = (at - current.end) > gap
            too_long = (at - current.start) > max_span
            if too_far or too_long:
                bursts.append(current)
                current = Burst(actor=actor, role=event.role, start=at, end=at, events=[event])
            else:
                current.end = at
                current.events.append(event)
                # 同一批里如果有更明确的身份，以它为准（历史行 role 可能为空）
                current.role = current.role or event.role

        if current is not None:
            bursts.append(current)

    bursts.sort(key=lambda b: (b.start, b.actor))
    return bursts
