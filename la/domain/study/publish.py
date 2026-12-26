"""错题卷/听写页的发布：产物登记、发送回执与 outbox 留痕。

从 StudyService 抽出。卷面怎么组装(题目/图形/知识点)仍归 StudyService；
这里只管把已经算好的 HTML/音频变成**用户能收到的文件**：登记产物、写回执、记事件。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Sequence

from ..artifacts import KIND_FILE, KIND_HTML
from ..receipts import DOMAIN_ARTIFACT
from .errors import StudyError
from .sheet import render_html as render_sheet_html


class StudySheetPublisher:
    def __init__(
        self, artifacts: Callable[[], Any], receipts: Callable[[], Any], *,
        emit: Callable[..., None],
        build_model: Callable[..., Any],
        now: Callable[[], datetime],
        settings: Callable[[], Any],
        sheet_items: Callable[..., list[dict[str, Any]]],
        get_problem: Callable[[int], Any],
        schedule_note: Callable[[], str],
    ) -> None:
        # 依赖用 getter:StudyService.receipts / artifacts 在测试和一些装配路径里
        # 会在构造后被替换;快照住旧对象就会"文件出了却没有回执"。
        self._artifacts = artifacts
        self._receipts = receipts
        self._emit = emit
        self._build_model = build_model
        self._now = now
        self._settings = settings
        self._sheet_items = sheet_items
        self._get_problem = get_problem
        self._schedule_note = schedule_note

    def _receipt_for_artifact(
        self,
        artifact: Any,
        *,
        name: str,
        label: str,
        session_id: str | None = None,
    ) -> int:
        """给产物写一条 **artifact 域**的回执 —— 微信就是靠它把文件真的发给用户。

        ⚠️ 没有回执 = 用户收不到文件(桥接层只认回执里的 artifact_id)。
        回执写失败**不许**把出卷判成失败:文件已经在盘上了。

        ⚠️ `session_id` 必须是**发起这次出卷的会话**(member:<id> / web / CLI)。
        以前这里写死 "study",而桥接层在 2026-10-18 改成按会话取回执之后,
        微信里出的卷子就永远进不了 `_outbound_files` —— 文件在服务器上,人手里没有。
        默认仍退回 "study",保住网页/CLI 的旧行为。
        """
        receipts = self._receipts()
        if receipts is None:
            return 0
        artifacts = self._artifacts()
        try:
            receipt_id = receipts.record(
                kind="artifact.file",
                domain=DOMAIN_ARTIFACT,
                label=label,
                detail={"artifact_id": artifact.id, "name": name, "bytes": artifact.byte_size},
                undo_plan={
                    "type": "artifact",
                    "artifact_id": artifact.id,
                    "name": name,
                    "existed": False,
                    "path": str(artifacts.path_of(artifact)) if artifacts else "",
                },
                actor="agent",
                session_id=session_id or "study",
            )
            receipts.conn.commit()
            return int(receipt_id or 0)
        except Exception:  # noqa: BLE001 - 留痕失败不该让"卷子已经出好了"变成失败
            return 0

    def make_sheet_html(
        self,
        *,
        today: str | None = None,
        limit: int | None = None,
        dictation_words: Sequence[str] | None = None,
        title: str = "词语听写",
        repeat: int = 2,
        gap_s: float = 4.0,
        filename: str | None = None,
        session_id: str | None = None,
        **audio_kwargs: Any,
    ) -> dict[str, Any]:
        """出一份**单文件**互动错题卷(HTML)。图片与音频全部内联,双击就能打开。

        ⭐ 出卷这一步不调模型;只有"要带听写"时才会去要音频(而且按内容哈希缓存)。
        """
        artifacts = self._artifacts()
        if artifacts is None:
            raise StudyError("没有接产物层,出不了文件")
        moment = self._now()
        day = today or moment.date().isoformat()
        audio = None
        words: list[str] = []
        if dictation_words:
            from ..study.tts import TtsEngine, parse_words

            words = parse_words(dictation_words)
            if words:
                audio = TtsEngine(**audio_kwargs).build_dictation(
                    words, title=title, repeat=repeat, gap_s=gap_s,
                )
        model = self._build_model(
            today=day, limit=limit, dictation_words=words, audio=audio,
        )
        html = render_sheet_html(model)
        label = model.who + "的错题卷 " + day
        session = session_id or "study"
        artifact = artifacts.register_bytes(
            html.encode("utf-8"),
            filename=filename or ("错题卷-" + day + ".html"),
            label=label,
            kind=KIND_HTML,
            session_id=session,
            meta={
                "template_version": model.template_version,
                "items": len(model.items),
                "date": day,
                "dictation": len(words),
            },
        )
        # ⭐ 产物回执必须落在 **artifact 域**:桥接层就是靠它认领"这一轮写出来的文件"
        #    (见 bridge._outbound_files),微信那头才会把整份卷子当**文件**发出去。
        #    ⚠️ 少了这一步的后果实测过:卷子在服务器上好好的,用户手里什么都没有。
        deliver = filename or ("错题卷-" + day + ".html")
        receipt_id = self._receipt_for_artifact(
            artifact, name=deliver, label="错题卷:" + day, session_id=session,
        )
        self._emit(
            "study.sheet.html",
            {"artifact_id": artifact.id, "date": day, "items": len(model.items),
             "dictation": len(words)},
            key="study.sheet.html:" + artifact.id,
        )
        return {
            "artifact": artifact.as_dict(),
            "items": len(model.items),
            "date": day,
            "html": html,
            "model": model.as_dict(),
            #: 绑定在题目上的音频段数(听力/听写题,录入时已生成)—— 与整页听写段是两回事
            "problem_audios": sum(1 for item in model.items if item.audio_uri),
            "audio": None if audio is None else audio.as_dict(),
            #: 有没有写出发文件回执。只有渠道接回执层时才为 True;工具层据此决定
            #: 能不能说“文件发你了”,不许再无条件地骗用户。
            "delivered": bool(receipt_id),
        }

    def make_dictation_sheet(
        self,
        words: Sequence[str],
        *,
        title: str = "词语听写",
        repeat: int = 2,
        gap_s: float = 4.0,
        filename: str | None = None,
        session_id: str | None = None,
        **audio_kwargs: Any,
    ) -> dict[str, Any]:
        """只出一份**听写页**(带音频的 HTML)+ 音频本体(可单独发微信)。"""
        artifacts = self._artifacts()
        if artifacts is None:
            raise StudyError("没有接产物层,出不了文件")
        from ..study.tts import TtsEngine, parse_words

        clean = parse_words(words)
        if not clean:
            raise StudyError("词表是空的 —— 例如 --dictation 乌鸦,跳舞,清晨")
        audio = TtsEngine(**audio_kwargs).build_dictation(
            clean, title=title, repeat=repeat, gap_s=gap_s,
        )
        if not audio.ok:
            raise StudyError("发声失败:" + (audio.error or "未知原因"))
        moment = self._now()
        day = moment.date().isoformat()
        model = self._build_model(
            today=day, with_items=False, dictation_words=clean, audio=audio,
            extra_notes=[
                "这是一份听写页:点上面的播放器,它会读一遍、停一下、再读一遍。",
                "听写完把纸拍照发回微信,错的词会自动进错题本。",
            ],
        )
        model.title = model.who + "的" + title + " " + day
        html = render_sheet_html(model)
        suffix = ".mp3" if audio.media_type == "audio/mpeg" else ".wav"
        session = session_id or "study"
        audio_artifact = artifacts.register_bytes(
            bytes(audio.data),
            filename=(title + "-" + day + suffix),
            label=model.who + "的" + title + "音频 " + day,
            kind=KIND_FILE,
            session_id=session,
            meta={"provider": audio.provider, "voice": audio.voice,
                  "seconds": round(audio.seconds, 2), "words": clean},
        )
        page_artifact = artifacts.register_bytes(
            html.encode("utf-8"),
            filename=filename or (title + "-" + day + ".html"),
            label=model.title,
            kind=KIND_HTML,
            session_id=session,
            meta={"template_version": model.template_version, "words": clean,
                  "audio_artifact": audio_artifact.id},
        )
        # 听写页与音频都写回执:微信那头会把这两样都当**文件**发出去(见 D110)
        page_receipt = self._receipt_for_artifact(
            page_artifact,
            name=(filename or (title + "-" + day + ".html")),
            label="听写页:" + title + " " + day,
            session_id=session,
        )
        self._receipt_for_artifact(
            audio_artifact,
            name=(title + "-" + day + suffix),
            label="听写音频:" + title + " " + day,
            session_id=session,
        )
        self._emit(
            "study.dictation.made",
            {"artifact_id": page_artifact.id, "audio_artifact": audio_artifact.id,
             "words": len(clean), "provider": audio.provider},
            key="study.dictation:" + page_artifact.id,
        )
        return {
            "artifact": page_artifact.as_dict(),
            "audio_artifact": audio_artifact.as_dict(),
            "words": clean,
            "audio": audio.as_dict(),
            "html": html,
            "delivered": bool(page_receipt),
        }

    def build_review_sheet(
        self,
        *,
        today: str | None = None,
        limit: int | None = None,
        include_answers: bool = True,
    ) -> str:
        """把今天的复习清单渲染成一份**可打印 / 可发回手机**的错题卷。

        ⚠️ 纯字符串拼装:数字全部来自 SQL,格式固定,**不经过模型**。
        家长要的是"能打印出来给孩子做",不是"一段漂亮的散文"。
        """
        moment = self._now()
        day = today or moment.date().isoformat()
        settings = self._settings()
        who = settings.student_name or "孩子"
        cap = int(limit or settings.push_daily_limit)
        items = self._sheet_items(today=day, cap=cap)
        lines = [
            "# " + who + "的错题卷 · " + day,
            "",
            "共 " + str(len(items)) + " 道 · 生成时间 " + moment.strftime("%Y-%m-%d %H:%M")
            + " · " + self._schedule_note().split("。")[0],
            "",
        ]
        if not items:
            lines.append("今天没有到期的错题。")
            return "\n".join(lines)
        answers: list[str] = []
        for index, item in enumerate(items, start=1):
            problem = self._get_problem(int(item["problem_id"]))
            names = [str(name) for name in problem.knowledge_points]
            points = ("　[" + "、".join(names) + "]") if names else ""
            lines.append("## " + str(index) + ". 【" + str(item["subject"]) + "】" + points)
            lines.append("")
            stem = (item["stem_text"] or "").strip() or "(图题 —— 见错题照片)"
            lines.extend("　　" + row for row in stem.splitlines())
            if item["asset_count"]:
                lines.append("　　(配图 " + str(item["asset_count"]) + " 张,打开错题页可看)")
            if problem.audio_handle:
                # 🔊 听力/听写题的音频是**录入时绑好的**(D107):这里只印句柄,
                #    绝不重新合成 —— 重做会得到另一段声音,还白花钱。
                lines.append("　　🔊 " + (problem.audio_label or "音频") + " "
                             + problem.audio_handle + "(点开就能听)")
            lines.append("")
            lines.append("　　答:______________________________________")
            lines.append("")
            if include_answers:
                answer = (problem.answer_text or "").strip() or "(没记答案)"
                answers.append(str(index) + ". " + answer)
        if include_answers and answers:
            lines.extend(["---", "", "## 答案(给孩子做完再看)", ""])
            lines.extend("　　" + row for row in answers)
        return "\n".join(lines)

    def make_sheet(
        self,
        *,
        today: str | None = None,
        limit: int | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """生成错题卷并**登记成产物**(可下载、可发回微信)。"""
        artifacts = self._artifacts()
        if artifacts is None:
            raise StudyError("没有接产物层,出不了文件")
        moment = self._now()
        day = today or moment.date().isoformat()
        text = self.build_review_sheet(today=day, limit=limit)
        items = self._sheet_items(
            today=day, cap=int(limit or self._settings().push_daily_limit)
        )
        label = (self._settings().student_name or "孩子") + "的错题卷 " + day
        artifact = artifacts.register_text(
            text,
            filename="错题卷-" + day + ".md",
            label=label,
            session_id=session_id or "study",
        )
        self._emit(
            "study.sheet.made",
            {"artifact_id": artifact.id, "date": day, "items": len(items)},
            key="study.sheet:" + artifact.id,
        )
        return {"artifact": artifact.as_dict(), "items": len(items), "date": day, "text": text,
                "audios": sum(1 for item in items
                              if self._get_problem(int(item["problem_id"])).audio_handle)}

