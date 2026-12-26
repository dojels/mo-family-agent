"""Web 聊天页的经济服务异步结果取回。

Web 没有常驻推送通道，但用户打开着聊天页时每几秒轮询一次即可；页面关着时任务
仍留在服务端与 la 的待回传队列里，下次打开聊天页再取回。这里不调用主模型，
只把经济服务最终答案作为一条 assistant/message 落进同一会话。
"""

from __future__ import annotations

from pathlib import Path

from .. import config
from ..domain.econ_results import (
    SURFACE_WEB,
    EconResultStore,
    append_result_event,
    failure_outcome,
    interpret_job,
)
from ..domain.finance_service import FinanceServiceClient, FinanceServiceError
from ..memory.turn_lock import turn_lock


async def pump_web_results(
    *,
    assistant_conn,
    memory_store,
    client: FinanceServiceClient,
    member_id: int,
    session_id: str,
    limit: int = 3,
) -> int:
    """最多处理 limit 条 Web 待回传任务；返回本轮落进会话历史的条数。"""
    store = EconResultStore(assistant_conn)
    delivered = 0
    seen: set[int] = set()
    lock_dir = Path(config.ARCHIVE_DIR) / ".locks"
    for _ in range(max(0, int(limit))):
        row = store.claim(
            SURFACE_WEB, member_id=member_id, session_id=session_id, exclude_ids=seen
        )
        if row is None:
            break
        seen.add(row.id)
        try:
            if not row.terminal:
                job = {"status": "failed", "error": "未取得任务状态"}
                try:
                    job = await client.get_job(row.econ_job_id)
                except FinanceServiceError as exc:
                    if getattr(exc, "status_code", None) == 404:
                        outcome = failure_outcome("任务不存在或已过期")
                        store.update_job(
                            row.id,
                            job_status=outcome.job_status,
                            answer_text=outcome.answer_text,
                            error=outcome.error,
                        )
                        row = store.get(row.id)
                    else:
                        store.release(row.id, error=str(exc)[:500])
                        continue
                else:
                    outcome = interpret_job(job)
                    store.update_job(
                        row.id,
                        job_status=outcome.job_status,
                        answer_text=outcome.answer_text or None,
                        error=outcome.error,
                    )
                    row = store.get(row.id)
                if row is None:
                    continue
                if not row.terminal:
                    store.release(row.id, error="任务仍在运行")
                    continue
            text = row.answer_text.strip()
            if not text:
                outcome = failure_outcome("任务没有返回可用答复")
                store.update_job(
                    row.id, job_status=outcome.job_status, answer_text=outcome.answer_text, error=outcome.error
                )
                row = store.get(row.id)
                if row is None:
                    continue
                text = row.answer_text
            if row.history_seq is None:
                try:
                    async with turn_lock(row.session_id, timeout=0.5, directory=lock_dir):
                        seq = append_result_event(memory_store, row, text)
                        store.set_history_seq(row.id, seq)
                except TimeoutError:
                    store.release(row.id, error="当前会话正在处理另一轮，稍后重试")
                    continue
            store.mark_delivered(row.id)
            delivered += 1
        except Exception as exc:  # noqa: BLE001 - 单条失败释放后重试，不清空队列
            store.release(row.id, error=type(exc).__name__ + ": " + str(exc)[:200])
    return delivered
