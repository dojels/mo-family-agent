"""工具结果的内联预算 + 超大结果落盘取回(2026-12-03,D193;照 DSH 的 spill)。

**以前**:任何工具结果超过 4,000 字符,就被换成 "{truncated, preview: 前 3600 字}" ——
尾巴(页脚、"原文共 N 字"、OCR 说明)全丢,全文也没有任何地方可以取回。
用户那份 40 页 PDF 就是这么卡住的:它只能承认"翻不过去"。

**现在**:头尾各留一段(页脚一定在),全文写到 data/spill/ 下,并把路径和续读方法
一起交给模型 —— "被截断"不再是终点,只是"要再读一次文件"。

⚠️ 落盘写的是**脱敏之后**的结果(registry 已经处理过),不会把身份证/卡号带到盘上。
⚠️ 落盘失败不算工具失败:退回"头+尾内联",hint 里如实说全文没存下来。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .. import config

#: 包装字段(head/tail 之外的 key、hint)预留多少字符
ENVELOPE_RESERVE = 420


def spill_dir(session_id: str) -> Path:
    safe = "".join(
        ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(session_id or "session")
    )[:60]
    return Path(config.DATA_DIR) / "spill" / (safe or "session")


def _prune(directory: Path) -> None:
    cutoff = time.time() - max(int(config.RESULT_FILE_TTL_DAYS), 1) * 86400
    try:
        entries = list(directory.glob("*.json"))
    except OSError:
        return
    for path in entries:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
        except OSError:
            continue


def save_spill(session_id: str, tool: str, text: str) -> Path | None:
    """把完整结果写到 spill 文件,返回路径;写不进去返回 None(调用方如实说)。"""
    directory = spill_dir(session_id)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    safe_tool = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (tool or "tool"))
    path = directory / (time.strftime("%Y%m%d-%H%M%S") + "-" + safe_tool + ".txt")
    data = text.encode("utf-8")
    truncated = False
    if len(data) > config.SPILL_MAX_BYTES:
        data = data[: config.SPILL_MAX_BYTES]
        truncated = True
    try:
        path.write_bytes(data)
    except OSError:
        return None
    if truncated:
        try:
            with path.open("ab") as handle:
                handle.write("\n\n[... spill file hit the size limit; the rest was not saved]".encode("utf-8"))
        except OSError:
            pass
    _prune(directory)
    return path


def inline_tool_result(tool: str, payload: Any, *, session_id: str) -> str:
    """把一次工具结果变成**要发给模型的那段字符串**。

    预算内原样给;超预算:头尾各留一段 + 全文落盘 + 路径与续读提示。
    """
    # ⚠️ 字符串型结果**不要再包一层 JSON**:模型要读的是正文,不是带 \n 转义的字符串。
    #    包起来还会让 spill 文件变成"一整行",按行翻页就翻不动了(2026-12-03 实测)。
    if isinstance(payload, str):
        encoded = payload or "(空结果)"
    else:
        encoded = json.dumps(payload, ensure_ascii=False, default=str)
    budget = int(
        config.TOOL_RESULT_MAX_CHARS_BY_TOOL.get(tool, config.TOOL_RESULT_MAX_CHARS)
    )
    if len(encoded) <= budget:
        return encoded
    keep = max(budget - ENVELOPE_RESERVE, 200)
    head_chars = int(keep * 0.55)
    tail_chars = int(keep * 0.35)
    head = encoded[:head_chars]
    tail = encoded[-tail_chars:]
    body: dict[str, Any] = {
        "truncated": True,
        "original_chars": len(encoded),
        "omitted_chars": len(encoded) - len(head) - len(tail),
        "preview_head": head,
        "preview_tail": tail,
    }
    path = save_spill(session_id, tool, encoded)
    if path is not None:
        body["full_result_path"] = str(path)
        body["hint"] = (
            "完整结果已存到 full_result_path。要后面的内容就用 "
            "file(action=read, path=<full_result_path>, offset=<行号>) 分段读;"
            "要找某个词就直接搜那个文件。不要只说「被截断了」。"
        )
    else:
        body["hint"] = "结果太大且没能落盘 —— 需要更多内容就分段读源文件(offset/limit)。"
    return json.dumps(body, ensure_ascii=False)
