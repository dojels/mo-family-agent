"""微信侧经济服务长任务回传。

经济服务完成时间超过 Web/微信首轮等待时，la 只把任务号登记在待回传队列；
桥接进程里的这个常驻任务负责取回最终答复，直接推到原成员微信，并把同一段
答复写回会话历史。它不调用主模型、不改写结论。

必须跑在微信常驻进程里：主动推送需要活着的 context_token（见 reminder_push.py）。
窗口关着时任务留在队列里，下一轮继续试；发送成功后才标记 delivered。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Awaitable, Callable

from .. import config
from ..domain.econ_results import (
    SURFACE_WEIXIN,
    EconResultStore,
    append_result_event,
    failure_outcome,
    interpret_job,
)
from ..domain.finance_service import FinanceServiceClient, FinanceServiceError
from ..memory.turn_lock import turn_lock


class FinancePusher:
    def __init__(
        self,
        assistant_conn,
        memory_store,
        *,
        client: FinanceServiceClient,
        send_to: Callable[[str, int | None], Awaitable[tuple[bool, str]]],
        settings: config.Settings | None = None,
        interval_s: float = 30.0,
        log: Callable[[str], None] | None = None,
    ) -> None:
        self.assistant = assistant_conn
        self.memory_store = memory_store
        self.store = EconResultStore(assistant_conn)
        self.client = client
        self.send_to = send_to
        self.settings = settings or config.get_settings()
        self.interval_s = max(5.0, float(interval_s))
        self.log = log
        self.ticks = 0
        self._stop = False

    def _say(self, text: str) -> None:
        if self.log is not None:
            self.log(text)
        else:
            print("[econ-push] " + text, flush=True)

    def close(self) -> None:
        for conn in (self.assistant, getattr(self.memory_store, "conn", None)):
            if conn is None:
                continue
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass

    async def run_once(self, *, limit: int = 4) -> int:
        delivered = 0
        seen: set[int] = set()
        lock_dir = Path(config.ARCHIVE_DIR) / ".locks"
        for _ in range(max(0, int(limit))):
            row = self.store.claim(SURFACE_WEIXIN, exclude_ids=seen)
            if row is None:
                break
            seen.add(row.id)
            try:
                if not row.terminal:
                    try:
                        job: dict[str, Any] = await self.client.get_job(row.econ_job_id)
                    except FinanceServiceError as exc:
                        if getattr(exc, "status_code", None) == 404:
                            outcome = failure_outcome("任务不存在或已过期")
                            self.store.update_job(
                                row.id,
                                job_status=outcome.job_status,
                                answer_text=outcome.answer_text,
                                error=outcome.error,
                            )
                            row = self.store.get(row.id)
                        else:
                            self.store.release(row.id, error=str(exc)[:500])
                            continue
                    else:
                        outcome = interpret_job(job)
                        self.store.update_job(
                            row.id,
                            job_status=outcome.job_status,
                            answer_text=outcome.answer_text or None,
                            error=outcome.error,
                        )
                        row = self.store.get(row.id)
                    if row is None:
                        continue
                    if not row.terminal:
                        self.store.release(row.id, error="任务仍在运行")
                        continue
                text = row.answer_text.strip()
                if not text:
                    outcome = failure_outcome("任务没有返回可用答复")
                    self.store.update_job(
                        row.id, job_status="failed", answer_text=outcome.answer_text, error=outcome.error
                    )
                    row = self.store.get(row.id)
                    if row is None:
                        continue
                    text = row.answer_text
                if row.member_id is None:
                    self.store.release(row.id, error="任务缺少成员作用域")
                    continue
                if row.history_seq is None:
                    try:
                        async with turn_lock(row.session_id, timeout=0.5, directory=lock_dir):
                            seq = append_result_event(self.memory_store, row, text)
                            self.store.set_history_seq(row.id, seq)
                    except TimeoutError:
                        self.store.release(row.id, error="当前会话正在跑另一轮，稍后重试")
                        continue
                ok, reason = await self.send_to(text, int(row.member_id))
                if not ok:
                    self.store.release(row.id, error="微信未送达:" + str(reason)[:300])
                    continue
                self.store.mark_delivered(row.id)
                delivered += 1
            except Exception as exc:  # noqa: BLE001 - 一条失败不打死常驻任务
                self.store.release(row.id, error=type(exc).__name__ + ": " + str(exc)[:200])
        return delivered

    async def run_forever(self) -> None:
        while not self._stop:
            try:
                self.ticks += 1
                count = await self.run_once()
                if count:
                    self._say("已回传 " + str(count) + " 条经济服务长任务结果")
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._say("回传轮次异常:" + type(exc).__name__ + " " + str(exc)[:200])
            await asyncio.sleep(self.interval_s)
