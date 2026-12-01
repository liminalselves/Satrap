"""后台任务向当前插件宿主报告的有界完成记录"""

from dataclasses import dataclass
from typing import Literal

BackgroundJobKind = Literal["subagent", "shell"]


@dataclass(frozen=True)
class BackgroundJobNotice:
    """一轮后台任务结束时交给所属会话的结果"""

    job_id: str
    """创建时分配的会话内任务标识"""
    execution: int
    """同一任务被续跑后递增的完成序号"""
    kind: BackgroundJobKind
    """结果对应的工具类别"""
    status: str
    """结束时的任务终态"""
    summary: str
    """要交给主工作流的有界摘要, 完整结果留在发起插件"""
    wake: bool = True
    """结果是否交给主工作流处理, 取消等纯状态更新可关闭"""

    @property
    def input_id(self) -> str:
        """同一后台执行用于宿主投递去重的标识"""
        return f"job:{self.kind}:{self.job_id}:{self.execution}"
