"""Migration 34: economic-service long-task result delivery queue (D210).

Kept outside la/storage/migrations.py to respect the architecture line budget.
"""

from __future__ import annotations

MIGRATION_34_ASSISTANT_ECON_RESULTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS econ_pending_results (
        id               INTEGER PRIMARY KEY,
        econ_job_id      TEXT    NOT NULL UNIQUE,
        member_id        INTEGER,
        session_id       TEXT    NOT NULL,
        surface          TEXT    NOT NULL,
        question         TEXT    NOT NULL DEFAULT '',
        status           TEXT    NOT NULL DEFAULT 'pending'
                         CHECK (status IN ('pending', 'delivering', 'delivered')),
        job_status       TEXT    NOT NULL DEFAULT 'unknown'
                         CHECK (job_status IN ('unknown', 'queued', 'running', 'succeeded', 'failed')),
        attempts         INTEGER NOT NULL DEFAULT 0,
        history_seq      INTEGER,
        answer_text      TEXT    NOT NULL DEFAULT '',
        last_error       TEXT    NOT NULL DEFAULT '',
        created_at       TEXT    NOT NULL,
        claimed_at       TEXT,
        last_checked_at  TEXT,
        delivered_at     TEXT
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS idx_econ_pending_surface"
    " ON econ_pending_results(surface, status, id)",
    "CREATE INDEX IF NOT EXISTS idx_econ_pending_member"
    " ON econ_pending_results(member_id, status, id)",
)
