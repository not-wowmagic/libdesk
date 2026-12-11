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

import os
import sqlite3

from werkzeug.security import generate_password_hash

from seed_data import dev_password_hash

# Demo accounts exist only in local dev mode. LIBDESK_DEV=1 is the ONLY
# switch that seeds them or shows the login demo box; every other value
# (including unset) is production mode.
DEV_ENV = "LIBDESK_DEV"

# Bootstrap admin (production mode): when no admin exists yet, the
# password below creates one (Decision 7). Names only here; values live
# in the deployment environment and are never logged.
BOOTSTRAP_USERNAME_ENV = "LIBDESK_BOOTSTRAP_USERNAME"
BOOTSTRAP_PASSWORD_ENV = "LIBDESK_BOOTSTRAP_PASSWORD"
BOOTSTRAP_DISPLAY_NAME_ENV = "LIBDESK_BOOTSTRAP_DISPLAY_NAME"
DEFAULT_BOOTSTRAP_USERNAME = "librarian"
DEFAULT_BOOTSTRAP_DISPLAY_NAME = "Librarian"
MIN_BOOTSTRAP_PASSWORD_LENGTH = 8

# Bump only by appending a step to MIGRATIONS below.
SCHEMA_VERSION = 6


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
    role         TEXT NOT NULL CHECK (role IN ('student', 'librarian', 'admin')),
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

-- Fines ledger (integer cents, starts empty, no retroactive fines).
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

-- In-app notifications (per member; no email by design). One row per member
-- event; dedupe_key is the idempotency guard for lazy generation
-- (INSERT OR IGNORE). Loan/hold/fine ids are plain references with no FK:
-- the holds and fines tables land in earlier chain PRs and may not exist on
-- this base, while the dedupe key carries the integrity rule either way.
-- Starts empty on every seeded database: rows appear only when a member
-- loads their portal after the event is observable.
CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY,
    member_id  INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL CHECK (kind IN ('due_soon', 'overdue', 'hold_ready', 'hold_expired', 'fine_assessed')),
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,
    loan_id    INTEGER,
    hold_id    INTEGER,
    fine_id    INTEGER,
    due_on     TEXT,
    dedupe_key TEXT NOT NULL UNIQUE,
    created_on TEXT NOT NULL,
    read_on    TEXT
);

CREATE INDEX IF NOT EXISTS idx_notifications_member
    ON notifications(member_id, created_on DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_notifications_unread
    ON notifications(member_id) WHERE read_on IS NULL;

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

CREATE TABLE IF NOT EXISTS audit_events (
    id             INTEGER PRIMARY KEY,
    actor_id       INTEGER,
    actor_username TEXT NOT NULL DEFAULT '',
    actor_role     TEXT NOT NULL DEFAULT '',
    action         TEXT NOT NULL,
    target_type    TEXT NOT NULL DEFAULT '',
    target_id      INTEGER,
    details        TEXT NOT NULL DEFAULT '{}',
    created_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_audit_events_created
    ON audit_events (created_at DESC, id DESC);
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
    "status TEXT NOT NULL CHECK (status IN ('available', 'on_loan', 'held', 'damaged', 'lost', 'withdrawn')))",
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
    # Preserve EVERY copies index generically (Decision 10 lesson
    # D-S4b-7): capture the live index DDL before the DROP and replay
    # it after the rename, instead of enumerating today's indexes.
    # Autoindexes carry sql NULL and are rebuilt from the UNIQUE
    # columns; the explicit IF NOT EXISTS trio below backstops any
    # index a future schema might add without this capture seeing it.
    index_sqls = [
        row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'copies' AND sql IS NOT NULL"
        )
    ]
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
        *index_sqls,
        "CREATE INDEX IF NOT EXISTS idx_copies_book_id ON copies(book_id)",
        "CREATE INDEX IF NOT EXISTS idx_copies_status ON copies(status)",
        "CREATE INDEX IF NOT EXISTS idx_copies_book_id_status "
        "ON copies(book_id, status)",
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


def bootstrap_first_admin(conn: sqlite3.Connection) -> bool:
    """Create the first admin from env when no admin exists yet.

    Decision 7: fires iff zero admins exist (librarians may exist) and
    a usable password is set. Idempotent: if any admin row exists, or
    the bootstrap username is already taken, nothing changes -- an
    existing account's password is never reset or overwritten. Returns
    True only when an admin was created. Never logs the password.
    """
    credentials = bootstrap_credentials()
    if credentials is None:
        return False
    if conn.execute(
        "SELECT 1 FROM users WHERE role = 'admin' LIMIT 1"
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
        VALUES (?, ?, 'admin', NULL, ?)
        """,
        (
            username,
            generate_password_hash(password, method="pbkdf2:sha256"),
            display_name,
        ),
    )
    return True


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


def _migration_3_renewal_count(conn: sqlite3.Connection) -> None:
    """Backfill ``loans.renewal_count`` (default 0) (2 -> 3).

    Folded in from the renewals PR per its seam note: idempotent, and a
    database that already has the column keeps its counts untouched.
    """
    _add_column_if_missing(
        conn, "loans", "renewal_count", "INTEGER NOT NULL DEFAULT 0"
    )


def _migration_4_admin_role(conn: sqlite3.Connection) -> None:
    """Widen ``users.role`` CHECK to include 'admin' (3 -> 4).

    SQLite cannot alter a CHECK in place, so rebuild ``users`` once on
    the copies-lifecycle pattern, preserving every row verbatim --
    usernames, password hashes, roles, member links. Nobody is
    promoted: roles are copied unchanged. Idempotent: a missing table
    (fresh DB, created wide by SUPPORT_SCHEMA next) or a CHECK that
    already names 'admin' no-ops. Per-statement only, so the caller's
    transaction/savepoint (see _run_migrations) owns rollback.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
    ).fetchone()
    if row is None or "'admin'" in (row[0] or ""):
        return
    statements = (
        "CREATE TABLE users_new (id INTEGER PRIMARY KEY, "
        "username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, "
        "role TEXT NOT NULL CHECK (role IN ('student', 'librarian', 'admin')), "
        "member_id INTEGER REFERENCES members(id) ON DELETE SET NULL, "
        "display_name TEXT NOT NULL)",
        "INSERT INTO users_new (id, username, password_hash, role, "
        "member_id, display_name) SELECT id, username, password_hash, "
        "role, member_id, display_name FROM users",
        "DROP TABLE users",
        "ALTER TABLE users_new RENAME TO users",
    )
    for statement in statements:
        conn.execute(statement)


# Decision 10, books/copies part (PR-S4b). The same four indexes are
# in seed.py's fresh SCHEMA_SQL; IF NOT EXISTS makes fresh and existing
# databases converge. The remaining Decision 10 indexes (loans/holds/
# fines/users) land in PR-S6's appended step 6 below.
BOOK_COPY_INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_books_category ON books(category)",
    "CREATE INDEX IF NOT EXISTS idx_books_author ON books(author)",
    "CREATE INDEX IF NOT EXISTS idx_copies_status ON copies(status)",
    "CREATE INDEX IF NOT EXISTS idx_copies_book_id_status "
    "ON copies(book_id, status)",
)


def _migration_5_book_copy_indexes(conn: sqlite3.Connection) -> None:
    """Add the Decision 10 books/copies indexes (4 -> 5), rows untouched."""
    for statement in BOOK_COPY_INDEX_STATEMENTS:
        conn.execute(statement)


# Decision 10 remainder (PR-S6): circulation + users indexes. The two
# loans indexes also live in seed.py's fresh SCHEMA_SQL (loans is a core
# table); holds/fines/users are support tables created by
# _ensure_support_defaults AFTER migrations on a fresh DB, so this step
# creates each index only when its table already exists, and
# ensure_support_schema re-asserts all six unguarded after the defaults
# so fresh and legacy databases converge (the S4b v5 lesson). Note
# idx_fines_member_id duplicates the older idx_fines_member coverage;
# both names stay so the Decision 10 set is explicit and stable.
CIRCULATION_INDEX_STATEMENTS = (
    ("loans", "CREATE INDEX IF NOT EXISTS idx_loans_returned_on_due_on "
              "ON loans(returned_on, due_on)"),
    ("loans", "CREATE INDEX IF NOT EXISTS idx_loans_member_id_returned_on "
              "ON loans(member_id, returned_on)"),
    ("holds", "CREATE INDEX IF NOT EXISTS idx_holds_book_id_status "
              "ON holds(book_id, status)"),
    ("holds", "CREATE INDEX IF NOT EXISTS idx_holds_member_id_status "
              "ON holds(member_id, status)"),
    ("fines", "CREATE INDEX IF NOT EXISTS idx_fines_member_id "
              "ON fines(member_id)"),
    ("users", "CREATE INDEX IF NOT EXISTS idx_users_role ON users(role)"),
)


def _migration_6_circulation_indexes(conn: sqlite3.Connection) -> None:
    """Add the remaining Decision 10 indexes (5 -> 6), rows untouched."""
    existing = {
        row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    for table, statement in CIRCULATION_INDEX_STATEMENTS:
        if table in existing:
            conn.execute(statement)


MIGRATIONS = (
    (1, _migration_1_core_tables),
    (2, _migration_2_loans_shape_and_indexes),
    (3, _migration_3_renewal_count),
    (4, _migration_4_admin_role),
    (5, _migration_5_book_copy_indexes),
    (6, _migration_6_circulation_indexes),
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


def _ensure_support_defaults(
    conn: sqlite3.Connection, *, skip_bootstrap: bool = False
) -> None:
    # One by one, not executescript(): that would commit a caller-owned
    # transaction (seed.py's stays open until its final commit). Comment
    # lines are stripped first so a semicolon in a schema comment never
    # splits a statement in half.
    schema_sql = "\n".join(
        line
        for line in SUPPORT_SCHEMA.splitlines()
        if not line.lstrip().startswith("--")
    )
    for statement in schema_sql.split(";"):
        if statement.strip():
            conn.execute(statement)

    for key, value in DEFAULT_SETTINGS.items():
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )

    user_count = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    # Dev-seeded demo cohorts ONLY (Decision 5 hash-once): one PBKDF2
    # computation per distinct demo password, hash string reused for
    # the cohort. UI-created accounts and bootstrap_first_admin
    # always get a fresh full-cost hash -- never this cache.
    dev_hash_cache: dict[str, str] = {}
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
                    dev_password_hash(password, dev_hash_cache),
                    role,
                    linked_member,
                    display_name,
                ),
            )

    # No-op when an admin already exists or when no usable bootstrap
    # password is in the env (Decision 7). Dev-seeded demo accounts can
    # collide with the default bootstrap username, which also no-ops.
    # The FULL dev seed skips this so its cohort admins are the first
    # admins (a colliding bootstrap username would otherwise crash
    # or skew the cohort counts); every other path keeps it.
    if not skip_bootstrap:
        bootstrap_first_admin(conn)


def ensure_support_schema(
    conn: sqlite3.Connection, *, skip_bootstrap: bool = False
) -> None:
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
    _ensure_support_defaults(conn, skip_bootstrap=skip_bootstrap)
    _ensure_copy_lifecycle_statuses(conn)
    # Convergence: a lifecycle rebuild replaces copies, and a DB
    # already stamped v5 by an earlier build may lack these indexes.
    # Re-asserting them here (IF NOT EXISTS) heals both cases. The
    # v6 six are re-asserted unguarded for the same reason: on a fresh
    # DB their support tables were created by the defaults just above,
    # after step 6 ran guarded.
    for statement in BOOK_COPY_INDEX_STATEMENTS:
        conn.execute(statement)
    for _table, statement in CIRCULATION_INDEX_STATEMENTS:
        conn.execute(statement)
