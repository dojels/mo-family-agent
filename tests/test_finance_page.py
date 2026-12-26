"""经济数据页：持仓/自选表格、数据底账、权限与服务降级。

页面只调用独立经济服务；测试通过假的服务客户端注入 fixtures，不在 la 里
创建 finance.db/reports.db。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from la import config
from la.domain.finance_service import FinanceServiceError
from la.domain.econ_results import SURFACE_WEB, EconResultStore
from la.family import identity, members
from la.storage import db
from la.storage.migrations import MIGRATIONS_ASSISTANT
from la.web.app import create_app
from la.web.finance_view import build_finance_view


def dashboard_fixture() -> dict:
    return {
        "coverage": {
            "first_period": "2022-03-31", "last_period": "2025-03-31",
            "periods": 5, "instruments": 2,
        },
        "counts": {
            "instruments": 2, "periods": 5, "facts": 3, "snapshots": 14,
            "raw_responses": 2, "external_observations": 4,
        },
        "instruments": [
            {
                "code": "600519", "name": "贵州茅台", "secucode": "600519.SH",
                "market": "SH", "first_period": "2022-03-31",
                "last_period": "2025-03-31", "period_count": 5,
            },
            {
                "code": "600009", "name": "上海机场", "secucode": "600009.SH",
                "market": "SH", "first_period": "2022-03-31",
                "last_period": "2025-03-31", "period_count": 5,
            },
        ],
        "ingest": {
            "id": 1, "started_at": "2026-12-16T15:01:01+00:00",
            "finished_at": "2026-12-16T15:01:06+00:00", "status": "success",
            "error_text": None,
        },
        "validation": {
            "id": 1, "started_at": "2026-12-16T15:01:08+00:00",
            "finished_at": "2026-12-16T15:01:08+00:00", "status": "warn",
            "counts": {"pass": 2, "fail": 1, "warn": 2, "skip": 1},
            "issue_groups": [
                {
                    "status": "warn", "check_code": "external_income_crosscheck",
                    "severity": "warning",
                    "items": [
                        {
                            "instrument_code": "600519", "report_date": "2023-12-31",
                            "dataset": "income", "message": "与新浪不一致: 1 项",
                        }
                    ],
                },
                {
                    "status": "fail", "check_code": "external_cashflow_crosscheck",
                    "severity": "error",
                    "items": [
                        {
                            "instrument_code": "600519", "report_date": "2022-12-31",
                            "dataset": "cashflow", "message": "与新浪不一致: 2 项",
                        }
                    ],
                },
            ],
        },
        "reports": {
            "count": 2, "page_count": 160,
            "items": [
                {
                    "id": 1, "code": "600519", "company_name": "贵州茅台",
                    "report_kind": "annual", "report_year": 2024,
                    "title": "贵州茅台2024年年度报告", "published_at": "2025-04-03",
                    "page_count": 143, "source_url": "https://example.test/600519-2024.pdf",
                },
                {
                    "id": 2, "code": "600009", "company_name": "上海机场",
                    "report_kind": "q1", "report_year": 2023,
                    "title": "上海机场2023年第一季度报告", "published_at": "2023-04-29",
                    "page_count": 17, "source_url": "javascript:alert(1)",
                },
            ],
        },
        "official_recheck": {
            "all_resolved": True, "generated_at": "2026-12-16T15:01:43+00:00",
            "report_count": 2,
            "scope": "F10 与新浪财经的 1 个两源差异组合（1 个关键科目）",
            "combination_count": 1, "item_count": 1,
            "conclusion": "两源差异属于版本差异。",
            "combinations": [
                {
                    "code": "600519", "report_date": "2023-12-31",
                    "statement": "income", "item_count": 1, "resolved": True,
                    "later_report": "贵州茅台2024年年度报告",
                    "original_report": "贵州茅台2023年年度报告",
                    "items": [
                        {
                            "name": "营业成本", "f10": "100", "sina": "90",
                            "later_pages": [88], "original_pages": [21],
                        }
                    ],
                }
            ],
        },
    }


def position_fixture() -> dict:
    return {
        "id": 1, "security_code": "600519", "display_name": "", "account_label": "",
        "shares": 100, "cost_total_cents": 15_420_000, "currency": "CNY",
        "note": "长期持有", "created_at": "2026-12-18T10:00:00+00:00",
        "updated_at": "2026-12-18T10:00:00+00:00",
        "name": "贵州茅台", "name_source": "canonical", "is_covered": True,
        "latest_report_period": "2025-03-31", "cost_total": "154,200.00",
        "cost_total_input": "154200.00", "avg_cost": "1542.000",
        "priced": True, "price_micros": 1_439_100_000, "price": "1439.10",
        "price_input": "1439.10", "price_as_of": "2026-12-18",
        "price_source": "manual", "market_value_cents": 14_391_000,
        "market_value": "143,910.00", "unrealized_pnl_cents": -1_029_000,
        "unrealized_pnl": "-10,290.00", "unrealized_pnl_pct": "-6.67%",
        "weight_pct": "100.00%",
    }


def portfolio_fixture() -> dict:
    return {
        "summary": {
            "position_count": 1, "security_count": 1,
            "priced_position_count": 1, "missing_price_count": 0,
            "total_cost_cents": 15_420_000, "total_cost": "154,200.00",
            "valuation_complete": True, "market_value_cents": 14_391_000,
            "market_value": "143,910.00", "unrealized_pnl_cents": -1_029_000,
            "unrealized_pnl": "-10,290.00", "unrealized_pnl_pct": "-6.67%",
            "valuation_dates": ["2026-12-18"], "as_of": "2026-12-19",
        },
        "positions": [position_fixture()],
    }


def incomplete_portfolio_fixture() -> dict:
    data = portfolio_fixture()
    second = position_fixture()
    second.update(
        {
            "id": 2, "security_code": "600009", "name": "上海机场",
            "shares": 1000, "cost_total_cents": 2_500_000,
            "cost_total": "25,000.00", "cost_total_input": "25000.00",
            "avg_cost": "25.000", "priced": False, "price_micros": None,
            "price": None, "price_input": "", "price_as_of": None,
            "price_source": None, "market_value_cents": None,
            "market_value": None, "unrealized_pnl_cents": None,
            "unrealized_pnl": None, "unrealized_pnl_pct": None,
            "weight_pct": None, "note": "",
        }
    )
    first = data["positions"][0]
    first["weight_pct"] = None
    data["positions"].append(second)
    data["summary"].update(
        {
            "position_count": 2, "security_count": 2,
            "priced_position_count": 1, "missing_price_count": 1,
            "total_cost_cents": 17_920_000, "total_cost": "179,200.00",
            "valuation_complete": False, "market_value_cents": None,
            "market_value": None, "unrealized_pnl_cents": None,
            "unrealized_pnl": None, "unrealized_pnl_pct": None,
        }
    )
    return data


def watchlist_fixture() -> dict:
    return {
        "count": 1,
        "items": [
            {
                "id": 3, "security_code": "600009", "display_name": "",
                "name": "上海机场", "name_source": "canonical", "is_covered": True,
                "latest_report_period": "2025-03-31", "note": "跟踪客流",
                "created_at": "2026-12-18T10:00:00+00:00",
                "updated_at": "2026-12-18T10:00:00+00:00",
            }
        ],
    }


class FakeFinanceClass:
    dashboard = dashboard_fixture()
    portfolio = portfolio_fixture()
    watchlist_payload = watchlist_fixture()
    stock_payload = None
    tracking_payload = None
    attachments_payload = None
    income_payload = None
    calls: list = []

    @classmethod
    def from_settings(cls, _settings):
        return cls()

    def get_dashboard(self):
        return type(self).dashboard

    def get_portfolio(self, owner):
        type(self).calls.append(("get_portfolio", owner))
        return type(self).portfolio

    def save_position(self, owner, payload):
        type(self).calls.append(("save_position", owner, dict(payload)))
        return type(self).portfolio

    def delete_position(self, owner, position_id):
        type(self).calls.append(("delete_position", owner, position_id))
        return type(self).portfolio

    def get_watchlist(self, owner):
        type(self).calls.append(("get_watchlist", owner))
        return type(self).watchlist_payload

    def save_watch(self, owner, payload):
        type(self).calls.append(("save_watch", owner, dict(payload)))
        return type(self).watchlist_payload

    def delete_watch(self, owner, watch_id):
        type(self).calls.append(("delete_watch", owner, watch_id))
        return type(self).watchlist_payload

    def get_stock_detail(self, owner, security_code):
        type(self).calls.append(("get_stock_detail", owner, security_code))
        return type(self).stock_payload

    def save_stock_analysis(self, owner, security_code, body, author="user"):
        type(self).calls.append(("save_stock_analysis", owner, security_code, body, author))
        return type(self).stock_payload

    def generate_stock_analysis(self, owner, security_code, instruction=""):
        type(self).calls.append(("generate_stock_analysis", owner, security_code, instruction))
        return {"analysis": {"body": "智能体草稿", "author": "agent"}}

    def get_income(self, owner):
        type(self).calls.append(("get_income", owner))
        return type(self).income_payload

    def save_transaction(self, owner, payload):
        type(self).calls.append(("save_transaction", owner, dict(payload)))
        return type(self).income_payload

    def delete_transaction(self, owner, transaction_id):
        type(self).calls.append(("delete_transaction", owner, transaction_id))
        return type(self).income_payload

    def get_tracking(self, owner):
        type(self).calls.append(("get_tracking", owner))
        return type(self).tracking_payload

    def save_tracking_indicator(self, owner, payload):
        type(self).calls.append(("save_tracking_indicator", owner, dict(payload)))
        return type(self).tracking_payload

    def save_tracking_observation(self, owner, payload):
        type(self).calls.append(("save_tracking_observation", owner, dict(payload)))
        return type(self).tracking_payload

    def save_tracking_binding(self, owner, payload):
        type(self).calls.append(("save_tracking_binding", owner, dict(payload)))
        return type(self).tracking_payload

    def delete_tracking_binding(self, owner, binding_id, security_code=None):
        type(self).calls.append(("delete_tracking_binding", owner, binding_id, security_code))
        return type(self).tracking_payload

    def get_attachments(self, owner, security_code):
        type(self).calls.append(("get_attachments", owner, security_code))
        return type(self).attachments_payload

    def save_attachment(self, owner, security_code, filename, content_type, data, title="", note=""):
        type(self).calls.append(
            ("save_attachment", owner, security_code, filename, content_type, bytes(data), title, note)
        )
        return {"attachment": {"id": 9}, "count": 2}

    def delete_attachment(self, owner, attachment_id, security_code=None):
        type(self).calls.append(("delete_attachment", owner, attachment_id, security_code))
        return {"deleted": attachment_id}

    def download_attachment(self, owner, attachment_id, security_code=None):
        type(self).calls.append(("download_attachment", owner, attachment_id, security_code))
        return {
            "content": b"%PDF-1.4 test",
            "content_type": "application/pdf",
            "filename": "2024年报.pdf",
        }


class AttachmentsErrorFinanceClass(FakeFinanceClass):
    def get_attachments(self, owner, security_code):
        raise FinanceServiceError("附件服务暂时不可用")


class IncompleteFinanceClass(FakeFinanceClass):
    portfolio = incomplete_portfolio_fixture()


class ErrorFinanceClass(FakeFinanceClass):
    def get_dashboard(self):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def get_portfolio(self, owner):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def get_watchlist(self, owner):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_position(self, owner, payload):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_watch(self, owner, payload):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def get_stock_detail(self, owner, security_code):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_stock_analysis(self, owner, security_code, body, author="user"):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def generate_stock_analysis(self, owner, security_code, instruction=""):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def get_income(self, owner):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_transaction(self, owner, payload):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def delete_transaction(self, owner, transaction_id):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def get_tracking(self, owner):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_tracking_indicator(self, owner, payload):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_tracking_observation(self, owner, payload):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_tracking_binding(self, owner, payload):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def delete_tracking_binding(self, owner, binding_id, security_code=None):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def get_attachments(self, owner, security_code):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def save_attachment(self, owner, security_code, filename, content_type, data, title="", note=""):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def delete_attachment(self, owner, attachment_id, security_code=None):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")

    def download_attachment(self, owner, attachment_id, security_code=None):
        raise FinanceServiceError("经济服务不可用：连接被拒绝")


def income_fixture() -> dict:
    return {
        "summary": {
            "transaction_count": 3,
            "realized_pnl_micros": 99_925_000,
            "dividend_net_micros": 90_000_000,
            "investment_income_micros": 189_925_000,
            "fees_micros": 80_000,
            "taxes_micros": 10_020_000,
            "realized_pnl": "99.93",
            "dividend_net": "90.00",
            "investment_income": "189.93",
            "fees": "0.08",
            "taxes": "10.02",
            "as_of": "2026-12-19",
        },
        "holdings": [
            {
                "security_code": "600519", "display_name": "贵州茅台", "account_label": "",
                "shares": 50, "cost_total_micros": 500_025_000, "avg_cost_micros": 10_000_500,
                "realized_pnl_micros": 99_925_000, "dividend_net_micros": 90_000_000,
                "cost_total": "500.03", "avg_cost": "10.0005",
                "realized_pnl": "99.93", "dividend_net": "90.00",
            }
        ],
        "securities": [
            {
                "security_code": "600519", "display_name": "贵州茅台", "shares": 50,
                "cost_total_micros": 500_025_000, "realized_pnl_micros": 99_925_000,
                "dividend_net_micros": 90_000_000, "investment_income_micros": 189_925_000,
                "cost_total": "500.03", "realized_pnl": "99.93",
                "dividend_net": "90.00", "investment_income": "189.93",
            }
        ],
        "transactions": [
            {
                "id": 3, "security_code": "600519", "display_name": "贵州茅台",
                "account_label": "", "kind": "dividend", "kind_label": "分红",
                "trade_date": "2026-01-07", "shares": 0, "price": "",
                "amount_micros": 100_000_000, "fees_cents": 0, "taxes_cents": 1000,
                "amount": "100.00", "fees": "0.00", "taxes": "10.00",
                "net_cash_micros": 90_000_000, "net_cash": "90.00",
                "realized_pnl_micros": None, "realized_pnl": "", "note": "现金分红",
                "source": "manual", "source_label": "手工",
            },
        ],
        "basis": "CNY、加权平均成本；已实现口径，不含当前未实现浮动盈亏。",
    }


def stock_fixture() -> dict:
    return {
        "security_code": "600519",
        "name": "贵州茅台",
        "name_source": "canonical",
        "is_covered": True,
        "coverage": {
            "secucode": "600519.SH", "market": "SH",
            "first_period": "2022-03-31", "last_period": "2025-03-31",
            "period_count": 5,
        },
        "positions": [position_fixture()],
        "watchlist": {
            "id": 3, "security_code": "600519", "display_name": "",
            "name": "贵州茅台", "name_source": "canonical", "is_covered": True,
            "latest_report_period": "2025-03-31", "note": "等待批价",
            "created_at": "2026-12-18T10:00:00+00:00",
            "updated_at": "2026-12-18T10:00:00+00:00",
        },
        "analysis": {
            "body": "核心逻辑\n第二段：关注批价。",
            "author": "user",
            "created_at": "2026-12-18T10:00:00+00:00",
            "updated_at": "2026-12-19T10:00:00+00:00",
        },
        "income": {**income_fixture()["securities"][0], "has_transactions": True},
    }


def attachments_fixture() -> dict:
    return {
        "security_code": "600519",
        "attachments": [
            {
                "id": 9,
                "security_code": "600519",
                "title": "2024 年度报告",
                "original_filename": "贵州茅台2024年报.pdf",
                "content_type": "application/pdf",
                "size_bytes": 2 * 1024 * 1024,
                "sha256": "abc123",
                "note": "研究资料",
                "uploaded_at": "2026-12-19T10:00:00+00:00",
            }
        ],
        "count": 1,
        "usage": {"total_count": 1, "total_bytes": 2 * 1024 * 1024},
        "limits": {
            "max_file_bytes": 20 * 1024 * 1024,
            "max_per_stock": 50,
            "max_total_bytes": 500 * 1024 * 1024,
        },
    }


def tracking_fixture() -> dict:
    cpi_latest = {
        "id": 1, "observed_on": "2026-11-30", "value": "0.6",
        "source": "eastmoney", "source_label": "东方财富数据中心",
        "source_url": "https://data.eastmoney.com/cjsj/cpi.html",
        "public": True, "fetched_at": "2026-12-19T10:00:00+00:00",
        "note": "CPI", "created_at": "2026-12-18T10:00:00+00:00",
    }
    cpi_history = [
        {**cpi_latest, "id": 11, "observed_on": "2026-10-31", "value": "0.5", "fetched_at": "2026-12-19T10:00:00+00:00"},
        cpi_latest,
    ]
    price_latest = {
        "id": 3, "observed_on": "2026-12-18", "value": "2210.50",
        "source": "manual", "source_label": "手工录入", "source_url": "", "public": False,
        "fetched_at": "2026-12-18T10:00:00+00:00",
        "note": "渠道", "created_at": "2026-12-18T10:00:00+00:00",
    }
    price_history = [
        {**price_latest, "id": 13, "observed_on": "2026-12-17", "value": "2199", "fetched_at": "2026-12-18T10:00:00+00:00"},
        price_latest,
    ]
    custom_latest = {
        "id": 4, "observed_on": "2026-12-18", "value": "12",
        "source": "manual", "source_label": "手工录入", "source_url": "", "public": False,
        "fetched_at": "2026-12-18T10:00:00+00:00",
        "note": "", "created_at": "2026-12-18T10:00:00+00:00",
    }
    binding = {
        "id": 7, "security_code": "600519", "security_name": "贵州茅台",
        "indicator_key": "moutai_wholesale", "indicator_name": "贵州茅台飞天散瓶批价",
        "indicator_unit": "元/瓶", "note": "跟踪批价",
        "created_at": "2026-12-18T10:00:00+00:00", "latest": price_latest,
    }
    return {
        "indicators": [
            {
                "key": "cn_cpi_yoy", "name": "中国 CPI 同比", "unit": "%",
                "frequency": "monthly", "frequency_label": "月度", "category": "macro",
                "category_label": "宏观", "description": "居民消费价格指数同比。",
                "builtin": True, "editable": False, "latest": cpi_latest, "history": cpi_history,
            },
            {
                "key": "gold_cny_g", "name": "黄金价格", "unit": "元/克",
                "frequency": "daily", "frequency_label": "日度", "category": "commodity",
                "category_label": "商品", "description": "国内黄金参考价。",
                "builtin": True, "editable": False, "latest": None, "history": [],
            },
            {
                "key": "cn_10y_yield", "name": "中国 10 年期国债收益率", "unit": "%",
                "frequency": "daily", "frequency_label": "日度", "category": "rates",
                "category_label": "利率", "description": "10 年期国债收益率。",
                "builtin": True, "editable": False, "latest": None, "history": [],
            },
            {
                "key": "moutai_wholesale", "name": "贵州茅台飞天散瓶批价", "unit": "元/瓶",
                "frequency": "daily", "frequency_label": "日度", "category": "stock",
                "category_label": "个股/行业", "description": "散瓶批价。",
                "builtin": True, "editable": False, "latest": price_latest, "history": price_history,
            },
            {
                "key": "custom:abc", "name": "渠道批价", "unit": "元/瓶",
                "frequency": "daily", "frequency_label": "日度", "category": "custom",
                "category_label": "自定义", "description": "渠道调研。",
                "builtin": False, "editable": True, "latest": custom_latest, "history": [custom_latest],
            },
        ],
        "bindings": [binding],
        "stock_bindings": [
            {"security_code": "600519", "security_name": "贵州茅台", "bindings": [binding]}
        ],
        "counts": {
            "indicators": 5, "builtin_indicators": 4, "custom_indicators": 1,
            "bindings": 1, "observed_indicators": 3,
        },
        "frequencies": [
            {"value": "daily", "label": "日度"}, {"value": "weekly", "label": "周度"},
            {"value": "monthly", "label": "月度"}, {"value": "quarterly", "label": "季度"},
            {"value": "annual", "label": "年度"}, {"value": "irregular", "label": "不定期"},
        ],
        "today": "2026-12-19",
        "refresh": {
            "last_attempt_at": "2026-12-19T10:35:00+00:00",
            "last_success_at": "2026-12-19T10:35:00+00:00",
            "successful": 1, "failed": 0, "running": 0,
            "adapters": [{
                "id": 1, "adapter": "eastmoney_cpi", "source": "eastmoney",
                "source_label": "东方财富数据中心", "status": "succeeded",
                "started_at": "2026-12-19T10:35:00+00:00",
                "finished_at": "2026-12-19T10:35:00+00:00",
                "message": "", "items_written": 120,
                "last_success_at": "2026-12-19T10:35:00+00:00",
            }],
        },
    }


class FinancePageTests(unittest.TestCase):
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
        self.conn = db.connect_assistant()
        db.migrate(self.conn, MIGRATIONS_ASSISTANT)
        self.client = TestClient(create_app(), follow_redirects=False)
        response = self.client.post("/setup", data={"pin": "123456", "pin2": "123456"})
        self.assertEqual(response.status_code, 200, response.text)
        FakeFinanceClass.calls = []
        FakeFinanceClass.portfolio = portfolio_fixture()
        FakeFinanceClass.watchlist_payload = watchlist_fixture()
        FakeFinanceClass.stock_payload = stock_fixture()
        FakeFinanceClass.tracking_payload = tracking_fixture()
        FakeFinanceClass.attachments_payload = attachments_fixture()
        FakeFinanceClass.income_payload = income_fixture()

    def tearDown(self) -> None:
        self.client.close()
        self.conn.close()
        for key, value in self._patched.items():
            setattr(config, key, value)
        self._tmp.cleanup()

    def _get(self, path: str, klass=FakeFinanceClass):
        with patch("la.web.routes_finance.FinanceServiceClient", klass), patch(
            "la.web.routes_finance_income.FinanceServiceClient", klass
        ):
            return self.client.get(path)

    def _post(self, path: str, data: dict, klass=FakeFinanceClass):
        with patch("la.web.routes_finance.FinanceServiceClient", klass), patch(
            "la.web.routes_finance_income.FinanceServiceClient", klass
        ):
            return self.client.post(path, data=data)

    def _post_file(self, path: str, data: dict, files: dict, klass=FakeFinanceClass):
        with patch("la.web.routes_finance.FinanceServiceClient", klass), patch(
            "la.web.routes_finance_income.FinanceServiceClient", klass
        ):
            return self.client.post(path, data=data, files=files)

    def test_positions_page_shows_summary_cards_form_and_nav(self):
        response = self._get("/finance")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        for needle in (
            "我的持仓", "贵州茅台", "600519", "154,200.00", "143,910.00",
            "-10,290.00", "-6.67%", "1439.10", "2026-12-18", "长期持有",
            "添加持仓", "数据来源 经济服务",
            "自选跟踪", "数据底账", 'action="/finance/positions"',
        ):
            self.assertIn(needle, body)
        self.assertIn('class="nav-item on"', body)
        self.assertIn('class="tab on"', body)
        self.assertIn('class="on" href="/finance"', body)

    def test_positions_edit_form_prefills_and_incomplete_valuation_is_explicit(self):
        response = self._get("/finance?edit=1")
        body = response.text
        self.assertIn("编辑持仓", body)
        self.assertIn('value="154200.00"', body)
        self.assertIn('value="1439.10"', body)
        response = self._get("/finance", klass=IncompleteFinanceClass)
        body = response.text
        self.assertIn("组合未完整估值", body)
        self.assertIn("有 1 个持仓没有报价", body)
        self.assertIn("市值、浮动盈亏和仓位占比暂不显示", body)
        self.assertIn("上海机场", body)
        self.assertNotIn('class="metric-value finance-metric-muted">143,910.00', body)

    def test_auto_quote_display_and_manual_override_form_do_not_copy_auto_price(self):
        data = portfolio_fixture()
        position = data["positions"][0]
        position.update({
            "price_source": "auto",
            "price_source_label": "自动收盘（东方财富+腾讯双源一致）",
            "price_currency": "HKD",
            "price_native": "344.60",
            "price": "295.08",
            "price_change_pct": "-1.37%",
            "price_as_of": "2026-12-22",
            "manual_price_input": "",
            "manual_price_as_of": None,
            "price_quality": "verified",
        })
        data["quote_refresh"] = {
            "scheduled_date": "2026-12-22", "status": "success",
            "updated": 11, "requested": 11, "failed": 0,
        }
        FakeFinanceClass.portfolio = data
        body = self._get("/finance").text
        self.assertIn("自动收盘", body)
        self.assertIn("344.60 HKD / 295.08", body)
        self.assertIn("-1.37%", body)
        self.assertIn("自动行情最近一次", body)
        self.assertIn("更新 11/11", body)
        body = self._get("/finance?edit=1").text
        self.assertIn('name="price" value=""', body)
        self.assertNotIn('name="price" value="295.08"', body)

    def test_save_and_delete_position_use_member_scope_and_payload(self):
        response = self._post(
            "/finance/positions",
            {
                "position_id": "",
                "security_code": "600009",
                "display_name": "上海机场",
                "account_label": "默认账户",
                "shares": "1000",
                "cost_total": "25000.00",
                "price": "",
                "price_date": "2026-12-19",
                "note": "跟踪客流",
            },
        )
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(response.headers["location"], "/finance?notice=saved")
        name, owner, payload = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_position")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(payload["security_code"], "600009")
        self.assertEqual(payload["shares"], "1000")
        self.assertEqual(payload["price"], "")
        self.assertEqual(payload["price_date"], "")
        response = self._post("/finance/positions/1/delete", {})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/finance?notice=deleted")
        self.assertEqual(FakeFinanceClass.calls[-1][0], "delete_position")
        self.assertEqual(FakeFinanceClass.calls[-1][2], 1)

    def test_watchlist_add_list_delete(self):
        response = self._get("/finance/watchlist")
        self.assertEqual(response.status_code, 200)
        body = response.text
        self.assertIn("添加自选", body)
        self.assertIn("上海机场", body)
        self.assertIn("跟踪客流", body)
        self.assertIn("加入自选", body)
        response = self._post(
            "/finance/watchlist",
            {"security_code": "600519", "display_name": "", "note": "等待价格"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/finance/watchlist?notice=watch_saved")
        name, owner, payload = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_watch")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(payload["security_code"], "600519")
        response = self._post("/finance/watchlist/3/delete", {})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(FakeFinanceClass.calls[-1][0], "delete_watch")
        self.assertEqual(FakeFinanceClass.calls[-1][2], 3)

    def test_positions_and_watchlist_names_link_to_stock_pages(self):
        positions = self._get("/finance")
        self.assertIn('href="/finance/stock/600519"', positions.text)
        watchlist = self._get("/finance/watchlist")
        self.assertIn('href="/finance/stock/600009"', watchlist.text)

    def test_stock_page_shows_coverage_positions_watchlist_and_analysis(self):
        response = self._get("/finance/stock/600519")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        for needle in (
            "贵州茅台", "已接入财报库", "2022-03-31", "2025-03-31", "5 个报告期",
            "持仓与自选", "等待批价", "核心分析", "最后编辑", "核心逻辑",
            "编辑分析", 'action="/finance/stock/600519/analysis"',
            'href="/finance"', 'href="/finance/watchlist"',
            'href="/finance?edit=1#position-form"',
            "关联跟踪指标", "贵州茅台飞天散瓶批价", "跟踪批价", "绑定指标",
            "打开数据追踪", "投资收入（已实现）", "189.93", "研究资料", "2024 年度报告", "贵州茅台2024年报.pdf",
            "2.0 MB", "研究资料", 'enctype="multipart/form-data"',
            'action="/finance/stock/600519/attachments"',
            'href="/finance/stock/600519/attachments/9/download"',
            'action="/finance/stock/600519/attachments/9/delete"',
            'finance-analysis-edit',
        ):
            self.assertIn(needle, body)
        self.assertEqual(FakeFinanceClass.calls[-3][0], "get_stock_detail")
        self.assertTrue(FakeFinanceClass.calls[-3][1].startswith("member:"))
        self.assertEqual(FakeFinanceClass.calls[-3][2], "600519")
        self.assertEqual(FakeFinanceClass.calls[-2][0], "get_tracking")
        self.assertEqual(FakeFinanceClass.calls[-1][0], "get_attachments")
        self.assertEqual(FakeFinanceClass.calls[-1][2], "600519")

    def test_stock_analysis_form_opens_when_empty_or_error(self):
        empty = stock_fixture()
        empty["analysis"] = None
        FakeFinanceClass.stock_payload = empty
        response = self._get("/finance/stock/600519")
        self.assertIn("还没有保存分析", response.text)
        self.assertIn('<details class="finance-analysis-edit" open>', response.text)
        response = self._get("/finance/stock/600519", klass=ErrorFinanceClass)
        self.assertEqual(response.status_code, 200)
        self.assertIn("经济服务暂时不可用", response.text)

    def test_income_page_shows_summary_tables_form_and_nav(self):
        response = self._get("/finance/income")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        for needle in (
            "投资收入", "189.93", "99.93", "90.00", "500.03", "10.0005",
            "加权平均", "登记交易", "交易流水", "贵州茅台", "现金分红",
            'action="/finance/income/transactions"', 'name="kind"',
            'href="/finance/income"', "投资收入：手工交易流水",
        ):
            self.assertIn(needle, body)

    def test_save_and_delete_transaction_use_service_and_member_scope(self):
        response = self._post(
            "/finance/income/transactions",
            {
                "kind": "buy", "security_code": "600519", "display_name": "",
                "account_label": "A股", "trade_date": "2026-01-05", "shares": "100",
                "price": "10", "amount": "", "fees": "0.05", "taxes": "0", "note": "测试",
            },
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"], "/finance/income?notice=transaction_saved"
        )
        name, owner, payload = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_transaction")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(payload["kind"], "buy")
        self.assertEqual(payload["shares"], "100")
        self.assertEqual(payload["price"], "10")
        response = self._post("/finance/income/transactions/3/delete", {})
        self.assertEqual(response.status_code, 303)
        name, owner, transaction_id = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "delete_transaction")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(transaction_id, 3)

    def test_income_page_service_error_is_explicit(self):
        response = self._get("/finance/income", klass=ErrorFinanceClass)
        self.assertEqual(response.status_code, 200)
        self.assertIn("经济服务暂时不可用", response.text)
        self.assertNotIn("189.93", response.text)

    def test_save_stock_analysis_uses_service_and_member_scope(self):
        response = self._post(
            "/finance/stock/600519/analysis", {"body": "更新分析\n第二行"}
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/finance/stock/600519?notice=analysis_saved")
        name, owner, code, body, author = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_stock_analysis")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(code, "600519")
        self.assertEqual(body, "更新分析\n第二行")
        self.assertEqual(author, "user")
        self.assertEqual(self._get("/finance/stock/bad").status_code, 404)

    def test_generate_stock_analysis_uses_econ_agent_and_redirects(self):
        page = self._get("/finance/stock/600519")
        self.assertEqual(page.status_code, 200)
        self.assertIn('action="/finance/stock/600519/analysis/generate"', page.text)
        self.assertIn('name="instruction"', page.text)
        self.assertIn("让经济智能体生成分析", page.text)
        response = self._post(
            "/finance/stock/600519/analysis/generate",
            {"instruction": "重点看经营现金流"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"],
            "/finance/stock/600519?notice=analysis_generated",
        )
        name, owner, code, instruction = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "generate_stock_analysis")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(code, "600519")
        self.assertEqual(instruction, "重点看经营现金流")
        self.assertEqual(self._get("/finance/stock/bad").status_code, 404)

    def test_tracking_page_shows_builtins_custom_and_stock_bindings(self):
        response = self._get("/finance/tracking")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        for needle in (
            "数据追踪", "常用指标", "中国 CPI 同比", "黄金价格", "中国 10 年期国债收益率",
            "贵州茅台飞天散瓶批价", "自定义指标", "渠道批价", "录入观测",
            "新增自定义指标", "股票绑定", "贵州茅台", "跟踪批价",
            'action="/finance/tracking/observations"',
            'action="/finance/tracking/indicators"',
            'href="/finance/stock/600519"',
            'class="on" href="/finance/tracking"',
            "公共源每小时自动抓取", "悬停折线可看具体日期和数值", "公共源刷新", "最近刷新", "较上期",
            "近1年区间", "CPI（东方财富）", "近1个月",
            'href="/finance/tracking?span=1m"', "finance-trend-tooltip",
            "finance-trend-data", "finance-trend-hover", "finance-trend-guide", "pointermove",
        ):
            self.assertIn(needle, body)
        self.assertEqual(FakeFinanceClass.calls[-1][0], "get_tracking")
        self.assertTrue(FakeFinanceClass.calls[-1][1].startswith("member:"))
        match = re.search(
            r'<script type="application/json" class="finance-trend-data">(.*?)</script>',
            body, re.S,
        )
        self.assertIsNotNone(match)
        payload = json.loads(match.group(1))
        self.assertEqual(payload["points"][0]["observed_on"], "2026-10-31")
        self.assertEqual(payload["points"][0]["value"], "0.5")
        self.assertEqual(payload["unit"], "%")

    def test_tracking_span_control_is_a_server_rendered_link(self):
        response = self._get("/finance/tracking?span=all")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('class="pill on" href="/finance/tracking?span=all"', response.text)
        self.assertIn("全部", response.text)
        self.assertIn('href="/finance/tracking?span=1m"', response.text)
        one_month = self._get("/finance/tracking?span=1m")
        self.assertEqual(one_month.status_code, 200, one_month.text)
        self.assertIn('class="pill on" href="/finance/tracking?span=1m"', one_month.text)
        self.assertIn("近1个月", one_month.text)

    def test_tracking_observation_and_custom_indicator_use_service(self):
        response = self._post(
            "/finance/tracking/observations",
            {"indicator_key": "cn_cpi_yoy", "observed_on": "2026-12-19", "value": "0.3", "note": "统计口径"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/finance/tracking?notice=observation_saved")
        name, owner, payload = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_tracking_observation")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(payload["indicator_key"], "cn_cpi_yoy")
        self.assertEqual(payload["value"], "0.3")
        response = self._post(
            "/finance/tracking/indicators",
            {"name": "渠道库存", "unit": "天", "frequency": "weekly", "description": "手工"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/finance/tracking?notice=indicator_saved")
        name, owner, payload = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_tracking_indicator")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(payload["name"], "渠道库存")
        self.assertEqual(payload["frequency"], "weekly")

    def test_stock_tracking_binding_add_and_delete(self):
        response = self._post(
            "/finance/stock/600519/binding",
            {"indicator_key": "cn_cpi_yoy", "note": "宏观"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/finance/stock/600519?notice=binding_saved")
        name, owner, payload = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_tracking_binding")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(payload["security_code"], "600519")
        self.assertEqual(payload["indicator_key"], "cn_cpi_yoy")
        response = self._post("/finance/stock/600519/binding/7/delete", {})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/finance/stock/600519?notice=binding_deleted")
        name, owner, binding_id, security_code = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "delete_tracking_binding")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(binding_id, 7)
        self.assertEqual(security_code, "600519")

    def test_stock_attachment_upload_download_delete_use_service(self):
        response = self._post_file(
            "/finance/stock/600519/attachments",
            {"title": "2024 年报", "note": "渠道资料"},
            {"file": ("贵州茅台2024年报.pdf", b"%PDF-1.4 test", "application/pdf")},
        )
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(
            response.headers["location"],
            "/finance/stock/600519?notice=attachment_saved",
        )
        name, owner, code, filename, content_type, data, title, note = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "save_attachment")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(code, "600519")
        self.assertEqual(filename, "贵州茅台2024年报.pdf")
        self.assertEqual(content_type, "application/pdf")
        self.assertEqual(data, b"%PDF-1.4 test")
        self.assertEqual(title, "2024 年报")
        self.assertEqual(note, "渠道资料")

        response = self._get("/finance/stock/600519/attachments/9/download")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.content, b"%PDF-1.4 test")
        self.assertEqual(response.headers["content-type"], "application/pdf")
        disposition = response.headers["content-disposition"]
        self.assertIn("attachment;", disposition)
        self.assertIn("filename*=UTF-8''", disposition)
        self.assertIn("2024%E5%B9%B4%E6%8A%A5.pdf", disposition)
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")

        response = self._post(
            "/finance/stock/600519/attachments/9/delete", {}
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response.headers["location"],
            "/finance/stock/600519?notice=attachment_deleted",
        )
        name, owner, attachment_id, security_code = FakeFinanceClass.calls[-1]
        self.assertEqual(name, "delete_attachment")
        self.assertTrue(owner.startswith("member:"))
        self.assertEqual(attachment_id, 9)
        self.assertEqual(security_code, "600519")

    def test_stock_attachment_requires_file_and_explains_upload_errors(self):
        response = self._post_file("/finance/stock/600519/attachments", {"title": "年度报告"}, {})
        self.assertEqual(response.status_code, 200)
        self.assertIn("请选择要上传的附件", response.text)

        response = self._get("/finance/stock/600519", klass=AttachmentsErrorFinanceClass)
        self.assertEqual(response.status_code, 200)
        self.assertIn("研究资料", response.text)
        self.assertIn("附件暂时不可用", response.text)
        self.assertIn("核心分析", response.text)
        self.assertIn('action="/finance/stock/600519/analysis"', response.text)

    def test_diagnostics_page_keeps_admin_only_data_ledger(self):
        response = self._get("/finance/diagnostics")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.text
        for needle in (
            "数据底账", "贵州茅台2024年年度报告", "数据构建与校验", "校验结果",
            "利润表与新浪核对", "官方原文复核", "全部已解释",
            "F10 100 / 新浪 90", "2 份公告 · 160 页",
            "https://example.test/600519-2024.pdf",
        ):
            self.assertIn(needle, body)
        self.assertNotIn("javascript:alert", body)
        self.assertNotIn('action="/finance', body)

    def test_non_admin_guard_applies_to_all_finance_subpages(self):
        mom = members.create_member(self.conn, "妈妈", role="parent", pin="654321")
        self.client.post("/logout")
        login = self.client.post("/login", data={"member_id": str(mom.id), "pin": "654321"})
        self.assertEqual(login.status_code, 303)
        for path in (
            "/finance", "/finance/watchlist", "/finance/tracking",
            "/finance/stock/600519", "/finance/stock/600519/attachments/9/download",
            "/finance/diagnostics",
        ):
            response = self._get(path)
            self.assertEqual(response.status_code, 403, path)
            self.assertIn("管理员页面", response.text)
        chat = self.client.get("/chat")
        self.assertEqual(chat.status_code, 200)
        self.assertNotIn('href="/finance"', chat.text)

    def test_chat_econ_updates_pumps_web_results_and_history_polling_cursor(self):
        member_row = self.conn.execute(
            "SELECT id FROM app_members WHERE active = 1 ORDER BY id LIMIT 1"
        ).fetchone()
        member_id = int(member_row[0])
        session_id = identity.session_id_for_member(member_id)
        row_id = EconResultStore(self.conn).enqueue(
            job_id="job-chat-1",
            member_id=member_id,
            session_id=session_id,
            surface=SURFACE_WEB,
            question="贵州茅台2024营收",
        )
        self.assertIsNotNone(row_id)

        class FakePollClient:
            @classmethod
            def from_settings(cls, settings):
                return cls()

            async def get_job(self, job_id):
                return {"id": job_id, "status": "succeeded", "answer": "经济服务异步答复。"}

        with patch.dict(os.environ, {
            "LA_ECON_SERVICE_URL": "http://econ.test",
            "LA_ECON_SERVICE_TOKEN": "token",
        }, clear=False), patch("la.web.routes_chat.FinanceServiceClient", FakePollClient):
            config.get_settings(reload=True)
            response = self.client.get("/chat/econ-updates?after=0")
        config.get_settings(reload=True)
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual(len(payload["updates"]), 1)
        self.assertIn("经济服务异步答复", payload["updates"][0]["html"])
        self.assertGreater(payload["last_seq"], 0)
        page = self.client.get("/chat")
        self.assertIn("经济服务异步答复", page.text)
        self.assertIn("data-last-seq=", page.text)

    def test_service_unavailable_states(self):
        response = self._get("/finance", klass=ErrorFinanceClass)
        self.assertEqual(response.status_code, 200)
        self.assertIn("经济服务暂时不可用", response.text)
        self.assertIn("LA_ECON_SERVICE_URL", response.text)
        response = self._get("/finance/diagnostics", klass=ErrorFinanceClass)
        self.assertEqual(response.status_code, 200)
        self.assertIn("数据还没准备好", response.text)
        self.assertIn("经济服务不可用", response.text)
        response = self._get("/finance/tracking", klass=ErrorFinanceClass)
        self.assertEqual(response.status_code, 200)
        self.assertIn("经济服务暂时不可用", response.text)

    def test_generated_at_refreshes_without_cache(self):
        first = SimpleNamespace(
            timezone="UTC", now=lambda: datetime(2026, 1, 1, 8, 0, tzinfo=ZoneInfo("UTC"))
        )
        second = SimpleNamespace(
            timezone="UTC", now=lambda: datetime(2026, 1, 1, 8, 0, 5, tzinfo=ZoneInfo("UTC"))
        )
        view1 = build_finance_view(dashboard_fixture(), settings=first)
        view2 = build_finance_view(dashboard_fixture(), settings=second)
        self.assertNotEqual(view1["generated_at"], view2["generated_at"])
        self.assertEqual(view1["metrics"], view2["metrics"])

    def test_missing_official_recheck_is_optional(self):
        data = dashboard_fixture()
        data["official_recheck"] = None
        view = build_finance_view(
            data,
            settings=SimpleNamespace(timezone="UTC", now=lambda: datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC"))),
        )
        self.assertIsNone(view["official_recheck"])
        self.assertEqual(view["reports"]["count"], 2)


if __name__ == "__main__":
    unittest.main()
