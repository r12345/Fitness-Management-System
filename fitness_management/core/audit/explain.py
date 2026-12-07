"""第四段：把「发现」翻译成人能读的一段话，并校验它没有编造证据。

这一段是整个链路里唯一适合放大模型的地方 —— 判定已经由 rules.py 做完，
模型不需要（也不允许）改变结论，只负责把一串事实组织成可读的因果描述。

**Critic 在这里的作用很具体**：任何写进 ``detail`` 的日志编号，
必须真的出现在该条发现的 ``evidence`` 里。模型最常见、也最危险的失败模式
不是胡编结论，而是**把证据也一起编了** ——「该账号在 #999 删除了教练 #88」，
读者没法核实，只能选择相信，那审计就退化成了讲故事。
校验不通过就退回模板文案，而不是带着假证据出报告。

当前默认走模板（本项目还没有配模型 Key，见 .env）。接模型时只需在
:func:`explain` 里加一个分支，``verify`` 不用动 —— 这正是把它单独拆出来的原因。
"""
import logging
import re
from typing import Optional

from .rules import AFTER_HOURS_END, AFTER_HOURS_START, Finding

logger = logging.getLogger(__name__)

# 证据引用统一写成「日志 #123、#124」。
#
# 这个前缀不是装饰，是**必需的消歧**：报告正文里还有「教练#90」这种对象编号，
# 只认 `#(\d+)` 的话两者分不开 —— 模板里刚写完「删除了 教练#90」，
# Critic 就会把它当成「引用了不存在的日志 #90」而打回，整段说明降级成一句废话。
# 第一版就是这么错的，被自己的校验抓了个正着（测试里留了用例）。
# 一处「日志」后面跟一串编号也算全部引用，所以匹配的是整块而不是单个。
_CITATION_BLOCK = re.compile(r"日\s*志\s*#([\d、,\s#]+)")
MAX_CITATIONS = 8


def _citations(text: str) -> set:
    """取出「日志 #…」后面那一串编号。"""
    ids = set()
    for block in _CITATION_BLOCK.findall(text or ""):
        ids.update(int(number) for number in re.findall(r"\d+", block))
    return ids


def evidence_ids(finding: Finding) -> set:
    """这条发现允许引用的日志编号集合。"""
    ids = set()
    for item in finding.evidence or []:
        value = item.get("log_id")
        if isinstance(value, int):
            ids.add(value)
    return ids


def verify(detail: str, finding: Finding) -> tuple[bool, str]:
    """Critic：``detail`` 引用的日志编号必须都在证据里。

    :return: (是否通过, 不通过的原因)
    """
    allowed = evidence_ids(finding)
    cited = _citations(detail)

    if not cited:
        return False, "没有引用任何证据，读者无法核实"

    fabricated = sorted(cited - allowed)
    if fabricated:
        return False, "引用了不存在的日志：" + "、".join(f"#{i}" for i in fabricated)

    return True, ""


def _citation_tail(finding: Finding) -> str:
    ids = sorted(evidence_ids(finding))[:MAX_CITATIONS]
    if not ids:
        return ""
    return "证据：日志 " + "、".join(f"#{i}" for i in ids)


def _template(finding: Finding) -> str:
    """按规则生成一段固定的说明。措辞写死，是为了让报告之间可比。"""
    metrics = finding.metrics or {}
    burst = finding.burst
    window = ""
    if burst is not None:
        window = f"{burst.start.strftime('%m-%d %H:%M')}–{burst.end.strftime('%H:%M')}"

    if finding.rule_id == "BULK_DELETE":
        targets = metrics.get("targets") or []
        detail = (
            f"操作人 {finding.subject} 在 {window} 的 {metrics.get('minutes', 0)} 分钟内"
            f"连续删除 {metrics.get('count', 0)} 条记录"
            + (f"（{'、'.join(targets[:6])}）" if targets else "")
            + "。逐条删除都在权限范围内，但与日常操作频率明显不符，"
            "最可能的情况是清理测试数据，其次是误操作或恶意清表。"
        )
    elif finding.rule_id == "ACCOUNT_ANOMALY":
        flags = "、".join(metrics.get("flags") or [])
        detail = (
            f"账号 {finding.subject} 的当前档案显示：{flags}，"
            f"但该账号在 {window} 仍有 {metrics.get('count', 0)} 次写操作。"
            "账号状态与操作行为不一致，说明停用只改了档案、没有真正收回访问权。"
        )
    elif finding.rule_id == "PRIVILEGE_DENIED":
        detail = (
            f"账号 {finding.subject} 在 {window} 有 {metrics.get('denied', 0)} 次写操作被权限校验拒绝"
            + (f"，其中 {metrics.get('heavy', 0)} 次针对删除或配置变更" if metrics.get("heavy") else "")
            + "。单次越权多为点错入口，但短时间内重复出现，更像是有人在试探自己权限的边界。"
        )
    elif finding.rule_id == "LOGIN_BRUTEFORCE":
        detail = (
            f"账号 {finding.subject} 在 {window} 的 {metrics.get('minutes', 0)} 分钟内"
            f"登录失败 {metrics.get('count', 0)} 次，已触发登录限流。"
            "连续失败通常意味着口令被反复猜测；也可能是本人记错密码，需要与当事人确认。"
        )
    elif finding.rule_id == "AFTER_HOURS":
        role_text = burst.role if burst is not None else ""
        detail = (
            f"账号 {finding.subject} 在非营业时段（{AFTER_HOURS_START}:00–{AFTER_HOURS_END}:00）"
            f"有 {metrics.get('count', 0)} 次写操作"
            + (f"，当前身份为 {role_text}" if role_text else "")
            + "。门店若夜间不营业，这些操作应当能对应到一次加班或远程处理记录。"
        )
    elif finding.rule_id == "CONFIG_CHANGE":
        detail = (
            f"账号 {finding.subject} 在 {window} 修改了 {metrics.get('count', 0)} 处系统配置或字典。"
            "配置项会影响全系统的展示与校验口径（如营业时间、地址），"
            "变更本身合法，但需要能对应到一次明确的运维需求。"
        )
    else:
        detail = f"{finding.title}。"

    tail = _citation_tail(finding)
    return f"{detail}\n{tail}" if tail else detail


def explain(finding: Finding, allow_llm: bool = False) -> str:
    """给一条发现写说明，并过一遍 Critic。

    :param allow_llm: 预留。接上模型后在这里加分支：把 finding 与证据交给模型
        生成叙述，再用 :func:`verify` 校验；不通过仍退回模板。
        现在传 True 也只是走模板 —— 宁可不接，也不要一个假装接了的分支。
    """
    detail = _template(finding)
    ok, reason = verify(detail, finding)
    if not ok:
        # 模板自己都过不了校验说明生成逻辑有 bug，退化成最小事实陈述
        logger.warning("审计说明未通过证据校验（%s）：%s", reason, finding.rule_id)
        ids = sorted(evidence_ids(finding))[:MAX_CITATIONS]
        detail = finding.title + (
            "。证据：日志 " + "、".join(f"#{i}" for i in ids) if ids else ""
        )
    return detail


def explain_all(findings: list, allow_llm: bool = False) -> list:
    """就地补全 ``detail`` 字段，返回同一个列表。"""
    for finding in findings:
        finding.detail = explain(finding, allow_llm=allow_llm)
    return findings


def refused_example() -> Optional[str]:
    """给测试和文档用：一个会被 Critic 打回的说明样例。

    单独留一个函数而不是写在测试里，是因为「什么算编造」这件事
    应该由实现方定义 —— 判定和校验必须同源。
    """
    return "该账号在日志 #999999 中删除了教练 #888888。"
