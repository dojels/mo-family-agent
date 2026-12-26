"""健康域的领域错误类型（独立模块，避免查询与服务互相 import）。"""

from __future__ import annotations


class HealthError(RuntimeError):
    """健康域的领域错误。"""
