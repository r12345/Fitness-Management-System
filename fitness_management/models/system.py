"""系统配置、日志与字典相关数据模型。"""
from datetime import datetime
from typing import Optional

from sqlalchemy import JSON, DateTime, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from . import Base


class User(Base):
    """系统登录用户表，对应 MySQL 的 sys_user。"""

    __tablename__ = "sys_user"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="用户编号")
    username: Mapped[str] = mapped_column(String(64), nullable=False, comment="登录账号")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False, comment="加密密码")
    role: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="角色标识：admin超级管理员,reception前台运营,coach健身教练,member普通会员"
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False, comment="姓名")
    phone: Mapped[str] = mapped_column(String(20), nullable=False, comment="手机号")
    status: Mapped[str] = mapped_column(String(16), nullable=False, comment="状态")
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="创建时间"
    )

    member: Mapped[Optional["Member"]] = relationship(back_populates="user")
    coach_info: Mapped[Optional["Coach"]] = relationship(back_populates="user")
    reception_info: Mapped[Optional["Reception"]] = relationship(back_populates="user")


class SystemConfig(Base):
    """系统配置表，对应 MySQL 的 sys_config。"""

    __tablename__ = "sys_config"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="配置编号")
    key: Mapped[str] = mapped_column(String(64), nullable=False, comment="配置键")
    value: Mapped[str] = mapped_column(Text, nullable=False, comment="配置值")
    remark: Mapped[Optional[str]] = mapped_column(Text, nullable=True, comment="说明")




class SystemLog(Base):
    """系统日志表，对应 MySQL 的 sys_log。

    ``role`` 是后加的列，刻意留成可空：历史行没有身份可填，
    强行 NOT NULL 就得给它们编一个，反而污染数据。
    有了它才能把「超级管理员 / 前台运营 / 健身教练 / 普通会员」
    四种身份的操作分开看、分开筛。

    ``user`` 存的是**登录账号**（不是姓名）。姓名靠账号去 sys_user 关联出来，
    这样账号改名换姓也不怕日志跟着失真。

    ``result`` 是审计模块加的一列，用来回答「这次操作到底成没成」——
    加之前只有成功的写操作才入库，被拒的越权尝试一条都留不下来，
    事后想查「谁在试探」无从查起。现在失败也入库，靠 result 区分，
    面向人的日志页仍默认只看 ``success``（见 crud/system.py:get_system_logs）。

    ``target_type`` / ``target_id`` 把「改了什么」从 content 那句中文里提出来，
    变成可以直接聚合的列 —— 否则「最近谁动过教练表」只能靠字符串匹配。
    历史行这两列为空，由审计链路从 content 回填（见 core/audit/events.py）。
    """

    __tablename__ = "sys_log"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="日志编号")
    log_type: Mapped[str] = mapped_column(String(32), nullable=False, comment="日志类型")
    role: Mapped[Optional[str]] = mapped_column(
        String(32),
        nullable=True,
        comment="操作人身份：admin超级管理员,reception前台运营,coach健身教练,member普通会员"
    )
    user: Mapped[str] = mapped_column(String(64), nullable=False, comment="操作人登录账号")
    content: Mapped[str] = mapped_column(Text, nullable=False, comment="操作内容")
    result: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default="success",
        comment="结果：success成功 denied被拒 failed失败 error异常",
    )
    target_type: Mapped[Optional[str]] = mapped_column(
        String(32),
        nullable=True,
        comment="操作对象类型：coach/member/course/appointment/schedule/config/dict/account",
    )
    target_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, comment="操作对象编号"
    )
    ip: Mapped[Optional[str]] = mapped_column(String(45), nullable=True, comment="来源IP")
    extra: Mapped[Optional[dict]] = mapped_column(
        JSON, nullable=True, comment="附加上下文（只记字段名与影响面，不记值）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        server_default=func.now(),
        comment="时间"
    )


class DictItem(Base):
    """字典表，对应 MySQL 的 sys_dict。"""

    __tablename__ = "sys_dict"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True, comment="字典编号")
    dict_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="字典类型")
    dict_value: Mapped[str] = mapped_column(String(128), nullable=False, comment="字典值")
    status: Mapped[str] = mapped_column(String(16), nullable=False, comment="状态")
