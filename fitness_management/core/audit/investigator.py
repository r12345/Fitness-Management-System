"""取证段（Agent）：模型自己决定「这条结论还需要看什么」。

前四段里，模型的角色都是「把已有材料变成另一种形式」（文本→结构、事实→叙述）。
这一段不一样：**它要做一个动作选择** —— 基于当前证据，判断还缺什么背景，
然后调用对应的探测工具。这是这条链路里唯一存在「下一步做什么」的决定。

**能探测什么**

三个工具，都只在已读入的事件集合里筛，不查库：

* ``actor_context``：该操作人前后 30 分钟的其他操作。
  用来回答「他平时也这么干吗」——如果前后也在改教练，这批删除可能是例行整理。
* ``peer_context``：同一时间窗内**其他人**的同类操作。
  用来回答「别人也这样吗」——如果同一时段三个前台都在删，那是集体操作；
  只有一个人在删，才值得问。
* ``target_history``：对该对象的既往操作。
  用来回答「第一次动它还是反复动」——反复动同一批对象和一次性删一批，
  性质完全不同。

这三个问题的共同点：**答案就在手边，但要不要看取决于人在不在疑**。
把它交给模型，是因为「需不需要更多背景」本质上是个开放判断，
写成 if-else 只会变成又一套阈值。

**为什么只做一轮**

本地 7B 的多轮工具调用实测很不稳（第二步开始就丢格式、反复请求同一工具）。
而这条链路的价值在于「把明显相关的背景补上」，一轮足够 ——
三个工具的信息在第一次调用后就被完整回灌了，再问一轮只是重新组织同一批事实。
所以这里明确是「单轮决策 + 上限 2 个探测」，而不是多轮 Agent 循环。
真要上多轮，应该换云端的 function calling，而不是让 7B 硬撑。
"""
import logging
from typing import Optional

from fitness_management.core.config import settings

from . import llm
from .events import AuditEvent, target_text
from .rules import Finding

logger = logging.getLogger(__name__)

TOOLS = ("actor_context", "peer_context", "target_history")

TOOL_DOC = """可用探测工具：
- actor_context：该操作人前后 30 分钟的其他操作
- peer_context：同一时间窗内其他人在做同类操作吗
- target_history：对该对象的既往操作"""

SYSTEM = """你在判断一条审计结论是否缺少必要背景。
只输出 JSON，不要解释。

{"probes":["工具名"],"reason":"一句话"}

probes 可为空数组（表示现有证据已足够）。最多选 2 个。"""

# 证据窗口与上限。窗口取 30 分钟是因为 correlator 的批次上限是 60 分钟，
# 前后各 30 分钟刚好覆盖「同一件事」的边界。
CONTEXT_MINUTES = 30
MAX_PROBES = 2
# 一次探测最多补多少条证据：证据比结论长就没人看了
MAX_ADDED = 6


def _ts(event: AuditEvent):
    return event.at


def _actor_context(finding: Finding, events: list) -> list:
    burst = finding.burst
    if burst is None:
        return []
    low = burst.start.timestamp() - CONTEXT_MINUTES * 60
    high = burst.end.timestamp() + CONTEXT_MINUTES * 60
    inside = {id(e) for e in burst.events}
    picked = [
        e for e in events
        if e.actor == finding.subject
        and id(e) not in inside
        and low <= _ts(e).timestamp() <= high
    ]
    return picked[-MAX_ADDED:]


def _peer_context(finding: Finding, events: list) -> list:
    burst = finding.burst
    if burst is None:
        return []
    low, high = burst.start.timestamp(), burst.end.timestamp()
    picked = [
        e for e in events
        if e.actor != finding.subject
        and e.action in {"delete", "config"}
        and low <= _ts(e).timestamp() <= high
    ]
    return picked[-MAX_ADDED:]


def _target_history(finding: Finding, events: list) -> list:
    targets = {
        (item.get("target_type"), item.get("target_id"))
        for item in (finding.evidence or [])
        if item.get("log_id")
    }
    targets = {t for t in targets if t[0] and t[1]}
    if not targets:
        return []
    picked = [
        e for e in events
        if (e.target_type, e.target_id) in targets and e.actor != finding.subject
    ]
    return picked[-MAX_ADDED:]


_HANDLERS = {
    "actor_context": _actor_context,
    "peer_context": _peer_context,
    "target_history": _target_history,
}


def _build_prompt(finding: Finding, events: list) -> str:
    metrics = finding.metrics or {}
    burst = finding.burst
    lines = [
        f"规则：{finding.title}",
        f"账号：{finding.subject}",
        f"次数：{metrics.get('count', 0)}",
    ]
    if burst is not None:
        lines.append(
            "时间窗：{}–{}".format(
                burst.start.strftime("%m-%d %H:%M"), burst.end.strftime("%H:%M")
            )
        )
    if metrics.get("targets"):
        lines.append("涉及对象：" + "、".join(str(t) for t in metrics["targets"][:6]))
    # 顺带给一点规模信息，让模型知道「池子有多大」
    lines.append(f"当前读入的事件总数：{len(events)}")
    return "\n".join(lines) + "\n\n" + TOOL_DOC + "\n\n输出："


def investigate(
    finding: Finding,
    events: list,
    *,
    allow: Optional[bool] = None,
) -> dict:
    """给一条发现补充取证。

    :return: ``{"requested": [...], "executed": [...], "added": n,
        "ms": int, "tokens_in": int, "tokens_out": int, "note": str}``

    不改 ``finding.evidence`` 之外的东西 —— 结论（rule_id/severity）永远不动。
    补进来的证据只是让说明能引用更多上下文，不能反过来降低严重度，
    否则「模型看到更多信息就改判」会变成一条绕开规则的暗道。
    """
    enabled = allow if allow is not None else bool(
        getattr(settings, "AUDIT_LLM_ALLOW_PROBE", True)
    )
    meta = {"requested": [], "executed": [], "added": 0, "ms": 0,
            "tokens_in": 0, "tokens_out": 0, "note": ""}

    if not enabled or not events:
        meta["note"] = "未开启取证"
        return meta

    ok, reason = llm.probe()
    if not ok:
        meta["note"] = f"模型不可用：{reason}"
        return meta

    try:
        # max_tokens 给足 800：推理模型会把预算先花在思考上，
        # 200 时实测直接 finish_reason=length、content 为空
        result = llm.chat_json(SYSTEM, _build_prompt(finding, events), max_tokens=800)
    except (llm.LLMUnavailable, llm.LLMBadOutput) as exc:
        meta["note"] = f"取证决策失败：{exc}"
        return meta

    meta["ms"] = result.ms
    meta["tokens_in"] = result.tokens_in
    meta["tokens_out"] = result.tokens_out

    probes = result.data.get("probes")
    if not isinstance(probes, list):
        meta["note"] = "决策结果格式不对，按无需取证处理"
        return meta

    # 去重 + 白名单 + 截断：模型可能重复、可能编一个不存在的工具名
    requested = []
    for name in probes:
        key = llm.in_enum(name, TOOLS)
        if key and key not in requested:
            requested.append(key)
    meta["requested"] = requested[:MAX_PROBES]

    existing = {item.get("log_id") for item in (finding.evidence or [])}
    for name in meta["requested"]:
        handler = _HANDLERS[name]
        try:
            picked = handler(finding, events)
        except Exception as exc:  # noqa: BLE001  单个工具失败不影响其它
            logger.info("取证工具 %s 失败：%s", name, exc)
            continue
        meta["executed"].append(name)
        for event in picked:
            if event.log_id in existing:
                continue
            if meta["added"] >= MAX_ADDED:
                break
            finding.evidence = list(finding.evidence or []) + [event.evidence()]
            existing.add(event.log_id)
            meta["added"] += 1

    if meta["added"]:
        meta["note"] = "补取证 " + "、".join(meta["executed"]) + f"，新增 {meta['added']} 条"
    else:
        meta["note"] = "决策为无需追加证据" if not meta["requested"] else "探测无新增"
    return meta
