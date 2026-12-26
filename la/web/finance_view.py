"""经济数据页的展示层：只把只读汇总翻译成页面字段，不查库、不调模型。"""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

from .. import config
from ..base.clock import parse_iso

DATASET_LABELS = {
    "balance": "资产负债表",
    "income": "利润表",
    "cashflow": "现金流量表",
    "indicator": "业绩指标",
}
REPORT_KIND_LABELS = {
    "annual": "年度报告",
    "h1": "半年度报告",
    "q1": "一季度报告",
    "q3": "三季度报告",
}

CHECK_LABELS = {
    "balance_assets_equals_liab_plus_equity": "资产 = 负债 + 权益",
    "balance_equity_equals_parent_plus_minority": "权益 = 归母 + 少数股东",
    "basic_eps_cross_source": "每股收益两源核对",
    "cashflow_cce_add_identity": "现金及等价物增加额恒等式",
    "cashflow_end_cce_identity": "期末现金恒等式",
    "cashflow_operate_subtotal_identity": "经营现金流小计恒等式",
    "dataset_presence": "数据集完整性",
    "external_balance_crosscheck": "资产负债表与新浪核对",
    "external_cashflow_crosscheck": "现金流量表与新浪核对",
    "external_income_crosscheck": "利润表与新浪核对",
    "gross_margin_cross_source": "毛利率两源核对",
    "income_netprofit_equals_parent_plus_minority": "净利润 = 归母 + 少数股东",
    "income_netprofit_equals_profit_minus_tax": "净利润 = 利润总额 - 所得税",
    "income_total_profit_composition": "利润总额构成",
    "netprofit_yoy_cross_source": "净利润同比两源核对",
    "netprofit_yoy_negative_base": "净利润同比：上年同期亏损",
    "notice_date_alignment": "披露日对齐",
    "parent_netprofit_cross_source": "归母净利润两源核对",
    "required_items": "必填科目",
    "revenue_cross_source": "营业收入两源核对",
    "revenue_yoy_cross_source": "营业收入同比两源核对",
    "snapshot_metadata": "快照元数据",
    "update_date_alignment": "更新日对齐",
}
INGEST_LABELS = {
    "success": "成功",
    "failed": "失败",
    "running": "运行中",
}
VALIDATION_LABELS = {
    "pass": "通过",
    "warn": "通过，有提示",
    "fail": "有失败",
}


def _local_text(value: Any, tz: ZoneInfo) -> str:
    moment = parse_iso(str(value or ""))
    if moment is None:
        return "—"
    return config.format_local(moment.astimezone(tz))


def _safe_url(value: Any) -> str:
    url = str(value or "").strip()
    return url if url.startswith(("https://", "http://")) else ""


def _unavailable(settings: config.Settings, message: str) -> dict[str, Any]:
    return {
        "generated_at": config.format_local(settings.now()),
        "data_dir": "经济服务",
        "error": message,
    }


def _build_finance_view(data: dict[str, Any], *, tz: ZoneInfo) -> dict[str, Any]:
    raw_instruments = data["instruments"]
    names = {str(item["code"]): str(item["name"]) for item in raw_instruments}
    instruments = [
        {
            "code": str(item["code"]),
            "name": str(item["name"]),
            "secucode": str(item.get("secucode") or ""),
            "market": str(item.get("market") or ""),
            "first_period": item.get("first_period") or "—",
            "last_period": item.get("last_period") or "—",
            "period_count": int(item.get("period_count") or 0),
        }
        for item in raw_instruments
    ]

    report_items = [
        {
            "id": int(item["id"]),
            "code": str(item["code"]),
            "company_name": str(item["company_name"]),
            "title": str(item["title"]),
            "report_kind": str(item["report_kind"]),
            "kind_label": REPORT_KIND_LABELS.get(
                str(item["report_kind"]), str(item["report_kind"])
            ),
            "report_year": int(item["report_year"] or 0),
            "published_at": str(item["published_at"] or ""),
            "page_count": int(item["page_count"] or 0),
            "source_url": _safe_url(item["source_url"]),
        }
        for item in data["reports"]["items"]
    ]

    ingest = data["ingest"]
    build = {
        "status": str(ingest["status"]) if ingest else "",
        "status_label": INGEST_LABELS.get(str(ingest["status"]), "—") if ingest else "尚未构建",
        "finished_at": _local_text(ingest["finished_at"], tz) if ingest else "—",
        "error_text": str(ingest.get("error_text") or "") if ingest else "",
        "raw_responses": int(data["counts"]["raw_responses"]),
        "external_observations": int(data["counts"]["external_observations"]),
        "snapshots": int(data["counts"]["snapshots"]),
    }

    validation = data["validation"]
    validation_view = None
    if validation is not None:
        groups = []
        for group in validation["issue_groups"]:
            groups.append(
                {
                    "status": group["status"],
                    "status_label": "失败" if group["status"] == "fail" else "提示",
                    "check_code": group["check_code"],
                    "label": CHECK_LABELS.get(group["check_code"], group["check_code"]),
                    "issues": group["items"],
                }
            )
        validation_view = {
            "id": int(validation["id"]),
            "status": validation["status"],
            "status_label": VALIDATION_LABELS.get(
                validation["status"], validation["status"] or "未知"
            ),
            "finished_at": _local_text(validation["finished_at"], tz),
            "counts": validation["counts"],
            "issue_groups": groups,
            "status_tone": {
                "pass": "confirmed", "warn": "draft", "fail": "fail",
            }.get(validation["status"], ""),
        }

    official = data["official_recheck"]
    official_view = None
    if official is not None:
        if official.get("error"):
            official_view = {"error": official["error"]}
        else:
            combinations = []
            for combination in official.get("combinations") or []:
                combinations.append(
                    {
                        "code": combination["code"],
                        "report_date": combination["report_date"],
                        "statement": combination["statement"],
                        "statement_label": DATASET_LABELS.get(
                            combination["statement"], combination["statement"]
                        ),
                        "company_name": names.get(combination["code"], ""),
                        "item_count": combination["item_count"],
                        "resolved": combination["resolved"],
                        "later_report": combination["later_report"],
                        "original_report": combination["original_report"],
                        "rows": combination["items"],
                    }
                )
            official_view = {
                "all_resolved": bool(official["all_resolved"]),
                "generated_at": _local_text(official.get("generated_at"), tz),
                "report_count": int(official.get("report_count") or 0),
                "scope": str(official.get("scope") or ""),
                "combination_count": int(official.get("combination_count") or 0),
                "item_count": int(official.get("item_count") or 0),
                "conclusion": str(official.get("conclusion") or ""),
                "combinations": combinations,
            }

    coverage = data["coverage"]
    metrics = [
        {
            "label": "标的",
            "value": f"{int(data['counts']['instruments'])}",
            "unit": "只",
            "note": "全部已入库证券",
        },
        {
            "label": "报告期",
            "value": f"{int(data['counts']['periods'])}",
            "unit": "个",
            "note": f"{coverage.get('first_period') or '—'} 至 {coverage.get('last_period') or '—'}",
        },
        {
            "label": "规范事实",
            "value": f"{int(data['counts']['facts']):,}",
            "unit": "条",
            "note": f"快照 {int(data['counts']['snapshots']):,} 个",
        },
        {
            "label": "公告库",
            "value": f"{int(data['reports']['count'])}",
            "unit": "份",
            "note": f"{int(data['reports']['page_count']):,} 页",
        },
    ]
    return {
        "generated_at": "",
        "data_dir": "经济服务",
        "error": "",
        "metrics": metrics,
        "coverage": coverage,
        "instruments": instruments,
        "build": build,
        "validation": validation_view,
        "reports": {
            "count": int(data["reports"]["count"]),
            "page_count": int(data["reports"]["page_count"]),
            "documents": report_items,
            "page_count_text": f"{int(data['reports']['page_count']):,}",
        },
        "official_recheck": official_view,
    }



def build_finance_view(data: dict[str, Any], *, settings: config.Settings) -> dict[str, Any]:
    """把经济服务返回的只读汇总转成页面视图；generated_at 每次请求重新计算。"""
    view = _build_finance_view(data, tz=ZoneInfo(settings.timezone))
    fresh = dict(view)
    fresh["generated_at"] = config.format_local(settings.now())
    return fresh


def build_finance_unavailable_view(
    settings: config.Settings, message: str,
) -> dict[str, Any]:
    return _unavailable(settings, message)
