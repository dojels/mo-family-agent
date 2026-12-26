"""时间上下文:对话记录。

为什么要有这一层(见 D196):
    `conversation_history()` 以前把事件压成 `{role, content}`,事件上的
    `time / seq / via` 全被丢掉。之后每需要一个元数据,就只能往 content 上补 ——
    时间只是第一个受害者。

现在记录是**带时间的 TurnMessage**:UI、模型渲染器、计费/压缩各自消费它,
不再从字符串里找时间。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TurnMessage:
    """一条进入对话投影的消息。`at` 是**事件时间**(ISO8601,带偏移)。"""

    role: str                 # user | assistant
    content: str
    at: str = ""              # 为空 = 时间未知(导入的历史可能没有)
    seq: int = 0
    kind: str = "chat"        # chat | ask | wake
    reasoning: str = ""       # assistant 专用
