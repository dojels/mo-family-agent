"""错题复习写入的事务原子性。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from la.domain.receipts import ReceiptLog
from la.domain.schemas.study import ProblemCreate
from la.domain.services.study_service import StudyService
from la.storage import db
from la.storage.migrations import MIGRATIONS_ASSISTANT

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


class _BoomEmitStudy(StudyService):
    def _emit(self, event_type, payload, key=None, *, commit=True):
        super()._emit(event_type, payload, key=key, commit=commit)
        raise RuntimeError("写 outbox 之后的故障")


class StudyAtomicityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self._tmp.name) / "assistant.db")
        db.migrate(self.conn, MIGRATIONS_ASSISTANT)
        self.receipts = ReceiptLog(self.conn)
        self.service = StudyService(
            self.conn, receipts=self.receipts, now_provider=lambda: NOW,
        )
        self.problem = self.service.add_problem(ProblemCreate(
            subject="数学", stem_text="1+1=?", answer_text="2",
        ))

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _count(self, table: str) -> int:
        return int(self.conn.execute("SELECT count(*) FROM " + table).fetchone()[0])

    def test_single_unit_review_failure_rolls_back_log_receipt_outbox(self) -> None:
        unit_id = int(self.problem.review_units[0].id)
        before_logs = self._count("app_review_logs")
        before_receipts = self._count("ops_receipts")
        before_outbox = self._count("ops_outbox")
        before_reps = int(self.conn.execute(
            "SELECT reps FROM app_review_units WHERE id = ?", (unit_id,)
        ).fetchone()[0])
        service = _BoomEmitStudy(
            self.conn, receipts=self.receipts, now_provider=lambda: NOW,
        )
        with self.assertRaises(RuntimeError):
            service.record_review(unit_id, 3)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._count("app_review_logs"), before_logs)
        self.assertEqual(self._count("ops_receipts"), before_receipts)
        self.assertEqual(self._count("ops_outbox"), before_outbox)
        reps = int(self.conn.execute(
            "SELECT reps FROM app_review_units WHERE id = ?", (unit_id,)
        ).fetchone()[0])
        self.assertEqual(reps, before_reps, "单元状态必须一起回滚")

    def test_problem_review_failure_rolls_back_all_units(self) -> None:
        today = NOW.date().isoformat()
        self.conn.execute(
            "UPDATE app_review_units SET due_date_local = ? WHERE problem_id = ?",
            (today, self.problem.id),
        )
        self.conn.commit()
        before_logs = self._count("app_review_logs")
        before_receipts = self._count("ops_receipts")
        before_outbox = self._count("ops_outbox")
        service = _BoomEmitStudy(
            self.conn, receipts=self.receipts, now_provider=lambda: NOW,
        )
        with self.assertRaises(RuntimeError):
            service.record_problem_review(int(self.problem.id), 3, today=today)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._count("app_review_logs"), before_logs)
        self.assertEqual(self._count("ops_receipts"), before_receipts)
        self.assertEqual(self._count("ops_outbox"), before_outbox)


if __name__ == "__main__":
    unittest.main()
