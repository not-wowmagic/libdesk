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
"""

# Full copies.status vocabulary once predecessors merge: base pair, 'held'
# from #27, plus lifecycle states. Targeting the superset composes either
# order (after #27 keeps 'held' rows; before it, #27's check no-ops).
COPY_STATUSES = ("available", "on_loan", "held", "damaged", "lost", "withdrawn")
COPY_LIFECYCLE_COLUMNS = ("status_changed_on", "status_changed_by")


def _ensure_copy_lifecycle_statuses(conn: sqlite3.Connection) -> None:
    """Widen copies.status and add lifecycle stamps, preserving every row.

    SQLite cannot alter a CHECK in place, so rebuild once with the full
    vocabulary. Idempotent: a complete CHECK + both stamp columns no-ops
    (fresh seeded databases take this path).
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'copies'"
    ).fetchone()
    if row is None:
        return
    columns = {r[1] for r in conn.execute("PRAGMA table_info(copies)")}
    sql_text = row[0] or ""
    if all(f"'{s}'" in sql_text for s in COPY_STATUSES) and all(
        c in columns for c in COPY_LIFECYCLE_COLUMNS
    ):
        return
    stamp_select = ", ".join(
        f"{c}" if c in columns else "NULL" for c in COPY_LIFECYCLE_COLUMNS
    )
    status_list = ", ".join(f"'{s}'" for s in COPY_STATUSES)
    statements = (
        "CREATE TABLE copies_new (id INTEGER PRIMARY KEY, "
        "book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE, "
        "accession_no TEXT NOT NULL UNIQUE, "
        f"status TEXT NOT NULL CHECK (status IN ({status_list})), "
        "status_changed_on TEXT, status_changed_by TEXT)",
        "INSERT INTO copies_new (id, book_id, accession_no, status, "
        f"status_changed_on, status_changed_by) SELECT id, book_id, "
        f"accession_no, status, {stamp_select} FROM copies",
        "DROP TABLE copies",
        "ALTER TABLE copies_new RENAME TO copies",
        "CREATE INDEX IF NOT EXISTS idx_copies_book_id ON copies(book_id)",
    )
    # Per-statement, never executescript(): that implicitly COMMITs a
    # caller-owned transaction (seed.py / PR #12's savepoint contract).
    # Inside a caller transaction, rebuild under a savepoint instead; FK
    # toggling is a no-op there, so a referencing-rows failure rolls back
    # to the savepoint and leaves the caller's transaction intact.
    if conn.in_transaction:
        conn.execute("SAVEPOINT libdesk_copy_lifecycle")
        try:
            for statement in statements:
                conn.execute(statement)
        except BaseException:
            conn.execute("ROLLBACK TO libdesk_copy_lifecycle")
            conn.execute("RELEASE libdesk_copy_lifecycle")
            raise
        conn.execute("RELEASE libdesk_copy_lifecycle")
        return
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                conn.execute(statement)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def ensure_support_schema(conn: sqlite3.Connection) -> None:
    """Create support tables and seed defaults if they are missing.

    Safe to call on every new database connection. Existing values are never
    overwritten.
    """
    conn.executescript(SUPPORT_SCHEMA)
    _ensure_copy_lifecycle_statuses(conn)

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
