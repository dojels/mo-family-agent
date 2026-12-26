"""独立经济服务的客户端。

la 不内嵌经济智能体、不读财务数据库；这里只发一个版本化 HTTP 请求，
把经济服务给出的最终答复取回来。未配置服务地址/令牌时明确失败，不偷偷
回退到进程内实现。
"""

from __future__ import annotations

import re
import uuid
from typing import Any
from urllib.parse import quote, unquote

import httpx

from .. import config


class FinanceServiceError(RuntimeError):
    """独立经济服务不可用、未配置或返回失败。"""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class FinanceServicePending(FinanceServiceError):
    """经济服务已受理但还没在本轮等待时间内完成；带任务号供后台取回。"""

    def __init__(self, message: str, *, job_id: str) -> None:
        super().__init__(message)
        self.job_id = str(job_id)


class FinanceServiceClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        wait_s: float = 200.0,
        transport: httpx.AsyncBaseTransport | None = None,
        sync_transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.token = (token or "").strip()
        self.wait_s = max(0.0, float(wait_s))
        self._transport = transport
        self._sync_transport = sync_transport

    @classmethod
    def from_settings(cls, settings: config.Settings) -> "FinanceServiceClient":
        return cls(
            settings.econ_service_url,
            settings.econ_service_token,
            wait_s=settings.econ_service_wait_s,
        )

    async def ask(
        self,
        question: str,
        *,
        requester_ref: str | None = None,
        wait_s: float | None = None,
    ) -> str:
        question = str(question or "").strip()
        if not question:
            raise FinanceServiceError("缺少要分析的问题")
        if not self.base_url or not self.token:
            raise FinanceServiceError(
                "独立经济服务未配置：请设置 LA_ECON_SERVICE_URL 与 LA_ECON_SERVICE_TOKEN。"
            )
        effective_wait = self.wait_s if wait_s is None else max(0.0, float(wait_s))
        payload: dict[str, Any] = {
            "question": question,
            "wait_seconds": effective_wait,
        }
        if requester_ref:
            payload["requester_ref"] = str(requester_ref)
        headers = {
            "Authorization": "Bearer " + self.token,
            "Idempotency-Key": "la-" + uuid.uuid4().hex,
        }
        timeout = max(10.0, effective_wait + 10.0)
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
                response = await client.post(
                    self.base_url + "/v1/ask", json=payload, headers=headers
                )
        except httpx.TimeoutException as exc:
            raise FinanceServiceError(
                "经济服务超过等待上限仍未返回；任务可能仍在服务端执行。请稍后重试。"
            ) from exc
        except httpx.HTTPError as exc:
            raise FinanceServiceError("无法连接独立经济服务：" + str(exc)[:200]) from exc
        body = self._json(response)
        if response.status_code == 200:
            job = body.get("job") if isinstance(body, dict) else None
            if isinstance(job, dict) and job.get("status") == "succeeded":
                answer = str(job.get("answer") or "").strip()
                if answer:
                    return answer
            raise FinanceServiceError("经济服务返回了成功状态，但没有可用的答复")
        if response.status_code == 202:
            job = body.get("job") if isinstance(body, dict) else None
            job_id = str(job.get("id") or "") if isinstance(job, dict) else ""
            message = "经济服务仍在处理这个任务" + (f"（任务号 {job_id}）" if job_id else "") + "。"
            if job_id:
                raise FinanceServicePending(message, job_id=job_id)
            raise FinanceServiceError(message)
        if response.status_code == 401:
            raise FinanceServiceError("经济服务令牌无效；请检查 LA_ECON_SERVICE_TOKEN")
        message = ""
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or "")
            elif error:
                message = str(error)
            job = body.get("job")
            if not message and isinstance(job, dict):
                message = str(job.get("error") or "")
        raise FinanceServiceError(
            f"经济服务返回错误（HTTP {response.status_code}）"
            + ("：" + message[:300] if message else "")
        )

    async def get_job(self, job_id: str) -> dict[str, Any]:
        """读取服务端任务；后台异步回传只走这一个查询口。"""
        key = str(job_id or "").strip()
        if not key:
            raise FinanceServiceError("缺少经济服务任务号")
        if not self.base_url or not self.token:
            raise FinanceServiceError(
                "独立经济服务未配置：请设置 LA_ECON_SERVICE_URL 与 LA_ECON_SERVICE_TOKEN。"
            )
        headers = {
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=10.0, transport=self._transport) as client:
                response = await client.get(
                    self.base_url + "/v1/requests/" + quote(key, safe=""),
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise FinanceServiceError("读取经济服务任务超时") from exc
        except httpx.HTTPError as exc:
            raise FinanceServiceError("无法连接独立经济服务：" + str(exc)[:200]) from exc
        body = self._json(response)
        if response.status_code == 200:
            job = body.get("job") if isinstance(body, dict) and "job" in body else body
            if isinstance(job, dict):
                return job
            raise FinanceServiceError("经济服务返回了空任务")
        if response.status_code == 401:
            raise FinanceServiceError("经济服务令牌无效；请检查 LA_ECON_SERVICE_TOKEN", status_code=401)
        message = ""
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or "")
            elif error:
                message = str(error)
        raise FinanceServiceError(
            f"读取经济服务任务失败（HTTP {response.status_code}）"
            + ("：" + message[:300] if message else ""),
            status_code=response.status_code,
        )

    def _personal_request(
        self,
        method: str,
        path: str,
        member_ref: str,
        payload: dict[str, Any] | None = None,
        *,
        params: dict[str, Any] | None = None,
        content: bytes | None = None,
        content_type: str = "",
        timeout_s: float = 20.0,
    ) -> dict[str, Any]:
        if not self.base_url or not self.token:
            raise FinanceServiceError(
                "独立经济服务未配置：请设置 LA_ECON_SERVICE_URL 与 LA_ECON_SERVICE_TOKEN。"
            )
        member = str(member_ref or "").strip()
        if not member:
            raise FinanceServiceError("个人经济数据请求缺少成员作用域")
        headers = {
            "Authorization": "Bearer " + self.token,
            "X-Member-Ref": member,
        }
        if content is not None:
            headers["Content-Type"] = content_type or "application/octet-stream"
        try:
            with httpx.Client(timeout=timeout_s, transport=self._sync_transport) as client:
                if content is not None:
                    response = client.request(
                        method, self.base_url + path, headers=headers, params=params, content=content
                    )
                else:
                    response = client.request(
                        method, self.base_url + path, headers=headers, params=params, json=payload
                    )
        except httpx.TimeoutException as exc:
            raise FinanceServiceError("经济服务读取超时") from exc
        except httpx.HTTPError as exc:
            raise FinanceServiceError("无法连接独立经济服务：" + str(exc)[:200]) from exc
        body = self._json(response)
        if response.status_code == 200:
            return body
        if response.status_code == 401:
            raise FinanceServiceError("经济服务令牌无效；请检查 LA_ECON_SERVICE_TOKEN")
        message = ""
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or "")
        raise FinanceServiceError(
            f"经济服务返回错误（HTTP {response.status_code}）"
            + ("：" + message[:300] if message else "")
        )

    def get_portfolio(self, member_ref: str) -> dict[str, Any]:
        return self._personal_request("GET", "/v1/portfolio", member_ref)

    def save_position(self, member_ref: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._personal_request("POST", "/v1/portfolio/positions", member_ref, payload)

    def delete_position(self, member_ref: str, position_id: int) -> dict[str, Any]:
        return self._personal_request("DELETE", f"/v1/portfolio/positions/{int(position_id)}", member_ref)

    def get_watchlist(self, member_ref: str) -> dict[str, Any]:
        return self._personal_request("GET", "/v1/watchlist", member_ref)

    def save_watch(self, member_ref: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._personal_request("POST", "/v1/watchlist", member_ref, payload)

    def delete_watch(self, member_ref: str, watch_id: int) -> dict[str, Any]:
        return self._personal_request("DELETE", f"/v1/watchlist/{int(watch_id)}", member_ref)

    def get_income(self, member_ref: str) -> dict[str, Any]:
        return self._personal_request("GET", "/v1/income", member_ref)

    def save_transaction(
        self, member_ref: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        return self._personal_request("POST", "/v1/transactions", member_ref, payload)

    def delete_transaction(self, member_ref: str, transaction_id: int) -> dict[str, Any]:
        return self._personal_request(
            "DELETE", f"/v1/transactions/{int(transaction_id)}", member_ref
        )

    def get_tracking(self, member_ref: str) -> dict[str, Any]:
        return self._personal_request("GET", "/v1/tracking", member_ref)

    def save_tracking_indicator(self, member_ref: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._personal_request("POST", "/v1/tracking/indicators", member_ref, payload)

    def save_tracking_observation(self, member_ref: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._personal_request("POST", "/v1/tracking/observations", member_ref, payload)

    def save_tracking_binding(self, member_ref: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._personal_request("POST", "/v1/tracking/bindings", member_ref, payload)

    def delete_tracking_binding(
        self, member_ref: str, binding_id: int, security_code: str | None = None
    ) -> dict[str, Any]:
        path = f"/v1/tracking/bindings/{int(binding_id)}"
        if security_code:
            path += "?security_code=" + quote(str(security_code).strip(), safe="")
        return self._personal_request("DELETE", path, member_ref)

    def get_stock_detail(self, member_ref: str, security_code: str) -> dict[str, Any]:
        return self._personal_request(
            "GET", f"/v1/stocks/{str(security_code).strip()}", member_ref
        )

    def save_stock_analysis(
        self, member_ref: str, security_code: str, body: str, author: str = "user"
    ) -> dict[str, Any]:
        return self._personal_request(
            "POST",
            f"/v1/stocks/{str(security_code).strip()}/analysis",
            member_ref,
            {"body": body, "author": author},
        )

    def generate_stock_analysis(
        self,
        member_ref: str,
        security_code: str,
        instruction: str = "",
    ) -> dict[str, Any]:
        return self._personal_request(
            "POST",
            f"/v1/stocks/{str(security_code).strip()}/analysis/generate",
            member_ref,
            {"instruction": instruction},
            timeout_s=330.0,
        )

    def get_attachments(self, member_ref: str, security_code: str) -> dict[str, Any]:
        return self._personal_request(
            "GET", "/v1/attachments", member_ref,
            params={"security_code": str(security_code).strip()},
        )

    def save_attachment(
        self,
        member_ref: str,
        security_code: str,
        filename: str,
        content_type: str,
        data: bytes,
        title: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        return self._personal_request(
            "POST",
            "/v1/attachments",
            member_ref,
            params={
                "security_code": str(security_code).strip(),
                "filename": filename,
                "title": title,
                "note": note,
            },
            content=bytes(data),
            content_type=content_type,
            timeout_s=120.0,
        )

    def delete_attachment(
        self, member_ref: str, attachment_id: int, security_code: str | None = None
    ) -> dict[str, Any]:
        path = f"/v1/attachments/{int(attachment_id)}"
        params = {"security_code": str(security_code).strip()} if security_code else None
        return self._personal_request("DELETE", path, member_ref, params=params)

    def download_attachment(
        self, member_ref: str, attachment_id: int, security_code: str | None = None
    ) -> dict[str, Any]:
        if not self.base_url or not self.token:
            raise FinanceServiceError(
                "独立经济服务未配置：请设置 LA_ECON_SERVICE_URL 与 LA_ECON_SERVICE_TOKEN。"
            )
        member = str(member_ref or "").strip()
        if not member:
            raise FinanceServiceError("个人经济数据请求缺少成员作用域")
        headers = {
            "Authorization": "Bearer " + self.token,
            "X-Member-Ref": member,
        }
        params = {"security_code": str(security_code).strip()} if security_code else None
        try:
            with httpx.Client(timeout=60.0, transport=self._sync_transport) as client:
                response = client.get(
                    self.base_url + f"/v1/attachments/{int(attachment_id)}/download",
                    headers=headers, params=params,
                )
        except httpx.TimeoutException as exc:
            raise FinanceServiceError("经济服务附件下载超时") from exc
        except httpx.HTTPError as exc:
            raise FinanceServiceError("无法连接独立经济服务：" + str(exc)[:200]) from exc
        if response.status_code == 200:
            return {
                "content": response.content,
                "content_type": response.headers.get("Content-Type") or "application/octet-stream",
                "filename": self._download_filename(response.headers.get("Content-Disposition", "")),
            }
        body = self._json(response)
        message = ""
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or "")
        raise FinanceServiceError(
            f"经济服务返回错误（HTTP {response.status_code}）"
            + ("：" + message[:300] if message else "")
        )

    @staticmethod
    def _download_filename(disposition: str) -> str:
        text = disposition or ""
        encoded = re.search(r"filename\*=UTF-8''([^;]+)", text, re.IGNORECASE)
        if encoded:
            return unquote(encoded.group(1).strip())
        plain = re.search(r'filename="([^"]+)"', text)
        if plain:
            return plain.group(1)
        return "attachment"

    def get_dashboard(self) -> dict[str, Any]:
        """读取经济数据页的只读汇总；页面不再自己打开任何经济数据库。"""
        if not self.base_url or not self.token:
            raise FinanceServiceError(
                "独立经济服务未配置：请设置 LA_ECON_SERVICE_URL 与 LA_ECON_SERVICE_TOKEN。"
            )
        try:
            with httpx.Client(timeout=20.0, transport=self._sync_transport) as client:
                response = client.get(
                    self.base_url + "/v1/finance/dashboard",
                    headers={"Authorization": "Bearer " + self.token},
                )
        except httpx.TimeoutException as exc:
            raise FinanceServiceError("经济服务读取超时") from exc
        except httpx.HTTPError as exc:
            raise FinanceServiceError("无法连接独立经济服务：" + str(exc)[:200]) from exc
        body = self._json(response)
        if response.status_code == 200:
            data = body.get("data")
            if isinstance(data, dict):
                return data
            raise FinanceServiceError("经济服务返回了空的数据视图")
        if response.status_code == 401:
            raise FinanceServiceError("经济服务令牌无效；请检查 LA_ECON_SERVICE_TOKEN")
        message = ""
        if isinstance(body, dict):
            error = body.get("error")
            if isinstance(error, dict):
                message = str(error.get("message") or "")
        raise FinanceServiceError(
            f"经济服务返回错误（HTTP {response.status_code}）"
            + ("：" + message[:300] if message else "")
        )

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


async def ask_finance_service(
    question: str,
    *,
    settings: config.Settings | None = None,
    client: FinanceServiceClient | None = None,
    wait_s: float | None = None,
    requester_ref: str | None = None,
) -> str:
    resolved = client or FinanceServiceClient.from_settings(settings or config.get_settings())
    kwargs: dict[str, Any] = {"wait_s": wait_s}
    if requester_ref:
        kwargs["requester_ref"] = str(requester_ref)
    if wait_s is None:
        kwargs.pop("wait_s")
    return await resolved.ask(question, **kwargs)
