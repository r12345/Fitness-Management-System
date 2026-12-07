"""编排：把六段串成一次扫描，并保证「挂在哪一步」是可见的。

顺序不是随意的，每一步的输入都是上一步的输出，而且**每一步都能单独降级**：

    读取日志 → 规则还原 →(模型补全) 归并 → 判定 →(模型取证) 写说明 → 落库

括号里那两步是本轮新加的 Agent 环节，位置是刻意选的：

* **补全放在归并之前** —— correlator 按 ``action`` 和 ``target`` 切批次，
  还原不准会直接让批次切错，后面补再多次也没用。
* **取证放在判定之后** —— 规则先把「可疑」定下来，模型只能补充背景，
  不能反过来让判定变松。这是「模型不碰结论」的具体做法。
* **说明放在最后** —— 它只影响可读性，挂了也不该影响结论。

降级规则：

* 读取失败 → 整次扫描 FAILED。没有原料就什么都不该产出，
  绝不能返回一个「0 条发现」的空报告 —— 那会被读成「一切正常」。
* 规则还原失败 → 整次 FAILED（没有事件就没有判定）。
* 模型补全失败 → 退回纯规则结果，覆盖度如实记「N 条未做模型补全」。
* 判定失败 → 整次 FAILED（这条链路的结论就是判定结果，没有它等于没扫）。
* 取证失败 → 跳过，说明照写。
* 写说明失败 → 退回模板，不影响结论。

**模型是同步阻塞调用**，而这里是 async。所有模型环节都过
``asyncio.to_thread``，否则一次 14 秒的推理会把整个事件循环卡住
（本地 7B 在 CPU 上就是这么慢）。

粒度上还有一个刻意的选择：**一次扫描只开一个事务**。
发现和扫描批次要么一起落库、要么一起不落，不会出现「有发现但不知道属于哪次扫描」。
唯一例外是失败路径 —— 那里会先把 FAILED 状态提交掉，否则回滚后
连「曾经尝试扫过但失败了」都留不下来。
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from fitness_management.crud import audit as audit_crud

from . import (
    correlator,
    events as events_mod,
    explain,
    explainer,
    investigator,
    llm,
    report,
    reconstructor,
    rules,
)
from .base import Coverage, Step, digest, run_step

logger = logging.getLogger(__name__)

DEFAULT_DAYS = 7
MAX_DAYS = 90
ROW_LIMIT = 20000


async def scan(
    db: AsyncSession,
    *,
    days: int = DEFAULT_DAYS,
    start: datetime | None = None,
    end: datetime | None = None,
    triggered_by: str | None = None,
    allow_llm: bool | None = None,
) -> dict:
    """跑一次审计扫描。

    :param days: 回溯天数（``start`` 未指定时生效），上限 ``MAX_DAYS``。
    :param start/end: 显式窗口，测试与补扫用；给了就不再按 days 算。
    :param allow_llm: ``None`` 表示跟随 ``AUDIT_LLM_ENABLED``（正常情况）；
        显式传 ``False`` 用于「只想要确定性结论」的场景，比如对照实验 ——
        同一窗口跑两遍，一遍带模型一遍不带，才能说清模型到底值不值。
    """
    if allow_llm is None:
        allow_llm = llm.enabled()
    end = end or datetime.now()
    start = start or (end - timedelta(days=max(1, min(days, MAX_DAYS))))
    if start >= end:
        raise ValueError("扫描窗口不合法：起始时间必须早于结束时间")

    coverage = Coverage(
        window_start_ms=int(start.timestamp() * 1000),
        window_end_ms=int(end.timestamp() * 1000),
    )
    steps: list[dict] = []

    run = await audit_crud.create_run(
        db, window_start=start, window_end=end, triggered_by=triggered_by
    )
    # 立刻提交，让批次记录独立落库。
    #
    # 原来这里是「一次扫描只开一个事务」，加了模型之后这个假设不成立了：
    # 本地 7B 跑完整条链路要 3 分钟，如果从 create_run 到最后的 commit 一直
    # 挂着同一个事务，这段时间 sys_log 上会压着锁 —— 实测把并发写入的回归脚本
    # 直接卡成 `Lock wait timeout exceeded (1205)`。
    # 审计是旁路功能，**绝不能因为它跑得久就把主业务锁住**，所以改成：
    # 所有 DB 读写挤到前后两端，中间（还原/归并/判定/模型）不持事务。
    await db.commit()

    # ---- ① 读取日志 ----
    started = time.perf_counter()
    try:
        rows = await audit_crud.load_log_rows(db, start, end, limit=ROW_LIMIT)
        total = await audit_crud.count_log_rows(db, start, end)
    except Exception as exc:  # noqa: BLE001
        await _fail(db, run, steps + [
            Step(agent="loader", status="FAILED", error=f"{type(exc).__name__}: {exc}",
                 ms=int((time.perf_counter() - started) * 1000)).as_dict()
        ], coverage)
        raise

    steps.append(
        Step(
            agent="loader",
            ms=int((time.perf_counter() - started) * 1000),
            size_out=len(rows),
            output_digest=digest([row.get("id") for row in rows]),
            note="" if total <= len(rows) else f"窗口内共 {total} 条，被上限截断",
        ).as_dict()
    )
    coverage.rows_read = len(rows)
    if total > len(rows):
        coverage.notes.append(f"窗口内共 {total} 条日志，本次只读了最早的 {len(rows)} 条")

    # 读完就结束读事务：后面全是内存计算与模型调用，不该再压着数据库
    await db.commit()

    # ---- ② 还原 ----
    reconstructed, step = run_step(
        "reconstructor", lambda: events_mod.reconstruct(rows), size_in=len(rows)
    )
    events, stats = reconstructed if reconstructed else ([], {"unparsed": len(rows)})
    if reconstructed is None:
        step.note = "整段还原失败，本次不产出任何结论"
        await _fail(db, run, steps + [step.as_dict()], coverage)
        raise RuntimeError("日志还原失败，无法继续审计")

    coverage.rows_unparsed = stats.get("unparsed", 0)
    step.note = "读列 {} 条 / 从内容还原 {} 条".format(
        stats.get("from_column", 0), stats.get("from_content", 0)
    )
    steps.append(step.as_dict())

    # ---- ②.5 模型补全（Agent：只补规则盲区）----
    # 位置必须在归并之前：correlator 按 action/target 切批次，
    # 还原错了批次就切错了，后面补多少次都救不回来。
    if allow_llm:
        payload, llm_step = await asyncio.to_thread(
            run_step,
            "reconstructor_llm",
            lambda: reconstructor.enrich(events),
            len(events),
        )
        llm_step.model = llm.describe().get("model", "")
        if payload is not None:
            events, enrich = payload
            llm_step.tokens_in = enrich.get("tokens_in", 0)
            llm_step.tokens_out = enrich.get("tokens_out", 0)
            llm_step.size_out = enrich.get("filled", 0)
            if enrich.get("available"):
                llm_step.note = (
                    "盲区 {} 行 / 去重 {} 句 / 补全 {} 行 / 未变 {} 行".format(
                        enrich["candidates"], enrich["unique"],
                        enrich["filled"], enrich["nochange"],
                    )
                )
            else:
                # 模型不可用不是错误：纯规则结果本身有效，只是覆盖度要收紧
                llm_step.note = "模型不可用，保留纯规则结果：" + (enrich.get("reason") or "")
            if enrich.get("skipped"):
                llm_step.note += " / 超上限未处理 {} 条".format(enrich["skipped"])
                coverage.notes.append(
                    "{} 条日志未做模型补全（超出单次上限）".format(enrich["skipped"])
                )
            coverage.rows_unparsed = sum(1 for event in events if event.action == "other")
        else:
            llm_step.note = "模型补全整段失败，保留纯规则结果"
            coverage.notes.append("模型补全失败，本次仅用规则还原结果")
        steps.append(llm_step.as_dict())

    # ---- ③ 归并 ----
    bursts, step = run_step("correlator", lambda: correlator.correlate(events), size_in=len(events))
    bursts = bursts or []
    steps.append(step.as_dict())

    # ---- ④ 账号状态（跨表关联，这一层的价值全在这里）----
    started = time.perf_counter()
    try:
        states = await audit_crud.load_account_states(db, [b.actor for b in bursts])
    except Exception as exc:  # noqa: BLE001
        # 拿不到档案只影响 ACCOUNT_ANOMALY 一条规则，不该让整次扫描失败
        states = {}
        coverage.notes.append("账号档案读取失败，已跳过「账号状态异常」判定")
        steps.append(Step(agent="account_state", status="FAILED",
                          error=f"{type(exc).__name__}: {exc}",
                          ms=int((time.perf_counter() - started) * 1000)).as_dict())
    else:
        missing = sum(1 for state in states.values() if not state.get("exists", True))
        coverage.account_states_missing = missing
        steps.append(Step(agent="account_state",
                          ms=int((time.perf_counter() - started) * 1000),
                          size_out=len(states),
                          output_digest=digest(sorted(states.items())),
                          note="" if not missing else f"{missing} 个操作人查不到档案").as_dict())

    # 人工确认过的（规则 + 对象）在有效期内不再重复报。
    # 在这里读、而不是在判定之后读，是为了把「所有 DB 读取」都压在模型环节之前。
    try:
        dismissed = await audit_crud.load_dismissed_keys(db)
    except Exception as exc:  # noqa: BLE001
        # 读不到白名单最多是多报几条，不该让整次扫描失败
        dismissed = set()
        coverage.notes.append("白名单读取失败，本次未做误报抑制")
        logger.info("白名单读取失败：%s", exc)
    # DB 阶段到此结束
    await db.commit()

    # ---- ⑤ 判定 ----
    findings, step = run_step("detector", lambda: rules.detect(bursts, states), size_in=len(bursts))
    if findings is None:
        step.note = "规则引擎失败，本次结论不可用"
        await _fail(db, run, steps + [step.as_dict()], coverage)
        raise RuntimeError("规则判定失败，无法产出审计结论")

    suppressed = [f for f in findings if (f.rule_id, f.subject) in dismissed]
    findings = [f for f in findings if (f.rule_id, f.subject) not in dismissed]
    if suppressed:
        step.note = "{} 条为此前已确认的正常操作，未重复报告".format(len(suppressed))
    steps.append(step.as_dict())

    # ---- ⑤.5 模型取证（Agent：自己决定补什么背景）----
    # 放在判定之后，是因为模型只能补充背景，不能反过来说服规则降级。
    # 按严重度取前 N 条：低危条目不值得为它等一次 7B 推理。
    if allow_llm and findings:
        head = _ranked(findings)
        payload, probe_step = await asyncio.to_thread(
            run_step,
            "investigator",
            lambda: [investigator.investigate(f, events) for f in head],
            len(head),
        )
        probe_step.model = llm.describe().get("model", "")
        metas = payload or []
        probe_step.tokens_in = sum(m.get("tokens_in", 0) for m in metas)
        probe_step.tokens_out = sum(m.get("tokens_out", 0) for m in metas)
        added = sum(m.get("added", 0) for m in metas)
        probe_step.size_out = added
        probe_step.note = "对 {} 条高优先级发现取证，追加证据 {} 条".format(len(head), added)
        if metas and all(not m.get("executed") for m in metas):
            probe_step.note = "模型判断均无需追加证据"
        steps.append(probe_step.as_dict())

    # ---- ⑥ 写说明（LLM + Critic 重写回路）----
    payload, step = await asyncio.to_thread(
        run_step, "explainer", lambda: _write_details(findings, allow_llm), len(findings)
    )
    step.model = llm.describe().get("model", "") if allow_llm else ""
    if payload is None:
        step.note = "说明生成失败，保留空说明"
        payload = (findings, {})
    findings, explain_summary = payload
    step.size_out = len(findings)
    step.attempts = explain_summary.get("attempts", 0)
    step.tokens_in = explain_summary.get("tokens_in", 0)
    step.tokens_out = explain_summary.get("tokens_out", 0)
    if allow_llm:
        step.note = "模型 {} 条 / 模板 {} 条 / 被打回 {} 条".format(
            explain_summary.get("llm", 0),
            explain_summary.get("template", 0),
            explain_summary.get("rejected", 0),
        )
        if explain_summary.get("reasons"):
            # 打回原因进 note：prompt 该不该改，看这一行就够
            step.error = "；".join(explain_summary["reasons"])
    steps.append(step.as_dict())

    # ---- ⑦ 落库 ----
    coverage.rows_fallback = stats.get("from_content", 0)
    status = "SUCCEEDED" if coverage.complete else "DEGRADED"
    saved = await audit_crud.save_findings(db, run.id, findings)
    # 回填落库后的编号：扫描结果里直接给出，前端不用再查一次 run 明细
    for finding, row in zip(findings, saved):
        finding.id = row.id
    await audit_crud.finish_run(
        db,
        run,
        status=status,
        event_count=len(bursts),
        finding_count=len(findings),
        coverage=coverage.as_dict(),
        steps=steps,
    )
    await db.commit()

    summary = report.summarize(
        findings, coverage.as_dict(), len(rows), len(bursts), start, end
    )
    return {
        "run_id": run.id,
        "status": status,
        "summary": summary,
        "findings": [finding.as_dict() for finding in findings],
        "steps": steps,
        "markdown": report.to_markdown(summary, findings),
    }


# ----------------------------------------------------------------------
# 说明生成：模型与模板的混合
# ----------------------------------------------------------------------
def _ranked(findings: list) -> list:
    """按严重度取前 N 条。

    ``max_findings`` 存在的原因很实际：本地 7B 一条说明要 14 秒，
    20 条发现就是 5 分钟。审计是给人看的东西，等 5 分钟才出报告，
    人会去看第二遍的概率几乎为零。低危条目用模板足够。
    换成云端模型时这个上限会自动放开（见 ``llm.limits()``）。
    """
    limit = int(llm.limits()["max_findings"])
    ranked = sorted(findings, key=lambda item: rules.SEVERITY_ORDER.get(item.severity, 99))
    return ranked[:limit]


def _write_details(findings: list, allow_llm: bool):
    """前 N 条走模型（带 Critic 回路），其余走模板。

    :return: (findings, 汇总统计)
    """
    if not allow_llm:
        for finding in findings:
            finding.detail = explain.explain(finding)
        return findings, {"llm": 0, "template": len(findings), "rejected": 0,
                          "attempts": 0, "tokens_in": 0, "tokens_out": 0, "reasons": []}

    chosen = {id(item) for item in _ranked(findings)}
    head = [item for item in findings if id(item) in chosen]
    tail = [item for item in findings if id(item) not in chosen]

    head, summary = explainer.explain_all(head)
    # 未被选中的条目仍要过一遍模板 + 校验，不能留着空 detail
    for item in tail:
        item.detail = explain.explain(item)
    summary["template"] = summary.get("template", 0) + len(tail)
    return findings, summary


async def _fail(db: AsyncSession, run, steps: list, coverage: Coverage) -> None:
    """把失败落库并提交。

    失败路径必须自己提交：调用方（API）拿到异常后 get_db 会 rollback，
    不先提交的话「这次尝试过但失败了」的记录会一起消失 ——
    而「审计今天没跑」和「审计跑了但挂了」是两件完全不同的事。
    """
    try:
        await audit_crud.finish_run(
            db, run,
            status="FAILED",
            event_count=0,
            finding_count=0,
            coverage=coverage.as_dict(),
            steps=steps,
        )
        await db.commit()
    except Exception:  # noqa: BLE001
        # 连失败都记不下来就只能放弃了，但绝不能盖住原始异常
        await db.rollback()
