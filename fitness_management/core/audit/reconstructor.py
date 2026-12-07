"""第一段（Agent）：用模型补规则还原不了的那部分日志。

**它补的是什么，不补什么**

``events.reconstruct`` 已经能把绝大多数行还原出来了：``log_type`` 有规范值、
``content`` 里有「删除」「修改」这种关键词、对象名在词表里、编号带 ``#``。
它失败的只有两类：

1. ``action`` 落到 ``other`` —— 兜底文案（``新增课程：xxx`` 之外的怪写法）
   或者词表没覆盖的说法；
2. 对象类型和编号都没认出来 —— 新业务的中文叫法不在词表里。

模型只处理这两类。**能规则做的一律不送模型**，原因不是省钱，是稳定性：
``#90`` 这种数字用正则一次就对，送进模型反而会被丢掉（实测确实丢了）。

**为什么模型给的置信度不能用**

实测 deepseek-r1:7b 对「删除教练：#90」和「登录失败」给出相同的 0.8，
说明它是照抄 prompt 里的示例数字，不是在评估自己。所以这里统一按来源定权重
（读列 1.0 / 规则推断 0.85 / 模型补全 0.6），模型自报的数字直接丢弃。

**数字一定是规则补的**

模型输出的 ``target_id`` 只在前者为空时才被采纳，而且必须先过
:func:`llm.as_int`（它会拒绝 ``"admin"`` 这种）。之后不管模型填没填，
都用原文再做一次 ``#(\\d+)`` 匹配 —— 正则能拿到就一定用正则的结果。
"""
import logging
from typing import Optional

from . import llm
from .events import ACTIONS, AuditEvent, _CN_TARGET_TYPES, _HASH_ID, _TYPE_LABELS

logger = logging.getLogger(__name__)

# 模型可以输出的对象类型。target_type 用英文代号，和 events 里的写法保持一致。
TARGET_TYPES = tuple(sorted(set(_CN_TARGET_TYPES.values())))

# 模型不该输出 other —— 那等于「我也没认出来」，保留原值即可
_MODEL_ACTIONS = tuple(sorted(a for a in ACTIONS if a != "other"))

SYSTEM = """你是日志归一器。把中文操作日志转成结构化 JSON。
只输出 JSON，不要解释，不要 markdown 围栏。

{"items":[{"id":<整数>,"action":"<动作>","target_type":"<对象类型>","target_id":<整数或null>}]}

action 只能取：""" + ", ".join(_MODEL_ACTIONS) + """
target_type 只能取：""" + ", ".join(TARGET_TYPES) + """
target_id 只在原文出现明确数字编号时填，否则 null。
看不出来就填 other 和 unknown，不要猜。"""


# 这些动作天然没有操作对象，缺 target_type 不算盲区。
# 不排除的话，一份 376 行的真实日志里会有 44 行「进模型」（其实全是
# 「xxx 登录系统」「到店打卡」这类），模型给不出对象、也不该给 ——
# 白白花掉一次 14 秒的推理，还会把「正常无对象」误报成还原失败。
_NO_TARGET_ACTIONS = frozenset({"login", "login_fail", "logout", "password", "checkin"})


def _needs_model(event: AuditEvent) -> bool:
    """这条事件是否落在规则盲区里。"""
    if event.source == "column":
        return False  # 结构化列已经给了答案，模型没有增益
    if event.action == "other":
        return True
    if event.action in _NO_TARGET_ACTIONS:
        return False
    return not event.target_type and not event.target_id


def _build_prompt(batch: list) -> str:
    lines = [f'{e.log_id}|{e.content[:80]}' for e in batch]
    return "输入（id|内容）：\n" + "\n".join(lines) + "\n\n输出："


def _apply(event: AuditEvent, item: dict) -> bool:
    """把模型结果写回事件。返回是否真的改动了什么。

    校验按「宁可不要，也不要错的」原则：
    枚举外、类型不对、**原文里找不到依据**的一律丢弃，保留规则原来的结果。
    """
    changed = False
    content = event.content or ""

    action = llm.in_enum(item.get("action"), _MODEL_ACTIONS)
    if action and event.action == "other":
        event.action = action
        changed = True

    target_type = llm.in_enum(item.get("target_type"), TARGET_TYPES)
    if target_type and not event.target_type:
        # 「原文证伪」：模型给的对象类型，原文里必须真的出现了某个已知中文对象名。
        #
        # 实测 7B 在这里的准确率很低 ——「上架新套餐」猜 account、
        # 「调整课时包」猜 coach、「下架旧优惠券」猜 plan，全是凭上下文瞎蒙。
        # 名词到类型的映射本质上是查表，查表就该由词表做。
        # 所以这里只认「原文里确实提到了某类对象」的情况，
        # 其余宁可留空 —— 留空会在覆盖度里如实计数，猜错则会安静地污染下游统计。
        if any(label in content for label in _CN_TARGET_TYPES):
            event.target_type = target_type
            changed = True

    target_id = llm.as_int(item.get("target_id"))
    if target_id and not event.target_id:
        event.target_id = target_id
        changed = True

    if not changed:
        return False

    # 数字永远用正则再确认一遍：模型把「删除教练：#90」的编号丢掉过
    match = _HASH_ID.search(content)
    if match:
        event.target_id = int(match.group(1))

    event.source = "llm"
    event.confidence = 0.6  # 按来源定权重，不采纳模型自报的数字
    return True


def enrich(events: list, *, max_rows: Optional[int] = None) -> tuple[list, dict]:
    """就地补全事件，返回 (事件列表, 统计)。

    统计字段直接进覆盖度：
    ``candidates`` 落在盲区的行数、``unique`` 去重后的文案数
    （相同文案只问模型一次）、``filled`` 真补出来的行数、
    ``skipped`` 因为上限没送的行数、``nochange`` 模型给了但没带来变化的行数
    （含「输出被校验拒了」和「与现状一致」两种情况）、
    ``batches`` 实际调用次数、``tokens_in/out``、``ms``。

    模型不可用时返回 ``available=False`` 而不是抛异常 ——
    纯规则结果本身是有效的，只是覆盖度要如实写「未做模型补全」。
    """
    caps = llm.limits()
    limit = max_rows if max_rows is not None else caps["max_rows"]
    batch_size = max(1, caps["batch"])

    stats = {
        "available": False,
        "reason": "",
        "candidates": 0,
        "unique": 0,
        "filled": 0,
        "skipped": 0,
        "nochange": 0,
        "batches": 0,
        "ms": 0,
        "tokens_in": 0,
        "tokens_out": 0,
    }

    candidates = [event for event in events if _needs_model(event)]
    stats["candidates"] = len(candidates)
    if not candidates:
        stats["available"] = llm.enabled()
        return events, stats

    # 同一句文案只问一次模型。
    #
    # 这不是抠门，是真实数据的形状决定的：当前库 376 行里有 44 行落进盲区，
    # 但去重后只有 8 种文案（「xxx登录系统」「到店打卡」这类重复度极高）。
    # 逐行送模型要 6 批 × 20 秒，按文案送去重后 1 批就够。
    # 相同 content 的语义必然相同，回填是安全的 —— 注意这也意味着
    # 模型对某一句判断错了会同时污染这一组，所以校验比数量更重要。
    groups: dict = {}
    for event in candidates:
        groups.setdefault(event.content, []).append(event)
    unique_events = [group[0] for group in groups.values()]
    stats["unique"] = len(unique_events)

    ok, reason = llm.probe()
    if not ok:
        stats["reason"] = reason
        stats["skipped"] = len(candidates)
        return events, stats
    stats["available"] = True

    todo = unique_events[:limit]
    # 截断按「行」算，报出来的数字才对得上覆盖度
    stats["skipped"] = sum(len(groups[e.content]) for e in unique_events[limit:])
    if stats["skipped"]:
        logger.info("模型还原有上限，%d 行留在纯规则结果上", stats["skipped"])

    for start in range(0, len(todo), batch_size):
        batch = todo[start:start + batch_size]
        try:
            # 8 条 items 的 JSON 本身只要 300 token 左右，但推理模型会先花一大截在思考上；
            # 实测 900 时偶发截断，给到 1400 才稳
            result = llm.chat_json(SYSTEM, _build_prompt(batch), max_tokens=1400)
        except llm.LLMUnavailable as exc:
            # 连不上就整体停掉，不要每批都等一次超时
            stats["reason"] = str(exc)
            stats["skipped"] += sum(len(groups[e.content]) for e in todo[start:])
            stats["available"] = False
            break
        except llm.LLMBadOutput as exc:
            stats["nochange"] += sum(len(groups[e.content]) for e in batch)
            logger.info("一批日志还原失败：%s", exc)
            continue

        stats["batches"] += 1
        stats["ms"] += result.ms
        stats["tokens_in"] += result.tokens_in
        stats["tokens_out"] += result.tokens_out

        items = result.data.get("items")
        if not isinstance(items, list):
            stats["nochange"] += sum(len(groups[e.content]) for e in batch)
            continue

        # 按 log_id 对齐，不依赖模型保持顺序或条数
        by_id = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            key = llm.as_int(item.get("id"))
            if key:
                by_id[key] = item

        for representative in batch:
            item = by_id.get(representative.log_id)
            if item is None:
                stats["nochange"] += len(groups[representative.content])
                continue
            if not _apply(representative, item):
                stats["nochange"] += len(groups[representative.content])
                continue
            stats["filled"] += 1
            # 同文案的其余行照抄同一个结论
            for twin in groups[representative.content][1:]:
                if _apply(twin, item):
                    stats["filled"] += 1

    return events, stats


def describe_types() -> dict:
    """给文档/前端用的枚举说明。"""
    return {
        "actions": list(_MODEL_ACTIONS),
        "target_types": list(TARGET_TYPES),
        "labels": dict(_TYPE_LABELS),
    }
