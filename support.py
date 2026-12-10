"""Support tables, settings, and demo accounts for LibDesk.

Kept separate from ``seed.py`` so the Flask app can add the support tables to
an existing database without rebuilding the demo data.

Also owns schema migrations: ``ensure_support_schema`` runs ordered,
``PRAGMA user_version``-gated steps before seeding the support defaults, so
a pre-existing database gains any missing core tables, columns, and indexes
without touching its rows. Migrations never delete or rewrite user rows; a
step that cannot be applied safely raises :class:`MigrationError`, rolls
back, and leaves ``user_version`` at the last succeeded step.
"""

from __future__ import annotations

import sqlite3

from werkzeug.security import generate_password_hash

# Bump only by appending a step to MIGRATIONS below.
SCHEMA_VERSION = 2


class MigrationError(RuntimeError):
    """A migration step refused; it was rolled back, no user rows changed."""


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

# Canonical core schema: seed.py's SCHEMA_SQL with IF NOT EXISTS added.
# ``members`` first lets an empty/:memory: DB boot -- ``users`` references
# it, and inserting into ``users`` without it fails (base-code evidence).
CORE_SCHEMA_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS books (id INTEGER PRIMARY KEY, "
    "title TEXT NOT NULL, author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE, "
    "category TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS copies (id INTEGER PRIMARY KEY, "
    "book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE, "
    "accession_no TEXT NOT NULL UNIQUE, "
    "status TEXT NOT NULL CHECK (status IN ('available', 'on_loan')))",
    "CREATE TABLE IF NOT EXISTS members (id INTEGER PRIMARY KEY, "
    "name TEXT NOT NULL, course TEXT NOT NULL, "
    "year_level INTEGER NOT NULL CHECK (year_level BETWEEN 1 AND 4))",
    "CREATE TABLE IF NOT EXISTS loans (id INTEGER PRIMARY KEY, "
    "copy_id INTEGER NOT NULL REFERENCES copies(id), "
    "member_id INTEGER NOT NULL REFERENCES members(id), "
    "borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL, returned_on TEXT, "
    "CHECK (due_on >= borrowed_on), "
    "CHECK (returned_on IS NULL OR returned_on >= borrowed_on))",
)

# seed.py's secondary indexes, then its partial unique index, created
# separately so duplicate active loans can be reported by name first.
CORE_INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_copies_book_id ON copies(book_id)",
    "CREATE INDEX IF NOT EXISTS idx_loans_member_id ON loans(member_id)",
    "CREATE INDEX IF NOT EXISTS idx_loans_returned_on ON loans(returned_on)",
)

ONE_ACTIVE_LOAN_INDEX_SQL = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_loans_one_active_per_copy "
    "ON loans(copy_id) WHERE returned_on IS NULL"
)


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    # ``table`` is always an internal constant, never user input.
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_column_if_missing(
    conn: sqlite3.Connection, table: str, column: str, definition: str
) -> None:
    if column not in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _migration_1_core_tables(conn: sqlite3.Connection) -> None:
    """Create any missing core tables (user_version 0 -> 1)."""
    for statement in CORE_SCHEMA_STATEMENTS:
        conn.execute(statement)


def _migration_2_loans_shape_and_indexes(conn: sqlite3.Connection) -> None:
    """Add ``loans.returned_on`` if absent, then indexes (1 -> 2).

    ``returned_on`` is assumed by every active-loan filter in app.py/
    libdesk_math.py; existing rows gain NULL (read as active), rewrites none.
    """
    _add_column_if_missing(conn, "loans", "returned_on", "TEXT")
    for statement in CORE_INDEX_STATEMENTS:
        conn.execute(statement)

    # The partial unique index cannot be created over duplicate active
    # loans. Detect that first so the failure names the copies involved;
    # the loans themselves are never deleted, returned, or deduped here.
    duplicates = conn.execute(
        """
        SELECT copy_id, COUNT(*) FROM loans
        WHERE returned_on IS NULL
        GROUP BY copy_id HAVING COUNT(*) > 1
        ORDER BY copy_id
        """
    ).fetchall()
    if duplicates:
        detail = ", ".join(
            f"copy {copy_id} ({count} active loans)"
            for copy_id, count in duplicates
        )
        raise MigrationError(
            "Refusing to migrate: duplicate active loans violate the "
            f"one-active-loan-per-copy rule ({detail}). No loans were "
            "changed; resolve the duplicates by hand, then reopen the "
            "database."
        )
    try:
        conn.execute(ONE_ACTIVE_LOAN_INDEX_SQL)
    except sqlite3.Error as exc:
        raise MigrationError(
            "Refusing to migrate: could not create the "
            "one-active-loan-per-copy index. No loans were changed."
        ) from exc

    # IF NOT EXISTS no-ops on a same-named index: validate structurally
    # (unique, partial, solely on copy_id) plus the active-loan predicate,
    # quote/paren-insensitively, before stamping version 2.
    index_name = "idx_loans_one_active_per_copy"
    match = next(
        (r for r in conn.execute("PRAGMA index_list(loans)")
         if r[1] == index_name),
        None,
    )
    xinfo = conn.execute(f"PRAGMA index_xinfo({index_name})").fetchall()
    columns = [r[2] for r in xinfo if r[5]] if match else []
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'index' "
        "AND name = 'idx_loans_one_active_per_copy'"
    ).fetchone()
    index_sql = " ".join(row[0].upper().split()) if row and row[0] else ""
    for char in '"`[]()':
        index_sql = index_sql.replace(char, "")
    if (
        not match
        or match[2] != 1
        or match[4] != 1
        or columns != ["copy_id"]
        or "WHERE RETURNED_ON IS NULL" not in index_sql
    ):
        raise MigrationError(
            "Refusing to migrate: an existing "
            "idx_loans_one_active_per_copy index does not match the "
            "one-active-loan-per-copy rule. No loans were changed; "
            "fix or drop that index by hand, then reopen the database."
        )


MIGRATIONS = (
    (1, _migration_1_core_tables),
    (2, _migration_2_loans_shape_and_indexes),
)


def _run_migrations(conn: sqlite3.Connection) -> None:
    """Apply pending steps; bump ``user_version`` per step, in its txn.

    Steps run in their own transaction, or a SAVEPOINT inside a
    caller-owned one (seed.py); a failed step leaves the last succeeded version.
    """
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    if current > SCHEMA_VERSION:
        raise MigrationError(
            f"Refusing to migrate: database schema version {current} is "
            f"newer than this LibDesk supports ({SCHEMA_VERSION}). "
            "No changes were made."
        )
    for version, step in MIGRATIONS:
        if current >= version:
            continue
        owns_transaction = not conn.in_transaction
        savepoint = f"libdesk_migration_{version}"
        conn.execute(
            "BEGIN IMMEDIATE" if owns_transaction else f"SAVEPOINT {savepoint}"
        )

        def rollback_step() -> None:
            if owns_transaction:
                conn.execute("ROLLBACK")
            else:
                conn.execute(f"ROLLBACK TO {savepoint}")
                conn.execute(f"RELEASE {savepoint}")

        try:
            step(conn)
            conn.execute(f"PRAGMA user_version = {version}")
        except sqlite3.Error as exc:
            # Malformed legacy schemas surface as raw sqlite errors.
            rollback_step()
            raise MigrationError(
                f"Refusing to migrate: step to schema version {version} "
                f"failed ({exc}). No changes from this step were kept."
            ) from exc
        except BaseException:
            rollback_step()
            raise
        conn.execute(
            "COMMIT" if owns_transaction else f"RELEASE {savepoint}"
        )
        current = version


def _ensure_support_defaults(conn: sqlite3.Connection) -> None:
    # One by one, not executescript(): that would commit a caller-owned
    # transaction (seed.py's stays open until its final commit).
    for statement in SUPPORT_SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)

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


def ensure_support_schema(conn: sqlite3.Connection) -> None:
    """Migrate the schema, then create support tables/defaults if missing.

    Safe to call on every new database connection, including WAL file
    databases and ``:memory:``. Existing values are never overwritten;
    if a migration step refuses (see :class:`MigrationError`), no
    support defaults are seeded either.

    On a default-isolation connection outside any transaction, steps
    commit independently and defaults join Python's implicit transaction:
    the caller commits, as with any other writes (seed.py commits;
    app.py uses autocommit connections).
    """
    _run_migrations(conn)
    _ensure_support_defaults(conn)
