import asyncio
import unittest
from unittest.mock import patch

import httpx

from la.domain.finance_service import FinanceServiceClient, FinanceServiceError
from la.tools.finance_agent import make_finance_handler


def _json_response(status: int, payload: dict) -> httpx.Response:
    return httpx.Response(status, json=payload)


class FinanceServiceClientTests(unittest.TestCase):
    def _client(self, handler, **kwargs) -> FinanceServiceClient:
        return FinanceServiceClient(
            "http://econ.test",
            "service-token",
            wait_s=10,
            transport=httpx.MockTransport(handler),
            **kwargs,
        )

    def test_success_sends_question_and_returns_service_answer(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["authorization"] = request.headers.get("Authorization")
            seen["idempotency"] = request.headers.get("Idempotency-Key")
            seen["url"] = str(request.url)
            seen["body"] = request.content.decode("utf-8")
            return _json_response(
                200,
                {
                    "job": {
                        "id": "job-1",
                        "status": "succeeded",
                        "answer": "2024 年营业总收入为 1,741.44 亿元。",
                    }
                },
            )

        client = self._client(handler)
        answer = asyncio.run(client.ask("贵州茅台2024年营业总收入？"))
        self.assertEqual(answer, "2024 年营业总收入为 1,741.44 亿元。")
        self.assertEqual(seen["authorization"], "Bearer service-token")
        self.assertTrue(seen["url"].endswith("/v1/ask"))
        self.assertIn("贵州茅台2024年营业总收入？", seen["body"])
        self.assertTrue(seen["idempotency"].startswith("la-"))

    def test_ask_sends_requester_ref_when_present(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["body"] = request.content.decode("utf-8")
            return _json_response(
                200,
                {"job": {"id": "job-1", "status": "succeeded", "answer": "个人答案"}},
            )

        client = self._client(handler)
        answer = asyncio.run(
            client.ask("我的持仓成本是多少？", requester_ref="member:7")
        )
        self.assertEqual(answer, "个人答案")
        self.assertIn('"requester_ref":"member:7"', seen["body"])

    def test_pending_and_failed_are_not_silently_treated_as_answers(self):
        pending = self._client(
            lambda _request: _json_response(
                202, {"job": {"id": "job-pending", "status": "running"}}
            )
        )
        with self.assertRaises(FinanceServiceError) as ctx:
            asyncio.run(pending.ask("问题"))
        self.assertIn("job-pending", str(ctx.exception))

        failed = self._client(
            lambda _request: _json_response(
                502,
                {"error": {"message": "模型超时"}, "job": {"status": "failed"}},
            )
        )
        with self.assertRaises(FinanceServiceError) as ctx:
            asyncio.run(failed.ask("问题"))
        self.assertIn("模型超时", str(ctx.exception))

    def test_auth_and_unconfigured_errors_are_clear(self):
        unauthorized = self._client(
            lambda _request: _json_response(401, {"error": {"message": "bad token"}})
        )
        with self.assertRaises(FinanceServiceError) as ctx:
            asyncio.run(unauthorized.ask("问题"))
        self.assertIn("令牌无效", str(ctx.exception))
        unconfigured = FinanceServiceClient("", "")
        with self.assertRaises(FinanceServiceError) as ctx:
            asyncio.run(unconfigured.ask("问题"))
        self.assertIn("独立经济服务未配置", str(ctx.exception))

    def test_dashboard_is_read_through_the_same_service(self):
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/v1/finance/dashboard")
            self.assertEqual(request.headers.get("Authorization"), "Bearer service-token")
            return _json_response(200, {"data": {"counts": {"instruments": 2}}, "data_version": "abc"})

        client = FinanceServiceClient(
            "http://econ.test",
            "service-token",
            sync_transport=httpx.MockTransport(handler),
        )
        self.assertEqual(client.get_dashboard()["counts"]["instruments"], 2)

    def test_dashboard_error_is_explicit(self):
        client = FinanceServiceClient(
            "http://econ.test",
            "service-token",
            sync_transport=httpx.MockTransport(
                lambda _request: _json_response(
                    503, {"error": {"message": "经济数据文件不完整"}}
                )
            ),
        )
        with self.assertRaises(FinanceServiceError) as ctx:
            client.get_dashboard()
        self.assertIn("经济数据文件不完整", str(ctx.exception))

    def test_personal_client_sends_member_scope_and_uses_service_paths(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                {
                    "method": request.method,
                    "path": request.url.path,
                    "query": request.url.query.decode("utf-8") if isinstance(request.url.query, bytes) else str(request.url.query),
                    "member": request.headers.get("X-Member-Ref"),
                    "content_type": request.headers.get("Content-Type"),
                    "filename": request.url.params.get("filename"),
                    "security_code": request.url.params.get("security_code"),
                    "body": request.content.decode("utf-8") if request.content else "",
                }
            )
            return _json_response(
                200,
                {
                    "summary": {"position_count": 1},
                    "positions": [{"id": 1, "security_code": "600519"}],
                },
            )

        client = FinanceServiceClient(
            "http://econ.test",
            "service-token",
            sync_transport=httpx.MockTransport(handler),
        )
        result = client.get_portfolio("member:7")
        self.assertEqual(result["summary"]["position_count"], 1)
        self.assertEqual(seen[0]["method"], "GET")
        self.assertEqual(seen[0]["path"], "/v1/portfolio")
        self.assertEqual(seen[0]["member"], "member:7")

        client.save_position("member:7", {"security_code": "600519", "shares": 100})
        self.assertEqual(seen[1]["method"], "POST")
        self.assertEqual(seen[1]["path"], "/v1/portfolio/positions")
        self.assertIn("600519", seen[1]["body"])
        client.delete_watch("member:7", 5)
        self.assertEqual(seen[2]["method"], "DELETE")
        self.assertEqual(seen[2]["path"], "/v1/watchlist/5")
        client.get_stock_detail("member:7", "600519")
        self.assertEqual(seen[3]["method"], "GET")
        self.assertEqual(seen[3]["path"], "/v1/stocks/600519")
        self.assertEqual(seen[3]["member"], "member:7")
        client.save_stock_analysis("member:7", "600519", "核心逻辑")
        self.assertEqual(seen[4]["method"], "POST")
        self.assertEqual(seen[4]["path"], "/v1/stocks/600519/analysis")
        self.assertIn("核心逻辑", seen[4]["body"])
        client.get_tracking("member:7")
        self.assertEqual(seen[5]["path"], "/v1/tracking")
        client.save_tracking_indicator("member:7", {"name": "渠道批价", "frequency": "daily"})
        self.assertEqual(seen[6]["path"], "/v1/tracking/indicators")
        self.assertIn("渠道批价", seen[6]["body"])
        client.save_tracking_observation("member:7", {"indicator_key": "gold_cny_g", "value": "431.25"})
        self.assertEqual(seen[7]["path"], "/v1/tracking/observations")
        client.save_tracking_binding("member:7", {"security_code": "600519", "indicator_key": "moutai_wholesale"})
        self.assertEqual(seen[8]["path"], "/v1/tracking/bindings")
        client.delete_tracking_binding("member:7", 6, "600519")
        self.assertEqual(seen[9]["method"], "DELETE")
        self.assertEqual(seen[9]["path"], "/v1/tracking/bindings/6")
        self.assertEqual(seen[9]["query"], "security_code=600519")
        client.get_attachments("member:7", "600519")
        self.assertEqual(seen[10]["method"], "GET")
        self.assertEqual(seen[10]["path"], "/v1/attachments")
        self.assertEqual(seen[10]["security_code"], "600519")
        client.save_attachment(
            "member:7", "600519", "2024年报.pdf", "application/pdf",
            b"%PDF-1.4 test", title="2024 年报", note="资料",
        )
        self.assertEqual(seen[11]["method"], "POST")
        self.assertEqual(seen[11]["path"], "/v1/attachments")
        self.assertEqual(seen[11]["security_code"], "600519")
        self.assertEqual(seen[11]["filename"], "2024年报.pdf")
        self.assertEqual(seen[11]["content_type"], "application/pdf")
        self.assertTrue(seen[11]["body"].startswith("%PDF-1.4"))
        client.delete_attachment("member:7", 3, "600519")
        self.assertEqual(seen[12]["method"], "DELETE")
        self.assertEqual(seen[12]["path"], "/v1/attachments/3")
        self.assertEqual(seen[12]["query"], "security_code=600519")

    def test_generate_stock_analysis_sends_instruction_and_member_scope(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["method"] = request.method
            seen["path"] = request.url.path
            seen["member"] = request.headers.get("X-Member-Ref")
            seen["body"] = request.content.decode("utf-8")
            return _json_response(200, {"analysis": {"body": "智能体草稿", "author": "agent"}})

        client = FinanceServiceClient(
            "http://econ.test",
            "service-token",
            sync_transport=httpx.MockTransport(handler),
        )
        result = client.generate_stock_analysis("member:7", "600519", "重点看现金流")
        self.assertEqual(result["analysis"]["author"], "agent")
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["path"], "/v1/stocks/600519/analysis/generate")
        self.assertEqual(seen["member"], "member:7")
        self.assertIn("重点看现金流", seen["body"])

    def test_income_and_transaction_client_paths_and_member_scope(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(
                {
                    "method": request.method,
                    "path": request.url.path,
                    "member": request.headers.get("X-Member-Ref"),
                    "body": request.content.decode("utf-8"),
                }
            )
            return _json_response(200, {"summary": {"transaction_count": 0}})

        client = FinanceServiceClient(
            "http://econ.test",
            "service-token",
            sync_transport=httpx.MockTransport(handler),
        )
        client.get_income("member:7")
        client.save_transaction("member:7", {"kind": "buy", "security_code": "600519"})
        client.delete_transaction("member:7", 12)
        self.assertEqual([item["method"] for item in seen], ["GET", "POST", "DELETE"])
        self.assertEqual(
            [item["path"] for item in seen],
            ["/v1/income", "/v1/transactions", "/v1/transactions/12"],
        )
        self.assertTrue(all(item["member"] == "member:7" for item in seen))
        self.assertIn("600519", seen[1]["body"])

    def test_attachment_download_returns_bytes_and_filename(self):
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["path"] = request.url.path
            seen["security_code"] = request.url.params.get("security_code")
            seen["member"] = request.headers.get("X-Member-Ref")
            return httpx.Response(
                200,
                content=b"%PDF-1.4 download",
                headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": "attachment; filename=\"attachment.pdf\"; filename*=UTF-8''2024%E5%B9%B4%E6%8A%A5.pdf",
                },
            )

        client = FinanceServiceClient(
            "http://econ.test", "service-token",
            sync_transport=httpx.MockTransport(handler),
        )
        result = client.download_attachment("member:7", 9, "600519")
        self.assertEqual(result["content"], b"%PDF-1.4 download")
        self.assertEqual(result["filename"], "2024年报.pdf")
        self.assertEqual(result["content_type"], "application/pdf")
        self.assertEqual(seen["path"], "/v1/attachments/9/download")
        self.assertEqual(seen["security_code"], "600519")
        self.assertEqual(seen["member"], "member:7")

        def missing(_request):
            return _json_response(404, {"error": {"message": "附件不存在"}})

        client = FinanceServiceClient(
            "http://econ.test", "service-token",
            sync_transport=httpx.MockTransport(missing),
        )
        with self.assertRaises(FinanceServiceError) as ctx:
            client.download_attachment("member:7", 9, "600519")
        self.assertIn("附件不存在", str(ctx.exception))

    def test_personal_client_requires_member_and_reports_service_errors(self):
        client = FinanceServiceClient(
            "http://econ.test",
            "service-token",
            sync_transport=httpx.MockTransport(
                lambda _request: _json_response(
                    400, {"error": {"message": "同一账户已存在该证券的持仓"}}
                )
            ),
        )
        with self.assertRaises(FinanceServiceError) as ctx:
            client.save_position("member:7", {})
        self.assertIn("已存在该证券的持仓", str(ctx.exception))
        with self.assertRaises(FinanceServiceError) as ctx:
            client.get_portfolio("")
        self.assertIn("缺少成员作用域", str(ctx.exception))

    def test_network_error_does_not_fall_back_to_any_local_agent(self):
        def handler(_request):
            raise httpx.ConnectError("connection refused")

        with self.assertRaises(FinanceServiceError) as ctx:
            asyncio.run(self._client(handler).ask("问题"))
        self.assertIn("无法连接独立经济服务", str(ctx.exception))

    def test_handler_delegates_to_service_client(self):
        seen = []

        class Client:
            async def ask(self, question):
                seen.append(question)
                return "来自独立经济服务的答复。"

        handler = make_finance_handler(Client())
        answer = asyncio.run(handler({"question": "贵州茅台2024年财务数据"}))
        self.assertEqual(answer, "来自独立经济服务的答复。")
        self.assertEqual(seen, ["贵州茅台2024年财务数据"])

    def test_tool_metadata_is_registered(self):
        from la.tools.metadata import meta_for, read_only_names

        self.assertFalse(meta_for("finance_agent").get("read_only"))
        self.assertNotIn("finance_agent", read_only_names())


if __name__ == "__main__":
    unittest.main()
