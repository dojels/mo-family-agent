"""卷面模型装配：把到期错题、图形、音频与答案状态整理成 SheetModel。

从 StudyService 抽出。领域读取仍通过注入的 getter/callback 完成，这里只负责
把行数据变成卷面模型（不调模型、不写库）。
"""

from __future__ import annotations

import json
from typing import Any, Callable, Sequence

from ... import config
from .audio import describe_spec as describe_audio
from .audio import spec_of
from .sheet import (
    SheetModel,
    SheetProblem,
    data_uri,
    estimate_minutes,
    label_for,
    steps_from_raw,
)


class StudySheetModelBuilder:
    def __init__(
        self, conn: Any, *,
        media: Callable[[], Any],
        artifacts: Callable[[], Any],
        now: Callable[[], Any],
        settings: Callable[[], Any],
        sheet_items: Callable[..., list[dict[str, Any]]],
    ) -> None:
        self._conn = conn
        self._media = media
        self._artifacts = artifacts
        self._now = now
        self._settings = settings
        self._sheet_items = sheet_items

    def _figure_uri(self, asset_id: Any) -> tuple[str, str]:
        """把裁剪图从素材层读出来内联成 data:。返回 (uri, 说明)。"""
        if not asset_id or self._media() is None:
            return "", ""
        try:
            asset = self._media().get(int(asset_id))
        except Exception:  # noqa: BLE001 - 图没了不该让整份卷子出不来
            return "", "图形丢了(素材库里找不到),请打开错题页看原图"
        try:
            # ⚠️ 必须走 MediaStore.read_bytes:Asset.path() 用的是全局 MEDIA_DIR,
            #    在"自定义 root"(测试、多实例)下会读到错的目录 —— 实测踩过。
            payload = self._media().read_bytes(int(asset_id))
        except OSError:
            return "", "图形文件读不出来,请打开错题页看原图"
        return data_uri(payload, asset.media_type), "图形:原题照片裁剪"

    def _audio_uri(
        self, artifact_id: Any, spec: dict[str, Any] | None = None
    ) -> tuple[str, str, str]:
        """把**绑定在题上**的音频读出来内联成 data:。返回 (uri, 标签, 说明)。

        ⭐ 这里**绝不重新合成**:合成在录入那一刻已经做过一次(见 study/audio.py 模块头)。
        读不出来必须把原因写出来 —— 一道静默变哑的听力题,家长只会以为孩子不肯听。
        """
        info = dict(spec or {})
        label = str(info.get("label") or "音频")
        failure = str(info.get("error") or "").strip()
        if failure:
            return "", label, label + "没做成:" + failure + " —— 这一题请家长念一遍"
        wanted = str(artifact_id or "").strip()
        if not wanted:
            if info:
                return "", label, label + "没绑定(录入时没生成)—— 请家长念一遍,或重新识别这道题"
            return "", "", ""
        if self._artifacts() is None:
            return "", label, label + "读不出来:现在没有接产物层"
        try:
            artifact = self._artifacts().get(wanted)
            payload = self._artifacts().read_bytes(artifact)
        except Exception:  # noqa: BLE001 - 音频丢了不该让整份卷子出不来
            return "", label, label + "丢了(产物库里找不到)—— 重新识别一次这道题就能补回来"
        if len(payload) > int(config.HTML_INLINE_MAX_AUDIO_BYTES):
            return "", label, (label + "太大(" + str(round(len(payload) / 1024))
                                  + "KB),没内联进页面 —— 请到「素材」页打开它")
        caption = describe_audio(info) or label
        return data_uri(payload, artifact.media_type), label, caption + " · 点下面的播放器听(打印版没有声音)"

    def _answer_note(self, status: str, student_answer: str, answer: str) -> str:
        """把"为什么这题不能当标准答案"说清楚。⚠️ 不给结论,只摆事实。"""
        flag = str(status or "").strip().lower()
        if flag == "conflict":
            mine = (answer or "").strip() or "(空)"
            theirs = (student_answer or "").strip() or "(空)"
            return ("三方不一致:照片上孩子的作答是「" + theirs[:60] + "」,"
                    "这里给的是「" + mine[:60] + "」—— 先核对,再当标准答案用。")
        if flag == "incomplete":
            return ("题干或图形不全(照片可能没拍全),模型给不出可靠答案 —— "
                    "补拍或补齐题干后再识别一次。")
        return ""

    def build(
        self,
        *,
        today: str | None = None,
        limit: int | None = None,
        dictation_words: Sequence[str] | None = None,
        audio: Any = None,
        audio_note: str = "",
        extra_notes: Sequence[str] | None = None,
        with_items: bool = True,
    ) -> SheetModel:
        """把今天到期的错题装配成一份**卷面数据**。⭐ 全程不调模型。

        `with_items=False` 用于纯听写页:那份页面只要音频,不该顺带把错题也印上去。
        """
        moment = self._now()
        day = today or moment.date().isoformat()
        settings = self._settings()
        who = settings.student_name or "孩子"
        cap = int(limit or settings.push_daily_limit)
        rows = self._sheet_rows(today=day, cap=cap) if with_items else []
        items: list[SheetProblem] = []
        for index, row in enumerate(rows, start=1):
            uri, figure_note = self._figure_uri(row.get("figure_asset_id"))
            try:
                spec = json.loads(row.get("figure_spec") or "{}")
            except Exception:  # noqa: BLE001
                spec = {}
            figure_svg = str(spec.get("svg") or "")
            if figure_svg:
                figure_note = "图形:按题目参数重绘"
                if spec.get("needs_check"):
                    figure_note += "(模型说原照片上可能没框全,下面可对照原图)"
            # ⚠️ 只在"**本来该有图**"时才提示:裁过的图丢了、或识别说这题有图却没裁出来。
            #    有照片不等于有图形(实测:锯木头那道题的照片里根本没有图形),
            #    对那种题每次都喊"没裁出图形"是把噪声当提醒 —— 用户会很快学会无视它。
            source = str(row.get("figure_source") or "").strip().lower()
            if not uri and not figure_note and source in ("crop", "svg"):
                figure_note = "这道题有图形,但这次没取到 —— 打开错题页看原图"
            if uri and not figure_svg:
                turned = int(spec.get("rotation_applied") or 0)
                if turned:
                    # ⚠️ 旋转是这套流程里最不可靠的一环(实测模型报 270、正确答案是 90),
                    #    所以**把它写在图上**:摆反了一眼就能看出来,而不是悄悄印一张倒着的图
                    figure_note += "(照片是横躺的,已顺时针摆正 " + str(turned) + "° —— 摆反了点开原图核对)"
            # 🔊 声音:听力/听写题的音频**在录入时就做好并绑在题上**了(见 study/audio.py),
            #    出卷这里只是把产物读出来内联 —— 不调模型、不重新合成,所以每次都是同一段。
            audio_uri, audio_label, audio_note = self._audio_uri(
                row.get("audio_artifact_id"), row.get("audio")
            )
            status = str(row.get("answer_status") or "").strip().lower()
            answer = str(row.get("answer_text") or "").strip()
            student = str(row.get("student_answer") or "").strip()
            items.append(
                SheetProblem(
                    index=index,
                    subject=str(row.get("subject") or "其他"),
                    stem=str(row.get("stem_text") or "").strip() or "(图题 —— 见下方图形)",
                    kps=[str(name) for name in (row.get("kp_names") or [])],
                    answer=answer,
                    steps=steps_from_raw(row.get("solution_steps")),
                    answer_source=str(row.get("answer_source") or ""),
                    answer_status=status,
                    answer_label=label_for(str(row.get("answer_source") or ""), status),
                    student_answer=student,
                    figure_uri=uri,
                    figure_svg=figure_svg,
                    figure_note=figure_note,
                    audio_uri=audio_uri,
                    audio_label=audio_label,
                    audio_note=audio_note,
                    conflict_note=self._answer_note(status, student, answer),
                    problem_id=int(row.get("problem_id") or 0),
                    unit_ids=[int(value) for value in (row.get("unit_ids") or [])],
                )
            )
        audio_uri = ""
        note = audio_note
        if audio is not None and getattr(audio, "ok", False):
            audio_uri = data_uri(bytes(audio.data), audio.media_type)
            bits = [str(getattr(audio, "provider", "")), str(getattr(audio, "voice", ""))]
            note = audio_note or ("发声:" + " / ".join(item for item in bits if item)
                                  + " · " + ("%.0f" % float(getattr(audio, "seconds", 0))) + " 秒")
            for item in getattr(audio, "notes", []) or []:
                if item:
                    note += " · " + str(item)
        return SheetModel(
            who=who, day=day, minutes=estimate_minutes(len(items)), items=items,
            generated_at=moment.strftime("%Y-%m-%d %H:%M"),
            dictation_words=[str(item) for item in (dictation_words or [])],
            audio_uri=audio_uri, audio_note=note,
            extra_notes=[str(item) for item in (extra_notes or [])],
        )

    def _sheet_rows(self, *, today: str, cap: int) -> list[dict[str, Any]]:
        """卷面用的一行一题(带 M14 的新列 + 知识点 + 复习单元 id)。

        ⚠️ 与 _sheet_items 同一口径:**按题去重**,不是按复习单元 ——
        一道题有几个知识点就有几个单元,直接铺到纸上同一道题会印两遍。
        """
        picked = self._sheet_items(today=today, cap=cap)
        rows: list[dict[str, Any]] = []
        for item in picked:
            problem_id = int(item["problem_id"])
            row = self._conn.execute(
                "SELECT id, subject, stem_text, answer_text, student_answer, answer_source,"
                " answer_status, solution_steps, asset_ids, figure_asset_id, figure_source,"
                " figure_spec, audio_artifact_id, audio_spec"
                " FROM app_problems WHERE id = ?",
                (problem_id,),
            ).fetchone()
            if row is None:
                continue
            names = [
                str(value["name"])
                for value in self._conn.execute(
                    "SELECT k.name FROM app_problem_kps pk"
                    " JOIN app_knowledge_points k ON k.id = pk.kp_id"
                    " WHERE pk.problem_id = ? ORDER BY pk.kp_id",
                    (problem_id,),
                ).fetchall()
            ]
            units = [
                int(value["id"])
                for value in self._conn.execute(
                    "SELECT id FROM app_review_units WHERE problem_id = ? AND suspended = 0"
                    " ORDER BY ord",
                    (problem_id,),
                ).fetchall()
            ]
            payload = dict(row)
            payload["problem_id"] = problem_id
            payload["kp_names"] = names
            payload["unit_ids"] = units
            try:
                payload["asset_ids"] = json.loads(row["asset_ids"] or "[]")
            except Exception:  # noqa: BLE001
                payload["asset_ids"] = []
            payload["audio"] = spec_of(row["audio_spec"])
            payload["audio_artifact_id"] = row["audio_artifact_id"]
            rows.append(payload)
        return rows

