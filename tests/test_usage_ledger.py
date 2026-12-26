"""统一 token 账本(D195):**每一次**模型调用都要落一条账。

为什么有这一组测试:报表以前只看得见主对话循环的账 —— 看图(image_view)、
拍题识别、解题、记忆摘要、子代理、事实裁决这些调用同样花钱,却一条都不记,
于是"统计值比实际值低"。这一组守三件事:

  1. **口径唯一**:payload 由 usage_ledger 一处折叠,completion 里**不再加** reasoning;
  2. **只记该记的**:客户端只有显式给了 usage_source 才回调 —— 主循环/补一轮
     自己写的那两笔不能被记成双份;
  3. **来源分得开**:vision / summary / adjudicate 各落各的 source,
     报表才答得出"钱花在哪一类调用上"。

运行:
    .venv/Scripts/python.exe -m unittest tests.test_usage_ledger -v
"""

from __future__ import annotations

import dataclasses
import tempfile
import unittest
from pathlib import Path

from la import config
from la.llm.client import ChatResult, DeepSeekClient, Usage
from la.llm.fake import FakeClient
from la.llm.usage_ledger import (
    SOURCE_ADJUDICATE,
    SOURCE_CHAT,
    SOURCE_SUMMARY,
    SOURCE_VISION,
    record_usage,
    source_label,
    usage_payload,
)
from la.llm.vision import describe_image
from la.memory.archive import Event
from la.memory.fact_adjudicator import arbitrate
from la.memory.store import MemoryStore
from la.memory.summarize import LLMSummarizer
from la.storage import db
from la.storage.migrations import MIGRATIONS_MEMORY


def make_settings(session_id: str = "s1") -> config.Settings:
    return dataclasses.replace(
        config.get_settings(reload=True), provider="fake", session_id=session_id
    )


class TempStoreCase(unittest.TestCase):
    """一个临时 data 目录 + 一个真 MemoryStore(与其它网页/记忆测试同一套做法)。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.conn = db.connect(self.root / "memory.db")
        db.migrate(self.conn, MIGRATIONS_MEMORY)
        self.store = MemoryStore(self.conn, archive_dir=self.root / "archive")
        self.usage = Usage(
            prompt_tokens=100, completion_tokens=40, total_tokens=140,
            cache_hit_tokens=60, cache_miss_tokens=40, reasoning_tokens=25,
        )

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def usage_events(self, session: str = "s1") -> list[Event]:
        return [e for e in self.store.events(session) if e.type == "llm/usage"]


class PayloadCase(unittest.TestCase):
    """一、payload 的口径:各桶互不重叠,completion 里不再加 reasoning。"""

    def test_payload_keeps_buckets_disjoint_and_source(self) -> None:
        usage = Usage(
            prompt_tokens=100, completion_tokens=40, total_tokens=140,
            cache_hit_tokens=60, cache_miss_tokens=40, reasoning_tokens=25,
        )
        data = usage_payload(usage, {
            "source": SOURCE_VISION, "model": "deepseek-flash", "finish_reason": "stop",
        })
        self.assertEqual(data["prompt_tokens"], 100)
        self.assertEqual(data["cache_hit_tokens"], 60)
        self.assertEqual(data["cache_miss_tokens"], 40)
        # ⚠️ 这一条是这一组最要紧的:思考已含在 completion 里,别再相加。
        self.assertEqual(data["completion_tokens"], 40)
        self.assertEqual(data["reasoning_tokens"], 25)
        self.assertEqual(data["source"], SOURCE_VISION)
        self.assertEqual(data["model"], "deepseek-flash")
        self.assertEqual(data["finish_reason"], "stop")

    def test_missing_or_dirty_counts_become_zero(self) -> None:
        class Broken:
            prompt_tokens = None
            completion_tokens = "oops"
            total_tokens = -3

        data = usage_payload(Broken(), {"source": SOURCE_CHAT})
        self.assertEqual(data["prompt_tokens"], 0)
        self.assertEqual(data["completion_tokens"], 0)
        self.assertEqual(data["total_tokens"], 0)
        self.assertEqual(data["reasoning_tokens"], 0)

    def test_default_source_is_chat_but_empty_stays_empty(self) -> None:
        usage = Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)
        self.assertEqual(usage_payload(usage, {})["source"], SOURCE_CHAT)
        self.assertEqual(usage_payload(usage, {"source": ""})["source"], SOURCE_CHAT)

    def test_source_label_names_known_sources_and_keeps_unknown(self) -> None:
        self.assertEqual(source_label(SOURCE_VISION), "看图 / 页面截图")
        self.assertEqual(source_label("weird"), "weird")
        self.assertIn("未标注", source_label(""))


class RecordCase(TempStoreCase):
    """二、落账:一次调用一条事件;写失败只吞掉自己。"""

    def test_record_usage_appends_one_event(self) -> None:
        record_usage(self.store, "s1", self.usage, {"source": SOURCE_VISION, "model": "m"})
        events = self.usage_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].data["source"], SOURCE_VISION)
        self.assertEqual(events[0].data["completion_tokens"], 40)
        self.assertEqual(events[0].data["reasoning_tokens"], 25)
        self.assertFalse(events[0].surface, "token 账不该进对话投影")

    def test_broken_store_does_not_raise(self) -> None:
        class Boom:
            def append(self, *args, **kwargs):
                raise RuntimeError("db down")

        record_usage(Boom(), "s1", self.usage, {"source": SOURCE_VISION})  # 不抛

    def test_none_store_is_a_noop(self) -> None:
        record_usage(None, "s1", self.usage, {"source": SOURCE_VISION})


class ClientSinkCase(TempStoreCase):
    """三、客户端:只有显式给了 usage_source 才回调(主循环那两笔不会翻倍)。"""

    def _sink(self) -> list[dict]:
        seen: list[dict] = []

        def sink(usage, meta):
            seen.append(usage_payload(usage, meta))

        return seen, sink

    def test_fake_client_without_source_does_not_report(self) -> None:
        import asyncio

        seen, sink = self._sink()
        client = FakeClient(usage_sink=sink)
        asyncio.run(client.chat([{"role": "user", "content": "hi"}]))
        self.assertEqual(seen, [])

    def test_fake_client_reports_with_source_and_meta(self) -> None:
        import asyncio

        seen, sink = self._sink()
        client = FakeClient(usage_sink=sink)
        asyncio.run(client.chat(
            [{"role": "user", "content": "hi"}],
            usage_source=SOURCE_VISION,
            usage_meta={"step": 3, "tools_sent": True},
        ))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["source"], SOURCE_VISION)
        self.assertEqual(seen[0]["step"], 3)
        self.assertTrue(seen[0]["tools_sent"])

    def test_deepseek_client_reports_only_with_source(self) -> None:
        seen: list[dict] = []
        client = DeepSeekClient(api_key="k", usage_sink=lambda u, m: seen.append(dict(m)))
        result = ChatResult(text="x", model="m", finish_reason="stop", usage=self.usage)
        client._report_usage(result, None, None)
        self.assertEqual(seen, [])
        client._report_usage(result, SOURCE_CHAT, {"step": 1})
        self.assertEqual(seen[0]["source"], SOURCE_CHAT)
        self.assertEqual(seen[0]["step"], 1)


class CallSiteCase(TempStoreCase):
    """四、以前完全没记账的那几类调用,现在各落各的来源。"""

    def test_describe_image_records_vision(self) -> None:
        import asyncio

        client = FakeClient(usage_sink=lambda u, m: record_usage(self.store, "s1", u, m))
        text = asyncio.run(describe_image(client, b"\x89PNG\r\n", "image/png"))
        self.assertTrue(text)
        events = self.usage_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].data["source"], SOURCE_VISION)

    def test_fact_arbitration_records_adjudicate(self) -> None:
        import asyncio

        client = FakeClient(usage_sink=lambda u, m: record_usage(self.store, "s1", u, m))
        asyncio.run(arbitrate(client, "用户喜欢香菜", []))
        events = self.usage_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].data["source"], SOURCE_ADJUDICATE)

    def test_summary_records_summary(self) -> None:
        import asyncio

        client = FakeClient(usage_sink=lambda u, m: record_usage(self.store, "s1", u, m))
        summarizer = LLMSummarizer(client, make_settings())
        events = [Event(seq=1, type="user/message", time="2026-10-16T10:00:00+08:00",
                        data={"text": "你好"})]
        asyncio.run(summarizer.summarize(events, start_time="a", end_time="b"))
        events_seen = self.usage_events()
        self.assertEqual(len(events_seen), 1)
        self.assertEqual(events_seen[0].data["source"], SOURCE_SUMMARY)


class SessionWiringCase(TempStoreCase):
    """五、真实装配:MemorySession 把账本挂到客户端上,工具侧才记得了账。"""

    def test_session_attaches_the_sink_to_its_client(self) -> None:
        import asyncio

        from la.agent.session import MemorySession

        client = FakeClient()
        MemorySession(client, make_settings("s1"), store=self.store, session_id="s1")
        self.assertIsNotNone(client.usage_sink)
        asyncio.run(client.chat(
            [{"role": "user", "content": "看图"}], usage_source=SOURCE_VISION,
        ))
        events = self.usage_events("s1")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].data["source"], SOURCE_VISION)
        self.assertEqual(events[0].data["model"], "fake-echo")
