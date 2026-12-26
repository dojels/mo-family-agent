"""R4 验收:日程提醒/待办闹钟只提醒对应用户。"""

from __future__ import annotations

import dataclasses
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from la import config
from la.bridge.reminder_push import ReminderPusher
from la.domain.schemas.calendar import CalendarEventCreate
from la.domain.services.calendar_service import CalendarService
from la.storage import db
from la.storage.migrations import MIGRATIONS_ASSISTANT, MIGRATIONS_MEMORY
from la.tasks.schedules import ScheduleStore, TARGET_ALL_MEMBERS
from la.tasks.todos import TodoStore
from la.storage.migration_reminder_target import _memory_schedule_target_backfill

TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 10, 12, 19, 0, tzinfo=TZ)


class ReminderScopeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.memory = db.connect(self.tmp / "memory.db")
        db.migrate(self.memory, MIGRATIONS_MEMORY)
        self.assistant = db.connect(self.tmp / "assistant.db")
        db.migrate(self.assistant, MIGRATIONS_ASSISTANT)

    def tearDown(self) -> None:
        self.memory.close()
        self.assistant.close()
        self._tmp.cleanup()

    async def test_calendar_reminder_targets_the_event_owner(self):
        service = CalendarService(self.assistant, member_id=2)
        start = NOW + timedelta(minutes=60)
        event = service.create_event(CalendarEventCreate(
            title="妈妈的会",
            start=start.isoformat(timespec="seconds"),
            end=(start + timedelta(hours=1)).isoformat(timespec="seconds"),
            reminder_minutes=30,
        ))
        self.assertEqual(event.owner_id, 2)
        self.assertEqual(event.reminder_target_member_id, 2)

        async def send(text: str):
            return True, "ok"

        async def send_to(text: str, member_id: int | None):
            return True, "ok"

        pusher = ReminderPusher(
            self.memory, self.assistant, send=send, send_to=send_to,
            settings=dataclasses.replace(
                config.get_settings(reload=True), timezone="Asia/Shanghai"
            ),
            log=lambda line: None,
        )
        try:
            pusher.materialize(NOW)
            items = pusher._calendar_items(NOW + timedelta(minutes=31))
            self.assertEqual([item.target_member_id for item in items], [2])
        finally:
            pusher.close()

    async def test_todo_alarm_targets_the_todo_owner(self):
        todos = TodoStore(self.memory, member_id=3)
        todo = todos.add(
            "爸爸的会",
            due_at_local=(NOW + timedelta(hours=1)).isoformat(timespec="seconds"),
            remind_minutes_before=0,
        )
        self.assertEqual(todo.owner_id, 3)
        alarms = ScheduleStore(self.memory).for_todo(todo.id)
        self.assertEqual(len(alarms), 1)
        self.assertEqual(alarms[0].target_member_id, 3)

    async def test_schedule_created_in_member_session_targets_that_member(self):
        """聊天里「提醒我」是私人的：不传收件人时默认当前成员，不是全家广播。"""
        mine = ScheduleStore(self.memory, member_id=3)
        personal = mine.create(
            "只提醒我", kind="at", at=(NOW + timedelta(hours=1)).isoformat(timespec="seconds")
        )
        self.assertEqual(personal.target_member_id, 3)
        family = mine.create(
            "全家提醒", kind="at", at=(NOW + timedelta(hours=1)).isoformat(timespec="seconds"),
            target_member_id=TARGET_ALL_MEMBERS,
        )
        self.assertIsNone(family.target_member_id, "显式 0 仍然是全家")
        nobody = ScheduleStore(self.memory, member_id=None).create(
            "后台提醒", kind="at", at=(NOW + timedelta(hours=1)).isoformat(timespec="seconds")
        )
        self.assertIsNone(nobody.target_member_id, "CLI/后台没有成员身份，沿用全员")

    async def test_chat_schedule_tool_creates_a_personal_reminder(self):
        """聊天走的是 schedule 工具：它不传收件人时，落库必须是当前成员。"""
        from types import SimpleNamespace

        from la.tasks.goals import GoalStore
        from la.tools.task_tools import build_task_tools

        store = ScheduleStore(self.memory, member_id=3)
        specs = {
            spec.name: spec for spec in build_task_tools(
                todos=TodoStore(self.memory), goals=GoalStore(self.memory), schedules=store,
                library=SimpleNamespace(), add_fact=lambda *args, **kwargs: 0,
            )
        }
        result = await specs["schedule"].handler({
            "action": "create", "prompt": "吃药", "kind": "at",
            "at": (NOW + timedelta(hours=1)).isoformat(timespec="seconds"),
        })
        row = self.memory.execute(
            "SELECT target_member_id FROM schedules WHERE id = ?", (result["id"],)
        ).fetchone()
        self.assertEqual(row["target_member_id"], 3, "聊天里「提醒我」不能变成全家广播")

    async def test_legacy_standalone_reminders_get_their_owner_backfilled(self):
        """迁移 12：聊天里建的旧提醒按创建会话归位；网页显式「全部」保持不动。"""
        created_before = "2026-10-18T04:00:00+00:00"
        created_after = "2099-01-01T00:00:00+00:00"
        self.memory.execute(
            "INSERT INTO schedules(id, kind, at, every_seconds, prompt, enabled, created_at,"
            " updated_at, todo_id, target_member_id) VALUES"
            " ('s-chat', 'at', ?, NULL, '我的提醒', 1, ?, ?, NULL, NULL)",
            ((NOW + timedelta(hours=1)).isoformat(timespec="seconds"), created_before, created_before),
        )
        self.memory.execute(
            "INSERT INTO schedules(id, kind, at, every_seconds, prompt, enabled, created_at,"
            " updated_at, todo_id, target_member_id) VALUES"
            " ('s-web-old', 'at', ?, NULL, '旧网页提醒', 1, ?, ?, NULL, NULL)",
            ((NOW + timedelta(hours=1)).isoformat(timespec="seconds"), created_before, created_before),
        )
        self.memory.execute(
            "INSERT INTO schedules(id, kind, at, every_seconds, prompt, enabled, created_at,"
            " updated_at, todo_id, target_member_id) VALUES"
            " ('s-web-all', 'at', ?, NULL, '网页选的全体', 1, ?, ?, NULL, NULL)",
            ((NOW + timedelta(hours=1)).isoformat(timespec="seconds"), created_after, created_after),
        )
        self.memory.execute(
            "INSERT INTO schedules(id, kind, at, every_seconds, prompt, enabled, created_at,"
            " updated_at, todo_id, target_member_id) VALUES"
            " ('s-alarm', 'at', ?, NULL, '待办闹钟', 1, ?, ?, 't-x', NULL)",
            ((NOW + timedelta(hours=1)).isoformat(timespec="seconds"), created_before, created_before),
        )
        self.memory.execute(
            "INSERT INTO events(session_id, seq, type, time, data)"
            " VALUES ('member:2', 1, 'schedule/change', ?, ?)",
            (created_before, json.dumps({"event": "created", "schedule": {"id": "s-chat"}})),
        )
        self.memory.commit()
        _memory_schedule_target_backfill(self.memory)
        rows = {
            row["id"]: row["target_member_id"]
            for row in self.memory.execute("SELECT id, target_member_id FROM schedules")
        }
        self.assertEqual(rows["s-chat"], 2, "聊天里建的提醒归创建它的成员")
        self.assertEqual(rows["s-web-old"], 1, "收件人功能上线前的提醒本来就只属于管理员")
        self.assertIsNone(rows["s-web-all"], "上线后网页显式选的「全部」不能改成私人")
        self.assertIsNone(rows["s-alarm"], "待办闹钟的归属由待办负责，迁移不碰")


if __name__ == "__main__":
    unittest.main()
