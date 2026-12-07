"""第四段（Agent）：让模型写说明，用 Critic 打回重写。

**和「模板 + 校验」的区别在哪**

模板版是单向的：生成 → 校验 → 不过就换一句废话。
这里是有回路的：生成 → 校验 → **把打回原因喂回给模型重写** → 再校验。

这就是「Agent」和「流水线 + 门禁」的分界：流水线里下游只能丢弃上游的产出，
Agent 里下游能否决并驱动上游重做。钱和权限这个域里，值得留回路的地方不多，
「结论对了但证据编了」是其中之一 —— 它不是风格问题，是**读者没法核实**。

**为什么最后还是要退回模板**

模型三轮都写不对时，继续重试只是烧时间。审计报告宁可措辞平淡、
但每一句都能对上日志，也不要一段漂亮却无法核实的话。
所以降级顺序是：模型（≤1+max_rounds 次）→ 模板 → 最小事实陈述。

**Critic 为什么不用模型**

这是刻意的：让 LLM 校验 LLM 会共谋。``verify`` 只做一件事 ——
把正文里「日志 #N」的编号和证据里的 log_id 对账，这是个集合运算，
不需要也不应该由模型来判断。实测也正是这套规则校验抓出了两个格式级 bug，
换成模型只会得到「看起来合理」。
"""
import logging
from typing import Optional

from fitness_management.core.config import settings

from . import llm
from .explain import MAX_CITATIONS, _template, evidence_ids, verify
from .report import SEVERITY_LABELS
from .rules import Finding

logger = logging.getLogger(__name__)

SYSTEM = """你是一名内部审计员，为一条已确认的异常写一段说明。
规则已经判定完毕，你的任务是把事实讲清楚，不能改变结论。

只输出说明正文，不要标题，不要 markdown，不要 JSON，不要解释你的写作过程。
不要写「好的」「以下是」这类开场白。"""


def _facts(finding: Finding, allowed: list) -> str:
    """把 finding 压成模型能一次读懂的短文本。

    刻意用「字段: 值」的平铺格式而不是 JSON：本地 7B 对平铺文本的
    跟随度明显更好，也更省 token（上下文只有 4096）。
    """
    metrics = finding.metrics or {}
    burst = finding.burst
    lines = [
        f"规则：{finding.title}",
        f"严重度：{SEVERITY_LABELS.get(finding.severity, finding.severity)}",
        f"涉及账号：{finding.subject}",
    ]
    if burst is not None:
        lines.append(
            "时间：{}–{}（{} 分钟）".format(
                # 必须带年份。只给「09-21 23:07」时，实测 7B 会自己补成
                # 「2023年9月21日」——年份是它编的，而报告里写错年份会让人
                # 去翻错误的日期，比不写还糟。
                burst.start.strftime("%Y-%m-%d %H:%M"),
                burst.end.strftime("%H:%M"),
                metrics.get("minutes", 0),
            )
        )
    if metrics.get("count"):
        lines.append(f"次数：{metrics['count']}")
    if metrics.get("targets"):
        lines.append("涉及对象：" + "、".join(str(t) for t in metrics["targets"][:6]))
    if metrics.get("flags"):
        lines.append("档案状态：" + "、".join(str(f) for f in metrics["flags"]))
    if metrics.get("denied"):
        lines.append(f"被拒次数：{metrics['denied']}")
    if finding.suggestion:
        lines.append(f"建议方向：{finding.suggestion}")

    lines.append(
        "可引用的日志编号（只能引用这些，不许编）："
        + ("、".join(str(i) for i in allowed) if allowed else "无")
    )
    return "\n".join(lines)


def _instruction(allowed: list) -> str:
    tail = (
        "结尾另起一行写「证据：日志 "
        + "、".join(f"#{i}" for i in allowed[:MAX_CITATIONS])
        + "」。"
        if allowed
        else ""
    )
    return (
        "要求：\n"
        "1. 两到三句话。说清发生了什么、为什么值得注意、最可能的原因。\n"
        "2. 时间、次数、编号一律照抄上面给出的数字，不要自己补年月日。\n"
        "3. 不要下「一定是恶意」这种结论，给可能性排序即可。\n"
        # 这条是实测踩出来的：7B 会写「违反了规则」。但这里的规则是**检测条件**，
        # 不是门店制度 —— 连续删 20 条教练本身不违规，只是需要人确认。
        # 报告里出现「违规」两个字，性质就变了。
        "4. 不要写「违反规则」「违规」「违法」，这些只是检测条件，不是公司制度。\n"
        "5. 不要补充没给出的金额、人名、手机号。\n"
        + tail
    )


def _write(finding: Finding, allowed: list, feedback: str = "") -> tuple[str, Optional[llm.LLMResult]]:
    """让模型写一版。"""
    user = _facts(finding, allowed) + "\n\n" + _instruction(allowed)
    if feedback:
        # 打回原因必须原样告诉模型，它才知道上一版错在哪
        user += f"\n\n上一版被校验打回：{feedback}\n请重写，严格按要求执行。"
    # 走 chat_text 而不是 chat_json：这里要的就是一段正文，
    # 包成 JSON 只会多一个「被截断就整段作废」的失败点（实测踩过）
    result = llm.chat_text(SYSTEM, user, max_tokens=900)
    return (result.raw or "").strip(), result


def explain_finding(finding: Finding, *, max_rounds: Optional[int] = None) -> dict:
    """给一条发现写说明，带 Critic 重写回路。

    :return: ``{"detail": str, "source": "llm"|"template", "attempts": int,
        "rejected": [str], "ms": int, "tokens_in": int, "tokens_out": int}``

    返回值是 dict 而不是直接改 ``finding.detail``，
    这样调用方（pipeline）能把这轮的重写次数、被打回原因记进 Step —— 
    「Critic 打回率」是这个 Agent 唯一值得量的质量指标。
    """
    rounds = int(
        max_rounds if max_rounds is not None
        else getattr(settings, "AUDIT_LLM_MAX_ROUNDS", 2) or 0
    )
    allowed = sorted(evidence_ids(finding))
    meta = {
        "source": "template",
        "attempts": 0,
        "rejected": [],
        "ms": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "detail": "",
    }

    ok, reason = llm.probe()
    if not ok:
        meta["detail"] = _template(finding)
        meta["rejected"].append(f"模型不可用：{reason}")
        return meta

    feedback = ""
    for attempt in range(rounds + 1):
        try:
            text, result = _write(finding, allowed, feedback)
        except llm.LLMUnavailable as exc:
            # 连不上就别再试了，直接退回模板
            meta["rejected"].append(f"调用失败：{exc}")
            break
        except llm.LLMBadOutput as exc:
            meta["rejected"].append(f"输出无法解析：{exc}")
            meta["attempts"] = attempt + 1
            feedback = "输出不是可用的文本，请只输出说明正文。"
            continue

        meta["attempts"] = attempt + 1
        if result is not None:
            meta["ms"] += result.ms
            meta["tokens_in"] += result.tokens_in
            meta["tokens_out"] += result.tokens_out

        passed, why = verify(text, finding)
        if passed:
            meta["detail"] = text
            meta["source"] = "llm"
            return meta

        meta["rejected"].append(why)
        feedback = why
        logger.info("说明被打回（%s）：%s", finding.rule_id, why)

    # 全部轮次用尽：退回模板。模板本身过不了校验说明模板有 bug，
    # 那时退到「最小事实陈述」—— 标题 + 证据编号，不含任何推理。
    meta["source"] = "template"
    template = _template(finding)
    if verify(template, finding)[0]:
        meta["detail"] = template
    else:
        tail = "证据：日志 " + "、".join(f"#{i}" for i in allowed[:MAX_CITATIONS]) if allowed else ""
        meta["detail"] = finding.title + (f"。{tail}" if tail else "")
    return meta


def explain_all(findings: list, *, max_rounds: Optional[int] = None) -> tuple[list, dict]:
    """批量写说明，返回 (发现列表, 汇总统计)。

    汇总里 ``llm``/``template``/``rejected`` 三个数字决定这条链路
    到底值不值得留 —— 如果打回率长期接近 100%，说明 prompt 有问题，
    而不是「模型不行」。
    """
    summary = {"llm": 0, "template": 0, "rejected": 0, "attempts": 0,
               "ms": 0, "tokens_in": 0, "tokens_out": 0, "reasons": []}

    for finding in findings:
        meta = explain_finding(finding, max_rounds=max_rounds)
        finding.detail = meta["detail"]
        summary[meta["source"]] += 1
        summary["attempts"] += meta["attempts"]
        summary["ms"] += meta["ms"]
        summary["tokens_in"] += meta["tokens_in"]
        summary["tokens_out"] += meta["tokens_out"]
        if meta["rejected"]:
            summary["rejected"] += 1
            summary["reasons"].extend(meta["rejected"][:2])

    # 原因去重后截断，避免报告里出现一长串重复文案
    seen, unique = set(), []
    for reason in summary["reasons"]:
        if reason not in seen:
            seen.add(reason)
            unique.append(reason)
    summary["reasons"] = unique[:5]
    return findings, summary
