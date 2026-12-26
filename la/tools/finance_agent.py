"""经济智能体工具：只调用独立经济服务，不在 la 进程里运行经济循环。"""

from __future__ import annotations

from typing import Any

from ..domain.econ_results import SURFACE_WEB, SURFACE_WEIXIN
from ..domain.finance_service import (
    FinanceServiceClient,
    FinanceServiceError,
    FinanceServicePending,
    ask_finance_service,
)


def make_finance_handler(
    service_client: FinanceServiceClient | None = None,
    *,
    context: Any = None,
    register_pending: Any = None,
):
    """给主助手工具注册表用的异步 handler。

    Web/微信里先短等；超过等待时间就登记任务号，最终答复由经济服务直接回传
    当前会话。没有会话上下文（CLI/旧单测）时保持原来的同步等待语义。
    """

    async def handle(params: dict[str, Any]) -> str:
        question = str(params.get("question") or "").strip()
        if not question:
            raise ValueError("缺少要分析的问题")
        surface = str(getattr(context, "surface", "") or "")
        member_id = getattr(context, "member_id", None)
        requester_ref = "member:" + str(member_id) if member_id is not None else None
        if context is not None and surface in {SURFACE_WEB, SURFACE_WEIXIN} and member_id is not None:
            settings = getattr(context, "settings", None)
            wait_s = getattr(settings, "econ_service_async_wait_s", None)
            try:
                return await ask_finance_service(
                    question,
                    client=service_client,
                    wait_s=wait_s,
                    requester_ref=requester_ref,
                )
            except FinanceServicePending as pending:
                if register_pending is None:
                    raise FinanceServiceError(
                        "经济服务已受理任务（任务号 " + pending.job_id
                        + "），但当前入口没有接入异步回传登记。"
                    ) from pending
                try:
                    register_pending(pending.job_id, question)
                except Exception as exc:  # noqa: BLE001 - 没登记就不能承诺直发
                    raise FinanceServiceError(
                        "经济服务已受理任务（任务号 " + pending.job_id
                        + "），但登记异步回传失败：" + type(exc).__name__ + ": " + str(exc)[:200]
                    ) from exc
                return (
                    "已提交经济服务任务（任务号 " + pending.job_id
                    + "）。最终答复会由经济服务直接发送到当前会话。"
                    "请只简短告知用户已受理、结果稍后直达；不要猜测答案，不要重复调用 finance_agent。"
                )
        return await ask_finance_service(
            question, client=service_client, requester_ref=requester_ref
        )

    return handle
