"""会话压缩：选区、摘要落库、稳定性校验与手动入口。

从 MemorySession 抽出。它仍然通过 host 读取会话的 store / token 估算 / 投影状态，
但压缩算法本身不再和对话、工具、唤醒逻辑挤在同一个文件里。
"""

from __future__ import annotations

from typing import Any

from .. import config
from ..memory.decay import classify_bucket
from ..memory.topics import tags_from_events
from .render import render_for_model

COMPACTION_EVENT_TYPES = ("user/message", "assistant/message", "memory/note")
#: 手动压缩与自动压缩都保留最近这几条原文,不压成摘要。
RECENT_EVENTS_KEPT = 6


class CompactionService:
    def __init__(self, host: Any) -> None:
        self._host = host

    # -- 压缩 -------------------------------------------------------------
    def _uncompacted_events(self) -> list[Any]:
        """还没被压过的 surface 事件(投影里模型真正看得见的那批)。"""
        ranges = self._host.store.compacted_ranges(self._host.session_id)
        last_end = max((end for _, end in ranges), default=0)
        return [e for e in self._host.store.events(self._host.session_id, last_end + 1) if e.surface]

    def _conversation_tokens(self, event: Any) -> int:
        """这条事件在模型视图里占多少 token。

        ⭐ D196:不再手写加法 —— 走**同一个渲染器 + 同一个估算函数**。
        以前这里要跟 estimate_messages_tokens(conversation_history()) 保持"逐项一致",
        加个时间前缀就得在两个地方同步;现在只有一条公式,漂移从结构上不可能。

        ⚠️ 仍然不能拿 json.dumps(event.data) 代替:tool/result 的 JSON 很大,但它
          根本不进对话历史(2026-11-21 真机实测:JSON 56,727 token,真正的对话
          文字只有 9,662,按 JSON 累计会让压缩提前很多就停住)。
        """
        record = self._host._record_from_event(event)
        if record is None:
            return 0
        return config.estimate_messages_tokens(
            render_for_model([record], with_time=config.HISTORY_TIME_ENABLED)
        )

    def _pick_range(
        self, events: list[Any], total: int, target: int
    ) -> tuple[int, int] | None:
        """从已经扫好的事件里切一段:保留最近 6 条,其余按"压掉多少**对话文字**"取最旧的。

        抽出来只为一件事:**手动压缩的状态展示与真正的选区用同一份算法**
        (否则页面说"可压 20 条",真压时按另一套算 —— 那就是两份真相)。
        """
        if len(events) <= RECENT_EVENTS_KEPT:
            return None
        candidates = events[:-RECENT_EVENTS_KEPT]
        to_compact = max(total - target, 0)
        if to_compact <= 0:
            return None
        used = 0
        end_index: int | None = None
        for index, event in enumerate(candidates):
            # ⚠️ 只累计"会进投影的对话文字" —— tool/result 再大也不算。
            used += self._conversation_tokens(event)
            # ⚠️ D184:问答转录的 assistant 提问不是**回合边界** —— 区间若正好切在
            #    提问上,会把下面的 user 回答留在外面,摘要就变成"问了没答"。
            #    只在真正的 assistant/message(最终答复)上收口。
            if event.type == "assistant/message" and event.data.get("via") != "ask":
                end_index = index
            if used >= to_compact:
                break
        if end_index is None or end_index < 1:
            return None
        return candidates[0].seq, candidates[end_index].seq

    def pick_compaction_range(self) -> tuple[int, int] | None:
        """决定这次压掉哪一段(返回 seq 区间),让**留下来的历史 = 目标保留量**。

        ⭐ D134(用户 2026-10-16 拍板):目标是"历史压缩到当前的 20%",所以这里算的是
        **该压掉多少**:`该压的 = 当前整段历史 − 目标保留量`。

        ⚠️ 旧口径是反的:把"保留多少"当成"这次压掉多少",于是压完还剩 80%(实测踩到:
        20 万的历史压完只剩 15.2 万,而目标是 3.9 万)。这一条特别容易写反,
        由 `tests/test_m1.py::test_compaction_triggers_at_the_configured_number` 钉住。
        """
        events = self._uncompacted_events()
        total = self._host._history_tokens()
        return self._pick_range(events, total, self._host.compaction_retain_budget())

    def compaction_status(self) -> dict[str, Any]:
        """给「手动压缩」用的只读状态:多少事、多少 token、压完留多少、能不能压。

        ⚠️ "能不能压"必须调 `_pick_range` 而不是只看事件条数 —— 和历史太短、
           没有完整助手边界、已经压到保留线一样,都算"没有可压区间"。
        """
        events = self._uncompacted_events()
        total = self._host._history_tokens()
        target = self._host.compaction_retain_budget()
        return {
            "events": len(events),
            "messages": sum(
                1 for e in events if e.type in ("user/message", "assistant/message")
            ),
            "history_tokens": total,
            "retain_tokens": target,
            "recent_kept": RECENT_EVENTS_KEPT,
            "compactable": self._pick_range(events, total, target) is not None,
        }

    def compaction_retain_budget(self) -> int:
        """⭐ D134:压缩后要保留多少 —— **当前历史上下文的 20%**(用户拍板)。

        ⚠️ 口径是"**当前事件日志里那整段历史**",不是对话段预算、也不是投影里剩下的那些:
           * 旧口径是 `BUDGET_CONVERSATION × 0.5` —— 说的是"预算的一半",与当时真有
             12 万还是 3 万无关;
           * 投影里的 `retained_tokens` 也不行:它已经被对话段预算**裁过**(实测踩到:
             历史 12.8 万时投影里只剩 12 万,拿它乘 20% 会算出 2.4 万,而正确的是 2.56 万)。
        复现:`tests/test_m1.py::test_compaction_triggers_at_the_configured_number`。
        """
        actual = self._host._history_tokens()
        if actual <= 0:
            actual = int(getattr(self._host.last_projection, "retained_tokens", 0) or 0)
        return max(1, int(actual * config.BUDGET_COMPACT_RETAIN_RATIO))

    async def compact_once(self, *, via: str = "auto") -> int | None:
        """压一次最旧的未压缩区间。`via` 只用于留痕:auto / manual / cli。

        ⭐ 手动入口与自动压缩**共用这一条**;区别只在调用方是否先确认。
        """
        before_tokens = self._host._history_tokens()
        self._host.last_compaction = {
            "status": "nothing_to_compact",
            "via": via,
            "before_tokens": before_tokens,
        }
        picked = self._host.pick_compaction_range()
        if picked is None:
            return None
        start_seq, end_seq = picked
        range_events = self._host.store.events(self._host.session_id, start_seq, end_seq)
        events = [e for e in range_events if e.type in COMPACTION_EVENT_TYPES]
        if not events:
            self._host.last_compaction.update(
                status="nothing_to_compact", reason="empty_range",
                start_seq=start_seq, end_seq=end_seq,
            )
            return None
        # ⭐ 2026-11-07:标签从**整个区间**推(含 tool/result 与 ledger./health./study. 事件)——
        #    只看进摘要的那三类推不出领域,这正是 tags 以前永远是 [] 的另一半原因。
        tags = tags_from_events(range_events)
        self._host.store.append(
            self._host.session_id,
            "compaction/start",
            {"bucket": {"start_seq": start_seq, "end_seq": end_seq}, "via": via},
        )
        # 稳定性校验(设计深化 §1.3-③,照抄 DSH 的 assertStable):
        # 摘要生成期间这个会话若又追加了**进投影的事件**,说明区间还在长大 ——
        # 放弃这一轮,宁可不压,也不要压出一个"少了后半段"的摘要。
        #
        # ⚠️ D195 回归:LLMSummarizer 的模型调用会通过 usage_sink 往**同一个会话**
        #    写一条 `llm/usage`(surface=False)。以前这里比原始 `last_seq`,那条账
        #    每次都让 seq 变化 → 真实模型下**每次压缩都判 unstable、永远压不成**
        #    (只有 fake 的抽取式摘要不调模型,测试才一直是绿的)。
        #    衡量的应是"模型看得见的对话有没有变多",观测类事件不算。见
        #    tests/test_manual_compaction.py::test_llm_summarizer_usage_event_is_not_instability。
        observed_last_seq = self._host.store.last_seq(self._host.session_id)
        draft = await self._host.summarizer.summarize(
            events, start_time=events[0].time, end_time=events[-1].time
        )
        appended = self._host.store.events(self._host.session_id, observed_last_seq + 1)
        if any(event.surface for event in appended):
            self._host.store.append(
                self._host.session_id,
                "compaction/skipped",
                {
                    "bucket": {"start_seq": start_seq, "end_seq": end_seq},
                    "reason": "unstable",
                    "observed_last_seq": observed_last_seq,
                    "last_seq": self._host.store.last_seq(self._host.session_id),
                    "appended": [event.type for event in appended],
                    "via": via,
                },
            )
            self._host.last_compaction.update(
                status="skipped", reason="unstable",
                start_seq=start_seq, end_seq=end_seq,
            )
            self._host.emit("compaction_skipped", reason="unstable")
            return None
        summary_id = self._host.store.upsert_summary(
            session_id=self._host.session_id,
            start_seq=start_seq,
            end_seq=end_seq,
            start_time=events[0].time,
            end_time=events[-1].time,
            text=draft.text,
            anchors=draft.anchors,
            tags=tags,
            # 三档衰减(设计深化 §1.4):identity/decision 的桶 -> permanent,
            # 无笔记无锚点的闲聊 -> temporary,其余 periodic。
            category=classify_bucket(events),
        )
        self._host.store.append(
            self._host.session_id,
            "compaction/summary",
            {
                "summary_id": summary_id,
                "bucket": {"start_seq": start_seq, "end_seq": end_seq},
                "source": draft.source,
                "valid": draft.valid,
                "problems": list(draft.problems),
                "tags": tags,
                "via": via,
            },
        )
        self._host.last_compaction.update(
            status="compacted", summary_id=summary_id,
            after_tokens=self._host._history_tokens(),
            start_seq=start_seq, end_seq=end_seq,
        )
        # 手动压缩发生在回合中间时,回合末尾的 _maybe_compact 还会拿**压缩前**的投影
        # 再判一次(可能再压一次)。清掉它,让"刚压过"这件事对后续判断生效。
        self._host.last_projection = None
        self._host.emit("compaction", summary_id=summary_id, start_seq=start_seq, end_seq=end_seq)
        return summary_id

    async def compact_manual(self) -> dict[str, Any]:
        """用户主动要求的一次压缩(网页按钮 / `compact_context` 工具)。

        ⚠️ **不加锁**:工具跑在 respond() 已持有的回合锁里;网页路由会自己拿锁。
           在这里再拿一次同一把文件锁会死锁(同一进程也不保证可重入)。
        """
        before_tokens = self._host._history_tokens()
        target_tokens = max(
            1, int(before_tokens * config.BUDGET_COMPACT_RETAIN_RATIO)
        )
        summary_id = await self._host.compact_once(via="manual")
        after_tokens = self._host._history_tokens()
        report = dict(self._host.last_compaction or {})
        if summary_id is not None:
            return {
                "ok": True,
                "status": "compacted",
                "summary_id": int(summary_id),
                "before_tokens": before_tokens,
                "after_tokens": after_tokens,
                "target_tokens": target_tokens,
                # 目标达不到时(最近几条原文必须留着)要如实告诉模型,别让它复述"只剩目标"。
                "target_reached": after_tokens <= int(target_tokens * 1.1),
                "start_seq": int(report.get("start_seq") or 0),
                "end_seq": int(report.get("end_seq") or 0),
                "note": "已压缩",
            }
        return {
            "ok": False,
            "status": str(report.get("status") or "nothing_to_compact"),
            "reason": str(report.get("reason") or ""),
            "before_tokens": before_tokens,
            "after_tokens": after_tokens,
            "target_tokens": target_tokens,
            "note": "没有压缩",
        }

    async def _maybe_compact(self) -> None:
        projection = self._host.last_projection
        if projection is None:
            return
        if projection.dropped_turns == 0 and not projection.needs_compaction:
            return
        await self._host.compact_once()

