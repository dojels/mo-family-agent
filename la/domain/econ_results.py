"""经济服务异步结果在 la 的待回传队列。

经济服务自己保存任务与最终答复；la 只登记“哪个 job 要发回哪个成员的哪个会话”。
Web 在页面轮询时取回，微信由 FinancePusher 主动取回。两边都先取任务、再落会话
历史，成功送达后才标记 delivered；进程被杀时允许重试（at-least-once），不会把
任务误标成已送达。

这里不调用模型，也不重写经济服务答案。表在 assistant.db 迁移 34。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..base.clock import utc_now_iso

SURFACE_WEB = "web"
SURFACE_WEIXIN = "weixin"
SURFACES = (SURFACE_WEB, SURFACE_WEIXIN)
TERMINAL_JOB_STATUSES = frozenset({"succeeded", "failed"})
RELIVERY_LEASE_S = 120.0


@dataclass(frozen=True)
class PendingResult:
    id: int
    econ_job_id: str
    member_id: int | None
    session_id: str
    surface: str
    question: str
    status: str
    job_status: str
    attempts: int
    history_seq: int | None
    answer_text: str
    last_error: str
    created_at: str
    claimed_at: str | None
    last_checked_at: str | None
    delivered_at: str | None

    @property
    def terminal(self) -> bool:
        return self.job_status in TERMINAL_JOB_STATUSES


@dataclass(frozen=True)
class JobOutcome:
    job_status: str
    answer_text: str
    error: str


def interpret_job(job: dict[str, Any]) -> JobOutcome:
    """把经济服务任务转成可回传文本；失败也生成明确提示，不静默丢。"""
    status = str(job.get("status") or "")
    if status == "succeeded":
        answer = str(job.get("answer") or "").strip()
        if answer:
            return JobOutcome("succeeded", answer, "")
        return JobOutcome("failed", "经济分析任务没有返回可用答复。", "empty answer")
    if status == "failed":
        detail = str(job.get("error") or "任务失败")[:500]
        return JobOutcome("failed", "经济分析任务没有完成：" + detail, detail)
    if status in {"queued", "running"}:
        return JobOutcome(status, "", "")
    detail = "未知任务状态:" + (status or "空")
    return JobOutcome("failed", "经济分析任务没有完成：" + detail, detail)


def failure_outcome(reason: str) -> JobOutcome:
    detail = str(reason or "未知错误")[:500]
    return JobOutcome("failed", "经济分析任务没有完成：" + detail, detail)


def append_result_event(memory_store: Any, row: PendingResult, text: str) -> int:
    """把最终答复作为会话里的下一条助手消息落盘；不调用主模型。"""
    event = memory_store.append(
        row.session_id,
        "assistant/message",
        {
            "text": str(text),
            "via": "econ",
            "econ_job_id": row.econ_job_id,
        },
    )
    return int(event.seq)


class EconResultStore:
    """assistant.db 中的待回传队列。调用方给专用连接，避免和正在进行的会话事务串写。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        if self.conn.row_factory is None:
            self.conn.row_factory = sqlite3.Row

    def _row(self, row: sqlite3.Row | None) -> PendingResult | None:
        if row is None:
            return None
        return PendingResult(
            id=int(row["id"]),
            econ_job_id=str(row["econ_job_id"]),
            member_id=None if row["member_id"] is None else int(row["member_id"]),
            session_id=str(row["session_id"]),
            surface=str(row["surface"]),
            question=str(row["question"]),
            status=str(row["status"]),
            job_status=str(row["job_status"]),
            attempts=int(row["attempts"]),
            history_seq=None if row["history_seq"] is None else int(row["history_seq"]),
            answer_text=str(row["answer_text"]),
            last_error=str(row["last_error"]),
            created_at=str(row["created_at"]),
            claimed_at=None if row["claimed_at"] is None else str(row["claimed_at"]),
            last_checked_at=None if row["last_checked_at"] is None else str(row["last_checked_at"]),
            delivered_at=None if row["delivered_at"] is None else str(row["delivered_at"]),
        )

    def enqueue(
        self,
        *,
        job_id: str,
        member_id: int | None,
        session_id: str,
        surface: str,
        question: str,
    ) -> int:
        key = str(job_id or "").strip()
        if not key:
            raise ValueError("缺少经济服务任务号")
        session = str(session_id or "").strip()
        if not session:
            raise ValueError("缺少会话")
        if surface not in SURFACES:
            raise ValueError("不支持的异步回传渠道")
        member = None if member_id is None else int(member_id)
        self.conn.execute(
            "INSERT OR IGNORE INTO econ_pending_results"
            " (econ_job_id, member_id, session_id, surface, question, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (key, member, session, surface, str(question or "")[:4000], utc_now_iso()),
        )
        self.conn.commit()
        found = self.conn.execute(
            "SELECT id FROM econ_pending_results WHERE econ_job_id = ?", (key,)
        ).fetchone()
        if found is None:
            raise RuntimeError("无法登记经济服务待回传任务")
        return int(found["id"])

    def _now(self, now: datetime | None = None) -> datetime:
        return now or datetime.now(timezone.utc)

    def release_stale(self, *, now: datetime | None = None, lease_s: float = RELIVERY_LEASE_S) -> int:
        moment = self._now(now)
        cutoff = (moment - timedelta(seconds=max(0.0, float(lease_s)))).isoformat(timespec="seconds")
        cursor = self.conn.execute(
            "UPDATE econ_pending_results SET status = 'pending', claimed_at = NULL,"
            " last_error = CASE WHEN last_error = '' THEN '上次领取超时' ELSE last_error END"
            " WHERE status = 'delivering' AND claimed_at IS NOT NULL AND claimed_at <= ?",
            (cutoff,),
        )
        self.conn.commit()
        return int(cursor.rowcount)

    def claim(
        self,
        surface: str,
        *,
        member_id: int | None = None,
        session_id: str | None = None,
        exclude_ids: set[int] | None = None,
        now: datetime | None = None,
    ) -> PendingResult | None:
        if surface not in SURFACES:
            raise ValueError("不支持的异步回传渠道")
        self.conn.commit()
        self.release_stale(now=now)
        moment = self._now(now)
        clause = " AND member_id = ?" if member_id is not None else ""
        if session_id:
            clause += " AND session_id = ?"
        if exclude_ids:
            clause += " AND id NOT IN (" + ",".join("?" for _ in exclude_ids) + ")"
        params: list[Any] = [moment.isoformat(timespec="seconds"), surface]
        if member_id is not None:
            params.append(int(member_id))
        if session_id:
            params.append(str(session_id))
        if exclude_ids:
            params.extend(sorted(int(item) for item in exclude_ids))
        row = self.conn.execute(
            "UPDATE econ_pending_results SET status = 'delivering', claimed_at = ?,"
            " attempts = attempts + 1 WHERE id = ("
            " SELECT id FROM econ_pending_results WHERE status = 'pending'"
            " AND surface = ?" + clause + " ORDER BY id LIMIT 1"
            ") RETURNING *",
            params,
        ).fetchone()
        self.conn.commit()
        return self._row(row)

    def update_job(
        self,
        row_id: int,
        *,
        job_status: str,
        answer_text: str | None = None,
        error: str = "",
    ) -> None:
        self.conn.execute(
            "UPDATE econ_pending_results SET job_status = ?,"
            " answer_text = COALESCE(?, answer_text), last_error = ?,"
            " last_checked_at = ? WHERE id = ?",
            (
                str(job_status), None if answer_text is None else str(answer_text),
                str(error or "")[:1000], utc_now_iso(), int(row_id),
            ),
        )
        self.conn.commit()

    def release(self, row_id: int, *, error: str = "") -> None:
        self.conn.execute(
            "UPDATE econ_pending_results SET status = 'pending', claimed_at = NULL,"
            " last_error = ?, last_checked_at = ? WHERE id = ?",
            (str(error or "")[:1000], utc_now_iso(), int(row_id)),
        )
        self.conn.commit()

    def set_history_seq(self, row_id: int, seq: int) -> None:
        self.conn.execute(
            "UPDATE econ_pending_results SET history_seq = ? WHERE id = ?",
            (int(seq), int(row_id)),
        )
        self.conn.commit()

    def mark_delivered(self, row_id: int) -> None:
        self.conn.execute(
            "UPDATE econ_pending_results SET status = 'delivered', claimed_at = NULL,"
            " delivered_at = ?, last_checked_at = ? WHERE id = ?",
            (utc_now_iso(), utc_now_iso(), int(row_id)),
        )
        self.conn.commit()

    def get(self, row_id: int) -> PendingResult | None:
        row = self.conn.execute(
            "SELECT * FROM econ_pending_results WHERE id = ?", (int(row_id),)
        ).fetchone()
        return self._row(row)

    def pending_count(self, *, surface: str | None = None, member_id: int | None = None) -> int:
        sql = "SELECT COUNT(*) AS n FROM econ_pending_results WHERE status IN ('pending','delivering')"
        params: list[Any] = []
        if surface is not None:
            sql += " AND surface = ?"
            params.append(str(surface))
        if member_id is not None:
            sql += " AND member_id = ?"
            params.append(int(member_id))
        row = self.conn.execute(sql, params).fetchone()
        return int(row["n"]) if row is not None else 0
