"""Economic-service long-task registration wired into the main assistant.

The tool handler itself has no storage dependency; tool_catalog injects this
callback so a 202 from the service can be recorded against the current
member/session/surface without growing MemorySession.
"""

from __future__ import annotations

from typing import Any

from ..domain.econ_results import EconResultStore
from ..storage import db


def register_econ_pending(host: Any, job_id: str, question: str) -> int:
    conn = db.connect_assistant()
    try:
        return EconResultStore(conn).enqueue(
            job_id=job_id,
            member_id=getattr(host, "member_id", None),
            session_id=str(getattr(host, "session_id", "") or ""),
            surface=str(getattr(host, "surface", "") or ""),
            question=question,
        )
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
