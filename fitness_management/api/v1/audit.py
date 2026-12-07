"""审计接口：触发扫描、看结论、确认误报。

只有超级管理员能进来 —— 审计结论等于「谁可能有问题」，
让教练或前台看到别人的操作画像本身就是一次越权。
"""
from datetime import datetime
from typing import Optional

from fastapi import Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from .router import audit_router
from ...core.audit import llm, pipeline, report
from ...core.audit.rules import catalog as rule_catalog
from ...core.database import get_db
from ...core.security import require_roles
from ...crud import audit as audit_crud
from ...models import User
from ...schemas.audit import AuditDismissRequest, AuditScanRequest
from ...utils.res import success_response


@audit_router.get("/summary")
async def audit_summary(
    days: int = Query(7, ge=1, le=90, description="统计回溯天数"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles("admin")),
):
    """审计概览：还有什么没看、最近一次扫描怎么样、每天日志量是否正常。

    「每天日志量」一并给出来，是因为它决定上面那些结论能不能信：
    某天一条日志都没有，那天的「未发现异常」只能说明中间件没在跑。
    """
    counts = await audit_crud.summary_counts(db, days=days)
    latest = await audit_crud.latest_run(db)
    volume = await audit_crud.log_volume(db, days=days)

    return success_response(data={
        **counts,
        "days": days,
        "rules": rule_catalog(),
        # 当前生效的模型。前端据此决定要不要显示「本次报告由 xx 生成」，
        # 以及「模型环节是否可用」——不含 Key 本身。
        "model": llm.describe(),
        "log_volume": volume,
        "latest_run": None if latest is None else {
            "run_id": latest.id,
            "status": latest.status,
            "window_start": latest.window_start,
            "window_end": latest.window_end,
            "event_count": latest.event_count,
            "finding_count": latest.finding_count,
            "coverage": latest.coverage or {},
            "created_at": latest.created_at,
            "finished_at": latest.finished_at,
        },
        # 概览里直接告诉前端「该不该点扫描」：从没扫过、或者最后一次是失败
        "needs_scan": latest is None or latest.status in ("FAILED", "RUNNING"),
    })


@audit_router.post("/scan")
async def run_audit_scan(
    payload: AuditScanRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles("admin")),
):
    """跑一次扫描。

    同步执行而不是丢后台队列：本项目没有任务队列，硬塞一个「稍后查看」的异步接口
    只会让人不知道该等多久。7 天窗口在这个数据量下是毫秒级。
    真到需要异步的量级，再补 ``status=RUNNING`` 的轮询接口也不迟 ——
    ``sys_audit_run`` 已经留了 RUNNING 状态和 ``steps``，接的时候不用改表。
    """
    if (payload.start is None) != (payload.end is None):
        raise HTTPException(status_code=400, detail="start 与 end 必须同时提供，或都不提供")

    try:
        result = await pipeline.scan(
            db,
            days=payload.days,
            start=payload.start,
            end=payload.end or datetime.now(),
            triggered_by=current_user.username,
            allow_llm=payload.use_llm,
        )
    except ValueError as exc:
        # 窗口不合法这类输入问题，属于 400 而不是 500
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return success_response(msg="扫描完成", data=result)


@audit_router.get("/runs/{run_id}")
async def get_audit_run(
    run_id: int,
    include_dismissed: bool = Query(False, description="是否带上已确认的发现"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles("admin")),
):
    """一次扫描的明细：结论、发现、每步耗时与覆盖度。"""
    run = await audit_crud.get_run(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="扫描记录不存在")

    findings = await audit_crud.list_findings(db, run_id, include_dismissed=include_dismissed)
    coverage = run.coverage or {}
    by_severity = {"HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for item in findings:
        level = item.get("severity") or ""
        by_severity[level] = by_severity.get(level, 0) + 1

    return success_response(data={
        "run_id": run.id,
        "status": run.status,
        "window_start": run.window_start,
        "window_end": run.window_end,
        "event_count": run.event_count,
        "finding_count": run.finding_count,
        # 结论与扫描接口用同一个 report.headline 生成，避免「扫描时说 3 条、
        # 回头翻记录时说 2 条」—— 两次读的发现集可能因为 dismiss 而不一样，
        # 但文案规则必须只有一份。
        "headline": report.headline(
            findings, coverage, coverage.get("rows_read") or run.event_count or 0
        ),
        "by_severity": by_severity,
        "coverage": coverage,
        "complete": not coverage.get("notes") and not coverage.get("rows_unparsed"),
        "steps": run.steps or [],
        "triggered_by": run.triggered_by or "",
        "created_at": run.created_at,
        "finished_at": run.finished_at,
        "findings": findings,
    })


@audit_router.post("/findings/{finding_id}/dismiss")
async def dismiss_audit_finding(
    finding_id: int,
    payload: AuditDismissRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_roles("admin")),
):
    """确认一条发现是正常操作，之后 30 天内不再重复报。

    只改状态，不做任何业务处置：「确认没问题」和「把账号停掉」是两回事，
    后者的权限不该被审计页顺便拿到。真要处置，去成员/教练管理里操作，
    那边有权限校验，也会留一条操作日志 —— 审计自己的动作同样要可审计。
    """
    row = await audit_crud.dismiss_finding(db, finding_id, current_user.username)
    if row is None:
        raise HTTPException(status_code=404, detail="发现不存在")

    if payload and payload.reason:
        # 备注追加到明细末尾，而不是覆盖 —— 原说明是证据的一部分，不能被改写
        row.detail = f"{row.detail or ''}\n确认备注：{payload.reason}".strip()

    await db.commit()
    return success_response(msg="已确认，30 天内不再重复提示")
