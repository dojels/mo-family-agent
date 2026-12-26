import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from la import config
from la.agent.econ_pending import register_econ_pending
from la.bridge.finance_push import FinancePusher
from la.domain.econ_results import (
    SURFACE_WEB,
    SURFACE_WEIXIN,
    EconResultStore,
)
from la.domain.finance_service import (
    FinanceServiceClient,
    FinanceServiceError,
    FinanceServicePending,
)
from la.memory.store import MemoryStore
from la.storage import db
from la.tools.finance_agent import make_finance_handler
from la.web.econ_updates import pump_web_results


class AsyncWaitConfigTests(unittest.TestCase):
    def tearDown(self) -> None:
        config.get_settings(reload=True)

    def test_async_wait_default_override_and_bounds(self):
        with patch.dict(os.environ, {"LA_ECON_SERVICE_ASYNC_WAIT": ""}, clear=False):
            self.assertEqual(config.get_settings(reload=True).econ_service_async_wait_s, 0.0)
        with patch.dict(os.environ, {"LA_ECON_SERVICE_ASYNC_WAIT": "7"}, clear=False):
            self.assertEqual(config.get_settings(reload=True).econ_service_async_wait_s, 7.0)
        with patch.dict(os.environ, {"LA_ECON_SERVICE_ASYNC_WAIT": "999"}, clear=False):
            self.assertEqual(config.get_settings(reload=True).econ_service_async_wait_s, 200.0)
        with patch.dict(os.environ, {"LA_ECON_SERVICE_ASYNC_WAIT": "-3"}, clear=False):
            self.assertEqual(config.get_settings(reload=True).econ_service_async_wait_s, 0.0)

    def test_web_handler_uses_real_settings_async_wait(self):
        seen = {}

        class PendingClient:
            async def ask(self, question, *, wait_s=None, requester_ref=None):
                seen["wait_s"] = wait_s
                seen["requester_ref"] = requester_ref
                raise FinanceServicePending("仍在处理", job_id="job-config")

        with patch.dict(os.environ, {"LA_ECON_SERVICE_ASYNC_WAIT": "0"}, clear=False):
            settings = config.get_settings(reload=True)
            context = SimpleNamespace(surface=SURFACE_WEB, member_id=1, settings=settings)
            handler = make_finance_handler(
                PendingClient(), context=context, register_pending=lambda job_id, question: None
            )
            reply = asyncio.run(handler({"question": "测试"}))
        self.assertIn("job-config", reply)
        self.assertEqual(seen["wait_s"], 0.0)
        self.assertEqual(seen["requester_ref"], "member:1")


class _Runtime(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        self._patched = {
            key: getattr(config, key)
            for key in (
                "DATA_DIR", "ARCHIVE_DIR", "ARTIFACTS_DIR", "ASSISTANT_DB",
                "MEMORY_DB", "LOGS_DIR",
            )
        }
        config.DATA_DIR = self.tmp
        config.ARCHIVE_DIR = self.tmp / "archive"
        config.ARTIFACTS_DIR = self.tmp / "artifacts"
        config.ASSISTANT_DB = self.tmp / "assistant.db"
        config.MEMORY_DB = self.tmp / "memory.db"
        config.LOGS_DIR = self.tmp / "logs"
        config.ensure_runtime_dirs()
        self.assistant = db.connect_assistant()
        self.memory = db.connect_memory()
        self.memory_store = MemoryStore(self.memory, archive_dir=config.ARCHIVE_DIR)
        self.store = EconResultStore(self.assistant)

    def tearDown(self) -> None:
        for conn in (self.memory, self.assistant):
            try:
                conn.close()
            except Exception:
                pass
        for key, value in self._patched.items():
            setattr(config, key, value)
        self._tmp.cleanup()


class PendingClientTests(unittest.TestCase):
    def test_ask_returns_pending_with_job_id_and_wait_override(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = json.loads(request.content.decode("utf-8"))
            return httpx.Response(202, json={"job": {"id": "job-pending", "status": "running"}})

        client = FinanceServiceClient(
            "http://econ.test", "token", wait_s=100,
            transport=httpx.MockTransport(handler),
        )
        with self.assertRaises(FinanceServicePending) as ctx:
            asyncio.run(client.ask("问题", wait_s=7))
        self.assertEqual(ctx.exception.job_id, "job-pending")
        self.assertEqual(seen["body"]["wait_seconds"], 7)

    def test_get_job_reads_service_task_and_reports_404(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            if request.url.path.endswith("/missing"):
                return httpx.Response(404, json={"error": {"message": "任务不存在"}})
            return httpx.Response(
                200, json={"id": "job-1", "status": "succeeded", "answer": "答案"}
            )

        client = FinanceServiceClient(
            "http://econ.test", "token",
            transport=httpx.MockTransport(handler),
        )
        job = asyncio.run(client.get_job("job-1"))
        self.assertEqual(job["status"], "succeeded")
        self.assertEqual(seen["path"], "/v1/requests/job-1")
        with self.assertRaises(FinanceServiceError) as ctx:
            asyncio.run(client.get_job("missing"))
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertIn("任务不存在", str(ctx.exception))


class EconResultStoreTests(_Runtime):
    def test_enqueue_is_idempotent_and_claim_tracks_attempts(self):
        first = self.store.enqueue(
            job_id="job-1", member_id=7, session_id="member:7",
            surface=SURFACE_WEB, question="贵州茅台营收",
        )
        second = self.store.enqueue(
            job_id="job-1", member_id=7, session_id="member:7",
            surface=SURFACE_WEB, question="重复",
        )
        self.assertEqual(first, second)
        row = self.store.claim(SURFACE_WEB, member_id=7, session_id="member:7")
        self.assertIsNotNone(row)
        self.assertEqual(row.econ_job_id, "job-1")
        self.assertEqual(row.status, "delivering")
        self.assertEqual(row.attempts, 1)
        self.assertIsNone(self.store.claim(SURFACE_WEB, member_id=7, session_id="member:7"))
        self.store.update_job(row.id, job_status="running", error="仍在跑")
        self.store.release(row.id, error="稍后")
        again = self.store.claim(SURFACE_WEB, member_id=7, session_id="member:7")
        self.assertEqual(again.attempts, 2)
        self.store.update_job(again.id, job_status="succeeded", answer_text="最终答复")
        self.store.set_history_seq(again.id, 12)
        self.store.mark_delivered(again.id)
        done = self.store.get(again.id)
        self.assertEqual(done.status, "delivered")
        self.assertEqual(done.history_seq, 12)
        self.assertIsNotNone(done.delivered_at)
        self.assertEqual(self.store.pending_count(surface=SURFACE_WEB), 0)

    def test_claim_filters_surface_member_session_and_releases_stale(self):
        self.store.enqueue(
            job_id="job-2", member_id=8, session_id="member:8",
            surface=SURFACE_WEB, question="q",
        )
        self.assertIsNone(self.store.claim(SURFACE_WEB, member_id=7, session_id="member:7"))
        now = self.store.claim(SURFACE_WEB, member_id=8, session_id="member:8")
        self.assertIsNotNone(now)
        self.assertEqual(self.store.release_stale(lease_s=0), 1)
        again = self.store.claim(SURFACE_WEB, member_id=8, session_id="member:8")
        self.assertEqual(again.econ_job_id, "job-2")
        self.assertEqual(again.attempts, 2)


class FinanceHandlerAsyncTests(_Runtime):
    def test_web_handler_enqueues_pending_and_returns_direct_delivery_notice(self):
        seen = {}

        class PendingClient:
            async def ask(self, question, *, wait_s=None, requester_ref=None):
                seen["question"] = question
                seen["wait_s"] = wait_s
                seen["requester_ref"] = requester_ref
                raise FinanceServicePending("仍在处理", job_id="job-web")

        context = SimpleNamespace(
            surface=SURFACE_WEB,
            member_id=3,
            session_id="member:3",
            settings=SimpleNamespace(econ_service_async_wait_s=9.5),
        )
        calls = []

        def register_pending(job_id, question):
            calls.append((job_id, question))
            return self.store.enqueue(
                job_id=job_id,
                member_id=3,
                session_id="member:3",
                surface=SURFACE_WEB,
                question=question,
            )

        handler = make_finance_handler(
            PendingClient(), context=context, register_pending=register_pending
        )
        reply = asyncio.run(handler({"question": "贵州茅台2024营收"}))
        self.assertIn("job-web", reply)
        self.assertIn("直接发送", reply)
        self.assertEqual(seen, {"question": "贵州茅台2024营收", "wait_s": 9.5, "requester_ref": "member:3"})
        self.assertEqual(calls, [("job-web", "贵州茅台2024营收")])
        row = self.store.claim(SURFACE_WEB, member_id=3, session_id="member:3")
        self.assertIsNotNone(row)
        self.assertEqual(row.econ_job_id, "job-web")
        self.assertEqual(row.question, "贵州茅台2024营收")

    def test_agent_pending_helper_enqueues_for_host_context(self):
        host = SimpleNamespace(member_id=3, session_id="member:3", surface=SURFACE_WEB)
        row_id = register_econ_pending(host, "job-agent", "贵州茅台营收")
        self.assertGreater(row_id, 0)
        row = self.store.claim(SURFACE_WEB, member_id=3, session_id="member:3")
        self.assertIsNotNone(row)
        self.assertEqual(row.econ_job_id, "job-agent")
        self.assertEqual(row.question, "贵州茅台营收")

    def test_cli_context_keeps_sync_call_without_enqueue(self):
        seen = []

        class ImmediateClient:
            async def ask(self, question, **kwargs):
                seen.append((question, kwargs))
                return "同步答案"

        handler = make_finance_handler(
            ImmediateClient(), context=SimpleNamespace(surface="cli", member_id=None)
        )
        reply = asyncio.run(handler({"question": "问题"}))
        self.assertEqual(reply, "同步答案")
        self.assertEqual(seen, [("问题", {})])
        self.assertEqual(self.store.pending_count(), 0)


class FinanceDeliveryTests(_Runtime):
    def test_web_pump_writes_answer_history_and_marks_delivered(self):
        self.store.enqueue(
            job_id="job-web-1", member_id=1, session_id="member:1",
            surface=SURFACE_WEB, question="q",
        )

        class Client:
            async def get_job(self, job_id):
                return {"id": job_id, "status": "succeeded", "answer": "经济服务最终答复。"}

        delivered = asyncio.run(pump_web_results(
            assistant_conn=self.assistant,
            memory_store=self.memory_store,
            client=Client(),
            member_id=1,
            session_id="member:1",
        ))
        self.assertEqual(delivered, 1)
        events = self.memory_store.events("member:1", types=("assistant/message",))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].data["text"], "经济服务最终答复。")
        self.assertEqual(events[0].data["via"], "econ")
        row = self.store.claim(SURFACE_WEB)
        self.assertIsNone(row)

    def test_web_pump_keeps_running_job_pending_then_delivers(self):
        self.store.enqueue(
            job_id="job-web-run", member_id=1, session_id="member:1",
            surface=SURFACE_WEB, question="q",
        )
        state = {"done": False}

        class Client:
            async def get_job(self, job_id):
                if not state["done"]:
                    return {"id": job_id, "status": "running"}
                return {"id": job_id, "status": "succeeded", "answer": "稍后答复"}

        first = asyncio.run(pump_web_results(
            assistant_conn=self.assistant,
            memory_store=self.memory_store,
            client=Client(),
            member_id=1,
            session_id="member:1",
        ))
        self.assertEqual(first, 0)
        self.assertEqual(self.memory_store.events("member:1"), [])
        row = self.store.claim(SURFACE_WEB, member_id=1, session_id="member:1")
        self.assertIsNotNone(row)
        self.assertEqual(row.job_status, "running")
        self.store.release(row.id, error="测试复位")
        state["done"] = True
        second = asyncio.run(pump_web_results(
            assistant_conn=self.assistant,
            memory_store=self.memory_store,
            client=Client(),
            member_id=1,
            session_id="member:1",
        ))
        self.assertEqual(second, 1)
        events = self.memory_store.events("member:1", types=("assistant/message",))
        self.assertEqual(events[0].data["text"], "稍后答复")

    def test_weixin_pusher_sends_exact_answer_and_retries_without_duplicate_history(self):
        self.store.enqueue(
            job_id="job-wx-1", member_id=2, session_id="member:2",
            surface=SURFACE_WEIXIN, question="q",
        )
        sent = []
        ok = {"value": False}

        class Client:
            async def get_job(self, job_id):
                return {"id": job_id, "status": "succeeded", "answer": "原样答复"}

        async def send_to(text, member_id):
            sent.append((text, member_id))
            return (ok["value"], "窗口关闭" if not ok["value"] else "已发送")

        pusher = FinancePusher(
            self.assistant, self.memory_store, client=Client(), send_to=send_to,
            settings=config.get_settings(), interval_s=5,
        )
        first = asyncio.run(pusher.run_once())
        self.assertEqual(first, 0)
        self.assertEqual(len(sent), 1)
        row = self.store.claim(SURFACE_WEIXIN)
        self.assertIsNotNone(row)
        self.assertEqual(row.status, "delivering")
        self.store.release(row.id, error="重试")
        ok["value"] = True
        second = asyncio.run(pusher.run_once())
        self.assertEqual(second, 1)
        self.assertEqual(sent[-1], ("原样答复", 2))
        events = self.memory_store.events("member:2", types=("assistant/message",))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].data["text"], "原样答复")
        self.assertEqual(self.store.pending_count(surface=SURFACE_WEIXIN), 0)

    def test_weixin_pusher_marks_failed_job_with_clear_failure_notice(self):
        self.store.enqueue(
            job_id="job-wx-2", member_id=2, session_id="member:2",
            surface=SURFACE_WEIXIN, question="q",
        )
        sent = []

        class Client:
            async def get_job(self, job_id):
                return {"id": job_id, "status": "failed", "error": "模型超时"}

        async def send_to(text, member_id):
            sent.append((text, member_id))
            return True, "ok"

        pusher = FinancePusher(
            self.assistant, self.memory_store, client=Client(), send_to=send_to,
            settings=config.get_settings(), interval_s=5,
        )
        self.assertEqual(asyncio.run(pusher.run_once()), 1)
        self.assertIn("经济分析任务没有完成", sent[0][0])
        self.assertIn("模型超时", sent[0][0])
        events = self.memory_store.events("member:2", types=("assistant/message",))
        self.assertEqual(events[0].data["text"], sent[0][0])


if __name__ == "__main__":
    unittest.main()
