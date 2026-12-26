"""到期复习数据的读取与按题归并。

从 StudyService 抽出。这里只回答"今天哪些题到期、每道题有哪些单元"，
不负责渲染卡片/推送，也不写库。
"""

from __future__ import annotations

import json
from typing import Any, Callable


class StudyDueReader:
    def __init__(
        self, conn: Any, *,
        now: Callable[[], Any],
        owner_clause: Callable[..., tuple[str, list[object]]],
    ) -> None:
        self._conn = conn
        self._now = now
        self._owner_clause = owner_clause

    def due_problem_groups(
        self, *, today: str | None = None, limit: int = 20, subject: str | None = None
    ) -> list[dict[str, Any]]:
        """今天到期的题,**按题归并**(每道题带上它今天到期的单元 id)。

        ⭐ 为什么必须归并(用户 2026-10-13 报的"今日复习里怎么有重复的"):
           一道题有几个知识点就有几个单元,而它们的首次到期是**同一天** ——
           不归并的话孩子端会看到同一道题连着出现三四遍(实测 #1 一次 3 张)。
        """
        day = today or self._now().date().isoformat()
        sql = (
            "SELECT u.id AS unit_id, u.problem_id, u.due_date_local, u.ord"
            " FROM app_review_units u JOIN app_problems p ON p.id = u.problem_id"
            " WHERE u.suspended = 0 AND p.status <> 'archived' AND u.due_date_local <= ?"
        )
        clause, owner_params = self._owner_clause("p.owner_id")
        sql += " AND " + clause
        params: list[Any] = [day, *owner_params]
        if subject:
            sql += " AND p.subject = ?"
            params.append(subject)
        sql += " ORDER BY u.due_date_local, u.problem_id, u.ord LIMIT ?"
        # ⚠️ 多取一些:一个单元一行,归并之后条数会变少 —— 按 limit 取会把题数截短
        params.append(max(1, int(limit)) * 6)
        groups: dict[int, dict[str, Any]] = {}
        for row in self._conn.execute(sql, tuple(params)).fetchall():
            problem_id = int(row["problem_id"])
            group = groups.setdefault(problem_id, {
                "problem_id": problem_id, "unit_ids": [],
                "due_date_local": row["due_date_local"],
            })
            group["unit_ids"].append(int(row["unit_id"]))
        return list(groups.values())[:max(1, int(limit))]

    def due_items(
        self, *, today: str | None = None, limit: int | None = 50
    ) -> list[dict[str, Any]]:
        """今天该复习的条目(带学科/题干/知识点)—— 推送文本与界面共用同一份口径。

        ⚠️ limit 数的是**单元行**,不是题。要"按题取 N 道"必须传 None 取全再归并:
           以前 due_problem_items 传 cap*6 当单元上限,积压一多就会在归并**之前**
           把排在后面的新题截掉(2026-12-06 用户报的"新录的题一直不推送")。
        """
        day = today or self._now().date().isoformat()
        clause, params = self._owner_clause("p.owner_id")
        sql = (
            "SELECT u.id AS unit_id, u.problem_id, u.ord, u.due_date_local, u.lapses, u.reps,"
            " p.subject, p.stem_text, p.asset_ids, k.name AS kp_name"
            " FROM app_review_units u JOIN app_problems p ON p.id = u.problem_id"
            " LEFT JOIN app_knowledge_points k ON k.id = u.kp_id"
            " WHERE u.suspended = 0 AND p.status <> 'archived'"
            " AND u.due_date_local <= ? AND " + clause
            + " ORDER BY u.due_date_local, u.problem_id, u.ord"
        )
        values: list[Any] = [day, *params]
        if limit is not None:
            sql += " LIMIT ?"
            values.append(max(1, int(limit)))
        rows = self._conn.execute(sql, tuple(values)).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            items.append(
                {
                    "unit_id": int(row["unit_id"]),
                    "problem_id": int(row["problem_id"]),
                    "ord": int(row["ord"]),
                    "subject": row["subject"],
                    "stem_text": row["stem_text"],
                    "knowledge_point": row["kp_name"],
                    "due_date_local": row["due_date_local"],
                    "lapses": int(row["lapses"] or 0),
                    "reps": int(row["reps"] or 0),
                    "asset_count": len(json.loads(row["asset_ids"] or "[]")),
                }
            )
        return items

    def due_problem_items(self, *, today: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """今天到期的题,**按题归并**(一道题一条)。

        ⭐ 唯一一份"按题归并"的实现(D108):推送正文、错题卷、**都在这里取数** ——
        按单元铺的话同一道题会印三四遍(用户 2026-10-13 报的就是这个现象)。
        归并时把同一道题的几个知识点收集成 `kp_names`,答错次数取其中最大的一条。

        ⭐ 2026-12-06 修的两件事(用户 2026-12-06 报的"连续几天都是差不多的题"):
          ① 先取**全量**再归并 —— 以前按 cap*6 截单元行,积压超过上限时,
             排在后面的新题连进入排序的机会都没有;
          ② **今天刚到期的题排前面**,积压的旧题补在后面。否则按"越早到期越靠前"
             排,一积压就是同一批老题永久占满每日 10 个名额,新录的题永远不出现。
        """
        cap = max(1, int(limit))
        day = today or self._now().date().isoformat()
        raw = self.due_items(today=day, limit=None)
        unique: dict[int, dict[str, Any]] = {}
        for item in raw:
            problem_id = int(item["problem_id"])
            group = unique.get(problem_id)
            if group is None:
                group = {**item, "unit_ids": [], "kp_names": []}
                unique[problem_id] = group
            group["unit_ids"].append(int(item["unit_id"]))
            name = str(item.get("knowledge_point") or "").strip()
            if name and name not in group["kp_names"]:
                group["kp_names"].append(name)
            group["lapses"] = max(int(group.get("lapses") or 0), int(item.get("lapses") or 0))
        items = list(unique.values())
        items.sort(
            key=lambda item: (
                str(item.get("due_date_local") or "") != day,   # 今天到期的一律先列
                str(item.get("due_date_local") or ""),          # 其余按到期日从早到晚
                int(item.get("problem_id") or 0),
            )
        )
        return items[:cap]

    def sheet_items(self, *, today: str, cap: int) -> list[dict[str, Any]]:
        """错题卷的选题:**按题去重**。

        ⚠️ 一道题有几个知识点就有几个单元,直接铺到纸上同一道题会印两遍 ——
        纸面清单与屏幕上的复习卡不是一回事,这里必须去重(与 D108 同一件事)。
        """
        return self.due_problem_items(today=today, limit=cap)
