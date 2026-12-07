"""审计扫描与发现的请求模型。"""
from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


# ===== 请求模型 =====
class AuditScanRequest(BaseModel):
    """触发一次扫描。

    ``start`` / ``end`` 都为空时按 ``days`` 回溯；只给一个会退化成
    「从那个时间点到现在」，所以两个要么都给要么都不给 ——
    校验放在 pipeline 里（它同时是 Python 调用入口，不能只靠 pydantic 拦）。
    """

    days: int = Field(7, ge=1, le=90, description="回溯天数，未指定窗口时生效")
    start: Optional[datetime] = Field(None, description="窗口起点，补扫历史时用")
    end: Optional[datetime] = Field(None, description="窗口终点，默认当前时间")
    # 三态：不传 = 跟随 AUDIT_LLM_ENABLED；false = 只跑确定性链路。
    # 留这个开关是为了能做对照实验 —— 同一个窗口跑两遍，
    # 一遍带模型一遍不带，才说得清模型到底贡献了什么。
    use_llm: Optional[bool] = Field(
        None, description="是否启用模型环节；不传则跟随配置，false 表示只跑规则"
    )

    model_config = ConfigDict(from_attributes=True)


class AuditDismissRequest(BaseModel):
    """人工确认「这是正常操作」。"""

    reason: Optional[str] = Field(None, max_length=200, description="确认备注，记进发现明细")

    model_config = ConfigDict(from_attributes=True)
