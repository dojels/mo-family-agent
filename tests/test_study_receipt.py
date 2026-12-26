"""错题卷回执:解析 + 真落库 + 老回执按卷面反查。

⭐ 2026-12-06 用户报的真机问题:2026-11-27 / 12-01 / 12-03 三次回执,模型都只回了
"记好了/不用再安排",一次 quiz_write 都没调。到期日停在 11-27,推送天天同一批,
新录的题还被 10 个名额挤在外面。这里钉住三件事:
  ① 新回执带「明细:题号=会了/忘了」,解析不靠猜;
  ② 老回执(只有计数)按**当天卷面**的 data-unit 反查题目,对不上就拒绝;
  ③ 回执由代码落库,不经过模型。

运行:
    .venv/Scripts/python.exe -m unittest tests.test_study_receipt -v
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from la.bridge.bridge import Thread
from la.domain.artifacts import ArtifactStore
from la.domain.receipts import ReceiptLog
from la.domain.services.study_service import StudyError, StudyService
from la.domain.study.receipt import (
    HEADER,
    looks_like_sheet_receipt,
    parse_sheet_receipt,
)
from la.storage import db
from la.storage.migrations import MIGRATIONS_ASSISTANT

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 10, 13, 8, 0, tzinfo=TZ)
DAY = "2026-10-14"


class ParseTest(unittest.TestCase):
    def test_only_the_header_counts(self) -> None:
        self.assertTrue(looks_like_sheet_receipt(HEADER + "2026-11-27\n会了 1 道"))
        self.assertTrue(looks_like_sheet_receipt(HEADER))  # 抬头本身也算
        self.assertFalse(looks_like_sheet_receipt("今天的错题发我"))

    def test_parse_new_receipt_with_detail(self) -> None:
        text = "\n".join([
            HEADER + "2026-11-27",
            "会了 2 道 / 忘了 1 道",
            "需要再讲的:第 3 题",
            "明细:28=会了,29=忘了,30=未做",
            "学生:孩子",
        ])
        receipt = parse_sheet_receipt(text)
        self.assertIsNotNone(receipt)
        assert receipt is not None
        self.assertEqual(receipt.day, "2026-11-27")
        self.assertEqual(receipt.ok_count, 2)
        self.assertEqual(receipt.no_count, 1)
        self.assertEqual(receipt.again_positions, [3])
        self.assertEqual(receipt.verdicts, {28: 3, 29: 1})
        self.assertFalse(receipt.legacy)
        self.assertEqual(receipt.who, "孩子")

    def test_parse_legacy_receipt_has_no_verdicts(self) -> None:
        receipt = parse_sheet_receipt(HEADER + "2026-11-27\n会了 6 道 / 忘了 0 道")
        assert receipt is not None
        self.assertTrue(receipt.legacy)
        self.assertEqual(receipt.answered, 6)

    def test_parse_accepts_numeric_verdicts(self) -> None:
        receipt = parse_sheet_receipt(HEADER + "2026-11-27\n明细:#7=3,#8=1")
        assert receipt is not None
        self.assertEqual(receipt.verdicts, {7: 3, 8: 1})

    def test_parse_returns_none_when_not_a_receipt(self) -> None:
        self.assertIsNone(parse_sheet_receipt("会了 3 道 / 忘了 0 道"))


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.conn = db.connect(self.tmp / "assistant.db")
        db.migrate(self.conn, MIGRATIONS_ASSISTANT)
        self.artifacts = ArtifactStore(self.conn, root=self.tmp / "artifacts")
        self.receipts = ReceiptLog(self.conn)
        self.service = StudyService(
            self.conn,
            artifacts=self.artifacts,
            receipts=self.receipts,
            now_provider=lambda: NOW,
        )

    def tearDown(self) -> None:
        try:
            self.conn.close()
        except Exception:  # noqa: BLE001
            pass
        self._tmp.cleanup()

    def _problem(self, stem: str, kp: str = "加法") -> int:
        record = self.service.add_problem(
            {"subject": "数学", "stem_text": stem, "knowledge_points": [kp]},
            actor="user",
        )
        return int(record.id)

    def _logs(self) -> int:
        return int(self.conn.execute("SELECT count(*) FROM app_review_logs").fetchone()[0])

    def test_new_receipt_records_every_verdict_and_moves_due_date(self) -> None:
        first = self._problem("1+1=?")
        second = self._problem("2+2=?")
        before = self._logs()
        text = "\n".join([
            HEADER + DAY,
            "会了 1 道 / 忘了 1 道",
            "明细:" + str(first) + "=会了," + str(second) + "=忘了",
            "学生:孩子",
        ])
        info = self.service.record_sheet_receipt(text, session_id="member:1")
        self.assertTrue(info["ok"])
        self.assertEqual(info["source"], "明细")
        self.assertEqual(len(info["recorded"]), 2)
        self.assertEqual(self._logs() - before, 4, "每题两个单元,一次作答都要记到")
        # 会了 1 天 / 忘了 1 天:两道的下次到期都落在 10-15
        self.assertEqual(info["next_due"], "2026-10-15")
        self.assertEqual(self.service.review_queue(today=DAY), [])
        # 复习日志的时间是"回执当天 20:30",不是补记的今天早上八点
        row = self.conn.execute(
            "SELECT ts_utc FROM app_review_logs ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertTrue(str(row["ts_utc"]).startswith("2026-10-14T12:30:00"))

    def test_unanswered_items_are_not_recorded(self) -> None:
        first = self._problem("1+1=?")
        self._problem("2+2=?")
        text = HEADER + DAY + "\n会了 1 道 / 忘了 0 道\n明细:" + str(first) + "=会了,999=未做"
        info = self.service.record_sheet_receipt(text)
        self.assertEqual([item["problem_id"] for item in info["recorded"]], [first])
        self.assertIn("1 道未做,没有记", info["message"])

    def test_legacy_receipt_resolves_problem_ids_from_the_sheet(self) -> None:
        first = self._problem("1+1=?")
        second = self._problem("2+2=?")
        sheet = self.service.make_sheet_html(today=DAY)
        self.assertEqual(sheet["items"], 2)
        before = self._logs()
        info = self.service.record_sheet_receipt(
            HEADER + DAY + "\n会了 2 道 / 忘了 0 道\n学生:孩子"
        )
        self.assertEqual(info["source"], "卷面")
        self.assertEqual(sorted(item["problem_id"] for item in info["recorded"]),
                         sorted([first, second]))
        self.assertEqual(self._logs() - before, 4)

    def test_legacy_receipt_refuses_when_counts_do_not_match(self) -> None:
        self._problem("1+1=?")
        self._problem("2+2=?")
        self.service.make_sheet_html(today=DAY)
        before = self._logs()
        with self.assertRaises(StudyError):
            self.service.record_sheet_receipt(HEADER + DAY + "\n会了 1 道 / 忘了 0 道")
        self.assertEqual(self._logs(), before, "对不上就一个单元都不许写")

    def test_legacy_receipt_needs_positions_when_some_were_forgotten(self) -> None:
        self._problem("1+1=?")
        self._problem("2+2=?")
        self.service.make_sheet_html(today=DAY)
        with self.assertRaises(StudyError):
            self.service.record_sheet_receipt(HEADER + DAY + "\n会了 1 道 / 忘了 1 道")

    def test_push_prioritizes_today_and_reports_the_hidden_backlog(self) -> None:
        """⭐ 2026-12-06 的第二层原因:每日上限 10 道 + 按到期日从早到晚排,
        积压超过 10 道后新录的题永远挤不进来(线上 12-04 的 #38 就是这样被吞掉的)。"""
        old = [self._problem("旧题 " + str(index)) for index in range(3)]
        new = self._problem("今天新录的题")
        marks = ",".join("?" for _ in old)
        self.conn.execute(
            "UPDATE app_review_units SET due_date_local = '2026-10-13'"
            " WHERE problem_id IN (" + marks + ")",
            tuple(old),
        )
        self.conn.execute(
            "UPDATE app_review_units SET due_date_local = ? WHERE problem_id = ?", (DAY, new)
        )
        self.conn.commit()
        self.service.update_settings({"daily_limit": 2})
        text = self.service.push_text(now=datetime(2026, 10, 14, 20, 0, tzinfo=TZ))
        self.assertIsNotNone(text)
        assert text is not None
        first = [line for line in text.splitlines() if line.startswith("1. ")]
        self.assertTrue(first and "今天新录的题" in first[0], text)
        self.assertIn("另有 2 道更早到期的没排进来", text)

    def test_receipt_without_a_sheet_is_refused(self) -> None:
        self._problem("1+1=?")
        with self.assertRaises(StudyError):
            self.service.record_sheet_receipt(HEADER + "2026-10-14\n会了 1 道 / 忘了 0 道")


class BridgeTest(unittest.TestCase):
    """桥接层认出回执就走代码,不再把这段固定格式交给模型。"""

    def _thread(self, recorder) -> Thread:
        thread = object.__new__(Thread)
        thread.session_id = "member:1"
        thread.session = SimpleNamespace(study=recorder)
        return thread

    def test_bridge_records_receipt_and_says_what_happened(self) -> None:
        calls: list[tuple[str, dict]] = []

        class Recorder:
            def record_sheet_receipt(self, text, **kwargs):
                calls.append((text, kwargs))
                return {"message": "已按回执记好:1 道会了。"}

        thread = self._thread(Recorder())
        reply = thread._maybe_study_receipt(HEADER + DAY + "\n明细:1=会了")
        self.assertEqual(reply, "已按回执记好:1 道会了。")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["session_id"], "member:1")

    def test_bridge_does_not_swallow_a_broken_receipt(self) -> None:
        class Recorder:
            def record_sheet_receipt(self, text, **kwargs):
                raise StudyError("明细对不上")

        thread = self._thread(Recorder())
        reply = thread._maybe_study_receipt(HEADER + DAY + "\n会了 1 道")
        self.assertIsNotNone(reply)
        self.assertIn("没有记上", str(reply))
        self.assertIn("明细对不上", str(reply))

    def test_plain_message_is_not_intercepted(self) -> None:
        thread = self._thread(SimpleNamespace())
        self.assertIsNone(thread._maybe_study_receipt("今天的错题发我"))


if __name__ == "__main__":
    unittest.main()
