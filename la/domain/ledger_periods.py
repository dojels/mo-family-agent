"""记账周期解析（独立模块，避免服务与查询互相 import）。"""

from __future__ import annotations

from datetime import datetime, timedelta

from .ledger_errors import LedgerError


def _parse_ts(ts: str) -> datetime:
    try:
        return datetime.fromisoformat(ts)
    except ValueError as exc:
        raise LedgerError("时间格式必须是 ISO8601: " + str(ts)) from exc


def period_bounds(period: str, now: datetime) -> tuple[str, str]:
    """把 2026-10 / 2026-Q4 / 2026 / 2026-10-01 / a..b / 今天 / 本月 / 上月 解析成 [start, end)。"""
    text = (period or "").strip()
    if not text:
        raise LedgerError("必须给出统计周期")

    if ".." in text:
        left, _, right = text.partition("..")
        raw_end = right.strip()
        start = _parse_ts(left.strip())
        end = _parse_ts(raw_end)
        # ⚠️ schema 的示例就是 `2026-10-01..2026-10-31`(见 ExpenseQuery.period):
        #    用户写的是“到 10 月 31 日”,不是“到 10 月 31 日 0 点”。所以**只有日期**的
        #    右端按“含当天”处理(加一天),带时刻的右端仍按半开区间原样使用。
        #    以前一律原样返回,10 月 31 日整整一天都不统计,而且没有任何提示。
        try:
            if len(raw_end) <= 10 and "T" not in raw_end and " " not in raw_end:
                end = end + timedelta(days=1)
        except OverflowError as exc:
            raise LedgerError("时间区间超出支持范围: " + text) from exc
        # 边界统一成与 now 同一个时区,避免 naive 字符串和库里 `+08:00` 的 ts 做字符串比较。
        if now.tzinfo is not None:
            if start.tzinfo is None:
                start = start.replace(tzinfo=now.tzinfo)
            if end.tzinfo is None:
                end = end.replace(tzinfo=now.tzinfo)
        if end <= start:
            raise LedgerError("时间区间的结束必须晚于开始: " + text)
        return start.isoformat(), end.isoformat()

    # ⚠️ 2026-11-17 修:模型问「今天」时最自然的写法就是单个日期(2026-11-16),
    #    而这里以前只认月/季/年/区间/今天 —— 于是它抛 LedgerError,被注册表包成
    #    HANDLER_ERROR,自省报表就把它记成"工具真故障"(每天 22:00 的日报各一次)。
    #    用户说「单日」不是歧义,就直接按 [当天 00:00, 次日 00:00) 收下。
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        try:
            day = datetime.fromisoformat(text)
        except ValueError as exc:
            raise LedgerError("日期不合法(要 YYYY-MM-DD 且真实存在): " + text) from exc
        if now.tzinfo is not None and day.tzinfo is None:
            day = day.replace(tzinfo=now.tzinfo)
        try:
            return day.isoformat(), (day + timedelta(days=1)).isoformat()
        except OverflowError as exc:
            raise LedgerError("时间区间超出支持范围: " + text) from exc

    if len(text) == 7 and text[4] == "-" and text[5:].isdigit():
        year, month = int(text[:4]), int(text[5:])
        if not 1 <= month <= 12:
            raise LedgerError("月份必须在 1..12")
        try:
            start = datetime(year, month, 1, tzinfo=now.tzinfo)
            end = datetime(year + (month // 12), (month % 12) + 1, 1, tzinfo=now.tzinfo)
        except (ValueError, OverflowError) as exc:
            raise LedgerError("年份超出支持范围(1..9999): " + text) from exc
        return start.isoformat(), end.isoformat()

    if len(text) == 7 and text[4] == "-" and text[5] in "Qq" and text[6].isdigit():
        year, quarter = int(text[:4]), int(text[6])
        if not 1 <= quarter <= 4:
            raise LedgerError("季度只能是 Q1..Q4")
        start_month = (quarter - 1) * 3 + 1
        try:
            start = datetime(year, start_month, 1, tzinfo=now.tzinfo)
            end_month = start_month + 3
            if end_month > 12:
                end = datetime(year + 1, end_month - 12, 1, tzinfo=now.tzinfo)
            else:
                end = datetime(year, end_month, 1, tzinfo=now.tzinfo)
        except (ValueError, OverflowError) as exc:
            raise LedgerError("年份超出支持范围(1..9999): " + text) from exc
        return start.isoformat(), end.isoformat()

    if len(text) == 4 and text.isdigit():
        year = int(text)
        try:
            return (
                datetime(year, 1, 1, tzinfo=now.tzinfo).isoformat(),
                datetime(year + 1, 1, 1, tzinfo=now.tzinfo).isoformat(),
            )
        except (ValueError, OverflowError) as exc:
            raise LedgerError("年份超出支持范围(1..9999): " + text) from exc

    if text in ("本月", "这个月"):
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        end = (start + timedelta(days=32)).replace(day=1)
        return start.isoformat(), end.isoformat()

    if text in ("上月", "上个月"):
        this_month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = (this_month - timedelta(days=1)).replace(day=1)
        return start.isoformat(), this_month.isoformat()

    if text == "今天":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.isoformat(), (start + timedelta(days=1)).isoformat()

    raise LedgerError(
        "无法识别的周期格式: " + text
        + "(试 2026-10 / 2026-Q4 / 2026 / 2026-10-01 / "
        "2026-10-01..2026-10-31 / 今天 / 本月)"
    )
