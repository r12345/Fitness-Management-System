"""第三段：确定性规则引擎 —— 只发现，不解释。

这一步**故意不用大模型**，理由很实际：

* 检出率必须是可回归的。模型换个版本、温度抖一下，昨天报的今天不报，
  这种审计没人敢用；规则写死，跑 20 组已知答案的用例就能压住。
* 「连续删了 5 个会员」这种判断不需要语言能力，需要的是准确的计数和阈值。
  让模型来做，等于把一个可验证的算术题换成一道玄学题。

规则跑在**批次**上而不是单条日志上（见 correlator.py）：
单条删除永远合法，成串的删除才是信号。

每条规则返回的 Finding 里只有事实（谁、几点、几次、哪些对象），
解释文案交给 explain.py —— 分开是为了让「换了文案」和「改了判定」互不影响。
"""
from dataclasses import dataclass, field
from typing import Optional

from .correlator import BURST_GAP_MINUTES, Burst
from .events import target_text

HIGH = "HIGH"
MEDIUM = "MEDIUM"
LOW = "LOW"

SEVERITY_ORDER = {HIGH: 0, MEDIUM: 1, LOW: 2}

# 判定阈值。和测试用例一一对应，改这里就要改用例，别偷偷放宽。
BULK_DELETE_COUNT = 3          # 同一批次内删除 ≥3 次
DENIED_COUNT = 3               # 同一批次内被拒 ≥3 次
LOGIN_FAIL_COUNT = 5           # 同一批次内登录失败 ≥5 次
AFTER_HOURS_START = 23         # 23:00 之后
AFTER_HOURS_END = 6            # 06:00 之前

# 会被「非营业时间」规则盯上的身份。会员深夜自己约课、打卡是正常的，
# 员工深夜改配置、删数据才值得看一眼。
STAFF_ROLES = frozenset({"admin", "reception", "coach"})
# 不参与非营业时间判断的动作：登录本身不改变数据
READONLY_ACTIONS = frozenset({"login", "login_fail"})
# 删除/配置变更是「重动作」，被拒一次就值得提示
HEAVY_ACTIONS = frozenset({"delete", "config"})


@dataclass
class Finding:
    """一条待落库的发现。字段与 sys_audit_finding 对齐。

    ``id`` 在判定阶段是 None，落库后才回填 —— 扫描结果里直接带上它，
    前端就能拿返回的清单去点「确认误报」，不用再查一次 run 明细。
    """

    rule_id: str
    severity: str
    subject: str
    title: str
    suggestion: str = ""
    detail: str = ""
    evidence: list = field(default_factory=list)
    # 供 explain.py 拼说明用的脉络，不落库
    burst: Optional[Burst] = None
    metrics: dict = field(default_factory=dict)
    id: Optional[int] = None

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "rule_id": self.rule_id,
            "severity": self.severity,
            "subject": self.subject,
            "title": self.title,
            "detail": self.detail,
            "suggestion": self.suggestion,
            "evidence": self.evidence,
        }


def _evidence(events: list) -> list:
    """证据快照：最多留 20 条，够说明问题又不至于把一条记录撑成一篇。"""
    ordered = sorted(events, key=lambda e: (e.at, e.log_id))
    return [event.evidence() for event in ordered[:20]]


def rule_bulk_delete(bursts: list, states: dict) -> list:
    """同一批次内连续删除多个对象。

    这是最典型的「清表」形态：逐条都合法，连起来不正常。
    """
    findings = []
    for burst in bursts:
        deleted = [event for event in burst.events if event.action == "delete"]
        if len(deleted) < BULK_DELETE_COUNT:
            continue
        # 用统一的 target_text 拼，别在这里自己拼 f"{type}#{id}" ——
        # 各拼一份的结果就是报告里一半「教练#90」、一半「coach#90」。
        targets = sorted({
            target_text(event.target_type, event.target_id)
            for event in deleted
            if event.target_id
        })
        findings.append(
            Finding(
                rule_id="BULK_DELETE",
                severity=HIGH,
                subject=burst.actor,
                title=f"{burst.minutes} 分钟内连续删除 {len(deleted)} 条数据",
                suggestion="确认是否为清理测试数据的批量操作；若不是，立即核对被删对象并冻结该账号",
                evidence=_evidence(deleted),
                burst=burst,
                metrics={"count": len(deleted), "minutes": burst.minutes, "targets": targets},
            )
        )
    return findings


def rule_privilege_denied(bursts: list, states: dict) -> list:
    """越权尝试：被系统拒绝的写操作。

    这类日志在 2026-11-30 之前根本不存在（中间件只记 2xx），
    所以它既是新规则，也是新数据源才能支撑的规则。
    """
    findings = []
    for burst in bursts:
        denied = burst.denied()
        if not denied:
            continue
        heavy = [event for event in denied if event.action in HEAVY_ACTIONS]
        if len(denied) < DENIED_COUNT and not heavy:
            # 偶发一次普通越权（比如会员点错入口）先不报，避免噪音淹没真信号
            continue
        severity = HIGH if (len(denied) >= DENIED_COUNT or heavy) else MEDIUM
        findings.append(
            Finding(
                rule_id="PRIVILEGE_DENIED",
                severity=severity,
                subject=burst.actor,
                title=f"被拒绝的写操作 {len(denied)} 次"
                      + (f"，其中重动作 {len(heavy)} 次" if heavy else ""),
                suggestion="核对账号权限配置；同一账号反复越权应视为权限试探并强制改密",
                evidence=_evidence(denied),
                burst=burst,
                metrics={"denied": len(denied), "heavy": len(heavy)},
            )
        )
    return findings


def rule_login_bruteforce(bursts: list, states: dict) -> list:
    """短时间大量登录失败 —— 口令爆破的典型形态。"""
    findings = []
    for burst in bursts:
        fails = [event for event in burst.events if event.action == "login_fail"]
        if len(fails) < LOGIN_FAIL_COUNT:
            continue
        findings.append(
            Finding(
                rule_id="LOGIN_BRUTEFORCE",
                severity=HIGH,
                subject=burst.actor,
                title=f"{burst.minutes} 分钟内登录失败 {len(fails)} 次",
                suggestion="确认是否本人在试密码；否则限制来源 IP 并通知账号持有人",
                evidence=_evidence(fails),
                burst=burst,
                metrics={"count": len(fails), "minutes": burst.minutes},
            )
        )
    return findings


def rule_after_hours(bursts: list, states: dict) -> list:
    """非营业时段的员工写操作。

    会员深夜预约、打卡都正常，所以只看员工身份，且排除登录这类不改变数据的动作。
    """
    findings = []
    for burst in bursts:
        if burst.role not in STAFF_ROLES:
            continue
        late = [
            event for event in burst.events
            if event.action not in READONLY_ACTIONS
            and (event.at.hour >= AFTER_HOURS_START or event.at.hour < AFTER_HOURS_END)
        ]
        if not late:
            continue
        findings.append(
            Finding(
                rule_id="AFTER_HOURS",
                severity=MEDIUM,
                subject=burst.actor,
                title=f"非营业时段（{AFTER_HOURS_START}:00–{AFTER_HOURS_END}:00）有 {len(late)} 次写操作",
                suggestion="与当事人核对是否为加班处理；门店若本就夜间营业，可把该账号加入白名单",
                evidence=_evidence(late),
                burst=burst,
                metrics={"count": len(late)},
            )
        )
    return findings


def rule_account_anomaly(bursts: list, states: dict) -> list:
    """已禁用 / 已离职的账号仍在操作。

    ``states`` 是操作人当前的档案状态（由 crud/audit.py 批量查出来）：
    ``{"正常": ..., "user_status": "禁用", "coach_status": "离职"}``。
    查不到档案的账号不报 —— 那属于数据完整性问题，不是审计问题。
    """
    findings = []
    for burst in bursts:
        state = states.get(burst.actor)
        if not state:
            continue
        if not state.get("exists", True):
            continue
        flags = []
        if state.get("user_status") == "禁用":
            flags.append("登录账号已禁用")
        if state.get("coach_status") in ("离职", "休假"):
            flags.append(f"教练档案状态为「{state['coach_status']}」")
        if not flags:
            continue
        findings.append(
            Finding(
                rule_id="ACCOUNT_ANOMALY",
                severity=HIGH,
                subject=burst.actor,
                title="、".join(flags) + f"，但仍有 {len(burst.events)} 次操作",
                suggestion="立即停用该账号并核对操作记录；离职人员不应保留系统写入权限",
                evidence=_evidence(burst.events),
                burst=burst,
                metrics={"flags": flags, "count": len(burst.events)},
            )
        )
    return findings


def rule_config_change(bursts: list, states: dict) -> list:
    """系统配置 / 字典变更。

    不一定是坏事，但它是「会改变全系统行为」的动作，必须留一条可追溯的结论。
    严重度给 LOW：报出来供人扫一眼，不打扰。
    """
    findings = []
    for burst in bursts:
        changes = [
            event for event in burst.events
            if event.action == "config" or event.target_type in ("config", "dict")
        ]
        if not changes:
            continue
        findings.append(
            Finding(
                rule_id="CONFIG_CHANGE",
                severity=LOW,
                subject=burst.actor,
                title=f"系统配置 / 字典变更 {len(changes)} 次",
                suggestion="确认变更为计划内操作；营业时间、地址等对外信息改动后需同步核对",
                evidence=_evidence(changes),
                burst=burst,
                metrics={"count": len(changes)},
            )
        )
    return findings


# 注册顺序即报告里的默认顺序（同级按命中时间再排）
RULES = (
    rule_bulk_delete,
    rule_account_anomaly,
    rule_privilege_denied,
    rule_login_bruteforce,
    rule_after_hours,
    rule_config_change,
)

# 规则清单的唯一来源：接口把它下发给前端，前端不要自己再写一份中文名。
# 写死在前端的那份迟早和这里对不上，失败方式还是静默的（只是「说明看不懂」）。
_RULE_META = {
    "BULK_DELETE": ("连续批量删除", HIGH, f"同一操作人 {BURST_GAP_MINUTES} 分钟内删除 ≥{BULK_DELETE_COUNT} 条"),
    "ACCOUNT_ANOMALY": ("账号状态与操作不符", HIGH, "已禁用账号或已离职教练仍有写操作"),
    "PRIVILEGE_DENIED": ("越权尝试", HIGH, f"同一批次被拒 ≥{DENIED_COUNT} 次，或重动作被拒 1 次"),
    "LOGIN_BRUTEFORCE": ("登录爆破", HIGH, f"同一批次登录失败 ≥{LOGIN_FAIL_COUNT} 次"),
    "AFTER_HOURS": ("非营业时段操作", MEDIUM, f"员工身份在 {AFTER_HOURS_START}:00–{AFTER_HOURS_END}:00 有写操作"),
    "CONFIG_CHANGE": ("配置变更", LOW, "系统配置或字典被修改"),
}


def catalog() -> list:
    """规则说明，按严重度排序。"""
    items = [
        {
            "rule_id": rule_id,
            "name": name,
            "severity": severity,
            "description": description,
        }
        for rule_id, (name, severity, description) in _RULE_META.items()
    ]
    items.sort(key=lambda item: (SEVERITY_ORDER.get(item["severity"], 9), item["rule_id"]))
    return items



def detect(bursts: list, states: Optional[dict] = None) -> list:
    """跑全部规则，返回按严重度排序的发现。

    同一条日志可能被多条规则命中（比如「离职账号在深夜连续删除」），
    这里不合并 —— 它们说的是不同的错，合并反而丢了信息。
    """
    states = states or {}
    findings: list[Finding] = []
    for rule in RULES:
        findings.extend(rule(bursts, states))

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.rule_id, f.subject))
    return findings
