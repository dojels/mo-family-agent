"""错题域的领域错误类型（独立成模块，避免卡片/录入与服务层循环 import）。"""

from __future__ import annotations


class StudyError(RuntimeError):
    """错题域的领域错误。"""
