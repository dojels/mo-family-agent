"""日程写入的事务原子性。

业务行、回执、outbox 必须同事务：中间失败不能留下"日程改了但没有回执"或
"回执在但日程没改"的半截状态。用同一条连接在失败后立即查，命中未回滚的行会暴露问题。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from la.domain.audit import AuditSink
from la.domain.receipts import ReceiptLog
from la.domain.services.calendar_service import CalendarService
from la.storage import db
from la.storage.migrations import MIGRATIONS_ASSISTANT

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


class CalendarAtomicityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self._tmp.name) / "assistant.db")
        db.migrate(self.conn, MIGRATIONS_ASSISTANT)
        self.receipts = ReceiptLog(self.conn)
        self.service = CalendarService(
            self.conn, audit=AuditSink(self.conn), receipts=self.receipts,
            now_provider=lambda: NOW,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _counts(self) -> tuple[int, int, int]:
        return (
            int(self.conn.execute("SELECT count(*) FROM app_events").fetchone()[0]),
            int(self.conn.execute("SELECT count(*) FROM ops_receipts").fetchone()[0]),
            int(self.conn.execute("SELECT count(*) FROM ops_outbox").fetchone()[0]),
        )

    def _create(self) -> object:
        return self.service.create_event({
            "title": "复诊", "start": "2026-12-15T09:00:00+08:00",
        })

    def test_create_failure_rolls_back_event_receipt_and_outbox(self) -> None:
        class Boom(CalendarService):
            def _receipt_created(self, *args, **kwargs):
                super()._receipt_created(*args, **kwargs)
                raise RuntimeError("写入回执之后的故障")

        service = Boom(self.conn, receipts=self.receipts, now_provider=lambda: NOW)
        with self.assertRaises(RuntimeError):
            service.create_event({"title": "复诊", "start": "2026-12-15T09:00:00+08:00"})
        self.assertFalse(self.conn.in_transaction, "失败后事务必须已回滚/结束")
        self.assertEqual(self._counts(), (0, 0, 0))

    def test_reschedule_failure_rolls_back_update_receipt_and_outbox(self) -> None:
        event = self._create()
        before = self._counts()

        class Boom(CalendarService):
            def _emit(self, event_type, payload):
                super()._emit(event_type, payload)
                raise RuntimeError("写 outbox 之后的故障")

        service = Boom(self.conn, receipts=self.receipts, now_provider=lambda: NOW)
        with self.assertRaises(RuntimeError):
            service.reschedule({"uid": event.uid, "new_start": "2026-12-16T09:00:00+08:00"})
        refreshed = self.service.get(event.uid)
        self.assertEqual(refreshed.dtstart, event.dtstart, "改期必须整体回滚")
        self.assertEqual(self._counts(), before, "失败不该多出回执/outbox")
        self.assertFalse(self.conn.in_transaction)

    def test_cancel_failure_rolls_back_status_receipt_and_outbox(self) -> None:
        event = self._create()
        before = self._counts()

        class Boom(CalendarService):
            def _emit(self, event_type, payload):
                super()._emit(event_type, payload)
                raise RuntimeError("写 outbox 之后的故障")

        service = Boom(self.conn, receipts=self.receipts, now_provider=lambda: NOW)
        with self.assertRaises(RuntimeError):
            service.cancel({"uid": event.uid})
        refreshed = self.service.get(event.uid)
        self.assertEqual(refreshed.status, "confirmed", "取消失败必须整体回滚")
        self.assertEqual(self._counts(), before)
        self.assertFalse(self.conn.in_transaction)


if __name__ == "__main__":
    unittest.main()
