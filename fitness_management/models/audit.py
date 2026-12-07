"""审计扫描与发现的数据模型。

两张表分开是有意的：

``sys_audit_run``  一次扫描一行，记「什么时候扫了哪段时间、覆盖了多少、每步花了多久」。
                   没有它，审计结论从哪来就说不清 —— 也没法回答
                   「这次只报了 2 条是因为真没有，还是因为那段时间日志没读到」。
``sys_audit_finding`` 一次扫描命中的 N 条问题。**只由审计链路写**，
                   业务代码一行都不碰，所以它天然不可能影响任何业务事务。

发现里的 ``evidence`` 存的是命中日志行的快照（id / 时间 / 内容 / 结果），
而不是外键 —— 日志可能被清理，但结论要能独立复现。
"""
from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from . import Base


class AuditRun(Base):
    """一次审计扫描。"""

    __tablename__ = "sys_audit_run"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="扫描编号")
    # RUNNING / SUCCEEDED / DEGRADED / FAILED
    # DEGRADED = 有分片没读全，结论可用但要连带声明覆盖缺口
    status: Mapped[str] = mapped_column(String(16), nullable=False, comment="扫描状态")
    window_start: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="扫描窗口起")
    window_end: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="扫描窗口止")
    event_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", comment="归并后的事件数"
    )
    finding_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", comment="命中条数"
    )
    # {"shards": 4, "failed_shards": 0, "unparsed_rows": 3, "missing_columns": 0}
    coverage: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True, comment="覆盖度")
    # [{"agent": "reconstructor", "ms": 12, "in": 300, "out": 300, "digest": "..."}]
    steps: Mapped[Optional[list]] = mapped_column(JSON, nullable=True, comment="每步耗时与摘要指纹")
    triggered_by: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="触发人账号"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间"
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="完成时间"
    )


class AuditFinding(Base):
    """一条审计发现。"""

    __tablename__ = "sys_audit_finding"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="发现编号")
    run_id: Mapped[int] = mapped_column(
        ForeignKey("sys_audit_run.id", ondelete="CASCADE"), nullable=False, comment="所属扫描"
    )
    rule_id: Mapped[str] = mapped_column(String(32), nullable=False, comment="规则标识")
    severity: Mapped[str] = mapped_column(String(16), nullable=False, comment="HIGH/MEDIUM/LOW")
    subject: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="涉及对象（账号/角色）"
    )
    title: Mapped[str] = mapped_column(String(255), nullable=False, comment="一句话结论")
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="解释")
    evidence: Mapped[Optional[list]] = mapped_column(
        JSON, nullable=True, comment="证据：命中日志行的快照"
    )
    suggestion: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, comment="建议处置"
    )
    # OPEN / DISMISSED —— 人确认「这是正常操作」后置 DISMISSED，下次扫描不再重复报
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="OPEN", comment="处理状态"
    )
    dismissed_by: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, comment="确认人"
    )
    dismissed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True, comment="确认时间"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间"
    )
