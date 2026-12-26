"""错题卡片的视图装配（不是 HTML；孩子端/家长端是两种投影）。

从 StudyService 抽出：题库查询、知识点文本这类领域读取留在服务里，
这里只把行数据整理成 UI / 模型可消费的卡片结构。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable, Sequence

from .audio import describe_spec as describe_audio
from .audio import plan_from_problem, spec_of
from .errors import StudyError


class StudyCards:
    def __init__(
        self, conn: sqlite3.Connection, *,
        knowledge_point_text: Callable[[int], str],
        get_problem: Callable[[int], Any],
    ) -> None:
        self.conn = conn
        self._knowledge_point_text = knowledge_point_text
        self._get_problem = get_problem

    def question_assets(self, row: Any) -> dict[str, Any]:
        """题目**自带的两样素材**:图形(裁剪/矢量重绘)与声音(听力/听写的音频)。

        ⭐ 两样都是**录入那一刻**就做好并绑在题上的(见 D104 / D107),所以这里只从库里读,
        不重新生成。孩子端也要看到它们 —— 听力题没有声音就不是那道题,图形题没有图也不是。
        """
        try:
            figure = json.loads(row["figure_spec"] or "{}")
        except Exception:  # noqa: BLE001
            figure = {}
        audio = spec_of(row["audio_spec"])
        # ⚠️ 手输的题(聊天里"录错题"、网页"手工录一道")**从来没走过识别**,于是
        #    audio_spec 是空的;模板以前一律写"这题不需要声音"—— 实测 #14 一道语文
        #    听写题就被这句话盖掉了。这里如实算一句:这题**看着要不要出声**。
        pending_plan = None
        if not audio and not row["audio_artifact_id"]:
            pending_plan = plan_from_problem(
                stem=row["stem_text"], answer=row["answer_text"],
                subject=str(row["subject"] or ""),
                extra_hints=self._knowledge_point_text(int(row["id"])),
            )
        asset_id = row["figure_asset_id"]
        try:
            photos = [int(item) for item in json.loads(row["asset_ids"] or "[]")]
        except Exception:  # noqa: BLE001
            photos = []
        return {
            # 📷 可**直接粘进页面**的句柄:内联器认 /assets/<素材 id>(见 D110)。
            #    ⚠️ 只给整数 id 是不够的 —— 模型没法把它变成引用(实测就是这么漏掉图与声音的)。
            "photo_handles": ["/assets/" + str(item) for item in photos],
            "figure_handle": ("/assets/" + str(asset_id)) if asset_id else None,
            # 图形:矢量重绘优先(SVG 源码,模板里直接内联),裁剪图永远留着当证据
            "figure_svg": str(figure.get("svg") or ""),
            "figure_asset_id": int(asset_id) if asset_id else None,
            "figure_source": str(row["figure_source"] or ""),
            "figure_kind": str(figure.get("kind") or ""),
            "figure_needs_check": bool(figure.get("needs_check")),
            "figure_rotation": int(figure.get("rotation_applied") or 0),
            "figure_description": str(figure.get("description") or ""),
            # 声音:句柄给下游直接用,别让它再合成一遍(重做会得到另一段声音)
            "audio_artifact_id": row["audio_artifact_id"],
            "audio_handle": ("/artifacts/" + str(row["audio_artifact_id"])
                             if row["audio_artifact_id"] else None),
            "audio_label": str(audio.get("label") or ""),
            "audio_purpose": str(audio.get("purpose") or ""),
            "audio_note": describe_audio(audio),
            "audio_error": str(audio.get("error") or ""),
            "audio_seconds": float(audio.get("seconds") or 0),
            # 给家长核对用的几项:要念的原文 / 音色 / 谁合成的 / 花了多少
            "audio_text": str(audio.get("text") or ""),
            "audio_voice": str(audio.get("voice") or ""),
            "audio_provider": str(audio.get("provider") or ""),
            "audio_spent_yuan": float(audio.get("spent_yuan") or 0),
            # 没生成音频时,"这题要不要出声"的诚实回答(空串 = 真的不需要)。
            # fixable = 题干/答案里读得出要念什么,补做一次就有声了。
            "audio_hint": (
                "" if (audio or row["audio_artifact_id"] or pending_plan is None)
                else pending_plan.describe()
            ),
            "audio_fixable": bool(pending_plan is not None and pending_plan.ok),
        }

    def render_card(self, unit_id: int, *, perspective: str = "child") -> dict[str, Any]:
        """一张复习卡(**按单元**)。

        ⚠️ 孩子端**只有**题干 + 图片 + 两个按钮;家长端才有知识点、错因、复习状态。
        这条边界是能力域 §6.5 明确划的:不把家长视角下的评价暴露给孩子。

        ⭐ 孩子端的清单请用 `render_problem_card`(一道题一张卡):单元是**记账单位**,
        不是"孩子要做几遍"的单位 —— 见 D108。
        """
        if perspective not in ("child", "parent"):
            raise StudyError("视角只能是 child 或 parent")
        row = self.conn.execute(
            "SELECT * FROM app_review_units WHERE id = ?", (unit_id,)
        ).fetchone()
        if row is None:
            raise StudyError("复习单元不存在: " + str(unit_id))
        card = self.render_problem_card(
            int(row["problem_id"]), unit_ids=[int(unit_id)], perspective=perspective
        )
        card["unit_id"] = int(unit_id)
        card["due_date_local"] = row["due_date_local"]
        if perspective == "parent":
            # 单元自己的那几项(按单元的弱点统计,不是整题的)
            card["fsrs_state"] = row["fsrs_state"]
            card["reps"] = int(row["reps"])
            card["lapses"] = int(row["lapses"])
            kp = self.conn.execute(
                "SELECT name FROM app_knowledge_points WHERE id = ?", (row["kp_id"],)
            ).fetchone() if row["kp_id"] else None
            card["knowledge_point"] = kp["name"] if kp else None
        return card

    def render_problem_card(
        self, problem_id: int, *, unit_ids: Sequence[int] | None = None,
        perspective: str = "child",
    ) -> dict[str, Any]:
        """一道题的复习卡。⭐ **孩子端一道题只有一张卡**(D108)。

        用户 2026-10-13 报的:"今日复习里,怎么有重复的" —— 一道题有几个知识点就有几个
        复习单元,而它们的首次到期是**同一天**,于是同一道题连着出现三四遍(实测 #1 三张)。
        单元是**记账单位**(为了分清他卡在「通分」还是「约分」),不是"要做几遍"的单位。
        """
        if perspective not in ("child", "parent"):
            raise StudyError("视角只能是 child 或 parent")
        self._get_problem(problem_id)
        row = self.conn.execute("SELECT * FROM app_problems WHERE id = ?",
                                (int(problem_id),)).fetchone()
        if row is None:
            raise StudyError("错题不存在: " + str(problem_id))
        ids = [int(value) for value in (unit_ids or [])]
        if not ids:
            ids = [int(item["id"]) for item in self.conn.execute(
                "SELECT id FROM app_review_units WHERE problem_id = ? AND suspended = 0"
                " ORDER BY ord", (int(problem_id),)).fetchall()]
        points = [str(item["name"]) for item in self.conn.execute(
            "SELECT k.name FROM app_problem_kps pk JOIN app_knowledge_points k ON k.id = pk.kp_id"
            " WHERE pk.problem_id = ? ORDER BY k.name", (int(problem_id),)).fetchall()]
        card: dict[str, Any] = {
            # ⚠️ unit_id 保留(单数):老调用方(工具/测试)还在按它记账
            "unit_id": ids[0] if ids else None,
            "unit_ids": ids,
            "problem_id": int(problem_id),
            "perspective": perspective,
            "subject": row["subject"],
            "stem_text": row["stem_text"],
            "asset_ids": [int(item) for item in json.loads(row["asset_ids"] or "[]")],
            "knowledge_points": points,
        }
        card.update(self.question_assets(row))
        if perspective == "child":
            card["buttons"] = [{"label": "忘了", "rating": 1}, {"label": "会了", "rating": 3}]
            card["guidance"] = "先自己想一想,想不出来就点「忘了」——没有关系。"
            if len(ids) > 1:
                # 说清楚"这一下会记到几个单元" —— 不然家长会以为漏记了
                card["guidance"] += "(这题今天有 " + str(len(ids)) + " 个单元到期,一次作答一起记。)"
            return card
        card.update({
            "answer_text": row["answer_text"],
            "explanation": row["explanation"],
        })
        return card

