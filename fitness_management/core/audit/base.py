"""审计链路的公共外壳：每一步都留耗时与输出指纹。

为什么非要记指纹——审计结论是「有人做了不该做的事」这种话，
一旦被质疑就必须能复现。两次扫描同样的窗口，如果指纹变了，
说明中间有东西不稳定（规则改过、数据变了、或者代码里混进了随机性），
先把这个暴露出来，比事后争论「上次为什么报这条」便宜得多。

指纹只证明「输入相同则输出相同」，不存原文：
日志内容里有会员姓名和手机号，不该为了排障把它们复制到第二张表。

每一步都就地降级：某一步抛异常时返回 ``None`` + 记错误，
由编排层决定「整体失败」还是「带缺口继续」。审计是旁路功能，
一次扫描挂掉不能让任何业务受影响 —— 它本来就不在任何业务事务里。
"""
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


def digest(payload: Any) -> str:
    """输出指纹：结构稳定、与键顺序无关的短哈希。"""
    try:
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = repr(payload)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


@dataclass
class Step:
    """一步的执行记录。

    后四个字段是给「用模型的那几步」准备的：没有 token 和重试次数，
    报告里就只能写「跑了模型」，说不出花了多少、值不值。
    """

    agent: str
    status: str = "OK"
    ms: int = 0
    size_in: int = 0
    size_out: int = 0
    output_digest: str = ""
    note: str = ""
    error: str = ""
    # --- 模型用量（非模型步骤保持 0）---
    tokens_in: int = 0
    tokens_out: int = 0
    # Critic 打回次数。0 表示一次通过，-1 表示没走模型
    attempts: int = 0
    model: str = ""

    def as_dict(self) -> dict:
        return {
            "agent": self.agent,
            "status": self.status,
            "ms": self.ms,
            "size_in": self.size_in,
            "size_out": self.size_out,
            "output_digest": self.output_digest,
            "note": self.note,
            "error": self.error,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "attempts": self.attempts,
            "model": self.model,
        }


def run_step(
    agent: str,
    fn: Callable[[], Any],
    size_in: int = 0,
    on_error: Any = None,
) -> tuple[Any, Step]:
    """跑一步，把耗时、规模、指纹和异常都收进 Step。

    :param on_error: 失败时返回的兜底值。默认 None 表示「这一步没产出」，
        调用方必须显式处理 None，不允许当成空列表混过去 ——
        「没读到」和「读到了 0 条」在审计里是两个完全不同的结论。
    """
    step = Step(agent=agent, size_in=size_in)
    started = time.perf_counter()
    try:
        output = fn()
    except Exception as exc:  # noqa: BLE001  旁路功能，任何异常都不该冒泡到业务
        step.status = "FAILED"
        step.error = f"{type(exc).__name__}: {exc}"
        step.ms = int((time.perf_counter() - started) * 1000)
        logger.warning("审计步骤 %s 失败：%s", agent, step.error)
        return on_error, step

    step.ms = int((time.perf_counter() - started) * 1000)
    if output is None:
        step.status = "EMPTY"
        return None, step

    step.size_out = len(output) if hasattr(output, "__len__") else 1
    step.output_digest = digest(output)
    return output, step


@dataclass
class Coverage:
    """覆盖度声明：这次扫描「少看了什么」。

    审计报告里最危险的一句话是「未发现异常」—— 它可能意味着真没有，
    也可能意味着那段时间根本没读到日志。把缺口量化出来，读者才能自己判断。
    """

    window_start_ms: int = 0
    window_end_ms: int = 0
    rows_read: int = 0
    rows_unparsed: int = 0
    rows_fallback: int = 0
    account_states_missing: int = 0
    notes: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "window_start_ms": self.window_start_ms,
            "window_end_ms": self.window_end_ms,
            "rows_read": self.rows_read,
            "rows_unparsed": self.rows_unparsed,
            "rows_fallback": self.rows_fallback,
            "account_states_missing": self.account_states_missing,
            "notes": list(self.notes),
        }

    @property
    def complete(self) -> bool:
        return not self.rows_unparsed and not self.notes


def merge_optional(*values: Optional[dict]) -> dict:
    """合并可选配置，None 直接跳过。"""
    result: dict = {}
    for value in values:
        if value:
            result.update(value)
    return result
