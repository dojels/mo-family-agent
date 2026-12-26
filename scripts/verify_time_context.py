"""时间上下文验收(D196,离线、零成本):记录 / 渲染 / 运行时 / duration / 区间。

为什么要有这个脚本:
  * 测试套件管"每条规则不回归",这个脚本管"整条链路按真实装配跑一遍"——
    投影、计费、运行时、工具四层都走同一个 MemorySession;
  * 改完时间前缀、duration、区间之后,跑一遍就能看出"模型到底看到了什么"。

运行:
    .venv/Scripts/python.exe scripts/verify_time_context.py
"""
from __future__ import annotations

import asyncio
import dataclasses
import sys
import tempfile
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.dont_write_bytecode = True

from la import config  # noqa: E402
from la.agent.message import TurnMessage  # noqa: E402
from la.agent.prompts import build_runtime_context  # noqa: E402
from la.agent.render import render_for_model  # noqa: E402
from la.agent.session import MemorySession  # noqa: E402
from la.llm.fake import FakeClient  # noqa: E402
from la.memory.store import MemoryStore  # noqa: E402
from la.storage import db  # noqa: E402
from la.storage.migrations import MIGRATIONS_MEMORY  # noqa: E402
from la.ui.cli import configure_stdio  # noqa: E402

configure_stdio()

PASS = 0
FAIL = 0


def check(label: str, ok: bool) -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  PASS  " + label)
    else:
        FAIL += 1
        print("  FAIL  " + label)


def settings() -> config.Settings:
    return dataclasses.replace(
        config.get_settings(reload=True), provider="fake", session_id="verify-time"
    )


async def main() -> None:
    print("D196 时间上下文验收(离线)")
    records = [
        TurnMessage("user", "开始步行", at="2026-12-12T09:00:00+08:00", seq=1),
        TurnMessage("assistant", "好", at="2026-12-12T09:00:05+08:00", seq=2),
    ]
    messages = render_for_model(records)
    check("user 消息带绝对时间", messages[0]["content"] == "[2026-12-12 09:00] 开始步行")
    check("assistant 消息不带时间", messages[1]["content"] == "好")
    check(
        "元数据不泄漏到 API 字段",
        all(set(m) <= {"role", "content", "reasoning_content"} for m in messages),
    )

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        root = Path(tmp)
        conn = db.connect(root / "memory.db")
        db.migrate(conn, MIGRATIONS_MEMORY)
        store = MemoryStore(conn, archive_dir=root / "archive")
        session = MemorySession(FakeClient(), settings(), store=store, session_id="verify-time")
        session.start()

        # ---- 中间有消息的 40 分钟:两个锚点由模型选,代码相减 ----
        store.append("verify-time", "user/message", {"text": "开始步行"},
                     time="2026-12-12T09:00:00+08:00")
        for index in range(3):
            store.append("verify-time", "assistant/message", {"text": "中间第 %d 条" % index},
                         time="2026-12-12T09:10:00+08:00")
        store.append("verify-time", "user/message", {"text": "走完了"},
                     time="2026-12-12T09:40:00+08:00")

        spec = next(s for s in session.registry.specs() if s.name == "duration")
        result = await spec.handler(
            {"from": "2026-12-12 09:00", "to": "2026-12-12 09:40"}
        )
        check("duration 在中间有消息时仍算 40 分钟", result["minutes"] == 40)
        check("duration 返回人话时长", result["text"] == "40 分钟")

        projection = session._build_projection(session.conversation_history(), "", "")
        history_text = "\n".join(
            str(m.get("content") or "")
            for m in projection.messages
            if m.get("role") == "user"
        )
        check("投影里两个锚点都可见",
              "[2026-12-12 09:00] 开始步行" in history_text
              and "[2026-12-12 09:40] 走完了" in history_text)
        check("计费与投影同一条公式",
              session._history_tokens() ==
              config.estimate_messages_tokens(render_for_model(session.conversation_history())))

        # ---- 运行时"距上一条"来自事件库 ----
        session._prev_user_at = store.last_user_at("verify-time")
        runtime = build_runtime_context(
            settings(), turn=2, prev_user_at=session._prev_user_at
        )
        check("运行时带距上一条用户消息", "距上一条用户消息:" in runtime)

        # ---- 区间:开始 → 重启 → 仍在 ----
        store.append("verify-time", "interval/open", {"label": "步行"},
                     time="2026-12-12T09:00:00+08:00")
        restarted = MemorySession(FakeClient(), settings(), store=store, session_id="verify-time")
        restarted.start()
        check("区间在重启后仍能看到",
              [item.label for item in restarted.intervals.open_items()] == ["步行"])
        runtime = build_runtime_context(
            settings(), turn=2, open_intervals=restarted.intervals.open_items()
        )
        check("运行时渲染进行中", "进行中: 步行" in runtime)

        # ---- 历史字节稳定(前缀缓存的前提) ----
        first = session._build_projection(session.conversation_history(), "", "")
        store.append("verify-time", "user/message", {"text": "又一句"},
                     time="2026-12-12T10:00:00+08:00")
        second = session._build_projection(session.conversation_history(), "", "")
        check("已存在消息的渲染字节不变",
              first.messages[1]["content"] == second.messages[1]["content"])

        conn.close()

    print()
    print("通过 " + str(PASS) + " / 失败 " + str(FAIL))
    if FAIL:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
