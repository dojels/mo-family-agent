"""健康查询：指标字典、按天聚合、趋势与目标进度。

从 HealthService 抽出。这里只读、不写库；写入、同步与导入仍归 HealthService。
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from typing import Any, Callable

from .errors import HealthError
from ..schemas.health import TrendQuery, TrendResult
from .metrics import DEFAULT_ALPHA, EWMA_LAG_DAYS, ewma_trend, weekly_rate


class HealthQueries:
    def __init__(
        self, conn: Any, *,
        now: Callable[[], Any],
        owner_clause: Callable[..., tuple[str, list[object]]],
        aggregate_rule: Callable[[str], str],
        workout_amount_text: Callable[..., str],
    ) -> None:
        self._conn = conn
        self._now = now
        self._owner_clause = owner_clause
        self._aggregate_rule = aggregate_rule
        self._workout_amount_text = workout_amount_text

    def metric_type(self, code: str) -> sqlite3.Row:
        row = self._conn.execute(
            "SELECT * FROM app_metric_types WHERE code = ?", (code,)
        ).fetchone()
        if row is None:
            known = [item[0] for item in self._conn.execute(
                "SELECT code FROM app_metric_types ORDER BY id")]
            raise HealthError("未知指标: " + code + ";可用指标:" + "/".join(known))
        return row
    def list_metric_types(self) -> list[dict[str, Any]]:
        return [
            {"code": row["code"], "name": row["name"], "unit": row["unit"],
             "decimals": int(row["decimals"])}
            for row in self._conn.execute("SELECT * FROM app_metric_types ORDER BY id")
        ]
    def latest(self, metric_code: str) -> dict[str, Any] | None:
        clause, params = self._owner_clause()
        row = self._conn.execute(
            "SELECT * FROM app_measurements WHERE metric_code = ? AND " + clause
            + " ORDER BY measured_at DESC LIMIT 1",
            (metric_code, *params),
        ).fetchone()
        if row is None:
            return None
        return {"metric_code": row["metric_code"], "value": float(row["value"]),
                "unit": row["unit"], "measured_at": row["measured_at"],
                "local_date": row["local_date"]}
    def daily_values(self, metric_code: str, *, days: int = 90) -> list[tuple[str, float]]:
        """按天聚合。**规则来自字典**:步数是加总,体重是平均,最大摄氧量取最后一条。

        ⚠️ 2026-11-11:以前写死 AVG。iPhone 的步数一天有几十条记录,
        取平均会把「今天 8000 步」显示成「平均每段 60 步」—— 静默错一个量级。
        """
        since = (self._now() - timedelta(days=days)).date().isoformat()
        clause, params = self._owner_clause()
        rule = self._aggregate_rule(metric_code)
        if rule == "last":
            rows = self._conn.execute(
                "SELECT local_date, value AS v FROM app_measurements m"
                " WHERE metric_code = ? AND local_date >= ? AND " + clause
                + " AND measured_at = (SELECT MAX(measured_at) FROM app_measurements x"
                "   WHERE x.metric_code = m.metric_code AND x.local_date = m.local_date"
                "   AND x.owner_id IS m.owner_id)"
                " GROUP BY local_date ORDER BY local_date",
                (metric_code, since, *params),
            ).fetchall()
        else:
            expression = {
                "sum": "SUM(value)", "avg": "AVG(value)",
                "min": "MIN(value)", "max": "MAX(value)",
            }.get(rule, "AVG(value)")
            rows = self._conn.execute(
                "SELECT local_date, " + expression + " AS v FROM app_measurements"
                " WHERE metric_code = ? AND local_date >= ? AND " + clause
                + " GROUP BY local_date ORDER BY local_date",
                (metric_code, since, *params),
            ).fetchall()
        return [(row["local_date"], float(row["v"])) for row in rows]
    def recent_workouts(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """最近的运动记录。**带 owner 过滤** —— 页面以前直接查表,家庭版会串数据。"""
        clause, params = self._owner_clause()
        rows = self._conn.execute(
            "SELECT ts, local_date, kind, duration_min, distance_km, reps, kcal, source"
            " FROM app_workouts WHERE " + clause + " ORDER BY ts DESC LIMIT ?",
            (*params, max(1, int(limit))),
        ).fetchall()
        #: 每条都带一句「量」的文案与拆开的数字 —— 页面与模型都用它,
        #: 免得两边各写一份格式化(小数位、单位最容易打架)。
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["amount_text"] = self._workout_amount_text(
                item["duration_min"], item["distance_km"], item["reps"]
            )
            item["distance_text"] = (
                "" if item["distance_km"] is None
                else "{:.2f}".format(float(item["distance_km"])).rstrip("0").rstrip(".")
            )
            result.append(item)
        return result
    def trend(self, query: TrendQuery | dict[str, Any] | None = None) -> TrendResult:
        if query is None:
            query = TrendQuery()
        if not isinstance(query, TrendQuery):
            query = TrendQuery.model_validate(query)
        metric = self.metric_type(query.metric_code)
        samples = self.daily_values(query.metric_code, days=query.days)
        points = ewma_trend(samples, alpha=DEFAULT_ALPHA)
        rate = weekly_rate(points)
        summary = ""
        if points:
            latest = points[-1]
            summary = (
                "最近一次 " + str(round(latest.value, int(metric["decimals"])))
                + metric["unit"] + ",趋势值 "
                + str(round(latest.trend, int(metric["decimals"]))) + metric["unit"]
            )
            if rate is not None:
                direction = "上升" if rate > 0 else "下降"
                summary += ";" + str(query.days) + " 天里趋势" + direction + "约 "
                summary += str(round(abs(rate), 2)) + metric["unit"] + "/周"
        else:
            summary = "这段时间没有 " + metric["name"] + " 的记录。"
        return TrendResult(
            metric_code=query.metric_code,
            unit=metric["unit"],
            days=query.days,
            points=[point.as_dict() for point in points],
            weekly_rate=round(rate, 3) if rate is not None else None,
            trend_lag_days=EWMA_LAG_DAYS,
            summary=summary + "(趋势线有约 " + str(EWMA_LAG_DAYS) + " 天滞后,属正常)",
        )
    def goal_progress(self, goal_id: int) -> dict[str, Any]:
        row = self._conn.execute(
            "SELECT * FROM app_health_goals WHERE id = ?", (goal_id,)
        ).fetchone()
        if row is None:
            raise HealthError("目标不存在: " + str(goal_id))
        latest = self.latest(row["metric"])
        current = float(latest["value"]) if latest else None
        start = row["start_value"]
        target = float(row["target_value"])
        progress = None
        if current is not None and start is not None and abs(target - float(start)) > 1e-9:
            progress = (current - float(start)) / (target - float(start))
        return {
            "id": int(row["id"]),
            "metric": row["metric"],
            "target_value": target,
            "start_value": start,
            "current_value": current,
            "progress": round(progress, 3) if progress is not None else None,
            "status": row["status"],
            "note": "进度由领域数据算出,不来自记忆",
            "source": "health",
        }
