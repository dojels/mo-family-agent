"""投资收入页：手工交易流水、加权平均已实现盈亏与现金分红。

页面只调用独立经济服务，不在 la 里计算成本或改写持仓。首期只支持 CNY、
买入/卖出/分红，不自动同步持仓快照。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import config
from ..domain.finance_service import FinanceServiceClient, FinanceServiceError
from .routes_finance import _denied, _generated, _is_admin, _owner_ref

NOTICES = {
    "transaction_saved": "交易流水已登记。",
    "transaction_deleted": "交易流水已删除；已实现盈亏已按剩余流水重算。",
}


def _today_text() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _blank_form() -> dict[str, str]:
    return {
        "kind": "buy",
        "security_code": "",
        "display_name": "",
        "account_label": "",
        "trade_date": _today_text(),
        "shares": "",
        "price": "",
        "amount": "",
        "fees": "",
        "taxes": "",
        "note": "",
    }


def register_finance_income_routes(app, *, templates) -> None:
    def _income_response(
        request: Request,
        settings: config.Settings,
        member: Any,
        *,
        form: dict[str, Any] | None = None,
        error: str = "",
        notice: str = "",
    ):
        data = None
        service_error = ""
        try:
            data = FinanceServiceClient.from_settings(settings).get_income(
                _owner_ref(member)
            )
        except FinanceServiceError as exc:
            service_error = str(exc)
        if form is None:
            form = _blank_form()
        return templates.TemplateResponse(
            request,
            "finance_income.html",
            {
                "page": "finance",
                "tab": "income",
                "income": data,
                "form": form,
                "error": error,
                "service_error": service_error,
                "notice": NOTICES.get(notice, ""),
                "generated_at": _generated(settings),
                "today": _today_text(),
            },
        )

    @app.get("/finance/income", response_class=HTMLResponse)
    def finance_income(request: Request, notice: str = ""):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        return _income_response(
            request, config.get_settings(), member, notice=notice
        )

    @app.post("/finance/income/transactions")
    def finance_income_transaction_save(
        request: Request,
        kind: str = Form("buy"),
        security_code: str = Form(""),
        display_name: str = Form(""),
        account_label: str = Form(""),
        trade_date: str = Form(""),
        shares: str = Form(""),
        price: str = Form(""),
        amount: str = Form(""),
        fees: str = Form(""),
        taxes: str = Form(""),
        note: str = Form(""),
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        posted = {
            "kind": kind,
            "security_code": security_code,
            "display_name": display_name,
            "account_label": account_label,
            "trade_date": trade_date,
            "shares": shares,
            "price": price,
            "amount": amount,
            "fees": fees,
            "taxes": taxes,
            "note": note,
        }
        try:
            FinanceServiceClient.from_settings(settings).save_transaction(
                _owner_ref(member), posted
            )
        except FinanceServiceError as exc:
            return _income_response(
                request, settings, member, form=posted, error=str(exc)
            )
        return RedirectResponse(
            "/finance/income?notice=transaction_saved", status_code=303
        )

    @app.post("/finance/income/transactions/{transaction_id}/delete")
    def finance_income_transaction_delete(request: Request, transaction_id: int):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        try:
            FinanceServiceClient.from_settings(settings).delete_transaction(
                _owner_ref(member), transaction_id
            )
        except FinanceServiceError as exc:
            return _income_response(request, settings, member, error=str(exc))
        return RedirectResponse(
            "/finance/income?notice=transaction_deleted", status_code=303
        )
