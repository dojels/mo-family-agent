"""错题卷回执:把"做完卷子发回来的一段文字"变成可落库的评分。

⭐ 为什么要有这个模块(2026-12-06 用户报的真机问题):
    互动卷末尾会生成一段「【错题卷回执】… 会了 N 道 / 忘了 M 道」让用户复制回微信。
    这段回执以前**只有计数**,没有"哪几道"——模型得自己用 quiz_find 找题、再逐题调
    quiz_write。2026-11-27 / 12-01 / 12-03 三次,模型都只回了一句"记好了/不用再安排",
    **一个写入工具都没调**;题目的到期日因此一直停在 11-27,推送天天都是同一批。

    这里的取舍:**能由代码认出来的事,不要让模型去猜**。回执是固定格式(由
    la/domain/study/templates/sheet.html.j2 生成),解析它不需要语言理解。
    新回执带一行「明细:28=会了,29=忘了」;老回执只有计数时,退回**当天那张卷子**
    的 data-unit(单元 id)反查题目 —— 卷子是产物,盘上就有。

⚠️ 不猜:计数与卷面题目数对不上、或明细里有不存在的题号,一律拒绝并说清原因。
   "记错一次"比"没记"更难查(用户会以为已经复习过,而系统还把它排在明天)。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: 回执第一行的固定抬头。桥接层靠它判断"这条消息要不要交给代码处理"。
HEADER = "【错题卷回执】"

#: 评分:与孩子端两个按钮一致(3=会了,1=忘了)。"未做"不落库。
RATING_OK = 3
RATING_AGAIN = 1

_DATE_RE = re.compile(r"【错题卷回执】\s*(\d{4}-\d{2}-\d{2})")
_OK_RE = re.compile(r"会了\s*(\d+)\s*道")
_NO_RE = re.compile(r"忘了\s*(\d+)\s*道")
_AGAIN_RE = re.compile(r"需要再讲的\s*[:：]?\s*第\s*([0-9、,，\s]+?)\s*题")
_DETAIL_RE = re.compile(r"明细\s*[:：]\s*([^\n]*)")
_PAIR_RE = re.compile(r"#?(\d+)\s*[=:：]\s*(会了|忘了|未做|3|1)")

_VERDICT_RATING = {"会了": RATING_OK, "忘了": RATING_AGAIN, "3": RATING_OK, "1": RATING_AGAIN}


@dataclass
class SheetReceipt:
    """一段回执解析出来的东西。**verdicts 为空 = 老格式,只有计数。**"""

    day: str = ""
    ok_count: int = 0
    no_count: int = 0
    #: 明细里标了「未做」的题数。**不落库**,只在回执里说清楚"这几道没记"。
    unanswered: int = 0
    again_positions: list[int] = field(default_factory=list)
    verdicts: dict[int, int] = field(default_factory=dict)
    who: str = ""
    raw: str = ""

    @property
    def legacy(self) -> bool:
        return not self.verdicts

    @property
    def answered(self) -> int:
        return self.ok_count + self.no_count


def looks_like_sheet_receipt(text: str) -> bool:
    """这条消息是不是错题卷回执(**只看抬头**,不做任何猜测)。"""
    return str(text or "").lstrip().startswith(HEADER)


def parse_sheet_receipt(text: str) -> SheetReceipt | None:
    """解析回执。不是回执就返回 None;是回执但字段不全也返回部分结果。

    ⚠️ 容忍微信把一行折成多行:所有正则都只认关键字,不依赖排版。
    """
    raw = str(text or "").strip()
    if not looks_like_sheet_receipt(raw):
        return None
    receipt = SheetReceipt(raw=raw)
    date = _DATE_RE.search(raw)
    if date:
        receipt.day = date.group(1)
    ok = _OK_RE.search(raw)
    if ok:
        receipt.ok_count = int(ok.group(1))
    no = _NO_RE.search(raw)
    if no:
        receipt.no_count = int(no.group(1))
    again = _AGAIN_RE.search(raw)
    if again:
        receipt.again_positions = [
            int(item) for item in re.findall(r"\d+", again.group(1))
        ]
    detail = _DETAIL_RE.search(raw)
    if detail:
        for problem_id, verdict in _PAIR_RE.findall(detail.group(1)):
            rating = _VERDICT_RATING.get(verdict)
            if rating is not None:
                receipt.verdicts[int(problem_id)] = rating
            elif verdict == "未做":
                receipt.unanswered += 1
    who = re.search(r"学生\s*[:：]\s*([^\n]+)", raw)
    if who:
        receipt.who = who.group(1).strip()
    return receipt


__all__ = [
    "HEADER",
    "RATING_AGAIN",
    "RATING_OK",
    "SheetReceipt",
    "looks_like_sheet_receipt",
    "parse_sheet_receipt",
]
