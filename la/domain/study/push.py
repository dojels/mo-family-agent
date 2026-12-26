"""错题每日推送的正文与状态渲染。

从 StudyService 抽出：只负责"该不该推 / 几点 / 今天推哪几道"的人话渲染，
认领与发送仍由 Dispatcher / 渠道适配器完成。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable


class StudyPushRenderer:
    def __init__(
        self, *,
        settings: Callable[[], Any],
        now: Callable[[], datetime],
        due_problem_items: Callable[..., list[dict[str, Any]]],
        due_items: Callable[..., list[dict[str, Any]]],
        schedule_note: Callable[[], str],
    ) -> None:
        self._settings = settings
        self._now = now
        self._due_problem_items = due_problem_items
        self._due_items = due_items
        self._schedule_note = schedule_note

    def push_state(self, *, now: datetime | None = None) -> dict[str, Any]:
        """今天推送的状态。⚠️ 只回答"该不该推、几点推、有多少道",**不负责发**。"""
        moment = now or self._now()
        settings = self._settings()
        # ⚠️ due_count 是**几道题**,不是几个单元(单元数单独给 due_units):
        #    界面上写的是"N 道",按单元算会把同一道题数三遍(D108)。
        due = self._due_problem_items(today=moment.date().isoformat(), limit=200)
        units = self._due_items(today=moment.date().isoformat(), limit=1000)
        return {
            **settings.as_dict(),
            "today": moment.date().isoformat(),
            "now": moment.strftime("%H:%M"),
            "due_count": len(due),
            "due_units": len(units),
            "ready": bool(
                settings.push_enabled and moment.strftime("%H:%M") >= settings.push_time_local
            ),
            "schedule_note": self._schedule_note(),
        }

    def push_text(self, *, now: datetime | None = None) -> str | None:
        """**只渲染**今天的推送正文,不认领、不写 dispatch(D162)。

        为什么与 push_digest 分开:微信常驻进程要"发出去",而网页心跳要"占住
        这一天的 dispatches 让页面与上下文看得见"。两件事都需要同一段文字,
        但认领只能有一个入口 —— 所以渲染共用,认领留给 push_digest。
        """
        moment = now or self._now()
        settings = self._settings()
        if not settings.push_enabled:
            return None
        if moment.strftime("%H:%M") < settings.push_time_local:
            return None
        day = moment.date().isoformat()
        who = settings.student_name or "孩子"
        # ⚠️ 必须**按题归并**:按单元铺的话同一道题会在推送里连着出现三四遍(D108)
        limit = max(1, int(settings.push_daily_limit))
        all_items = self._due_problem_items(today=day, limit=100000)
        items = all_items[:limit]
        head = "📚 " + who + "今天的错题复习"
        if not items:
            return head + ":今天没有到期的题,明天见。"
        lines = [head + "(" + str(len(items)) + " 道,预计 " + str(max(5, len(items) * 3)) + " 分钟):"]
        for index, item in enumerate(items, start=1):
            stem = (item["stem_text"] or "").strip().replace("\n", " ")
            if len(stem) > 28:
                stem = stem[:28] + "…"
            names = list(item.get("kp_names") or [])
            tail = (" · " + "、".join(names)) if names else ""
            mark = " ⚠️反复错" if item["lapses"] >= 3 else ""
            lines.append(
                str(index) + ". 【" + str(item["subject"]) + "】" + (stem or "(图题)")
                + tail + mark
            )
        hidden = len(all_items) - len(items)
        if hidden > 0:
            # ⚠️ 不许静默截断:以前只印"10 道",而实际到期 19 道 —— 用户会以为
            #    那 9 道"系统觉得不用复习",新录的题也就永远等不到。
            lines.append("另有 " + str(hidden) + " 道更早到期的没排进来 —— 打开错题页能一起过。")
        lines.append("打开错题页逐张过一遍:会了 / 忘了,各点一下就好。")
        return "\n".join(lines)

    def push_digest(self, *, now: datetime | None = None) -> str | None:
        """给确定性调度器的入口:到点给出正文,**认领由 Dispatcher 做**。

        ⭐ 它不碰模型,只读库、算日期、拼字符串。"今天推没推过"由 dispatches
        表的主键抢占回答(重启、并发都不会重发)。
        """
        return self.push_text(now=now)

