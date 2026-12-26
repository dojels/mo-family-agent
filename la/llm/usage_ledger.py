"""统一 token 账本:任何一次模型调用都能把用量落成一条 `llm/usage`。

D136 起,只有**主对话循环**和**补一轮**写了 token 账;看图、拍题识别、摘要、
子代理、事实裁决这些调用同样花钱,却一条都没记 —— 报表因此比真实账单低一截
(D195 实测:一周内 image_view 41 次、照片回执 23 条,全部无账)。

这一层只做两件事:
  1. `usage_payload()` 把一份 Usage + 来源折叠成事件 payload(**唯一口径**);
  2. `record_usage()` 把它写进 store —— 写失败只吞掉自己,观测不该把回复链带崩。

⚠️ 怎么接:客户端有一个可选的 `usage_sink`(Session 构造时挂上),
   每次 `client.chat(..., usage_source=...)` 成功后由客户端回调这里。
   **只有显式给了 `usage_source` 的调用才记账** —— 主循环/补一轮仍走它们
   自己的 store.append(带 step/tools_sent),不会重复记两笔。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

# -- 来源标签 ---------------------------------------------------------------
# 写进事件,报表按它分组。加新来源只改这一处,别在调用点写裸字符串。
SOURCE_CHAT = "chat"
SOURCE_REPAIR = "repair"
SOURCE_FALLBACK = "fallback"
SOURCE_VISION = "vision"
SOURCE_INTAKE = "intake"
SOURCE_SOLVE = "solve"
SOURCE_SUMMARY = "summary"
SOURCE_SUBAGENT = "subagent"
SOURCE_FINANCE = "finance"
SOURCE_ADJUDICATE = "adjudicate"

#: 面板上给人看的名字;报表按这个顺序列,未知来源原样显示。
SOURCE_LABELS: dict[str, str] = {
    SOURCE_CHAT: "主对话",
    SOURCE_REPAIR: "补一轮",
    SOURCE_FALLBACK: "轮数用尽兜底",
    SOURCE_VISION: "看图 / 页面截图",
    SOURCE_INTAKE: "拍题识别 / 补拍",
    SOURCE_SOLVE: "独立解题",
    SOURCE_SUMMARY: "记忆摘要",
    SOURCE_SUBAGENT: "子代理",
    SOURCE_FINANCE: "经济智能体",
    SOURCE_ADJUDICATE: "事实裁决",
}
#: D195 之前的事件没有 source 字段,报表不能把它们混进任何一类。
SOURCE_UNKNOWN = ""
SOURCE_UNKNOWN_LABEL = "未标注(D195 之前的旧账)"
SOURCE_ORDER: tuple[str, ...] = (
    SOURCE_CHAT, SOURCE_REPAIR, SOURCE_FALLBACK, SOURCE_VISION, SOURCE_INTAKE,
    SOURCE_SOLVE, SOURCE_SUMMARY, SOURCE_SUBAGENT, SOURCE_FINANCE, SOURCE_ADJUDICATE,
)

#: 客户端回调签名:一份 usage + 一段元数据(含 source/model/finish_reason/step…)。
UsageSink = Callable[[Any, Mapping[str, Any]], None]


def source_label(source: Any) -> str:
    """来源标签 -> 面板上的名字(空的旧账有单独一句,不假装是主对话)。"""
    key = str(source or "").strip()
    if not key:
        return SOURCE_UNKNOWN_LABEL
    return SOURCE_LABELS.get(key, key)


def _count(value: Any) -> int:
    """usage 里的计数一律当非负整数处理(缺省/脏值都算 0,不猜)。"""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def usage_payload(usage: Any, meta: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """一份调用用量 -> `llm/usage` 的事件 body。

    ⚠️ `completion_tokens` **已经包含** `reasoning_tokens`(实机核过:
       completion=77、reasoning=64、正文≈13)。reasoning 只作明细,任何地方都别再相加。
    """
    extra = dict(meta or {})
    return {
        "step": extra.get("step", ""),
        "tools_sent": bool(extra.get("tools_sent", False)),
        # D195:来源与模型 —— 报表靠它把"主对话"和"看图/摘要"分开,不再一笔糊涂账。
        "source": str(extra.get("source") or SOURCE_CHAT),
        "model": str(extra.get("model") or ""),
        "prompt_tokens": _count(getattr(usage, "prompt_tokens", 0)),
        "completion_tokens": _count(getattr(usage, "completion_tokens", 0)),
        "total_tokens": _count(getattr(usage, "total_tokens", 0)),
        "cache_hit_tokens": _count(getattr(usage, "cache_hit_tokens", 0)),
        "cache_miss_tokens": _count(getattr(usage, "cache_miss_tokens", 0)),
        "reasoning_tokens": _count(getattr(usage, "reasoning_tokens", 0)),
        "finish_reason": str(extra.get("finish_reason") or ""),
    }


def record_usage(
    store: Any,
    session_id: str,
    usage: Any,
    meta: Mapping[str, Any] | None = None,
) -> None:
    """把一次调用的用量写进事件日志。

    ⚠️ 写失败**只吞掉自己**:报表是观测,不该把回复链带崩(与 D136 同一条纪律)。
    """
    if store is None:
        return
    try:
        store.append(str(session_id), "llm/usage", usage_payload(usage, meta))
    except Exception:  # noqa: BLE001 - 账落不进去不影响这次调用本身
        pass


__all__ = [
    "SOURCE_ADJUDICATE",
    "SOURCE_CHAT",
    "SOURCE_FALLBACK",
    "SOURCE_INTAKE",
    "SOURCE_LABELS",
    "SOURCE_ORDER",
    "SOURCE_REPAIR",
    "SOURCE_SOLVE",
    "SOURCE_SUBAGENT",
    "SOURCE_FINANCE",
    "SOURCE_SUMMARY",
    "SOURCE_UNKNOWN",
    "SOURCE_UNKNOWN_LABEL",
    "SOURCE_VISION",
    "UsageSink",
    "record_usage",
    "source_label",
    "usage_payload",
]
