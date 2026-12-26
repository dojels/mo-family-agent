"""时间上下文:通用时间算术工具。

为什么是一个工具而不是每个场景加一个:
  * 任意两点之间"过了多久"是同一个运算,和具体业务无关;
  * 模型从历史前缀里能看见两个时刻,但日期减法经常错(尤其跨天/跨月);
  * 让模型只负责"选哪两个时刻",减法交给代码 —— 与"数字必须来自查询"同一条纪律。

⚠️ 只做算术,不猜时刻:解析不出来就报错,让它改成 YYYY-MM-DD HH:MM 或 now。
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from ..base import clock
from ..base.phases import PHASE_ANSWER
from .registry import RISK_LOW, ToolSpec


def build_time_tools(*, now_provider: Callable[[], datetime]) -> list[ToolSpec]:
    async def duration(params: dict) -> dict:
        current = now_provider()
        start = clock.parse_instant(str(params.get("from") or ""), now=current)
        end = clock.parse_instant(str(params.get("to") or "now"), now=current)
        if start is None or end is None:
            raise ValueError(
                "时刻格式应为 YYYY-MM-DD HH:MM 或带时区的 ISO8601,也接受 now"
            )
        delta = end - start
        if delta.total_seconds() < 0:
            raise ValueError("结束时刻早于开始时刻")
        return {
            "minutes": round(delta.total_seconds() / 60),
            "text": clock.humanize_delta(delta),
            "from": start.isoformat(timespec="seconds"),
            "to": end.isoformat(timespec="seconds"),
        }

    return [
        ToolSpec(
            name="duration",
            description=(
                "算两个时刻之间过了多久(代码计算,不要自己心算日期)。"
                "历史消息开头的 [YYYY-MM-DD HH:MM] 就是时刻;只给 from 时算到 now。"
                "⭐ 跨天、跨午夜都用它;返回 minutes 与人话文本。"
            ),
            phase=PHASE_ANSWER,
            risk=RISK_LOW,
            timeout_ms=1000,
            handler=duration,
            output_budget_tokens=200,
            writes=False,
            required=("from",),
            params={
                "type": "object",
                "properties": {
                    "from": {
                        "type": "string",
                        "description": "开始时刻,例如 2026-12-12 09:00(可带时区)",
                    },
                    "to": {
                        "type": "string",
                        "description": "结束时刻,默认 now",
                    },
                },
                "required": ["from"],
                "additionalProperties": False,
            },
        )
    ]
