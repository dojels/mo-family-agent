"""健康写入的事务原子性。

业务行、归属、回执、outbox 必须在同一个事务里；失败时不能留下半截记录。
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from la.domain.receipts import ReceiptLog
from la.domain.services.health_service import HealthService
from la.storage import db
from la.storage.migrations import MIGRATIONS_ASSISTANT

NOW = datetime(2026, 12, 15, 9, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


class _BoomEmitHealth(HealthService):
    def _emit(self, event_type, payload, key):
        super()._emit(event_type, payload, key)
        raise RuntimeError("写 outbox 之后的故障")


class _BoomReceipts:
    def __init__(self, real: ReceiptLog) -> None:
        self._real = real

    def record(self, **kwargs):
        self._real.record(**kwargs)
        raise RuntimeError("写回执之后的故障")


class HealthAtomicityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self._tmp.name) / "assistant.db")
        db.migrate(self.conn, MIGRATIONS_ASSISTANT)
        self.receipts = ReceiptLog(self.conn)
        self.service = HealthService(
            self.conn, receipts=self.receipts, now_provider=lambda: NOW,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def _counts(self) -> tuple[int, int, int, int, int, int, int]:
        def one(sql: str) -> int:
            return int(self.conn.execute(sql).fetchone()[0])
        return (
            one("SELECT count(*) FROM app_measurements"),
            one("SELECT count(*) FROM app_workouts"),
            one("SELECT count(*) FROM app_food_logs"),
            one("SELECT count(*) FROM app_foods"),
            one("SELECT count(*) FROM app_health_goals"),
            one("SELECT count(*) FROM ops_receipts"),
            one("SELECT count(*) FROM ops_outbox"),
        )

    def test_measurement_failure_rolls_back_everything(self) -> None:
        service = _BoomEmitHealth(
            self.conn, receipts=self.receipts, now_provider=lambda: NOW,
        )
        with self.assertRaises(RuntimeError):
            service.log_measurement({"metric_code": "weight", "value": 72.5})
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._counts(), (0, 0, 0, 0, 0, 0, 0))

    def test_workout_failure_rolls_back_everything(self) -> None:
        service = _BoomEmitHealth(
            self.conn, receipts=self.receipts, now_provider=lambda: NOW,
        )
        with self.assertRaises(RuntimeError):
            service.log_workout({"activity": "跑步", "duration_min": 30})
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._counts(), (0, 0, 0, 0, 0, 0, 0))

    def test_food_failure_rolls_back_food_and_log(self) -> None:
        service = _BoomEmitHealth(
            self.conn, receipts=self.receipts, now_provider=lambda: NOW,
        )
        with self.assertRaises(RuntimeError):
            service.log_food({"food_name": "苹果", "amount": 1, "kcal_per_unit": 95})
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self._counts(), (0, 0, 0, 0, 0, 0, 0))

    def test_goal_failure_rolls_back_goal_and_receipt(self) -> None:
        self.service.receipts = _BoomReceipts(self.receipts)
        with self.assertRaises(RuntimeError):
            self.service.create_goal({"metric": "weight", "target_value": 68})
        self.assertFalse(self.conn.in_transaction)
        counts = self._counts()
        self.assertEqual(counts[4], 0, "失败后不能留下健康目标")
        self.assertEqual(counts[5], 0, "失败后不能留下回执")


if __name__ == "__main__":
    unittest.main()
