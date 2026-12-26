import unittest
from zoneinfo import ZoneInfo

from la.web.finance_trends import normalize_span, prepare_tracking_view

TZ = ZoneInfo("Asia/Shanghai")


def point(observed_on: str, value: str, *, public: bool = True) -> dict:
    return {
        "observed_on": observed_on,
        "value": value,
        "source": "eastmoney" if public else "manual",
        "source_label": "东方财富数据中心" if public else "手工录入",
        "source_url": "",
        "fetched_at": "2026-12-20T11:35:00+00:00",
        "public": public,
    }


def indicator(history: list[dict], *, frequency: str = "daily", unit: str = "%",
              key: str = "cn_cpi_yoy", latest: dict | None = None) -> dict:
    return {
        "key": key, "name": "测试指标", "unit": unit, "frequency": frequency,
        "builtin": True, "description": "说明", "latest": latest or (history[-1] if history else None),
        "history": history,
    }


def tracking(*indicators: dict, refresh: dict | None = None) -> dict:
    return {
        "indicators": list(indicators),
        "counts": {},
        "refresh": refresh or {},
    }


class FinanceTrendsTests(unittest.TestCase):
    def test_normalize_span(self):
        self.assertEqual(normalize_span("1m"), "1m")
        self.assertEqual(normalize_span("1y"), "1y")
        self.assertEqual(normalize_span("5y"), "5y")
        self.assertEqual(normalize_span("bad"), "auto")
        self.assertEqual(normalize_span(None), "auto")

    def test_default_window_depends_on_frequency(self):
        daily = indicator([
            point("2025-12-17", "0.1"), point("2025-12-18", "0.2"),
            point("2026-06-30", "0.3"), point("2026-12-18", "0.4"),
        ])
        monthly = indicator([
            point("2021-11-30", "0.1"), point("2026-11-30", "0.4"),
        ], frequency="monthly")
        view = prepare_tracking_view(tracking(daily, monthly), span="auto", tz=TZ)
        builtin = view["builtin_indicators"]
        self.assertEqual(builtin[0]["trend"]["count"], 3)
        self.assertEqual(builtin[0]["trend"]["span_label"], "近1年")
        self.assertEqual(builtin[1]["trend"]["count"], 2)
        self.assertEqual(builtin[1]["trend"]["span_label"], "近5年")
        explicit = prepare_tracking_view(tracking(daily), span="all", tz=TZ)
        self.assertEqual(explicit["builtin_indicators"][0]["trend"]["count"], 4)
        self.assertEqual(explicit["builtin_indicators"][0]["trend"]["span_label"], "全部")

    def test_chart_statistics_and_percentage_points(self):
        view = prepare_tracking_view(
            tracking(indicator([
                point("2026-12-16", "1.0"), point("2026-12-17", "1.2"),
                point("2026-12-18", "1.1"),
            ], unit="元/克", key="gold_cny_g")),
            span="auto", tz=TZ,
        )
        trend = view["builtin_indicators"][0]["trend"]
        self.assertTrue(trend["has_trend"])
        self.assertIsNotNone(trend["chart"])
        self.assertEqual(trend["change"]["abs"], "-0.1")
        self.assertEqual(trend["change"]["direction"], "down")
        self.assertEqual(trend["change"]["abs_label"], "元/克")
        self.assertEqual(trend["change"]["pct"], "-8.33%")
        self.assertEqual(trend["range"]["high"], "1.2")
        self.assertEqual(trend["range"]["low"], "1.0")

        cpi = prepare_tracking_view(
            tracking(indicator([point("2026-11-30", "0.5"), point("2026-12-18", "0.6")])),
            span="auto", tz=TZ,
        )
        change = cpi["builtin_indicators"][0]["trend"]["change"]
        self.assertEqual(change["abs"], "+0.1")
        self.assertEqual(change["abs_label"], "个百分点")
        self.assertIsNone(change["pct"])

    def test_single_point_is_explicitly_not_a_trend(self):
        single = prepare_tracking_view(
            tracking(indicator([point("2026-12-18", "792.82")])), span="auto", tz=TZ
        )
        trend = single["builtin_indicators"][0]["trend"]
        self.assertEqual(trend["count"], 1)
        self.assertFalse(trend["has_trend"])
        self.assertIsNone(trend["chart"])
        self.assertEqual(trend["tooltip"]["points"], [])
        empty = prepare_tracking_view(
            tracking(indicator([], unit="%", key="cn_cpi_yoy")), span="auto", tz=TZ
        )
        self.assertFalse(empty["builtin_indicators"][0]["trend"]["has_data"])

    def test_one_month_span_and_tooltip_payload(self):
        view = prepare_tracking_view(
            tracking(indicator([
                point("2026-10-31", "1.0"), point("2026-11-15", "1.1"),
                point("2026-12-01", "1.2"), point("2026-12-18", "1.3"),
            ], unit="元/克", key="gold_cny_g")),
            span="1m", tz=TZ,
        )
        trend = view["builtin_indicators"][0]["trend"]
        self.assertEqual(trend["span_label"], "近1个月")
        self.assertEqual(trend["count"], 2)
        self.assertEqual(trend["start_on"], "2026-12-01")
        self.assertEqual(trend["end_on"], "2026-12-18")
        self.assertTrue(trend["has_trend"])
        self.assertEqual(trend["tooltip"]["unit"], "元/克")
        self.assertEqual(len(trend["tooltip"]["points"]), 2)
        self.assertEqual(trend["tooltip"]["points"][0]["observed_on"], "2026-12-01")
        self.assertEqual(trend["tooltip"]["points"][0]["value"], "1.2")
        self.assertEqual(trend["tooltip"]["points"][0]["source_label"], "东方财富数据中心")
        self.assertIn("x", trend["tooltip"]["points"][0])
        self.assertIn("y", trend["tooltip"]["points"][0])
        self.assertTrue(next(item for item in view["span_options"] if item["value"] == "1m")["active"])

    def test_one_month_span_works_for_monthly_data(self):
        view = prepare_tracking_view(
            tracking(indicator([
                point("2026-10-31", "0.5"), point("2026-11-30", "0.6"),
            ], frequency="monthly")),
            span="1m", tz=TZ,
        )
        trend = view["builtin_indicators"][0]["trend"]
        self.assertEqual(trend["span_label"], "近1个月")
        self.assertEqual(trend["count"], 2)
        self.assertEqual(trend["start_on"], "2026-10-31")

    def test_previous_change_remains_available_when_old_points_are_out_of_window(self):
        view = prepare_tracking_view(
            tracking(indicator([
                point("2025-01-01", "1.0"), point("2026-12-18", "1.1"),
            ])),
            span="1y", tz=TZ,
        )
        trend = view["builtin_indicators"][0]["trend"]
        self.assertEqual(trend["count"], 1)
        self.assertEqual(trend["change"]["abs"], "+0.1")

    def test_refresh_status_is_translated_without_faking_success(self):
        refresh = {
            "last_attempt_at": "2026-12-20T11:35:00+00:00",
            "last_success_at": "2026-12-20T10:35:00+00:00",
            "successful": 4, "failed": 1, "running": 0,
            "adapters": [
                {"adapter": "eastmoney_cpi", "status": "succeeded", "finished_at": "2026-12-20T11:35:00+00:00",
                 "last_success_at": "2026-12-20T11:35:00+00:00", "items_written": 120},
                {"adapter": "sge_gold", "status": "failed", "finished_at": "2026-12-20T11:35:00+00:00",
                 "last_success_at": "2026-12-20T10:35:00+00:00", "items_written": 0, "message": "网络失败"},
            ],
        }
        view = prepare_tracking_view(tracking(indicator([point("2026-12-18", "1.0")]), refresh=refresh), tz=TZ)
        refreshed = view["refresh_view"]
        self.assertEqual(refreshed["tone"], "warn")
        self.assertEqual(refreshed["failed"], 1)
        self.assertIn("1", refreshed["summary"])
        self.assertIn("保留上次成功值", refreshed["summary"])
        self.assertEqual(refreshed["adapters"][0]["label"], "CPI（东方财富）")
        self.assertEqual(refreshed["adapters"][0]["finished_display"], "2026-12-20 19:35")
        empty = prepare_tracking_view(tracking(indicator([])), tz=TZ)["refresh_view"]
        self.assertFalse(empty["available"])
        self.assertIn("还没有公共源刷新记录", empty["summary"])

    def test_public_time_is_local_and_mutation_does_not_leak(self):
        source = indicator([point("2026-12-18", "792.82", public=True)])
        view = prepare_tracking_view(tracking(source), tz=TZ)
        trend = view["builtin_indicators"][0]["trend"]
        self.assertEqual(trend["fetched_display"], "2026-12-20 19:35")
        self.assertEqual(trend["fetched_label"], "抓取")
        self.assertNotIn("trend", source)


if __name__ == "__main__":
    unittest.main()
