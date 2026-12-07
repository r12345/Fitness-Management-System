"""第五段：把发现汇成一份能贴进日报的结论。

一段审计文字最容易犯的错是只写「发现了什么」，不写「没看到什么」。
「近 7 天未发现异常」这句话，可能意味着真的太平，也可能意味着
那 7 天日志根本没写进来（中间件挂了、服务没起、或者扫的窗口算错了）。
所以每份报告都必须带上覆盖度，而且**头一句就要说清这份结论的边界**。
"""
from datetime import datetime

from .rules import SEVERITY_ORDER

# 严重度中文名。前端下拉、报告正文都用这一份，避免两处各写一套。
SEVERITY_LABELS = {"HIGH": "高", "MEDIUM": "中", "LOW": "低"}


def _severity_of(item) -> str:
    """兼容 Finding 对象和接口层转出来的 dict。

    同一句结论要在两个地方生成：扫描时（Finding 对象）和
    ``GET /runs/{id}``（已落库的 dict）。两边各写一份文案迟早会不一致，
    所以这里只做一次适配，让 headline 两处都能用。
    """
    if isinstance(item, dict):
        return item.get("severity", "")
    return getattr(item, "severity", "")


def headline(findings: list, coverage: dict, rows_read: int) -> str:
    """一句话结论。覆盖不完整时必须自己说出来，不能等人去翻明细。"""
    counts = {level: 0 for level in SEVERITY_LABELS}
    for finding in findings:
        level = _severity_of(finding)
        counts[level] = counts.get(level, 0) + 1

    if findings:
        parts = [
            f"{SEVERITY_LABELS.get(level, level)}危 {counts[level]} 条"
            for level in sorted(counts, key=lambda x: SEVERITY_ORDER.get(x, 9))
            if counts.get(level)
        ]
        text = f"共发现 {len(findings)} 条待确认问题（{'、'.join(parts)}）"
    else:
        text = f"近 {rows_read} 条日志中未发现异常"

    if coverage.get("rows_unparsed"):
        text += f"；另有 {coverage['rows_unparsed']} 条日志无法识别动作"
    if coverage.get("notes"):
        text += "；覆盖不完整，结论仅供参考（" + "；".join(coverage["notes"]) + "）"
    return text


def summarize(findings: list, coverage: dict, rows_read: int, event_count: int,
              window_start: datetime, window_end: datetime) -> dict:
    counts = {level: 0 for level in SEVERITY_LABELS}
    for finding in findings:
        counts[finding.severity] = counts.get(finding.severity, 0) + 1

    return {
        "window": {
            "start": window_start.strftime("%Y-%m-%d %H:%M"),
            "end": window_end.strftime("%Y-%m-%d %H:%M"),
        },
        "headline": headline(findings, coverage, rows_read),
        "rows_read": rows_read,
        "event_count": event_count,
        "finding_count": len(findings),
        "by_severity": counts,
        "by_rule": _by_rule(findings),
        "coverage": coverage,
        "complete": not coverage.get("notes") and not coverage.get("rows_unparsed"),
    }


def _by_rule(findings: list) -> list:
    bucket: dict[str, int] = {}
    for finding in findings:
        bucket[finding.rule_id] = bucket.get(finding.rule_id, 0) + 1
    return [
        {"rule_id": rule_id, "count": count}
        for rule_id, count in sorted(bucket.items(), key=lambda item: (-item[1], item[0]))
    ]


def to_markdown(summary: dict, findings: list, max_items: int = 20) -> str:
    """把一次扫描渲染成 Markdown，可直接贴进日报或周报。"""
    lines = [
        "## 系统操作审计",
        "",
        f"- 窗口：{summary['window']['start']} ~ {summary['window']['end']}",
        f"- 结论：{summary['headline']}",
        f"- 读取日志 {summary['rows_read']} 条，归并为 {summary['event_count']} 次操作批次",
        "",
    ]

    if not findings:
        lines.append("无需处理的发现。")
        return "\n".join(lines)

    lines.append("| 严重度 | 规则 | 账号 | 结论 |")
    lines.append("| --- | --- | --- | --- |")
    for finding in findings[:max_items]:
        level = SEVERITY_LABELS.get(finding.severity, finding.severity)
        lines.append(f"| {level} | {finding.rule_id} | {finding.subject} | {finding.title} |")

    if len(findings) > max_items:
        lines.append(f"| … | | | 其余 {len(findings) - max_items} 条见接口明细 |")

    lines.append("")
    for finding in findings[:max_items]:
        lines.append(f"### {finding.title}")
        lines.append("")
        lines.append(finding.detail)
        if finding.suggestion:
            lines.append("")
            lines.append(f"建议：{finding.suggestion}")
        lines.append("")

    return "\n".join(lines).strip() + "\n"
