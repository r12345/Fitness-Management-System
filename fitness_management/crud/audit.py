"""审计扫描与发现的数据库操作。

这一层只做两件事：**读**（日志行、账号档案状态）和**写自己的两张表**。
它不写任何业务表 —— 审计只出结论，不动数据。想执行处置（停用账号、删记录）
必须走原来的业务接口，那边有权限校验和操作日志。
"""
from datetime import datetime, timedelta

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from fitness_management.models import AuditFinding, AuditRun, Coach, SystemLog, User


async def load_log_rows(db: AsyncSession, start: datetime, end: datetime,
                        limit: int = 20000) -> list[dict]:
    """读取窗口内的日志行（含新增的审计列）。

    带上上限：一次扫一年的日志会把内存吃光，也会让报告失去意义。
    超出上限时返回的部分是**按时间升序的前 limit 条**，
    覆盖度里会记一条 note，报告顶部会声明「只扫了前 N 条」。
    """
    stmt = (
        select(
            SystemLog.id,
            SystemLog.log_type,
            SystemLog.role,
            SystemLog.user,
            SystemLog.content,
            SystemLog.result,
            SystemLog.target_type,
            SystemLog.target_id,
            SystemLog.ip,
            SystemLog.created_at,
        )
        .where(SystemLog.created_at >= start, SystemLog.created_at < end)
        .order_by(SystemLog.created_at.asc(), SystemLog.id.asc())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).mappings().all()
    return [dict(row) for row in rows]


async def count_log_rows(db: AsyncSession, start: datetime, end: datetime) -> int:
    """窗口内的日志总数，用来判断有没有被 limit 截断。"""
    return await db.scalar(
        select(func.count()).select_from(SystemLog).where(
            SystemLog.created_at >= start, SystemLog.created_at < end
        )
    ) or 0


async def load_account_states(db: AsyncSession, actors: list[str]) -> dict:
    """批量取操作人的档案状态。

    两条都要看：``sys_user.status`` 决定能不能登录，
    ``coach.status`` 决定还算不算在职员工 —— 离职了但账号没停用是真实存在的漏洞。
    """
    actors = [a for a in {a.strip() for a in actors} if a]
    if not actors:
        return {}

    stmt = (
        select(
            User.username,
            User.status.label("user_status"),
            User.role,
            User.name,
            Coach.status.label("coach_status"),
        )
        .outerjoin(Coach, Coach.user_id == User.id)
        .where(User.username.in_(actors))
    )
    rows = (await db.execute(stmt)).mappings().all()
    states = {
        row["username"]: {
            "exists": True,
            "user_status": row["user_status"],
            "role": row["role"],
            "name": row["name"],
            "coach_status": row["coach_status"],
        }
        for row in rows
    }
    # 查不到档案的（历史日志里的旧账号）标一条，覆盖度会统计
    for actor in actors:
        states.setdefault(actor, {"exists": False})
    return states


async def load_dismissed_keys(db: AsyncSession, days: int = 30) -> set:
    """近 N 天被人确认过的 (规则, 对象)。

    用于「同一件事别天天报」。人已经判断过是正常操作的，重复推送只会让人
    关掉这个功能 —— 审计工具最常见的死法不是漏报，是被自己的噪音淹掉。
    """
    since = datetime.now() - timedelta(days=days)
    rows = (
        await db.execute(
            select(AuditFinding.rule_id, AuditFinding.subject).where(
                AuditFinding.status == "DISMISSED",
                AuditFinding.dismissed_at >= since,
            )
        )
    ).all()
    return {(rule_id, subject) for rule_id, subject in rows}


async def create_run(db: AsyncSession, *, window_start: datetime, window_end: datetime,
                     triggered_by: str | None) -> AuditRun:
    """开一次扫描，先落 RUNNING —— 中途崩了也能看出「那次没跑完」。"""
    run = AuditRun(
        status="RUNNING",
        window_start=window_start,
        window_end=window_end,
        triggered_by=triggered_by,
        created_at=datetime.now(),
    )
    db.add(run)
    await db.flush()
    return run


async def finish_run(db: AsyncSession, run: AuditRun, *, status: str, event_count: int,
                     finding_count: int, coverage: dict, steps: list) -> AuditRun:
    run.status = status
    run.event_count = event_count
    run.finding_count = finding_count
    run.coverage = coverage
    run.steps = steps
    run.finished_at = datetime.now()
    await db.flush()
    return run


async def save_findings(db: AsyncSession, run_id: int, findings: list) -> list:
    """把发现写进自己的表。**这里是审计链路唯一的写入口。**"""
    rows = []
    for finding in findings:
        row = AuditFinding(
            run_id=run_id,
            rule_id=finding.rule_id,
            severity=finding.severity,
            subject=finding.subject,
            title=finding.title,
            detail=finding.detail,
            evidence=finding.evidence,
            suggestion=finding.suggestion,
            status="OPEN",
            created_at=datetime.now(),
        )
        db.add(row)
        rows.append(row)
    await db.flush()
    return rows


async def get_run(db: AsyncSession, run_id: int) -> AuditRun | None:
    return await db.scalar(select(AuditRun).where(AuditRun.id == run_id))


async def list_findings(db: AsyncSession, run_id: int, include_dismissed: bool = False) -> list[dict]:
    stmt = select(AuditFinding).where(AuditFinding.run_id == run_id)
    if not include_dismissed:
        stmt = stmt.where(AuditFinding.status == "OPEN")
    stmt = stmt.order_by(AuditFinding.id.asc())
    rows = (await db.execute(stmt)).scalars().all()
    return [
        {
            "id": row.id,
            "rule_id": row.rule_id,
            "severity": row.severity,
            "subject": row.subject,
            "title": row.title,
            "detail": row.detail,
            "evidence": row.evidence or [],
            "suggestion": row.suggestion or "",
            "status": row.status,
            "dismissed_by": row.dismissed_by or "",
            "created_at": row.created_at,
        }
        for row in rows
    ]


async def dismiss_finding(db: AsyncSession, finding_id: int, by: str) -> AuditFinding | None:
    """人确认「这是正常操作」。

    只改自己表里的状态，不做任何业务处置 —— 「确认没问题」和「把账号停了」
    是两回事，后者的权限不该被审计页顺便拿到。
    """
    row = await db.scalar(select(AuditFinding).where(AuditFinding.id == finding_id))
    if row is None:
        return None
    row.status = "DISMISSED"
    row.dismissed_by = by
    row.dismissed_at = datetime.now()
    await db.flush()
    return row


async def latest_run(db: AsyncSession) -> AuditRun | None:
    return await db.scalar(select(AuditRun).order_by(AuditRun.id.desc()).limit(1))


async def summary_counts(db: AsyncSession, days: int = 7) -> dict:
    """概览：近 N 天命中按规则/严重度分布，以及待处理条数。

    只统计没被 dismiss 的 —— 概览回答的是「现在还有什么没看」。
    """
    since = datetime.now() - timedelta(days=days)
    rows = (
        await db.execute(
            select(AuditFinding.rule_id, AuditFinding.severity, func.count())
            .where(AuditFinding.status == "OPEN", AuditFinding.created_at >= since)
            .group_by(AuditFinding.rule_id, AuditFinding.severity)
        )
    ).all()

    by_rule: dict[str, dict] = {}
    by_severity = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for rule_id, severity, count in rows:
        bucket = by_rule.setdefault(rule_id, {"rule_id": rule_id, "total": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0})
        bucket["total"] += count
        bucket[severity] = bucket.get(severity, 0) + count
        by_severity[severity] = by_severity.get(severity, 0) + count

    rules = sorted(by_rule.values(), key=lambda item: (-item["total"], item["rule_id"]))
    return {
        "by_rule": rules,
        "by_severity": by_severity,
        "open_total": sum(by_severity.values()),
    }


async def log_volume(db: AsyncSession, days: int = 7) -> list[dict]:
    """按天统计日志量与失败率 —— 覆盖度的另一面。

    某天日志量突然归零，往往意味着中间件或服务那天没在跑，
    这时候「未发现异常」就不是好消息。
    """
    since = datetime.now() - timedelta(days=days)
    rows = (
        await db.execute(
            select(
                func.date(SystemLog.created_at).label("day"),
                func.count().label("total"),
                func.sum(case((SystemLog.result != "success", 1), else_=0)).label("not_ok"),
            )
            .where(SystemLog.created_at >= since)
            .group_by(func.date(SystemLog.created_at))
            .order_by(func.date(SystemLog.created_at).asc())
        )
    ).mappings().all()
    return [
        {"day": str(row["day"]), "total": int(row["total"] or 0), "not_ok": int(row["not_ok"] or 0)}
        for row in rows
    ]
