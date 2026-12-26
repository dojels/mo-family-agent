# -*- coding: utf-8 -*-
"""2026-12-19 优化回归:发件箱毒丸、历史只读视图、wire schema 瘦身与缓存。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from pydantic import BaseModel, Field

from la.agent.history import read_conversation_history
from la.domain.outbox import OutboxRelay
from la.llm.tools import to_openai_tool
from la.memory.archive import (
    EVENT_TYPES,
    SURFACE_DEFAULT,
    Event,
    UnknownEventTypeError,
)
from la.memory.store import MemoryStore
from la.storage import db
from la.storage.migrations import MIGRATIONS_ASSISTANT, MIGRATIONS_MEMORY
from la.tools.registry import RISK_LOW, ToolSpec

#: 历史上已经写进 ops_outbox、但直到 D201 才进白名单的领域事件。
LEGACY_DOMAIN_EVENTS = (
    "calendar.event.created",
    "calendar.event.updated",
    "calendar.event.rescheduled",
    "calendar.event.cancelled",
    "calendar.event.reverted",
    "ledger.txn.deleted",
    "ledger.txn.restored",
    "ledger.txn.undone",
    "ledger.txn.corrected.undone",
    "ledger.refund.unlinked",
    "ledger.import.undone",
    "ledger.category.undone",
    "study.sheet.html",
    "study.sheet.made",
    "study.dictation.made",
    "study.answer.resolved",
)
LEGACY_EVENT_KEYS = tuple("outbox:legacy:" + str(index) for index in range(len(LEGACY_DOMAIN_EVENTS)))


class OutboxLegacyEventCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.assistant = db.connect(self.tmp / "assistant.db")
        db.migrate(self.assistant, MIGRATIONS_ASSISTANT)
        self.memory = db.connect(self.tmp / "memory.db")
        db.migrate(self.memory, MIGRATIONS_MEMORY)
        self.store = MemoryStore(self.memory, archive_dir=self.tmp / "archive")

    def tearDown(self) -> None:
        for conn in (self.assistant, self.memory):
            try:
                conn.close()
            except Exception:
                pass
        self._tmp.cleanup()

    def _insert(self, event_type: str, key: str, payload: dict[str, Any] | None = None) -> None:
        self.assistant.execute(
            "INSERT INTO ops_outbox(event_type, payload, idempotency_key, created_at)"
            " VALUES (?, ?, ?, ?)",
            (event_type, json.dumps(payload or {"n": 1}), key, "2026-12-19T10:00:00+08:00"),
        )
        self.assistant.commit()

    def _relay(self) -> OutboxRelay:
        return OutboxRelay(
            self.assistant,
            append_event=lambda kind, data: self.store.append("member:1", kind, data),
        )

    def test_legacy_domain_events_are_all_whitelisted_and_not_surfaced(self) -> None:
        for event_type in LEGACY_DOMAIN_EVENTS:
            self.assertIn(event_type, EVENT_TYPES, event_type + " 不在归档白名单")
            self.assertFalse(SURFACE_DEFAULT[event_type], event_type + " 不应进对话投影")

    def test_legacy_backlog_is_relayed_once_and_leaves_no_pending_rows(self) -> None:
        for event_type, key in zip(LEGACY_DOMAIN_EVENTS, LEGACY_EVENT_KEYS):
            self._insert(event_type, key)
        report = self._relay().drain()
        self.assertEqual(report.scanned, len(LEGACY_DOMAIN_EVENTS))
        self.assertEqual(report.relayed, len(LEGACY_DOMAIN_EVENTS))
        self.assertEqual(report.failed, 0)
        pending = self.assistant.execute(
            "SELECT count(*) FROM ops_outbox WHERE processed_at IS NULL"
        ).fetchone()[0]
        self.assertEqual(pending, 0)
        archived = self.store.events("member:1")
        self.assertEqual({event.type for event in archived}, set(LEGACY_DOMAIN_EVENTS))
        self.assertTrue(all(not event.surface for event in archived))

    def test_unknown_event_type_is_terminal_not_retried_forever(self) -> None:
        self._insert("future.event.never_whitelisted", "outbox:unknown:1")
        first = self._relay().drain()
        self.assertEqual(first.failed, 1)
        self.assertEqual(first.dead_lettered, 1)
        row = self.assistant.execute(
            "SELECT processed_at, attempts, last_error FROM ops_outbox"
        ).fetchone()
        self.assertIsNotNone(row["processed_at"], "未知类型必须终止重试")
        self.assertEqual(row["attempts"], 1)
        self.assertIn("未知事件类型", row["last_error"])
        second = self._relay().drain()
        self.assertEqual(second.scanned, 0, "下一轮不应再次扫描同一条毒丸记录")

    def test_archive_rejects_unknown_type_with_dedicated_error(self) -> None:
        with self.assertRaises(UnknownEventTypeError):
            self.store.append("member:1", "future.event.never_whitelisted", {})

    def test_event_reader_filters_types_in_sql_but_keeps_order(self) -> None:
        self.store.append("member:1", "turn/start", {})
        self.store.append("member:1", "user/message", {"text": "早"})
        self.store.append("member:1", "tool/result", {"tool": "x"})
        self.store.append("member:1", "assistant/message", {"text": "早"})
        events = self.store.events(
            "member:1", types=("user/message", "assistant/message")
        )
        self.assertEqual([event.type for event in events],
                         ["user/message", "assistant/message"])
        self.assertEqual([event.seq for event in events], sorted(event.seq for event in events))
        self.assertEqual(self.store.events("member:1", types=()), [])


class ConversationHistoryViewCase(unittest.TestCase):
    class _Store:
        def __init__(self) -> None:
            self.items = [
                Event(1, "turn/start", "2026-12-19T10:00:00+08:00", {}, False),
                Event(2, "user/message", "2026-12-19T10:00:01+08:00", {"text": "你好"}),
                Event(3, "assistant/message", "2026-12-19T10:00:02+08:00",
                      {"text": "在", "reasoning": "内心"}),
                Event(4, "user/message", "2026-12-19T10:00:03+08:00",
                      {"text": "定时任务", "via": "wake"}),
                Event(5, "assistant/message", "2026-12-19T10:00:04+08:00",
                      {"text": "报告", "via": "wake"}),
                Event(6, "user/message", "2026-12-19T10:00:05+08:00", {"text": "被压掉的"}),
            ]

        def compacted_ranges(self, session_id: str) -> list[tuple[int, int]]:
            return [(6, 6)]

        def events(self, session_id: str, types: Any = None) -> list[Event]:
            if types is None:
                return list(self.items)
            return [event for event in self.items if event.type in types]

    def test_reads_only_uncompacted_conversation_events_in_order(self) -> None:
        history = read_conversation_history(self._Store(), "member:1")
        self.assertEqual([item.role for item in history],
                         ["user", "assistant", "user", "assistant"])
        self.assertEqual([item.seq for item in history], [2, 3, 4, 5])
        self.assertEqual(history[1].reasoning, "内心")
        self.assertEqual(history[2].kind, "wake")

    def test_can_hide_wake_turns_for_the_web_timeline(self) -> None:
        history = read_conversation_history(self._Store(), "member:1", include_wake=False)
        self.assertEqual([item.seq for item in history], [2, 3])


async def _schema_handler(_params: dict[str, Any]) -> None:
    return None


class _Params(BaseModel):
    query: str = Field(description="查询词")
    mode: str = "fast"
    limit: int | None = None
    since: str | None = Field(default=None, description="起点")


class WireSchemaSlimmingCase(unittest.TestCase):
    def _spec(self) -> ToolSpec:
        return ToolSpec(
            name="probe", description="探针", phase="answer", risk=RISK_LOW,
            timeout_ms=1000, handler=_schema_handler, params={}, model=_Params,
        )

    def test_null_defaults_are_removed_but_real_defaults_survive(self) -> None:
        params = to_openai_tool(self._spec())["function"]["parameters"]
        self.assertNotIn("default", params["properties"]["limit"])
        self.assertNotIn("default", params["properties"]["since"])
        self.assertEqual(params["properties"]["mode"]["default"], "fast")
        self.assertIn("description", params["properties"]["query"])
        self.assertEqual(params["required"], ["query"])

    def test_cached_schema_is_isolated_from_caller_mutation(self) -> None:
        spec = self._spec()
        first = to_openai_tool(spec)
        first["function"]["parameters"]["properties"]["query"]["description"] = "被调用方改了"
        second = to_openai_tool(spec)
        self.assertEqual(second["function"]["parameters"]["properties"]["query"]["description"], "查询词")
        self.assertNotIn("default", second["function"]["parameters"]["properties"]["limit"])


if __name__ == "__main__":
    unittest.main()
