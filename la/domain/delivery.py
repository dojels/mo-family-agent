"""交付物的"同一份东西"判据。

通道层(微信/Web/CLI)只负责把产物交给用户，不该知道 html_page 的版本命名、
也不该各自实现一遍"只发最后一版"。这个模块把判据放在领域层：

* 同一网页(同一 title)的 create/patch 是同一交付物的不同版本；
* 同名的重写、带 -v2/-v3/(2) 后缀的新名字也是同一交付物；
* 名字不同的文件仍是不同交付物，不能互相吞掉。

为什么不能只看 artifact_id：html_page 每次 patch 都生成新 id，但它们交付的是同一页。
为什么不能只看文件名：同一页的 v1/v2/v3 名字不同，而 artifact_write 反复写同一个名字时
名字又相同。两条都要认。
"""

from __future__ import annotations

import re
from typing import Any

_VERSION_SUFFIX = re.compile(r"(?:[-_ ]v\d+|\(\d+\))$", re.IGNORECASE)


def delivery_key(artifact: Any, name: str = "") -> str:
    """返回一份交付物的稳定分组 key。

    artifact 需要有 meta / label / name / id 属性(Artifact 或测试替身均可)。
    name 是回执里记录的交付名；空时退回 artifact.name。
    """
    meta = getattr(artifact, "meta", None) or {}
    if str(meta.get("generator") or "") == "html_page":
        title = str(meta.get("title") or getattr(artifact, "label", "") or "").strip()
        if title:
            return "page:" + title.casefold()

    display = str(name or getattr(artifact, "name", "") or "").strip()
    if not display:
        return "id:" + str(getattr(artifact, "id", ""))
    if "." in display:
        stem, suffix = display.rsplit(".", 1)
    else:
        stem, suffix = display, ""
    stem = _VERSION_SUFFIX.sub("", stem).strip()
    return "name:" + (stem + ("." + suffix if suffix else "")).casefold()
