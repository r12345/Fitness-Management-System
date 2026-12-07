"""第一段：把「一行日志」还原成「一个结构化事件」。

这就是审计链路的入口，也是它存在的第一个理由。

``sys_log.content`` 是中间件用规则表拼出来的一句中文：``修改教练：第二``、
``预约课程：会员#154``、``删除排课：#12``。人能一眼看懂，但机器没法直接聚合 ——
「最近谁动过教练表」只能靠字符串匹配，而规则表没登记的路由还会走兜底文案
（``新增课程：xxx``），写法根本不可穷举。

同一张表里还混着历史遗留的类型值：``add_member`` / ``update_course`` /
``delete_member`` / ``add_course`` / ``update_config``，它们和现在的
``create`` / ``update`` / ``delete`` 说的是同一件事，却不聚合到一起。
不先把这套口径对齐，后面所有「按动作统计」「连续删除」的判断都会漏。

2026-11-30 起中间件会直接写 ``target_type`` / ``target_id`` 两列，
所以新日志的还原是**读列**（置信度 1.0），只有历史行才需要**猜**（置信度 0.85）。
猜不出来的一律标 0，不是静默丢弃 —— 覆盖度里会如实报出「有 N 行没解析出来」，
让读报告的人知道这份结论的边界在哪。
"""
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

# 归一后的动作集合。出现集合外的值说明归一漏了，会被记进覆盖度而不是硬塞。
ACTIONS = frozenset({
    "create", "update", "delete", "booking", "checkin", "cancel",
    "config", "login", "login_fail", "password", "other",
})

# 历史脏值的前缀 → 规范动作。add_member → create，update_course → update。
_LEGACY_PREFIX = {
    "add": "create",
    "create": "create",
    "update": "update",
    "edit": "update",
    "delete": "delete",
    "remove": "delete",
    "login": "login",
}

# 动作词 → 规范动作。按长度倒序匹配，避免「修改」抢在「修改系统配置」前面。
_CONTENT_ACTIONS = [
    ("修改系统配置", "config"),
    ("新增字典项", "config"),
    ("登录失败", "login_fail"),
    ("登录系统", "login"),
    ("修改本人登录密码", "password"),
    ("预约课程", "booking"),
    ("取消预约", "cancel"),
    ("新增", "create"),
    ("新建", "create"),
    ("添加", "create"),
    ("注册", "create"),
    ("修改", "update"),
    ("更新", "update"),
    ("调整", "update"),
    ("编辑", "update"),
    ("删除", "delete"),
    ("签到", "checkin"),
    ("打卡", "checkin"),
]

# content 里的中文对象名 → target_type。和 operation_log 的 _FIELD_LABELS 是一套说法。
_CN_TARGET_TYPES = {
    "教练": "coach",
    "会员": "member",
    "课程": "course",
    "预约": "appointment",
    "排课": "schedule",
    "训练计划": "plan",
    "器材": "equipment",
    "运营人员": "staff",
    "运营账号": "account",
    # 「账号」要排在「运营账号」之后：匹配是按字典顺序取第一个命中的，
    # 短的写前面会把「运营账号」抢掉。
    "账号": "account",
    "打卡记录": "checkin_record",
    "系统配置": "config",
    "字典项": "dict",
}

_HASH_ID = re.compile(r"#(\d+)")

# 类型 → 中文，写报告用。上面那张表是「中文 → 类型」，方向相反，
# 不能直接复用 —— 第一版拿 target_type 去查中文表，报告里就出现了「coach#90」。
_TYPE_LABELS = {value: key for key, value in _CN_TARGET_TYPES.items()}


@dataclass
class AuditEvent:
    """一条归一后的事件。纯数据，不带 ORM。"""

    log_id: int
    at: datetime
    actor: str
    role: str
    action: str
    result: str
    content: str
    target_type: Optional[str] = None
    target_id: Optional[int] = None
    ip: Optional[str] = None
    # 1.0 = 直接读结构化列；0.85 = 从 content 推断；0 = 没认出动作
    confidence: float = 0.0
    # "column" / "content" / "none"，用来解释这条事件的可信来源
    source: str = "none"

    def evidence(self) -> dict:
        """写进 finding.evidence 的快照。

        刻意存快照而不是外键：日志会被清理，但一条「已经报出来的结论」
        必须能独立复现。截断 content 到 120 字，证据不该比结论长。
        """
        return {
            "log_id": self.log_id,
            "at": self.at.strftime("%Y-%m-%d %H:%M:%S") if self.at else "",
            "actor": self.actor,
            "role": self.role,
            "action": self.action,
            "result": self.result,
            "target": target_text(self.target_type, self.target_id),
            "content": (self.content or "")[:120],
        }

    def to_dict(self) -> dict:
        return {
            "log_id": self.log_id,
            "at": self.at.isoformat() if self.at else None,
            "actor": self.actor,
            "role": self.role,
            "action": self.action,
            "result": self.result,
            "target_type": self.target_type,
            "target_id": self.target_id,
            "confidence": self.confidence,
            "source": self.source,
        }


def target_text(target_type: Optional[str], target_id: Optional[int]) -> str:
    """对象的中文写法，如 ``教练#90``。

    对外公开是没办法的事：报告正文、证据快照、批次摘要都要用同一套写法，
    各写一份的话「教练#90」和「coach#90」会同时出现在同一份报告里。
    类型未知但有编号时只给编号，两边都空就返回空串 —— 不占位、不留「#None」。
    """
    if not target_type and not target_id:
        return ""
    label = _TYPE_LABELS.get(target_type or "", target_type or "")
    if target_id:
        return f"{label}#{target_id}" if label else f"#{target_id}"
    return label or ""


def normalize_action(log_type: str, content: str) -> tuple[str, float]:
    """把 ``log_type`` 归一成规范动作，返回 (动作, 置信度)。

    三步：先认规范值 → 再拆历史前缀 → 最后从 content 猜。
    猜出来的置信度必然低于读出来的，这一点后面要用在「证据强度」上。
    """
    raw = (log_type or "").strip().lower()

    if raw in ACTIONS:
        return raw, 1.0

    # update_config 这类「动作_对象」写法：以 config 结尾的一律算配置变更
    if raw.endswith("_config"):
        return "config", 0.95

    head = raw.split("_")[0]
    if head in _LEGACY_PREFIX:
        return _LEGACY_PREFIX[head], 0.95

    action, _ = _action_from_content(content)
    return action, 0.85 if action != "other" else 0.0


def _action_from_content(content: str) -> tuple[str, float]:
    """从中文内容里认动作。按关键词表顺序匹配，命中最具体的那个。"""
    text = (content or "").strip()
    if not text:
        return "other", 0.0
    for keyword, action in _CONTENT_ACTIONS:
        if keyword in text:
            return action, 0.85
    return "other", 0.0


def _target_from_content(content: str) -> tuple[Optional[str], Optional[int]]:
    """从「修改教练：第二」这类内容里还原对象类型与编号。"""
    text = (content or "").strip()
    if not text:
        return None, None

    target_type = None
    for label, mapped in _CN_TARGET_TYPES.items():
        if label in text:
            target_type = mapped
            break

    match = _HASH_ID.search(text)
    target_id = int(match.group(1)) if match else None
    return target_type, target_id


def reconstruct(rows: list[dict]) -> tuple[list[AuditEvent], dict]:
    """一批日志行 → 一批事件 + 还原统计。

    :param rows: ``crud/audit.py:load_log_rows`` 取出的 dict（列名见下）。
    :return: (事件列表, {"unparsed": n, "from_content": n, "from_column": n})

    ``rows`` 里 ``result`` 列可能缺失（老库刚加列、或调用方只 select 了旧字段），
    一律按 ``success`` 处理 —— 它们本来就都是成功的写操作。
    """
    events: list[AuditEvent] = []
    stats = {"unparsed": 0, "from_content": 0, "from_column": 0}

    for row in rows:
        content = row.get("content") or ""
        log_type = row.get("log_type") or ""
        action, action_conf = normalize_action(log_type, content)

        target_type = row.get("target_type")
        target_id = row.get("target_id")
        if target_type or target_id:
            source = "column"
            stats["from_column"] += 1
            confidence = 1.0
        else:
            target_type, target_id = _target_from_content(content)
            if target_type or target_id:
                source = "content"
                stats["from_content"] += 1
                confidence = min(action_conf, 0.85)
            else:
                source = "none"
                confidence = action_conf

        if action == "other":
            stats["unparsed"] += 1

        events.append(
            AuditEvent(
                log_id=row.get("id") or 0,
                at=row.get("created_at") or datetime.now(),
                actor=(row.get("user") or "").strip(),
                role=row.get("role") or "",
                action=action,
                result=row.get("result") or "success",
                content=content,
                target_type=target_type,
                target_id=target_id,
                ip=row.get("ip"),
                confidence=confidence,
                source=source,
            )
        )

    return events, stats
