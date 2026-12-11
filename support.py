"""Support tables, settings, and demo accounts for LibDesk.

Kept separate from ``seed.py`` so the Flask app can add the support tables to
an existing database without rebuilding the demo data.
"""

from __future__ import annotations

import sqlite3

from werkzeug.security import generate_password_hash

DEFAULT_SETTINGS = {
    "library_name": "LibDesk Library",
    "default_loan_days": "14",
    "fine_per_day": "5.00",
    "academic_year": "2025-2026",
    "semester": "Second Semester",
    "announcement": (
        "Welcome back! Overdue items can be returned at the circulation desk."
    ),
}

# username, password, role, member_id, display_name
DEFAULT_USERS = [
    ("librarian", "library123", "librarian", None, "Elena Vargas"),
    ("student", "student123", "student", 1, "Alicia Ramos"),
]

SUPPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id           INTEGER PRIMARY KEY,
    username     TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role         TEXT NOT NULL CHECK (role IN ('librarian', 'student')),
    member_id    INTEGER REFERENCES members(id) ON DELETE SET NULL,
    display_name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Librarian-authored broadcast announcements (ambient notices, not the
-- per-member #31 notifications: no read state, no notification rows).
-- created_by is a username snapshot, like copies.status_changed_by in the
-- copy-lifecycle PR, so the byline survives account changes. Starts empty
-- on every seeded database; rows appear only when a librarian posts one.
CREATE TABLE IF NOT EXISTS announcements (
    id         INTEGER PRIMARY KEY,
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_by TEXT NOT NULL,
    created_on TEXT NOT NULL,
    expires_on TEXT
);

CREATE INDEX IF NOT EXISTS idx_announcements_active
    ON announcements(created_on DESC, id DESC);
"""


def ensure_support_schema(conn: sqlite3.Connection) -> None:
    """Create support tables and seed defaults if they are missing.

    Safe to call on every new database connection. Existing values are never
    overwritten.
    """
    conn.executescript(SUPPORT_SCHEMA)

    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )

    user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count == 0:
        has_members = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'members'"
        ).fetchone()
        for username, password, role, member_id, display_name in DEFAULT_USERS:
            linked_member = None
            if has_members and member_id is not None:
                exists = conn.execute(
                    "SELECT 1 FROM members WHERE id = ?", (member_id,)
                ).fetchone()
                linked_member = member_id if exists else None
            conn.execute(
                """
                INSERT INTO users
                    (username, password_hash, role, member_id, display_name)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    username,
                    generate_password_hash(password, method="pbkdf2:sha256"),
                    role,
                    linked_member,
                    display_name,
                ),
            )
