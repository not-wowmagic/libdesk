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

-- Fines ledger (integer cents; starts empty, no retroactive fines).
-- fines: one assessment per returned-overdue loan, rate snapshot at return.
-- fine_transactions: payment/waiver entries; balance is derivable in SQL as
-- assessed - SUM(payments) - SUM(waivers), so partial actions keep history
-- instead of overwriting a balance column.
CREATE TABLE IF NOT EXISTS fines (
    id             INTEGER PRIMARY KEY,
    loan_id        INTEGER NOT NULL UNIQUE REFERENCES loans(id) ON DELETE CASCADE,
    member_id      INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    assessed_cents INTEGER NOT NULL CHECK (assessed_cents > 0),
    rate_cents     INTEGER NOT NULL CHECK (rate_cents > 0),
    billable_days  INTEGER NOT NULL CHECK (billable_days > 0),
    assessed_on    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fine_transactions (
    id           INTEGER PRIMARY KEY,
    fine_id      INTEGER NOT NULL REFERENCES fines(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL CHECK (kind IN ('payment', 'waiver')),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    created_on   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fines_member ON fines(member_id);
CREATE INDEX IF NOT EXISTS idx_fine_tx_fine ON fine_transactions(fine_id, kind);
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
