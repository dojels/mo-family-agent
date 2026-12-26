"""D196 时间上下文:记录 / 渲染 / 运行时 / duration。

钉住四件事:
  1. 历史里 user 消息带**绝对时间**,assistant 不带;记录元数据不泄漏到 API 字段;
  2. 计费/压缩与投影**同一条公式**(不再是两份手写加法);
  3. 运行时"距上一条用户消息"来自事件库(重启/网页新 session 都不丢);
  4. duration 由代码算 —— 中间有消息、跨午夜都不会被"距上条"带错。
"""

from __future__ import annotations

import dataclasses
import tempfile
import unittest
from pathlib import Path

from la import config
from la.agent.message import TurnMessage
from la.agent.prompts import build_runtime_context
from la.agent.render import render_for_model
from la.agent.session import MemorySession
from la.llm.fake import FakeClient
from la.memory.store import MemoryStore
from la.storage import db
from la.storage.migrations import MIGRATIONS_MEMORY


def settings_for(session_id: str = "s1") -> config.Settings:
    return dataclasses.replace(
        config.get_settings(reload=True), provider="fake", session_id=session_id
    )


class TimeContextCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self.conn = db.connect(self.tmp / "memory.db")
        db.migrate(self.conn, MIGRATIONS_MEMORY)
        self.store = MemoryStore(self.conn, archive_dir=self.tmp / "archive")

    def tearDown(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def session(self) -> MemorySession:
        session = MemorySession(
            FakeClient(), settings_for(), store=self.store, session_id="s1",
        )
        session.start()
        return session

    # -- 渲染 ------------------------------------------------------------
    def test_user_gets_absolute_time_and_assistant_does_not(self) -> None:
        records = [
            TurnMessage("user", "开始步行", at="2026-12-12T09:00:00+08:00", seq=1),
            TurnMessage("assistant", "好,走完告诉我", at="2026-12-12T09:00:02+08:00", seq=2),
        ]
        messages = render_for_model(records)
        self.assertEqual(messages[0]["content"], "[2026-12-12 09:00] 开始步行")
        self.assertEqual(messages[1]["content"], "好,走完告诉我")
        # 元数据不能漏进 API 字段 —— client 会把所有键原样转发。
        for message in messages:
            self.assertLessEqual(set(message), {"role", "content", "reasoning_content"})

    def test_unknown_time_is_rendered_without_prefix(self) -> None:
        messages = render_for_model([TurnMessage("user", "旧消息", at="")])
        self.assertEqual(messages[0]["content"], "旧消息")

    def test_rendering_is_deterministic(self) -> None:
        records = [TurnMessage("user", "同一句", at="2026-12-12T09:00:00+08:00")]
        self.assertEqual(render_for_model(records), render_for_model(records))

    def test_history_time_switch_can_turn_off(self) -> None:
        original = config.HISTORY_TIME_ENABLED
        try:
            config.HISTORY_TIME_ENABLED = False
            messages = render_for_model(
                [TurnMessage("user", "开始步行", at="2026-12-12T09:00:00+08:00")]
            )
        finally:
            config.HISTORY_TIME_ENABLED = original
        self.assertEqual(messages[0]["content"], "开始步行")

    # -- 记录与计费 ------------------------------------------------------
    def test_history_records_carry_event_time(self) -> None:
        session = self.session()
        self.store.append(
            session.session_id, "user/message", {"text": "开始步行"},
            time="2026-12-12T09:00:00+08:00",
        )
        self.store.append(
            session.session_id, "assistant/message", {"text": "好"},
            time="2026-12-12T09:00:05+08:00",
        )
        history = session.conversation_history()
        self.assertEqual(history[0].at, "2026-12-12T09:00:00+08:00")
        user_event = next(
            e for e in self.store.events("s1") if e.type == "user/message"
        )
        self.assertEqual(history[0].seq, user_event.seq)
        self.assertEqual(history[1].at, "2026-12-12T09:00:05+08:00")

    def test_token_accounting_uses_the_same_renderer(self) -> None:
        session = self.session()
        self.store.append(
            session.session_id, "user/message", {"text": "开始步行"},
            time="2026-12-12T09:00:00+08:00",
        )
        self.store.append(
            session.session_id, "assistant/message", {"text": "好"},
            time="2026-12-12T09:00:05+08:00",
        )
        expected = config.estimate_messages_tokens(
            render_for_model(session.conversation_history())
        )
        self.assertEqual(session._history_tokens(), expected)
        self.assertEqual(
            sum(session._conversation_tokens(e) for e in session._uncompacted_events()),
            expected,
        )

    # -- 运行时 ----------------------------------------------------------
    def test_runtime_reports_elapsed_since_previous_user_message(self) -> None:
        text = build_runtime_context(
            settings_for(), turn=2, prev_user_at="2026-12-12T09:00:00+08:00",
        )
        self.assertIn("距上一条用户消息:", text)
        self.assertIn("2026-12-12 09:00", text)

    async def test_first_turn_does_not_fake_a_previous_message(self) -> None:
        session = self.session()
        await session.respond("你好")
        system = "\n".join(
            str(m.get("content") or "")
            for m in session.client.calls[-1]
            if m.get("role") == "system"
        )
        self.assertNotIn("距上一条用户消息", system,
                         "第一轮没有上一条,不能显示 0 分钟")

    def test_runtime_survives_a_restart(self) -> None:
        session = self.session()
        self.store.append(
            session.session_id, "user/message", {"text": "开始步行"},
            time="2026-12-12T09:00:00+08:00",
        )
        session._prev_user_at = self.store.last_user_at(session.session_id)
        text = build_runtime_context(
            settings_for(), turn=2, prev_user_at=session._prev_user_at,
        )
        self.assertIn("2026-12-12 09:00", text)

    # -- duration --------------------------------------------------------
    async def _duration(self, session: MemorySession, **params):
        spec = next(s for s in session.registry.specs() if s.name == "duration")
        return await spec.handler(params)

    async def test_duration_with_messages_in_between(self) -> None:
        """中间有 3 条消息也不能算成"距上条" —— 两个锚点由模型选,代码相减。"""
        session = self.session()
        result = await self._duration(
            session, **{"from": "2026-12-12 09:00", "to": "2026-12-12 09:40"}
        )
        self.assertEqual(result["minutes"], 40)
        self.assertEqual(result["text"], "40 分钟")

    async def test_duration_crosses_midnight(self) -> None:
        session = self.session()
        result = await self._duration(
            session, **{"from": "2026-12-12 23:50", "to": "2026-12-13 00:20"}
        )
        self.assertEqual(result["minutes"], 30)

    async def test_duration_rejects_reversed_range(self) -> None:
        session = self.session()
        with self.assertRaises(ValueError):
            await self._duration(
                session, **{"from": "2026-12-12 10:00", "to": "2026-12-12 09:00"}
            )

    async def test_duration_rejects_bad_format(self) -> None:
        session = self.session()
        with self.assertRaises(ValueError):
            await self._duration(session, **{"from": "前天"})

    async def test_duration_humanizes_days(self) -> None:
        session = self.session()
        result = await self._duration(
            session, **{"from": "2026-12-09 09:00", "to": "2026-12-12 11:00"}
        )
        self.assertIn("3 天", result["text"])

    async def test_duration_defaults_to_now(self) -> None:
        session = self.session()
        result = await self._duration(session, **{"from": "2026-01-01 00:00"})
        self.assertGreater(result["minutes"], 0)

    # -- 投影缓存 --------------------------------------------------------
    def test_prior_history_bytes_do_not_change_between_turns(self) -> None:
        session = self.session()
        self.store.append(
            session.session_id, "user/message", {"text": "第一句"},
            time="2026-12-12T09:00:00+08:00",
        )
        self.store.append(
            session.session_id, "assistant/message", {"text": "第一答"},
            time="2026-12-12T09:00:01+08:00",
        )
        first = session._build_projection(session.conversation_history(), "", "")
        self.store.append(
            session.session_id, "user/message", {"text": "第二句"},
            time="2026-12-12T09:10:00+08:00",
        )
        second = session._build_projection(session.conversation_history(), "", "")
        # 前两条(第一问 + 第一答)的渲染字节必须完全一致 —— 这是前缀缓存的前提。
        self.assertEqual(first.messages[1]["content"], second.messages[1]["content"])
        self.assertEqual(first.messages[2]["content"], second.messages[2]["content"])

    # -- 区间 / 进行中 ----------------------------------------------------
    def test_interval_events_fold_and_survive_restart(self) -> None:
        session = self.session()
        self.store.append(
            session.session_id, "interval/open",
            {"label": "步行", "kind": "activity"},
            time="2026-12-12T09:00:00+08:00",
        )
        items = session.intervals.open_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].label, "步行")
        self.assertIn("2026-12-12 09:00", items[0].runtime_line(settings_for().now()))

        # 重启:换一个 MemorySession,状态从事件重放出来。
        restarted = self.session()
        self.assertEqual([i.label for i in restarted.intervals.open_items()], ["步行"])

        self.store.append(
            session.session_id, "interval/close",
            {"id": items[0].id, "label": "步行"},
            time="2026-12-12T09:40:00+08:00",
        )
        self.assertEqual(restarted.intervals.open_items(), [])
        closed = restarted.intervals.close("步行")
        self.assertIsNone(closed, "已经关过的不该再关一次")

    def test_open_interval_is_rendered_in_runtime_context(self) -> None:
        session = self.session()
        self.store.append(
            session.session_id, "interval/open", {"label": "步行"},
            time="2026-12-12T09:00:00+08:00",
        )
        text = build_runtime_context(
            settings_for(), turn=2, open_intervals=session.intervals.open_items(),
        )
        self.assertIn("进行中: 步行", text)
        self.assertIn("2026-12-12 09:00", text)

    def test_interval_events_do_not_enter_chat_history(self) -> None:
        session = self.session()
        self.store.append(
            session.session_id, "interval/open", {"label": "步行"},
            time="2026-12-12T09:00:00+08:00",
        )
        self.assertEqual(session.conversation_history(), [], "区间是状态,不是聊过的内容")

    async def test_interval_tool_start_stop(self) -> None:
        session = self.session()
        spec = next(s for s in session.registry.specs() if s.name == "interval")
        started = await spec.handler({"action": "start", "label": "做饭"})
        self.assertTrue(started["ok"])
        self.assertEqual(started["label"], "做饭")
        stopped = await spec.handler({"action": "stop", "label": "做饭"})
        self.assertTrue(stopped["ok"])
        self.assertGreaterEqual(stopped["minutes"], 0)
        again = await spec.handler({"action": "stop", "label": "做饭"})
        self.assertFalse(again["ok"], "没有进行中的事时不能编一个")

    async def test_interval_can_be_disabled(self) -> None:
        original = config.INTERVAL_ENABLED
        try:
            config.INTERVAL_ENABLED = False
            session = self.session()
            spec = next(s for s in session.registry.specs() if s.name == "interval")
            result = await spec.handler({"action": "start", "label": "步行"})
        finally:
            config.INTERVAL_ENABLED = original
        self.assertFalse(result["ok"])
        self.assertIn("未启用", result["note"])

    async def test_interval_tool_list(self) -> None:
        session = self.session()
        spec = next(s for s in session.registry.specs() if s.name == "interval")
        await spec.handler({"action": "start", "label": "散步"})
        listed = await spec.handler({"action": "list"})
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 1)
        self.assertEqual(listed["items"][0]["label"], "散步")


if __name__ == "__main__":
    unittest.main()