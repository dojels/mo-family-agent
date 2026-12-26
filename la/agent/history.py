"""对话历史的只读视图。

事件 → 模型消息的转换规则只在这里,MemorySession 与网页聊天页共用。
抽出来的直接收益:聊天页只需要读历史,不必为了读历史装配一套完整会话
(46 个工具、模型客户端、领域服务)。压缩仍复用同一个转换函数,口径不变。
"""

from __future__ import annotations

from typing import Any

from .message import TurnMessage

CONVERSATION_EVENT_TYPES = ("user/message", "assistant/message")


def record_from_event(event: Any) -> TurnMessage | None:
    """事件 -> 对话记录。时间 / 序号 / 来源都带上,不再在投影边界丢掉。"""
    if event.type not in CONVERSATION_EVENT_TYPES:
        return None
    data = event.data or {}
    via = str(data.get("via") or "")
    kind = "wake" if via == "wake" else ("ask" if via == "ask" else "chat")
    if event.type == "user/message":
        return TurnMessage(
            role="user",
            content=str(data.get("text") or ""),
            at=str(event.time or ""),
            seq=int(event.seq or 0),
            kind=kind,
        )
    return TurnMessage(
        role="assistant",
        content=str(data.get("text") or ""),
        at=str(event.time or ""),
        seq=int(event.seq or 0),
        kind=kind,
        # 跨轮思维链默认不回传(config.REPLAY_HISTORY_REASONING):API 只要求
        # 轮内那条带字段;是否渲染由 render_for_model 统一决定。
        reasoning=str(data.get("reasoning") or ""),
    )


def read_conversation_history(
    store: Any, session_id: str, *, include_wake: bool = True
) -> list[TurnMessage]:
    """未被压缩区间覆盖的对话记录,按序号排列。

    include_wake=False 只给网页聊天时间线:唤醒那一轮不进普通聊天,
    但模型自己读历史时仍看得见。
    """
    ranges = store.compacted_ranges(session_id)

    def compacted(seq: int) -> bool:
        return any(start <= seq <= end for start, end in ranges)

    history: list[TurnMessage] = []
    for event in store.events(session_id, types=CONVERSATION_EVENT_TYPES):
        if compacted(event.seq):
            continue
        if not include_wake and (event.data or {}).get("via") == "wake":
            continue
        record = record_from_event(event)
        if record is not None:
            history.append(record)
    return history
