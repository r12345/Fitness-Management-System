"""审计链路：把操作日志变成可执行的结论。

七段，每段都能单独跑、单独测。前四段是确定性的，后三段才是 Agent：

    events         一行日志 → 一个结构化事件（归一历史脏值、从中文内容还原对象）
    correlator     散落的事件 → 一次操作批次（孤立的一条永远合法，成串的才是信号）
    rules          批次 → 发现（确定性规则，不用模型，保证检出率可回归）
    explain        发现 → 带证据编号的说明（模板版 + Critic 校验）

    llm            模型客户端（OpenAI 兼容；不配 Key 时自动用本机 Ollama）
    reconstructor  Agent①：只补规则认不出的那部分日志（语义抽取）
    investigator   Agent②：自己决定这条结论还需要看什么背景（工具选择）
    explainer      Agent③：写说明，被 Critic 打回后带着原因重写（拒绝回路）

    pipeline       把上面这些串成一次扫描，落库并给出报告与覆盖度

**哪些用模型、哪些坚决不用**，这条边界是按「可验证性」划的，不是按「能不能用」：

* 检出（rules）不用 —— 审计的漏报是致命的，检出率必须能回归，不能今天 5 条明天 3 条。
* 证据校验（explain.verify）不用 —— 让模型校验模型会共谋；这里只需要集合运算。
* 语义抽取（reconstructor）用 —— 规则表永远覆盖不完新业务的中文说法。
* 写说明（explainer）用 —— 把结构化事实组织成因果叙述是模型的主场，但必须被 verify 约束。

模型任意一步挂掉都不影响结论：reconstructor 退回纯规则、investigator 跳过、
explainer 退回模板。降级链写在 ``pipeline`` 的模块文档里。

对外只用 :func:`scan`。其余函数是给测试和排障用的 —— 纯函数，不碰数据库。
"""
from .base import Coverage, Step, digest, run_step
from .correlator import Burst, correlate
from .events import AuditEvent, reconstruct
from .pipeline import scan
from .rules import Finding, detect

__all__ = [
    "AuditEvent",
    "Burst",
    "Coverage",
    "Finding",
    "Step",
    "correlate",
    "detect",
    "digest",
    "reconstruct",
    "run_step",
    "scan",
]
