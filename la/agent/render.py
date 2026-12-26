"""时间上下文:模型视图的**唯一**渲染器。

规则(见 D196):
  * 历史里只放**不可变量**:user 消息前拼 `[YYYY-MM-DD HH:MM]`(来自事件时间);
  * 派生量(距上条/距今/时长)绝不写进历史 —— 它们只出现在运行时尾部或查询结果;
  * 输出**只含 API 字段**。`llm/client.py` 会把 message 的所有键原样转发,
    多一个 `seq` 就可能被服务端拒绝。
"""

from __future__ import annotations

from typing import Any, Sequence

from .. import config
from ..base import clock
from .message import TurnMessage


def render_for_model(
    records: Sequence[TurnMessage], *, with_time: bool | None = None
) -> list[dict[str, Any]]:
    """把记录渲染成发往模型的 messages。纯函数:同一批记录永远同一串字节。"""
    enabled = config.HISTORY_TIME_ENABLED if with_time is None else bool(with_time)
    out: list[dict[str, Any]] = []
    for record in records:
        content = record.content
        if enabled and record.role == "user" and record.at:
            stamp = clock.display_time(record.at)
            if stamp:
                content = "[" + stamp + "] " + content
        message: dict[str, Any] = {"role": record.role, "content": content}
        if (
            record.role == "assistant"
            and record.reasoning
            and config.REPLAY_HISTORY_REASONING
        ):
            message["reasoning_content"] = record.reasoning
        out.append(message)
    return out
