"""时间上下文:进行中的区间(开始 / 结束)。

为什么不是"每种活动一个计时器":
  * 步行、做饭、通勤、开会、学习……形状完全一样:一个 label + 一个开始时刻 + 一个结束时刻;
  * 所以只存**区间事件**,由 IntervalStore 折叠出"现在还在进行的有哪些";
  * 它是状态,不是聊过的内容(surface=False),压缩不会把它折进摘要;
  * 重启后从事件重放,不依赖进程内变量。

⚠️ 不做自动过期:超过 INTERVAL_MAX_HOURS 只在运行时标"可能忘了停",
   绝不替用户改数据(同"他说了才算"的口径)。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .. import config
from ..base import clock

EVENT_OPEN = "interval/open"
EVENT_CLOSE = "interval/close"


@dataclass(frozen=True)
class OpenInterval:
    id: int
    label: str
    kind: str
    opened_at: str

    def elapsed(self, now: datetime) -> timedelta:
        start = clock.parse_iso(self.opened_at)
        if start is None:
            return timedelta(0)
        if start.tzinfo is None:
            start = start.replace(tzinfo=now.tzinfo)
        return now - start

    def as_dict(self, now: datetime) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "kind": self.kind,
            "opened_at": self.opened_at,
            "elapsed_minutes": round(self.elapsed(now).total_seconds() / 60),
        }

    def runtime_line(self, now: datetime) -> str:
        elapsed = self.elapsed(now)
        line = (
            "进行中: " + self.label
            + "(" + clock.display_time(self.opened_at) + " 开始,已 "
            + clock.humanize_delta(elapsed) + ")"
        )
        if elapsed.total_seconds() > config.INTERVAL_MAX_HOURS * 3600:
            line += "(可能忘了停)"
        return line


@dataclass(frozen=True)
class ClosedInterval:
    id: int
    label: str
    opened_at: str
    closed_at: str

    def duration(self) -> timedelta:
        start = clock.parse_iso(self.opened_at)
        end = clock.parse_iso(self.closed_at)
        if start is None or end is None:
            return timedelta(0)
        if start.tzinfo is None and end.tzinfo is not None:
            start = start.replace(tzinfo=end.tzinfo)
        if end.tzinfo is None and start.tzinfo is not None:
            end = end.replace(tzinfo=start.tzinfo)
        return end - start

    def as_dict(self) -> dict[str, Any]:
        delta = self.duration()
        return {
            "id": self.id,
            "label": self.label,
            "opened_at": self.opened_at,
            "closed_at": self.closed_at,
            "minutes": round(delta.total_seconds() / 60),
            "text": clock.humanize_delta(delta),
        }


class IntervalStore:
    """事件折叠:open 记一条,close 记一条;当前打开的那些 = 扫一遍事件。"""

    def __init__(self, store, *, session_id: str) -> None:
        self.store = store
        self.session_id = session_id

    def _events(self) -> list[Any]:
        # 区间只关心两种事件;在 SQL 层过滤,避免每轮为这段提示解码整本会话。
        return self.store.events(
            self.session_id, types=(EVENT_OPEN, EVENT_CLOSE)
        )

    def open_items(self) -> list[OpenInterval]:
        opened: dict[int, OpenInterval] = {}
        for event in self._events():
            data = event.data or {}
            if event.type == EVENT_OPEN:
                opened[int(event.seq)] = OpenInterval(
                    id=int(event.seq),
                    label=str(data.get("label") or "").strip() or "未命名",
                    kind=str(data.get("kind") or "activity"),
                    opened_at=str(event.time or ""),
                )
            else:
                opened.pop(int(data.get("id") or -1), None)
        return sorted(opened.values(), key=lambda item: item.id)

    def open(
        self, label: str, *, kind: str = "activity", time: str | None = None
    ) -> OpenInterval:
        name = str(label or "").strip()
        if not name:
            raise ValueError("需要给一个名字,例如 步行 / 做饭 / 开会")
        for item in self.open_items():
            if item.label == name:
                return item  # 幂等:已经在进行,不重复开
        event = self.store.append(
            self.session_id, EVENT_OPEN,
            {"label": name, "kind": str(kind or "activity")},
            time=time,
        )
        return OpenInterval(
            id=int(event.seq), label=name, kind=str(kind or "activity"),
            opened_at=str(event.time or ""),
        )

    def close(
        self, label: str | None = None, *, note: str = "", time: str | None = None
    ) -> ClosedInterval | None:
        items = self.open_items()
        if not items:
            return None
        name = str(label or "").strip()
        if name:
            matched = [item for item in items if item.label == name]
            target = matched[-1] if matched else None
        else:
            target = items[-1]
        if target is None:
            return None
        event = self.store.append(
            self.session_id,
            EVENT_CLOSE,
            {"id": target.id, "label": target.label, "note": str(note or "")[:200]},
            time=time,
        )
        return ClosedInterval(
            id=target.id, label=target.label, opened_at=target.opened_at,
            closed_at=str(event.time or ""),
        )
