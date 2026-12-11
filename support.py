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

CREATE TABLE IF NOT EXISTS holds (
    id         INTEGER PRIMARY KEY,
    member_id  INTEGER NOT NULL REFERENCES members(id),
    book_id    INTEGER NOT NULL REFERENCES books(id),
    copy_id    INTEGER REFERENCES copies(id),
    status     TEXT NOT NULL CHECK (status IN ('queued', 'ready', 'fulfilled', 'expired', 'cancelled')),
    placed_on  TEXT NOT NULL,
    ready_on   TEXT,
    expires_on TEXT
);

CREATE INDEX IF NOT EXISTS idx_holds_book_id ON holds(book_id);
CREATE INDEX IF NOT EXISTS idx_holds_member_id ON holds(member_id);
CREATE INDEX IF NOT EXISTS idx_holds_copy_id ON holds(copy_id);
"""


def _ensure_held_copy_status(conn: sqlite3.Connection) -> None:
    """Let copies carry status 'held' (ready for pickup at the desk).

    Older databases were seeded with a CHECK that only allows 'available'
    and 'on_loan', which SQLite cannot alter in place, so rebuild the
    copies table once with the wider CHECK. Idempotent: a database whose
    copies CHECK already mentions 'held' is left untouched.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'copies'"
    ).fetchone()
    if row is None or "'held'" in (row[0] or ""):
        return
    conn.executescript(
        """
        PRAGMA foreign_keys = OFF;
        BEGIN;
        CREATE TABLE copies_new (
            id           INTEGER PRIMARY KEY,
            book_id      INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
            accession_no TEXT NOT NULL UNIQUE,
            status       TEXT NOT NULL CHECK (status IN ('available', 'on_loan', 'held'))
        );
        INSERT INTO copies_new (id, book_id, accession_no, status)
            SELECT id, book_id, accession_no, status FROM copies;
        DROP TABLE copies;
        ALTER TABLE copies_new RENAME TO copies;
        CREATE INDEX IF NOT EXISTS idx_copies_book_id ON copies(book_id);
        COMMIT;
        PRAGMA foreign_keys = ON;
        """
    )



def ensure_support_schema(conn: sqlite3.Connection) -> None:
    """Create support tables and seed defaults if they are missing.

    Safe to call on every new database connection. Existing values are never
    overwritten.
    """
    conn.executescript(SUPPORT_SCHEMA)
    _ensure_held_copy_status(conn)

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
