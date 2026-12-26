"""时间小工具:全项目**一处**实现的 UTC 时间戳与 ISO 解析。

以前 _utc_now() 在 7 个模块里各写一遍、parse_iso() 有两份逐字相同的拷贝。
它们看着无害,但漂移一次就是"一半表存秒级、一半存微秒级",排序与去重都会错。
放 base/ 是因为它是叶子层,谁都能 import,不会造成新的分层倒挂。

⭐ D196 起这里还负责"给模型/UI 看的时间格式"与"时刻解析":
   * display_time —— 历史消息前缀 / UI <time> 的唯一格式;
   * parse_instant —— duration 工具解析时刻(支持 now);
   * humanize_delta —— 代码算好的"37 分钟",不让模型做日期减法。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

#: 历史消息前缀与 UI 时间标签的唯一格式。改这里 = 改所有消费者。
DISPLAY_FORMAT = "%Y-%m-%d %H:%M"


def utc_now_iso() -> str:
    """UTC 时间戳(秒级,带 +00:00)。数据库里所有 *_at 的默认写法。"""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(text: str | None) -> datetime | None:
    """宽松解析 ISO8601;空串/坏格式一律返回 None(调用方自己决定怎么降级)。"""
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).strip())
    except ValueError:
        return None


def display_time(value: str | datetime | None, fmt: str = DISPLAY_FORMAT) -> str:
    """把事件时间格式化成给模型/UI 看的短格式;解析不了返回空串(宁可不标,也不猜)。"""
    if isinstance(value, datetime):
        return value.strftime(fmt)
    moment = parse_iso(value)
    return moment.strftime(fmt) if moment else ""


def parse_instant(text: str, *, now: datetime) -> datetime | None:
    """解析一个"时刻"。支持 now / ISO8601 / YYYY-MM-DD HH:MM;无时区按 now 的时区。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.lower() in ("now", "现在", "此刻"):
        return now
    moment = parse_iso(raw)
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=now.tzinfo)
    return moment


def humanize_delta(delta: timedelta) -> str:
    """人话时长:不到 1 分钟 / 37 分钟 / 1 小时 5 分钟 / 3 天 2 小时。"""
    seconds = int(abs(delta.total_seconds()))
    if seconds < 60:
        return "不到 1 分钟"
    minutes = seconds // 60
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(str(days) + " 天")
    if hours:
        parts.append(str(hours) + " 小时")
    if mins and not days:
        parts.append(str(mins) + " 分钟")
    if not parts:
        parts.append(str(minutes) + " 分钟")
    return " ".join(parts)
