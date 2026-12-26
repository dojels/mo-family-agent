"""追踪指标趋势的展示层。

只把经济服务已经返回的历史序列翻译成图表坐标、区间统计和刷新状态；
不读数据库、不抓取公共源、不调模型。历史是服务端按日期合并后的结果：
同一天公共源优先，日期较新的手工值可以出现在公共序列之后。
"""

from __future__ import annotations

import calendar
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from ..base.clock import parse_iso

SPAN_OPTIONS = (
    {"value": "auto", "label": "默认"},
    {"value": "1m", "label": "近1个月"},
    {"value": "1y", "label": "近1年"},
    {"value": "3y", "label": "近3年"},
    {"value": "5y", "label": "近5年"},
    {"value": "all", "label": "全部"},
)
VALID_SPANS = frozenset(item["value"] for item in SPAN_OPTIONS)
# 默认按指标自身频率取区间；日度和月度不拿同一个窗口硬套。
DEFAULT_RANGE_YEARS = {
    "daily": 1,
    "weekly": 3,
    "monthly": 5,
    "quarterly": 10,
    "annual": 30,
    "irregular": 1,
}
ADAPTER_LABELS = {
    "eastmoney_cpi": "CPI（东方财富）",
    "eastmoney_pmi": "PMI（东方财富）",
    "eastmoney_retail": "社零（东方财富）",
    "chinabond_yield": "国债收益率（中债）",
    "sge_gold": "黄金（上金所）",
}
STATUS_LABELS = {"succeeded": "成功", "failed": "失败", "running": "运行中"}
RATE_UNITS = {"%", "点"}


def normalize_span(value: Any) -> str:
    text = str(value or "").strip()
    return text if text in VALID_SPANS else "auto"


def _local_display(value: Any, tz: ZoneInfo) -> str:
    moment = parse_iso(str(value or ""))
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    return moment.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _plain(value: Decimal) -> str:
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _signed(value: Decimal) -> str:
    if value > 0:
        return "+" + _plain(value)
    if value < 0:
        return "-" + _plain(-value)
    return "0"


def _percent(change: Decimal, previous: Decimal) -> str | None:
    if previous <= 0:
        return None
    pct = (change / previous * Decimal("100")).quantize(Decimal("0.01"))
    return _signed(pct) + "%"


def _direction(change: Decimal) -> str:
    if change > 0:
        return "up"
    if change < 0:
        return "down"
    return "flat"


def _change_payload(
    latest: Decimal, previous: Decimal, unit: str, previous_day: str
) -> dict[str, Any]:
    change = latest - previous
    return {
        "abs": _signed(change),
        "abs_label": "个百分点" if unit == "%" else unit,
        "pct": None if unit in RATE_UNITS else _percent(change, previous),
        "direction": _direction(change),
        "previous_on": previous_day,
    }


def _range_payload(points: list[dict[str, Any]], values: list[Decimal]) -> dict[str, Any]:
    high_index = max(range(len(values)), key=lambda index: values[index])
    low_index = min(range(len(values)), key=lambda index: values[index])
    return {
        "high": str(points[high_index]["value"]),
        "high_on": str(points[high_index]["observed_on"]),
        "low": str(points[low_index]["value"]),
        "low_on": str(points[low_index]["observed_on"]),
    }


def _chart(points: list[dict[str, Any]], values: list[Decimal]) -> dict[str, Any] | None:
    if len(points) < 2:
        return None
    width, height = 100.0, 32.0
    low, high = min(values), max(values)
    step = width / (len(values) - 1)
    if high == low:
        y_values = [height / 2] * len(values)
    else:
        span = high - low
        y_values = [height - 2 - float((value - low) / span) * (height - 4) for value in values]
    coords = [
        (round(index * step, 2), round(y_value, 2))
        for index, y_value in enumerate(y_values)
    ]
    line = " ".join(str(x) + "," + str(y) for x, y in coords)
    return {
        "line": line,
        "area": line + " 100.0,32.0 0.0,32.0",
        "dot": coords[-1],
        "coords": coords,
        "width": 100,
        "height": 32,
    }


def _years_before(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def _months_before(day: date, months: int) -> date:
    month_index = day.year * 12 + (day.month - 1) - months
    year, month0 = divmod(month_index, 12)
    month = month0 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def _prepare_indicator(
    item: dict[str, Any], *, span: str, tz: ZoneInfo
) -> dict[str, Any]:
    raw_history = item.get("history")
    if not isinstance(raw_history, list):
        raw_history = []
    normalized: list[tuple[date, Decimal, dict[str, Any]]] = []
    for point in raw_history:
        if not isinstance(point, dict):
            continue
        try:
            observed = date.fromisoformat(str(point.get("observed_on") or ""))
            value = Decimal(str(point.get("value") or ""))
        except (ValueError, InvalidOperation):
            continue
        if not value.is_finite():
            continue
        normalized.append((observed, value, point))
    if not normalized and isinstance(item.get("latest"), dict):
        point = item["latest"]
        try:
            observed = date.fromisoformat(str(point.get("observed_on") or ""))
            value = Decimal(str(point.get("value") or ""))
        except (ValueError, InvalidOperation):
            pass
        else:
            if value.is_finite():
                normalized.append((observed, value, point))
    normalized.sort(key=lambda entry: entry[0])
    latest_record = item.get("latest") if isinstance(item.get("latest"), dict) else None

    frequency = str(item.get("frequency") or "")
    requested_years = None
    requested_months = None
    if span == "auto":
        requested_years = DEFAULT_RANGE_YEARS.get(frequency, 1)
    elif span == "all":
        pass
    elif span.endswith("m"):
        requested_months = int(span[:-1])
    else:
        requested_years = int(span[:-1])
    if requested_years or requested_months:
        anchor = normalized[-1][0] if normalized else None
        cutoff = None
        if anchor and requested_years:
            cutoff = _years_before(anchor, requested_years)
        elif anchor and requested_months:
            cutoff = _months_before(anchor, requested_months)
        window = [entry for entry in normalized if cutoff and entry[0] >= cutoff]
        span_label = (
            "近" + str(requested_years) + "年" if requested_years
            else "近" + str(requested_months) + "个月"
        )
    else:
        window = list(normalized)
        span_label = "全部"

    window_points = [entry[2] for entry in window]
    window_values = [entry[1] for entry in window]
    chart = _chart(window_points, window_values)
    tooltip_points: list[dict[str, Any]] = []
    if chart and chart.get("coords"):
        for coord, point in zip(chart["coords"], window_points):
            tooltip_points.append({
                "x": coord[0],
                "y": coord[1],
                "observed_on": str(point.get("observed_on") or ""),
                "value": str(point.get("value") or ""),
                "source_label": str(point.get("source_label") or ""),
            })
    change = None
    if len(normalized) >= 2:
        latest = normalized[-1]
        previous = normalized[-2]
        change = _change_payload(
            latest[1], previous[1], str(item.get("unit") or ""), previous[0].isoformat()
        )
    window_change = None
    if len(window) >= 2:
        window_change = _change_payload(
            window[-1][1], window[0][1], str(item.get("unit") or ""),
            window[0][0].isoformat(),
        )
    range_stats = _range_payload(window_points, window_values) if window else None
    fetched_display = ""
    fetched_label = ""
    if latest_record:
        fetched_display = _local_display(latest_record.get("fetched_at"), tz)
        fetched_label = "抓取" if latest_record.get("public") else "录入"
    trend = {
        "span": span,
        "span_label": span_label,
        "points": window_points,
        "count": len(window),
        "has_data": bool(window),
        "has_trend": bool(chart),
        "start_on": window[0][0].isoformat() if window else "",
        "end_on": window[-1][0].isoformat() if window else "",
        "chart": chart,
        "change": change,
        "window_change": window_change,
        "range": range_stats,
        "fetched_display": fetched_display,
        "fetched_label": fetched_label,
        "tooltip": {"unit": str(item.get("unit") or ""), "points": tooltip_points},
    }
    return {**item, "trend": trend}


def _prepare_refresh(tracking: dict[str, Any] | None, tz: ZoneInfo) -> dict[str, Any]:
    refresh = (tracking or {}).get("refresh") if isinstance(tracking, dict) else None
    if not isinstance(refresh, dict):
        refresh = {}
    adapters = []
    for item in refresh.get("adapters") or []:
        if not isinstance(item, dict):
            continue
        adapter = str(item.get("adapter") or "")
        adapters.append({
            **item,
            "label": ADAPTER_LABELS.get(adapter, str(item.get("source_label") or adapter)),
            "status_label": STATUS_LABELS.get(str(item.get("status") or ""), str(item.get("status") or "")),
            "finished_display": _local_display(item.get("finished_at"), tz),
            "last_success_display": _local_display(item.get("last_success_at"), tz),
        })
    successful = int(refresh.get("successful") or 0)
    failed = int(refresh.get("failed") or 0)
    running = int(refresh.get("running") or 0)
    total = len(adapters)
    last_attempt = _local_display(refresh.get("last_attempt_at"), tz)
    last_success = _local_display(refresh.get("last_success_at"), tz)
    if not adapters:
        summary = "还没有公共源刷新记录；定时任务尚未运行或尚未写入日志。"
        tone = "muted"
    elif running:
        summary = "公共源正在刷新；页面读取上一次已完整写入的值，完成后下次读取会看到新值。"
        tone = "warn"
    elif failed:
        summary = (
            "最近尝试 " + (last_attempt or "时间未知") + "：" + str(successful) + "/"
            + str(total) + " 个源成功、" + str(failed) + " 个失败；失败源保留上次成功值，不会拿旧值冒充新值。"
        )
        tone = "warn"
    else:
        summary = (
            "最近刷新 " + (last_attempt or "时间未知") + "：" + str(successful) + "/"
            + str(total) + " 个源成功。"
        )
        tone = "ok"
    return {
        "available": bool(adapters),
        "summary": summary,
        "tone": tone,
        "successful": successful,
        "failed": failed,
        "running": running,
        "total": total,
        "last_attempt_display": last_attempt,
        "last_success_display": last_success,
        "adapters": adapters,
        "note": "公共源是官方日/月频率；这里刷新的是最新已发布值，不是盘中实时行情。失败只记录失败，旧值会标明原日期。",
    }


def prepare_tracking_view(
    tracking: dict[str, Any] | None, *, span: Any = "auto", tz: ZoneInfo
) -> dict[str, Any]:
    """返回可直接渲染的追踪页视图；不修改服务返回的原始对象。"""
    selected = normalize_span(span)
    if not isinstance(tracking, dict):
        return {
            "indicators": [],
            "builtin_indicators": [],
            "custom_indicators": [],
            "counts": {
                "indicators": 0, "builtin_indicators": 0, "custom_indicators": 0,
                "bindings": 0, "observed_indicators": 0,
            },
            "span": selected,
            "span_options": [
                {**option, "active": option["value"] == selected} for option in SPAN_OPTIONS
            ],
            "refresh_view": _prepare_refresh(None, tz),
        }
    indicators = [
        _prepare_indicator(item, span=selected, tz=tz)
        for item in tracking.get("indicators") or []
        if isinstance(item, dict)
    ]
    return {
        **tracking,
        "indicators": indicators,
        "builtin_indicators": [item for item in indicators if item.get("builtin")],
        "custom_indicators": [item for item in indicators if not item.get("builtin")],
        "span": selected,
        "span_options": [
            {**option, "active": option["value"] == selected} for option in SPAN_OPTIONS
        ],
        "refresh_view": _prepare_refresh(tracking, tz),
    }
