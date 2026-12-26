"""记账域的领域错误类型（独立模块，供服务与查询共用）。"""

from __future__ import annotations


class LedgerError(RuntimeError):
    """记账域的领域错误(会变成 HTTP 400 / 工具的可操作错误信息)。"""
