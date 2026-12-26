"""时间上下文:进行中的区间工具(start / stop / list)。

一个工具、三个动作,而不是三种工具:
  * start —— 用户说"开始 X / 帮我计时 X";
  * stop  —— 用户说"X 完了 / 结束 / 停止";
  * list  —— 模型不确定时自己看(通常运行时已经给了,不需要额外调)。
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from .. import config
from ..base import clock
from ..base.phases import PHASE_ANSWER
from ..tasks.intervals import IntervalStore
from .registry import RISK_LOW, ToolSpec


def build_interval_tools(
    *, store: IntervalStore, now_provider: Callable[[], datetime]
) -> list[ToolSpec]:
    async def interval(params: dict) -> dict:
        if not config.INTERVAL_ENABLED:
            return {
                "ok": False,
                "action": str(params.get("action") or ""),
                "note": "区间追踪未启用(LA_INTERVAL=0);不要编一个开始时间,直接回答或问用户。",
            }
        action = str(params.get("action") or "list").strip().lower()
        current = now_provider()
        if action == "start":
            item = store.open(
                str(params.get("label") or ""),
                kind=str(params.get("kind") or "activity"),
                time=current.isoformat(timespec="seconds"),
            )
            return {
                "ok": True,
                "action": "start",
                "id": item.id,
                "label": item.label,
                "opened_at": item.opened_at,
                "note": "已开始;结束的时候用 interval(action=\"stop\", label=\""
                        + item.label + "\")。",
            }
        if action == "stop":
            wanted = str(params.get("label") or "").strip()
            opened = store.open_items()
            if wanted and not any(item.label == wanted for item in opened):
                return {
                    "ok": False,
                    "action": "stop",
                    "note": "没有叫「" + wanted + "」的进行中区间;不要编一个开始时间。",
                }
            closed = store.close(
                wanted or None,
                note=str(params.get("note") or ""),
                time=current.isoformat(timespec="seconds"),
            )
            if closed is None:
                return {
                    "ok": False,
                    "action": "stop",
                    "note": "现在没有进行中的事;不要编一个开始时间。",
                }
            payload = closed.as_dict()
            payload.update({"ok": True, "action": "stop"})
            return payload
        items = store.open_items()
        return {
            "ok": True,
            "action": "list",
            "count": len(items),
            "items": [item.as_dict(current) for item in items],
        }

    return [
        ToolSpec(
            name="interval",
            description=(
                "进行中的事:start 开一个区间,stop 结束并返回时长,list 看现在有哪些。"
                "⭐ 只有用户明确说「开始 X / 帮我计时」才 start;说「X 完了 / 结束」才 stop。"
                "只是随口提到某件事,不要自动开计时。"
            ),
            phase=PHASE_ANSWER,
            risk=RISK_LOW,
            timeout_ms=1000,
            handler=interval,
            output_budget_tokens=300,
            writes=True,
            required=("action",),
            params={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "stop", "list"],
                        "description": "start / stop / list",
                    },
                    "label": {
                        "type": "string",
                        "description": "名字,例如 步行 / 做饭 / 开会;stop 不填就关最近那个",
                    },
                    "kind": {
                        "type": "string",
                        "description": "可选分类,默认 activity",
                    },
                    "note": {
                        "type": "string",
                        "description": "stop 时的备注(可选)",
                    },
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        )
    ]
