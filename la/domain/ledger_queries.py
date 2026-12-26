"""记账查询：聚合、明细与页面读路径。

从 LedgerService 抽出。这里只读，不写库；写入/事务/回执仍归 LedgerService。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from pydantic import ValidationError

from .ledger_errors import LedgerError
from .ledger_periods import period_bounds
from .schemas.ledger import ExpenseQuery, ExpenseQueryResult, ExpenseRead, GroupRow


class LedgerQueries:
    def __init__(
        self, conn: Any, *,
        now: Callable[[], datetime],
        owner_clause: Callable[..., tuple[str, list[object]]],
        txn_legs: Callable[[int], tuple[str, int, str | None, str]],
    ) -> None:
        self._conn = conn
        self._now = now
        self._owner_clause = owner_clause
        self._txn_legs = txn_legs

    def read(self, txn_id: int) -> ExpenseRead:
        clause, params = self._owner_clause()
        txn = self._conn.execute(
            "SELECT * FROM app_txns_live WHERE id = ? AND " + clause,
            (txn_id, *params),
        ).fetchone()
        if txn is None:
            raise LedgerError("交易不存在: " + str(txn_id))
        rows = self._conn.execute(
            "SELECT p.amount_cents, a.name AS account, a.kind AS account_kind,"
            " c.name AS category"
            " FROM app_postings p JOIN app_accounts a ON a.id = p.account_id"
            " LEFT JOIN app_categories c ON c.id = p.category_id"
            " WHERE p.txn_id = ? ORDER BY p.id",
            (txn_id,),
        ).fetchall()
        direction, amount_cents, category, asset = self._txn_legs(int(txn["id"]))
        return ExpenseRead(
            id=int(txn["id"]),
            ts=txn["ts"],
            payee=txn["payee"],
            narration=txn["narration"],
            status=txn["status"],
            source=txn["source"],
            direction=direction,
            amount_cents=amount_cents,
            category=category,
            account=asset,
            postings=[(row["account"], int(row["amount_cents"])) for row in rows],
        )
    def drafts(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """待确认的草稿(带方向与金额)。**界面只渲染,不自己写 SQL。**

        ⚠️ 这段查询以前住在 web/app.py 里(2026-10-18 审计):方向映射、金额口径
           都在路由层重算了一遍,与 list_txns 迟早漂移;而且它绕过了 owner 过滤。
        """
        clause, params = self._owner_clause("t.owner_id")
        rows = self._conn.execute(
            "SELECT t.id, t.ts, t.payee, t.status, t.source,"
            " MAX(CASE WHEN a.kind = 'expense' THEN 1 ELSE 0 END) AS is_expense,"
            " SUM(CASE WHEN a.kind IN ('expense', 'income') THEN ABS(p.amount_cents)"
            "          ELSE 0 END) AS cents"
            " FROM app_txns_live t JOIN app_postings p ON p.txn_id = t.id"
            " JOIN app_accounts a ON a.id = p.account_id"
            " WHERE t.status = 'draft' AND " + clause
            + " GROUP BY t.id ORDER BY t.id DESC LIMIT ?",
            (*params, max(1, int(limit))),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["direction"] = "expense" if int(item.pop("is_expense") or 0) else "income"
            out.append(item)
        return out
    def asset_accounts(self) -> list[str]:
        """可选的资金账户(资产/负债)。界面下拉用。"""
        return [
            str(row["name"])
            for row in self._conn.execute(
                "SELECT name FROM app_accounts WHERE archived = 0"
                " AND kind IN ('asset', 'liability') ORDER BY id"
            ).fetchall()
        ]
    def query_expenses(self, query: ExpenseQuery | dict[str, Any]) -> ExpenseQueryResult:
        """全部聚合在 SQL 里做 —— 模型**不参与任何计算**(能力域 §10.7②)。

        口径(三个数一次给全,免得前端各自再算一遍):
          * expense_cents / income_cents —— 区间内的支出与收入,**不随 direction 变**;
          * net_cents = 收入 - 支出(结余,可能为负);
          * total_cents —— 按 direction 选中的那份合计(all = 收支总和)。
        """
        if not isinstance(query, ExpenseQuery):
            try:
                query = ExpenseQuery.model_validate(query)
            except ValidationError as exc:
                raise LedgerError("参数不合法: " + exc.errors()[0]["msg"]) from exc

        start, end = period_bounds(query.period, self._now())
        statuses = ("draft", "confirmed") if query.include_drafts else ("confirmed",)
        placeholders = ",".join("?" for _ in statuses)
        direction = query.direction if query.direction in ("expense", "income", "all") else "expense"

        dimension_sql = {
            "category": "COALESCE(c.name, '(未分类)')",
            "payee": "COALESCE(t.payee, '(无对方)')",
            "account": "a.name",
            "day": "substr(t.ts, 1, 10)",
            "month": "substr(t.ts, 1, 7)",
        }[query.dimension]

        # 统一的符号口径:支出腿取正,收入腿取相反数(收入的 posting 本来就是负的)。
        # 于是一行 posting 的 signed 永远是"这笔账在它自己那个方向上值多少钱"。
        signed = "CASE WHEN a.kind = 'expense' THEN p.amount_cents ELSE -p.amount_cents END"
        expense_expr = "CASE WHEN a.kind = 'expense' THEN p.amount_cents ELSE 0 END"
        income_expr = "CASE WHEN a.kind = 'income' THEN -p.amount_cents ELSE 0 END"
        owner_sql, owner_params = self._owner_clause("t.owner_id")
        base_sql = (
            " FROM app_postings p"
            " JOIN app_txns_live t ON t.id = p.txn_id"
            " JOIN app_accounts a ON a.id = p.account_id"
            " LEFT JOIN app_categories c ON c.id = p.category_id"
            " WHERE a.kind IN ('expense', 'income') AND t.status IN (" + placeholders + ")"
            " AND t.ts >= ? AND t.ts < ?"
            " AND " + owner_sql
        )
        params: list[Any] = [*statuses, start, end, *owner_params]
        pick_sql = "" if direction == "all" else " AND a.kind = ?"
        pick_params: list[Any] = [] if direction == "all" else [direction]

        rows = self._conn.execute(
            "SELECT " + dimension_sql + " AS key, SUM(" + signed + ") AS total,"
            " COUNT(DISTINCT t.id) AS n, SUM(" + expense_expr + ") AS expense,"
            " SUM(" + income_expr + ") AS income" + base_sql + pick_sql
            + " GROUP BY key ORDER BY total DESC",
            [*params, *pick_params],
        ).fetchall()
        totals = self._conn.execute(
            "SELECT SUM(" + expense_expr + ") AS expense, SUM(" + income_expr + ") AS income,"
            " COUNT(DISTINCT t.id) AS n" + base_sql,
            params,
        ).fetchone()
        picked = self._conn.execute(
            "SELECT COALESCE(SUM(" + signed + "), 0) AS total, COUNT(DISTINCT t.id) AS n"
            + base_sql + pick_sql,
            [*params, *pick_params],
        ).fetchone()
        samples = [
            int(item["id"])
            for item in self._conn.execute(
                "SELECT DISTINCT t.id, t.ts FROM app_postings p"
                " JOIN app_txns_live t ON t.id = p.txn_id"
                " JOIN app_accounts a ON a.id = p.account_id"
                " WHERE a.kind IN ('expense', 'income') AND t.status IN (" + placeholders + ")"
                " AND t.ts >= ? AND t.ts < ? AND " + owner_sql + pick_sql
                + " ORDER BY t.ts DESC LIMIT 5",
                [*params, *pick_params],
            ).fetchall()
        ]

        expense_cents = int(totals["expense"] or 0)
        income_cents = int(totals["income"] or 0)
        note = "只统计已确认的交易" if not query.include_drafts else "含未确认草稿"
        note += ";口径 " + {"expense": "只看支出", "income": "只看收入", "all": "收支合计"}[direction]

        # -- 逐笔明细(用户 2026-10-16 点名要的那一层)------------------------
        # ⭐ 为什么它必须存在:合计答得了"花了多少",答不了"每一天的每一笔都是什么"。
        #    实测(真实库):dimension=day 只给「10-12 合计 76 元,4 笔」——
        #    同一天那 4 笔各是什么、各多少,模型**手里根本没有**,只能如实说"给不出明细"。
        # ⚠️ 口径跟上面那套聚合**必须一致**:同一个 period_bounds、同一个状态集、
        #    同一个 direction 筛法 —— 否则"明细加起来 ≠ 合计",那是比没有明细更糟的错。
        detail_txns: list[dict[str, Any]] = []
        detail_note = ""
        # ⚠️ 只有要明细时才给 txn_total:默认形状与以前**逐字一样**(不多一个字段、
        #    也就不多一份解释负担)。总笔数在聚合里本来就有(txn_count)。
        txn_total = int(picked["n"] or 0) if query.detail else 0
        if query.detail:
            rows_detail = self.list_txns(
                period=query.period, limit=query.detail_limit,
                include_drafts=query.include_drafts, direction=direction,
            )
            # ⚠️ 总笔数**只认聚合那条路**(picked["n"],上面已经按同一口径算过):
            #    拿 len(rows_detail) 当总数,截断时会把"200"说成这一段真只有 200 笔。
            detail_txns = [
                {
                    "id": int(item["id"]),
                    "ts": str(item["ts"]),
                    "day": str(item["day"]),
                    "direction": item["direction"],
                    "amount_cents": int(item["cents"]),
                    "payee": item.get("payee"),
                    "narration": item.get("narration"),
                    "category": item.get("category"),
                    "account": item.get("account"),
                    "status": str(item["status"]),
                    "source": str(item.get("source") or ""),
                }
                for item in rows_detail
            ]
            shown = len(detail_txns)
            if shown < txn_total:
                # ⚠️ 截断了就**说清楚** —— 不许让模型拿"看到的这些"当成全部
                detail_note = ("这一段共 " + str(txn_total) + " 笔,明细只带了最近 "
                               + str(shown) + " 笔(上限 " + str(int(query.detail_limit))
                               + ");要更早的那些就缩小 period 或调大 detail_limit。")
            else:
                detail_note = "这一段一共 " + str(shown) + " 笔,全在 txns 里(时刻倒序)。"
        return ExpenseQueryResult(
            period=query.period,
            start=start,
            end=end,
            dimension=query.dimension,
            direction=direction,
            total_cents=int(picked["total"] or 0),
            expense_cents=expense_cents,
            income_cents=income_cents,
            net_cents=income_cents - expense_cents,
            # ⚠️ 笔数按 direction 口径数(默认只数支出),否则"这个月花了多少笔"
            #    会把收入也算进去 —— 那是另一个问题。
            txn_count=int(picked["n"] or 0),
            groups=[
                GroupRow(
                    key=str(row["key"]),
                    total_cents=int(row["total"] or 0),
                    txn_count=int(row["n"] or 0),
                    expense_cents=int(row["expense"] or 0),
                    income_cents=int(row["income"] or 0),
                )
                for row in rows
            ],
            txns=detail_txns,
            txn_total=txn_total,
            detail_note=detail_note,
            source="ledger",
            sample_txn_ids=samples,
            note=note,
        )
    def list_txns(
        self,
        *,
        period: str,
        limit: int = 200,
        include_drafts: bool = True,
        direction: str = "all",
    ) -> list[dict[str, Any]]:
        """一个周期内的明细(带方向/分类/账户)。口径与 query_expenses **同一套** SQL 表达式。

        ⚠️ direction 是**在 SQL 里筛的**,不是取回来再筛:先 LIMIT 再筛会让"只看支出"
        拿到一堆收入之外的空位(甚至一笔都不剩),而调用方以为那已经是全部。
        """
        start, end = period_bounds(period, self._now())
        statuses = ("draft", "confirmed") if include_drafts else ("confirmed",)
        placeholders = ",".join("?" for _ in statuses)
        pick = direction if direction in ("expense", "income") else ""
        pick_sql = "" if not pick else " AND a.kind = ?"
        pick_params: list[Any] = [] if not pick else [pick]
        owner_sql, owner_params = self._owner_clause("t.owner_id")
        rows = self._conn.execute(
            "SELECT t.id, t.ts, t.payee, t.narration, t.status, t.source,"
            " MAX(CASE WHEN a.kind = 'expense' THEN 1 ELSE 0 END) AS is_expense,"
            " SUM(CASE WHEN a.kind IN ('expense', 'income') THEN ABS(p.amount_cents)"
            "          ELSE 0 END) AS cents,"
            " (SELECT c.name FROM app_postings p2 JOIN app_categories c ON c.id = p2.category_id"
            "   WHERE p2.txn_id = t.id LIMIT 1) AS category,"
            " (SELECT a2.name FROM app_postings p2 JOIN app_accounts a2 ON a2.id = p2.account_id"
            "   WHERE p2.txn_id = t.id AND a2.kind IN ('asset', 'liability') LIMIT 1) AS account"
            " FROM app_txns_live t"
            " JOIN app_postings p ON p.txn_id = t.id"
            " JOIN app_accounts a ON a.id = p.account_id"
            " WHERE t.status IN (" + placeholders + ") AND t.ts >= ? AND t.ts < ?"
            " AND " + owner_sql
            + pick_sql
            + " GROUP BY t.id ORDER BY t.ts DESC, t.id DESC LIMIT ?",
            [*statuses, start, end, *owner_params, *pick_params, max(1, int(limit))],
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["direction"] = "expense" if int(item.pop("is_expense") or 0) else "income"
            item["cents"] = abs(int(item.get("cents") or 0))
            item["day"] = str(item["ts"])[:10]
            out.append(item)
        return out
    def monthly_trend(self, *, months: int = 6, end: datetime | None = None) -> list[dict[str, Any]]:
        """最近 N 个月(含当月)的收支。页面的趋势条用它 —— **数字同样来自 SQL**。"""
        now = end or self._now()
        index = now.year * 12 + (now.month - 1)
        out: list[dict[str, Any]] = []
        for offset in range(max(1, int(months)) - 1, -1, -1):
            cursor = index - offset
            period = str(cursor // 12).zfill(4) + "-" + str(cursor % 12 + 1).zfill(2)
            summary = self.query_expenses(ExpenseQuery(period=period, direction="all"))
            out.append(
                {
                    "period": period,
                    "expense_cents": summary.expense_cents,
                    "income_cents": summary.income_cents,
                    "net_cents": summary.net_cents,
                }
            )
        return out
