"""抽取结果的磁盘缓存(2026-12-03,D193)。

为什么要有它:PDF / 扫描件的抽取(尤其 OCR)一次几秒到几十秒、还按页花钱,而"翻页"
意味着同一份文件要被读很多次。缓存一次,后面按行翻页只是读本地文本。

键 = 源文件字节的 sha256。内容变一个字节,缓存就换一份 —— 不会读到旧内容。
⚠️ 缓存不该成为第二份"事实源":读不到缓存就重新抽;写不进缓存也照常返回。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from .. import config
from .extract import Extracted, extract_text


def cache_dir() -> Path:
    """缓存目录跟着 data/ 走(测试里 config.DATA_DIR 被改,这里自然跟着改)。"""
    return Path(config.DATA_DIR) / "cache" / "extract"


def cache_key(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:40]


def _prune(directory: Path) -> None:
    """顺手清掉过期缓存。**失败一律吞掉** —— 清理不该影响读文件。"""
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


def cached_extract(data: bytes, *, name: str = "", ocr: object = None) -> tuple[Extracted, bool]:
    """返回 (抽取结果, 是否命中缓存)。

    ⚠️ **失败也缓存**:一份扫描件如果没有文字层、又没配 OCR key,每次重读都去撞同一堵墙,
    OCR 还会重复花钱。缓存里连同 note(为什么读不出)一起存。
    """
    directory = cache_dir()
    path = directory / (cache_key(data) + ".json")
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("text"), str):
            return (
                Extracted(
                    kind=str(loaded.get("kind") or ""),
                    text=loaded["text"],
                    note=str(loaded.get("note") or ""),
                ),
                True,
            )
    except (OSError, ValueError):
        pass          # 没缓存 / 缓存坏了 —— 都重新抽
    extracted = extract_text(data, name=name, ocr=ocr, limit=config.EXTRACT_CACHE_LIMIT)
    try:
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {"kind": extracted.kind, "text": extracted.text, "note": extracted.note},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        _prune(directory)
    except OSError:
        pass          # 缓存写不进去,不该让"读这份文件"失败
    return extracted, False
