"""迁移 12：把「聊天里自己定的独立提醒」归回它的主人（D218）。

背景：`schedules` 在迁移 7 之前没有收件人列；有了收件人之后，聊天里的
`schedule` 工具又没有传 `target_member_id` —— 于是「提醒我」落库为 NULL，
在家庭版里被当成「全家」，家人的账号也会收到。

本迁移只做两件**能证明归属**的事，不猜：

1. 聊天会话产生的 `schedule/change` 事件（带 `event=created`）里记着创建时的
   session_id；`member:<id>` 的会话 => 提醒该成员。网页表单创建的提醒不写这类
   事件，因此不会被误伤。
2. 迁移 7 落地**之前**创建的独立提醒：那时系统还没有「提醒谁」这个选项，
   只有管理员一个成员，所以它们本来就是管理员的。只补 target 仍为空的行。

显式选过「全部」的网页提醒（迁移 7 之后创建、无事件、target 为 NULL）保持不动。
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import datetime

#: 迁移 7（schedules.target_member_id）在 sys_schema_version 里的版本号。
SCHEDULE_TARGET_VERSION = 7
#: 迁移 7 之前唯一的成员（与迁移 8 的旧待办归属一致）。
LEGACY_ADMIN_MEMBER_ID = 1


def _moment(text: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


def _member_of_session(session_id: object) -> int | None:
    raw = str(session_id or "")
    prefix = "member:"
    if not raw.startswith(prefix):
        return None
    try:
        return int(raw[len(prefix):])
    except ValueError:
        return None


def _session_creators(conn: sqlite3.Connection) -> dict[str, int]:
    """schedule id -> 创建它的成员（取最早那条 created 事件）。"""
    owners: dict[str, int] = {}
    rows = conn.execute(
        "SELECT session_id, data FROM events WHERE type = 'schedule/change' ORDER BY rowid"
    ).fetchall()
    for row in rows:
        member = _member_of_session(row[0])
        if member is None:
            continue
        try:
            data = json.loads(row[1] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("event") != "created":
            continue
        schedule = data.get("schedule") or {}
        schedule_id = str(schedule.get("id") or "") if isinstance(schedule, dict) else ""
        if schedule_id and schedule_id not in owners:
            owners[schedule_id] = member
    return owners


def _memory_schedule_target_backfill(conn: sqlite3.Connection) -> None:
    creators = _session_creators(conn)
    row = conn.execute(
        "SELECT applied_at FROM sys_schema_version WHERE version = ?",
        (SCHEDULE_TARGET_VERSION,),
    ).fetchone()
    cutoff = _moment(row[0]) if row is not None else None
    candidates = conn.execute(
        "SELECT id, created_at FROM schedules"
        " WHERE target_member_id IS NULL AND todo_id IS NULL"
    ).fetchall()
    for schedule_id, created_at in candidates:
        target = creators.get(str(schedule_id))
        if target is None and cutoff is not None:
            created = _moment(created_at)
            if (
                created is not None
                and created.tzinfo is not None
                and cutoff.tzinfo is not None
                and created < cutoff
            ):
                target = LEGACY_ADMIN_MEMBER_ID
        if target is None:
            continue
        conn.execute(
            "UPDATE schedules SET target_member_id = ?"
            " WHERE id = ? AND target_member_id IS NULL AND todo_id IS NULL",
            (int(target), str(schedule_id)),
        )


MIGRATION_12_MEMORY_REMINDER_TARGET: tuple[
    Callable[[sqlite3.Connection], None], ...
] = (_memory_schedule_target_backfill,)
