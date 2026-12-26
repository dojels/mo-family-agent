"""经济数据：我的持仓、自选，以及管理员只读数据底账。

页面只调用独立经济服务；不直接打开 finance.db / reports.db。个人数据按
当前成员作用域访问，成员引用由 la 服务端生成，不信任 URL 里的编号。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from fastapi import File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .. import config
from ..domain.finance_service import FinanceServiceClient, FinanceServiceError
from .finance_trends import prepare_tracking_view
from .finance_view import build_finance_unavailable_view, build_finance_view

NOTICES = {
    "saved": "持仓已保存。",
    "deleted": "持仓已移除。",
    "watch_saved": "自选已保存。",
    "watch_deleted": "自选已移除。",
    "analysis_saved": "个股分析已保存。",
    "analysis_generated": "经济智能体已生成并保存分析；可继续编辑。",
    "observation_saved": "观测已保存。",
    "indicator_saved": "自定义指标已保存。",
    "binding_saved": "跟踪指标已绑定。",
    "binding_deleted": "跟踪指标已解绑。",
    "attachment_saved": "附件已上传。",
    "attachment_deleted": "附件已移除。",
}

SECURITY_CODE_RE = re.compile(r"^[0-9]{5,6}$")
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
ATTACHMENT_ACCEPT = ".pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.md,.csv,.png,.jpg,.jpeg,.webp"


def _format_bytes(value: Any) -> str:
    try:
        size = int(value)
    except (TypeError, ValueError):
        return "—"
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


def _content_disposition(filename: str) -> str:
    suffix = ""
    if "." in filename:
        candidate = filename.rsplit(".", 1)[-1]
        if re.fullmatch(r"[A-Za-z0-9]{1,8}", candidate):
            suffix = "." + candidate.lower()
    fallback = "attachment" + suffix
    return 'attachment; filename="' + fallback + '"; filename*=UTF-8\'\'' + quote(filename, safe="")


def _denied() -> HTMLResponse:
    return HTMLResponse(
        "<h1>经济数据目前是管理员页面</h1>"
        "<p>请让管理员查看个人经济数据与数据底账。</p>",
        status_code=403,
    )


def _is_admin(member: Any) -> bool:
    return member is None or str(getattr(member, "role", "")) == "admin"


def _owner_ref(member: Any) -> str:
    if member is None:
        return "local"
    return "member:" + str(getattr(member, "id", ""))


def _generated(settings: config.Settings) -> str:
    return config.format_local(settings.now())


def _blank_position_form(data: dict[str, Any] | None) -> dict[str, Any]:
    as_of = ""
    if data is not None:
        as_of = str((data.get("summary") or {}).get("as_of") or "")
    return {
        "position_id": "",
        "security_code": "",
        "display_name": "",
        "account_label": "",
        "shares": "",
        "cost_total": "",
        "price": "",
        "price_date": as_of,
        "note": "",
    }


def _blank_observation_form(tracking: dict[str, Any] | None) -> dict[str, Any]:
    indicators = (tracking or {}).get("indicators") or []
    return {
        "indicator_key": str(indicators[0].get("key") or "") if indicators else "",
        "observed_on": str((tracking or {}).get("today") or ""),
        "value": "",
        "note": "",
    }


def _blank_indicator_form() -> dict[str, Any]:
    return {"name": "", "unit": "", "frequency": "monthly", "description": ""}


def _form_from_position(position: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    return {
        "position_id": str(position.get("id") or ""),
        "security_code": str(position.get("security_code") or ""),
        "display_name": str(position.get("display_name") or ""),
        "account_label": str(position.get("account_label") or ""),
        "shares": str(position.get("shares") or ""),
        "cost_total": str(position.get("cost_total_input") or ""),
        "price": str(
            position["manual_price_input"]
            if "manual_price_input" in position
            else position.get("price_input") or ""
        ),
        "price_date": str(
            (position.get("manual_price_as_of") if "manual_price_as_of" in position else position.get("price_as_of"))
            or ""
        ),
        "note": str(position.get("note") or ""),
    }


def register_finance_routes(app, *, templates) -> None:
    def _positions_response(
        request: Request,
        settings: config.Settings,
        member: Any,
        *,
        form: dict[str, Any] | None = None,
        error: str = "",
        edit_id: int | None = None,
        notice: str = "",
    ):
        owner = _owner_ref(member)
        data = None
        service_error = ""
        try:
            data = FinanceServiceClient.from_settings(settings).get_portfolio(owner)
        except FinanceServiceError as exc:
            service_error = str(exc)
        if data is not None and form is None:
            if edit_id is not None:
                found = next(
                    (
                        item for item in data.get("positions", [])
                        if int(item.get("id") or 0) == edit_id
                    ),
                    None,
                )
                if found is not None:
                    form = _form_from_position(found, data)
                else:
                    error = error or "找不到要编辑的持仓，可能已经被移除。"
                    edit_id = None
            if form is None:
                form = _blank_position_form(data)
        return templates.TemplateResponse(
            request,
            "finance_positions.html",
            {
                "page": "finance",
                "tab": "positions",
                "portfolio": data,
                "form": form or _blank_position_form(data),
                "edit_id": edit_id,
                "error": error,
                "service_error": service_error,
                "notice": NOTICES.get(notice, ""),
                "generated_at": _generated(settings),
            },
        )

    def _watch_response(
        request: Request,
        settings: config.Settings,
        member: Any,
        *,
        form: dict[str, Any] | None = None,
        error: str = "",
        notice: str = "",
    ):
        owner = _owner_ref(member)
        data = None
        service_error = ""
        try:
            data = FinanceServiceClient.from_settings(settings).get_watchlist(owner)
        except FinanceServiceError as exc:
            service_error = str(exc)
        if form is None:
            form = {"security_code": "", "display_name": "", "note": ""}
        return templates.TemplateResponse(
            request,
            "finance_watchlist.html",
            {
                "page": "finance",
                "tab": "watchlist",
                "watchlist": data,
                "form": form,
                "error": error,
                "service_error": service_error,
                "notice": NOTICES.get(notice, ""),
                "generated_at": _generated(settings),
            },
        )

    @app.get("/finance", response_class=HTMLResponse)
    def finance_positions(request: Request, notice: str = "", edit: str = ""):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        edit_id: int | None = None
        if str(edit or "").strip():
            try:
                edit_id = int(str(edit).strip())
            except ValueError:
                edit_id = None
        return _positions_response(
            request, config.get_settings(), member, edit_id=edit_id, notice=notice
        )

    @app.post("/finance/positions")
    def finance_position_save(
        request: Request,
        position_id: str = Form(""),
        security_code: str = Form(""),
        display_name: str = Form(""),
        account_label: str = Form(""),
        shares: str = Form(""),
        cost_total: str = Form(""),
        price: str = Form(""),
        price_date: str = Form(""),
        note: str = Form(""),
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        posted = {
            "position_id": position_id.strip(),
            "security_code": security_code,
            "display_name": display_name,
            "account_label": account_label,
            "shares": shares,
            "cost_total": cost_total,
            "price": price,
            "price_date": price_date,
            "note": note,
        }
        payload: dict[str, Any] = {
            "security_code": security_code,
            "display_name": display_name,
            "account_label": account_label,
            "shares": shares,
            "cost_total": cost_total,
            "price": price,
            "price_date": "" if not price.strip() else price_date,
            "note": note,
        }
        edit_id: int | None = None
        if position_id.strip():
            payload["id"] = position_id.strip()
            try:
                edit_id = int(position_id.strip())
            except ValueError:
                edit_id = None
        try:
            FinanceServiceClient.from_settings(settings).save_position(
                _owner_ref(member), payload
            )
        except FinanceServiceError as exc:
            return _positions_response(
                request, settings, member, form=posted, error=str(exc), edit_id=edit_id
            )
        return RedirectResponse("/finance?notice=saved", status_code=303)

    @app.post("/finance/positions/{position_id}/delete")
    def finance_position_delete(request: Request, position_id: int):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        try:
            FinanceServiceClient.from_settings(settings).delete_position(
                _owner_ref(member), position_id
            )
        except FinanceServiceError as exc:
            return _positions_response(
                request, settings, member, error=str(exc), edit_id=None
            )
        return RedirectResponse("/finance?notice=deleted", status_code=303)

    @app.get("/finance/watchlist", response_class=HTMLResponse)
    def finance_watchlist(request: Request, notice: str = ""):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        return _watch_response(
            request, config.get_settings(), member, notice=notice
        )

    @app.post("/finance/watchlist")
    def finance_watch_save(
        request: Request,
        security_code: str = Form(""),
        display_name: str = Form(""),
        note: str = Form(""),
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        posted = {"security_code": security_code, "display_name": display_name, "note": note}
        try:
            FinanceServiceClient.from_settings(settings).save_watch(
                _owner_ref(member),
                {
                    "security_code": security_code,
                    "display_name": display_name,
                    "note": note,
                },
            )
        except FinanceServiceError as exc:
            return _watch_response(
                request, settings, member, form=posted, error=str(exc)
            )
        return RedirectResponse("/finance/watchlist?notice=watch_saved", status_code=303)

    @app.post("/finance/watchlist/{watch_id}/delete")
    def finance_watch_delete(request: Request, watch_id: int):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        try:
            FinanceServiceClient.from_settings(settings).delete_watch(
                _owner_ref(member), watch_id
            )
        except FinanceServiceError as exc:
            return _watch_response(request, settings, member, error=str(exc))
        return RedirectResponse("/finance/watchlist?notice=watch_deleted", status_code=303)

    def _stock_response(
        request: Request,
        settings: config.Settings,
        member: Any,
        code: str,
        *,
        body: str | None = None,
        error: str = "",
        notice: str = "",
        binding_form: dict[str, Any] | None = None,
        attachment_form: dict[str, Any] | None = None,
        analysis_error: bool = False,
    ):
        owner = _owner_ref(member)
        stock = None
        tracking = None
        attachments = None
        service_error = ""
        attachments_error = ""
        client = FinanceServiceClient.from_settings(settings)
        try:
            stock = client.get_stock_detail(owner, code)
            tracking = client.get_tracking(owner)
        except FinanceServiceError as exc:
            service_error = str(exc)
        if not service_error:
            try:
                attachments = client.get_attachments(owner, code)
            except FinanceServiceError as exc:
                attachments_error = str(exc)
        bound_tracking: list[dict[str, Any]] = []
        indicator_choices: list[dict[str, Any]] = []
        if tracking is not None:
            group = next(
                (
                    item for item in tracking.get("stock_bindings", [])
                    if str(item.get("security_code") or "") == code
                ),
                None,
            )
            if group is not None:
                bound_tracking = list(group.get("bindings") or [])
            bound_keys = {str(item.get("indicator_key") or "") for item in bound_tracking}
            indicator_choices = [
                item for item in tracking.get("indicators", [])
                if str(item.get("key") or "") not in bound_keys
            ]
        if binding_form is None:
            binding_form = {"indicator_key": "", "note": ""}
        if attachment_form is None:
            attachment_form = {"title": "", "note": ""}
        attachment_items: list[dict[str, Any]] = []
        if attachments is not None:
            attachment_items = [dict(item) for item in attachments.get("attachments", [])]
            for item in attachment_items:
                item["size_label"] = _format_bytes(item.get("size_bytes"))
        attachment_usage = dict((attachments or {}).get("usage") or {})
        if attachment_usage:
            attachment_usage["total_size_label"] = _format_bytes(attachment_usage.get("total_bytes"))
        attachment_limits = dict((attachments or {}).get("limits") or {})
        if attachment_limits:
            attachment_limits["max_total_label"] = _format_bytes(attachment_limits.get("max_total_bytes"))
        if body is None:
            analysis = (stock or {}).get("analysis") or {}
            body = str(analysis.get("body") or "")
        return templates.TemplateResponse(
            request,
            "finance_stock.html",
            {
                "page": "finance",
                "tab": "positions",
                "security_code": code,
                "stock": stock,
                "tracking": tracking,
                "bound_tracking": bound_tracking,
                "indicator_choices": indicator_choices,
                "binding_form": binding_form,
                "attachments": attachments,
                "attachment_items": attachment_items,
                "attachment_usage": attachment_usage,
                "attachment_limits": attachment_limits,
                "attachments_error": attachments_error,
                "attachment_form": attachment_form,
                "attachment_accept": ATTACHMENT_ACCEPT,
                "analysis_body": body,
                "analysis_error": analysis_error,
                "error": error,
                "service_error": service_error,
                "notice": NOTICES.get(notice, ""),
                "generated_at": _generated(settings),
            },
        )

    @app.get("/finance/stock/{security_code}", response_class=HTMLResponse)
    def finance_stock(request: Request, security_code: str, notice: str = ""):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        return _stock_response(
            request, config.get_settings(), member, code, notice=notice
        )

    @app.post("/finance/stock/{security_code}/analysis")
    def finance_stock_analysis(
        request: Request, security_code: str, body: str = Form("")
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        settings = config.get_settings()
        try:
            FinanceServiceClient.from_settings(settings).save_stock_analysis(
                _owner_ref(member), code, body, "user"
            )
        except FinanceServiceError as exc:
            return _stock_response(
                request,
                settings,
                member,
                code,
                body=body,
                error=str(exc),
                analysis_error=True,
            )
        return RedirectResponse(
            f"/finance/stock/{code}?notice=analysis_saved", status_code=303
        )

    @app.post("/finance/stock/{security_code}/analysis/generate")
    def finance_stock_analysis_generate(
        request: Request, security_code: str, instruction: str = Form("")
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        settings = config.get_settings()
        try:
            FinanceServiceClient.from_settings(settings).generate_stock_analysis(
                _owner_ref(member), code, instruction
            )
        except FinanceServiceError as exc:
            return _stock_response(
                request,
                settings,
                member,
                code,
                error=str(exc),
                analysis_error=True,
            )
        return RedirectResponse(
            f"/finance/stock/{code}?notice=analysis_generated", status_code=303
        )

    @app.post("/finance/stock/{security_code}/attachments")
    def finance_stock_attachment_upload(
        request: Request,
        security_code: str,
        file: UploadFile | None = File(default=None),
        title: str = Form(""),
        note: str = Form(""),
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        settings = config.get_settings()
        posted = {"title": title, "note": note}
        if file is None or not file.filename:
            return _stock_response(
                request, settings, member, code,
                attachment_form=posted, error="请选择要上传的附件。",
            )
        data = file.file.read(MAX_ATTACHMENT_BYTES + 1)
        if not data:
            return _stock_response(
                request, settings, member, code,
                attachment_form=posted, error="附件不能为空。",
            )
        if len(data) > MAX_ATTACHMENT_BYTES:
            return _stock_response(
                request, settings, member, code,
                attachment_form=posted, error="单个附件不能超过 20 MB。",
            )
        try:
            FinanceServiceClient.from_settings(settings).save_attachment(
                _owner_ref(member),
                code,
                file.filename,
                file.content_type or "application/octet-stream",
                data,
                title=title,
                note=note,
            )
        except FinanceServiceError as exc:
            return _stock_response(
                request, settings, member, code,
                attachment_form=posted, error=str(exc),
            )
        return RedirectResponse(
            f"/finance/stock/{code}?notice=attachment_saved", status_code=303
        )

    @app.post("/finance/stock/{security_code}/attachments/{attachment_id}/delete")
    def finance_stock_attachment_delete(
        request: Request, security_code: str, attachment_id: int
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        settings = config.get_settings()
        try:
            FinanceServiceClient.from_settings(settings).delete_attachment(
                _owner_ref(member), attachment_id, code
            )
        except FinanceServiceError as exc:
            return _stock_response(request, settings, member, code, error=str(exc))
        return RedirectResponse(
            f"/finance/stock/{code}?notice=attachment_deleted", status_code=303
        )

    @app.get("/finance/stock/{security_code}/attachments/{attachment_id}/download")
    def finance_stock_attachment_download(
        request: Request, security_code: str, attachment_id: int
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        settings = config.get_settings()
        try:
            result = FinanceServiceClient.from_settings(settings).download_attachment(
                _owner_ref(member), attachment_id, code
            )
        except FinanceServiceError as exc:
            return _stock_response(request, settings, member, code, error=str(exc))
        filename = str(result.get("filename") or "attachment")
        return Response(
            content=result.get("content") or b"",
            media_type=str(result.get("content_type") or "application/octet-stream"),
            headers={
                "Content-Disposition": _content_disposition(filename),
                "Cache-Control": "private, no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/finance/stock/{security_code}/binding")
    def finance_stock_binding(
        request: Request,
        security_code: str,
        indicator_key: str = Form(""),
        note: str = Form(""),
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        settings = config.get_settings()
        posted = {"indicator_key": indicator_key, "note": note}
        try:
            FinanceServiceClient.from_settings(settings).save_tracking_binding(
                _owner_ref(member),
                {"security_code": code, "indicator_key": indicator_key, "note": note},
            )
        except FinanceServiceError as exc:
            return _stock_response(
                request, settings, member, code, binding_form=posted, error=str(exc)
            )
        return RedirectResponse(
            f"/finance/stock/{code}?notice=binding_saved", status_code=303
        )

    @app.post("/finance/stock/{security_code}/binding/{binding_id}/delete")
    def finance_stock_binding_delete(
        request: Request, security_code: str, binding_id: int
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        code = str(security_code or "").strip()
        if SECURITY_CODE_RE.fullmatch(code) is None:
            return HTMLResponse("证券代码必须是 5 到 6 位数字", status_code=404)
        settings = config.get_settings()
        try:
            FinanceServiceClient.from_settings(settings).delete_tracking_binding(
                _owner_ref(member), binding_id, code
            )
        except FinanceServiceError as exc:
            return _stock_response(
                request, settings, member, code, error=str(exc)
            )
        return RedirectResponse(
            f"/finance/stock/{code}?notice=binding_deleted", status_code=303
        )

    def _tracking_response(
        request: Request,
        settings: config.Settings,
        member: Any,
        *,
        observation_form: dict[str, Any] | None = None,
        indicator_form: dict[str, Any] | None = None,
        error: str = "",
        notice: str = "",
        span: str = "auto",
    ):
        owner = _owner_ref(member)
        tracking = None
        service_error = ""
        try:
            tracking = FinanceServiceClient.from_settings(settings).get_tracking(owner)
        except FinanceServiceError as exc:
            service_error = str(exc)
        view = prepare_tracking_view(tracking, span=span, tz=settings.tz)
        if tracking is not None:
            if observation_form is None:
                observation_form = _blank_observation_form(tracking)
            if indicator_form is None:
                indicator_form = _blank_indicator_form()
        return templates.TemplateResponse(
            request,
            "finance_tracking.html",
            {
                "page": "finance",
                "tab": "tracking",
                "tracking": view,
                "builtin_indicators": view["builtin_indicators"],
                "custom_indicators": view["custom_indicators"],
                "observation_form": observation_form or _blank_observation_form(tracking),
                "indicator_form": indicator_form or _blank_indicator_form(),
                "error": error,
                "service_error": service_error,
                "notice": NOTICES.get(notice, ""),
                "generated_at": _generated(settings),
            },
        )

    @app.get("/finance/tracking", response_class=HTMLResponse)
    def finance_tracking(request: Request, notice: str = "", span: str = "auto"):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        return _tracking_response(
            request, config.get_settings(), member, notice=notice, span=span
        )

    @app.post("/finance/tracking/observations")
    def finance_tracking_observation(
        request: Request,
        indicator_key: str = Form(""),
        observed_on: str = Form(""),
        value: str = Form(""),
        note: str = Form(""),
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        posted = {
            "indicator_key": indicator_key,
            "observed_on": observed_on,
            "value": value,
            "note": note,
        }
        try:
            FinanceServiceClient.from_settings(settings).save_tracking_observation(
                _owner_ref(member), posted
            )
        except FinanceServiceError as exc:
            return _tracking_response(
                request, settings, member, observation_form=posted, error=str(exc)
            )
        return RedirectResponse("/finance/tracking?notice=observation_saved", status_code=303)

    @app.post("/finance/tracking/indicators")
    def finance_tracking_indicator(
        request: Request,
        name: str = Form(""),
        unit: str = Form(""),
        frequency: str = Form("monthly"),
        description: str = Form(""),
    ):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        posted = {
            "name": name,
            "unit": unit,
            "frequency": frequency,
            "description": description,
        }
        try:
            FinanceServiceClient.from_settings(settings).save_tracking_indicator(
                _owner_ref(member), posted
            )
        except FinanceServiceError as exc:
            return _tracking_response(
                request, settings, member, indicator_form=posted, error=str(exc)
            )
        return RedirectResponse("/finance/tracking?notice=indicator_saved", status_code=303)

    @app.get("/finance/diagnostics", response_class=HTMLResponse)
    def finance_diagnostics(request: Request):
        member = getattr(request.state, "member", None)
        if not _is_admin(member):
            return _denied()
        settings = config.get_settings()
        try:
            data = FinanceServiceClient.from_settings(settings).get_dashboard()
            view = build_finance_view(data, settings=settings)
        except FinanceServiceError as exc:
            view = build_finance_unavailable_view(settings, str(exc))
        return templates.TemplateResponse(
            request,
            "finance.html",
            {"page": "finance", "tab": "diagnostics", "view": view},
        )
