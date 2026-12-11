"""Support tables, settings, and demo accounts for LibDesk.

Kept separate from ``seed.py`` so the Flask app can add the support tables to
an existing database without rebuilding the demo data.
"""

from __future__ import annotations

import os
import sqlite3

from werkzeug.security import generate_password_hash

# Demo accounts exist only in local dev mode. LIBDESK_DEV=1 is the ONLY
# switch that seeds them or shows the login demo box; every other value
# (including unset) is production mode.
DEV_ENV = "LIBDESK_DEV"

# First-librarian bootstrap (production mode): when no librarian exists yet,
# the password below creates one. Names only here; values live in the
# deployment environment and are never logged.
BOOTSTRAP_USERNAME_ENV = "LIBDESK_BOOTSTRAP_USERNAME"
BOOTSTRAP_PASSWORD_ENV = "LIBDESK_BOOTSTRAP_PASSWORD"
BOOTSTRAP_DISPLAY_NAME_ENV = "LIBDESK_BOOTSTRAP_DISPLAY_NAME"
DEFAULT_BOOTSTRAP_USERNAME = "librarian"
DEFAULT_BOOTSTRAP_DISPLAY_NAME = "Librarian"
MIN_BOOTSTRAP_PASSWORD_LENGTH = 8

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


def dev_mode_enabled() -> bool:
    """True only when LIBDESK_DEV is exactly ``1`` (demo mode)."""
    return os.environ.get(DEV_ENV, "") == "1"


def bootstrap_credentials() -> tuple[str, str, str] | None:
    """(username, password, display_name) from env, or None if unusable.

    Unusable means: password absent or shorter than
    MIN_BOOTSTRAP_PASSWORD_LENGTH, or a username containing whitespace.
    Password policy beyond that minimum is a later campaign step.
    """
    password = os.environ.get(BOOTSTRAP_PASSWORD_ENV, "")
    if len(password) < MIN_BOOTSTRAP_PASSWORD_LENGTH:
        return None
    username = (
        os.environ.get(BOOTSTRAP_USERNAME_ENV) or DEFAULT_BOOTSTRAP_USERNAME
    ).strip()
    if not username or any(ch.isspace() for ch in username):
        return None
    display_name = (
        os.environ.get(BOOTSTRAP_DISPLAY_NAME_ENV)
        or DEFAULT_BOOTSTRAP_DISPLAY_NAME
    ).strip() or DEFAULT_BOOTSTRAP_DISPLAY_NAME
    return username, password, display_name


def bootstrap_first_librarian(conn: sqlite3.Connection) -> bool:
    """Create the first librarian from env when none exists yet.

    Idempotent: if any librarian row already exists, or the bootstrap
    username is already taken, nothing changes — an existing librarian's
    password is never reset or overwritten. Returns True only when a
    librarian was created. Never logs the password.
    """
    credentials = bootstrap_credentials()
    if credentials is None:
        return False
    if conn.execute(
        "SELECT 1 FROM users WHERE role = 'librarian' LIMIT 1"
    ).fetchone():
        return False
    username, password, display_name = credentials
    if conn.execute(
        "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone():
        return False
    conn.execute(
        """
        INSERT INTO users
            (username, password_hash, role, member_id, display_name)
        VALUES (?, ?, 'librarian', NULL, ?)
        """,
        (
            username,
            generate_password_hash(password, method="pbkdf2:sha256"),
            display_name,
        ),
    )
    return True


def ensure_support_schema(conn: sqlite3.Connection) -> None:
    """Create support tables and seed defaults if they are missing.

    Safe to call on every new database connection. Existing values are never
    overwritten, and existing user rows are never deleted. Demo accounts are
    seeded only in dev mode (LIBDESK_DEV=1); otherwise a fresh database gets
    a librarian only via the env bootstrap.
    """
    conn.executescript(SUPPORT_SCHEMA)

    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )

    user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if user_count == 0 and dev_mode_enabled():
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

    # No-op when a librarian already exists (including just-seeded demo
    # accounts) or when no usable bootstrap password is in the env.
    bootstrap_first_librarian(conn)
