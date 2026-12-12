"""LibDesk — a library management app built on Flask + SQLite.

Run:
    python seed.py
    python app.py

Then open http://127.0.0.1:5050. Demo accounts exist only in local dev
mode (LIBDESK_DEV=1); production bootstraps its first admin from
the LIBDESK_BOOTSTRAP_* environment variables instead:

    librarian / library123
    student   / student123

The discrete-mathematics layer (sets, relations, functions, product rule)
still runs live underneath the catalog, circulation, and insights screens.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from hmac import compare_digest
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

import libdesk_math as dm
from reports import REPORTS
from support import (
    BOOTSTRAP_PASSWORD_ENV,
    DEFAULT_SETTINGS,
    bootstrap_credentials,
    dev_mode_enabled,
    ensure_support_schema,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB = BASE_DIR / "libdesk.db"


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def _resolve_secret_key() -> str:
    # Fail closed: no published fallback secret. Dev/testing get an ephemeral
    # per-process key; production (including Vercel) must set LIBDESK_SECRET.
    secret = os.environ.get("LIBDESK_SECRET")
    if secret:
        return secret
    if _env_flag("LIBDESK_DEV") or _env_flag("LIBDESK_TESTING"):
        return secrets.token_urlsafe(32)
    raise RuntimeError(
        "LIBDESK_SECRET is not set. Set a secret value in the environment "
        "(see .env.example), or set LIBDESK_DEV=1 for local demo use."
    )


app = Flask(__name__)
app.config.update(
    DB_PATH=os.environ.get("LIBDESK_DB") or str(DEFAULT_DB),
    SECRET_KEY=_resolve_secret_key(),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=_env_flag("LIBDESK_SECURE_COOKIE"),
    MAX_CONTENT_LENGTH=1024 * 1024,
)

# Demo accounts and the login demo box exist only in dev mode.
app.config["DEV_MODE"] = dev_mode_enabled()

# Support tables are added once per database path, not on every request.
_support_ready: set[str] = set()

LOAN_LENGTHS = tuple(dm.LOAN_LENGTH_DAYS)
MAX_RENEWALS = 2
PAGE_SIZE = 15
# Decision D5 (2026-12-11): a member holds at most 5 active loans and cannot
# borrow while any loan is overdue or any fine balance is unpaid. Named here
# rather than in settings: the settings page would need ranged validation for
# a new numeric key, and D5 fixes the value at 5.
MAX_ACTIVE_LOANS = 5
REPORT_BY_NUMBER = {report["number"]: report for report in REPORTS}

# Validation caps for free-text form fields and the fine setting. Seeded
# maxima (title 42, author 23, category 20, member name 17, course 25,
# announcement 68) sit far below these, so no seeded record is rejected.
MAX_BOOK_TITLE_LENGTH = 200
MAX_BOOK_AUTHOR_LENGTH = 120
MAX_BOOK_CATEGORY_LENGTH = 80
MAX_ISBN_LENGTH = 32
MAX_MEMBER_NAME_LENGTH = 120
MAX_MEMBER_COURSE_LENGTH = 80
MAX_LIBRARY_NAME_LENGTH = 120
MAX_ACADEMIC_YEAR_LENGTH = 32
MAX_SEMESTER_LENGTH = 80
MAX_ANNOUNCEMENT_LENGTH = 500
MAX_FINE_PER_DAY = 1000.0
# Portal-admin temporary passwords follow the single MIN_PASSWORD_LENGTH
# policy defined with the login-throttle/password-policy block below.
MAX_PORTAL_USERNAME_LENGTH = 64

# CSV import caps and header contracts. Canonical headers mirror the PR-32
# export column names where fields overlap; the export headers themselves
# are also accepted verbatim so an export file re-imports unchanged
# (book_id / loan-count columns are identity or derived state and ignored).
MAX_IMPORT_FILE_BYTES = 1024 * 1024
MAX_IMPORT_ROWS = 1000
MAX_IMPORT_ERRORS_SHOWN = 20
BOOK_IMPORT_HEADERS = ["title", "author", "isbn", "category", "copies"]
BOOK_EXPORT_HEADERS = [
    "book_id", "title", "author", "isbn", "category",
    "total_copies", "available_copies", "on_loan_copies",
]
MEMBER_IMPORT_HEADERS = ["name", "course", "year_level"]
MEMBER_EXPORT_HEADERS = [
    "member_id", "name", "course", "year_level",
    "total_loans", "active_loans", "overdue_loans",
]


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(app.config["DB_PATH"], isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # busy_timeout first, so the journal_mode change below also waits
        # briefly instead of failing instantly under write contention.
        conn.execute("PRAGMA busy_timeout = 5000").fetchone()
        db_path = str(app.config["DB_PATH"])
        # WAL lets readers proceed while a writer holds the database, and
        # writers wait up to busy_timeout instead of failing at once.
        # In-memory databases have no file (and no -wal/-shm sidecars) to
        # journal, so WAL is skipped for them; SQLite keeps their journal
        # mode as "memory" and they keep working for test/dev paths.
        if ":memory:" not in db_path:
            try:
                conn.execute("PRAGMA journal_mode = WAL").fetchone()
            except sqlite3.Error:
                # A not-yet-WAL database locked by another writer cannot
                # convert right now (verified: this raises locked after
                # busy_timeout). Continue in the current journal mode on
                # this connection instead of failing get_db(); a later
                # unlocked connection still converts the database to WAL.
                pass
        if db_path not in _support_ready:
            ensure_support_schema(conn)
            _support_ready.add(db_path)

        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exception=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def get_settings(db: sqlite3.Connection | None = None) -> dict[str, str]:
    conn = db or get_db()
    values = dict(DEFAULT_SETTINGS)
    for row in conn.execute("SELECT key, value FROM settings"):
        values[row["key"]] = row["value"]
    return values


def set_settings(db: sqlite3.Connection, values: dict[str, str]) -> None:
    # ``db.in_transaction`` is the honest signal across isolation levels:
    # get_db() connections run with isolation_level=None (autocommit, so
    # no transaction is open unless one was begun explicitly), while a
    # legacy-isolation connection may already hold an implicit transaction.
    # Either way, an open transaction belongs to the caller: nest inside
    # it with a SAVEPOINT instead of BEGIN/COMMIT, which would error or
    # commit the caller's work early.
    if db.in_transaction:
        db.execute("SAVEPOINT set_settings")
        try:
            db.executemany(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                list(values.items()),
            )
            db.execute("RELEASE set_settings")
        except sqlite3.Error:
            # Undo only our savepoint; the caller's transaction stays
            # theirs. Cleanup failures must not mask the original error.
            try:
                db.execute("ROLLBACK TO set_settings")
                db.execute("RELEASE set_settings")
            except sqlite3.Error:
                pass
            raise
        return

    # No caller transaction: take the write lock up front with
    # BEGIN IMMEDIATE so concurrent settings writes queue on
    # busy_timeout (see get_db) and different keys cannot lose updates.
    # COMMIT stays inside the try so a commit failure rolls back instead
    # of leaving this connection holding an open write transaction.
    db.execute("BEGIN IMMEDIATE")
    try:
        db.executemany(
            """
            INSERT INTO settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            list(values.items()),
        )
        db.execute("COMMIT")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------------------
# Fines ledger (integer cents; balance always derived from ledger rows)
# ---------------------------------------------------------------------------

FINE_GRACE_DAYS = 3
FINE_CAP_DAYS = 10


def settings_rate_cents(db: sqlite3.Connection) -> int:
    """fine_per_day setting (TEXT like '5.00') as integer cents, no floats."""
    raw = (get_settings(db).get("fine_per_day") or "0").strip()
    try:
        cents = (Decimal(raw) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        if not cents.is_finite():
            return 0
        return max(0, int(cents))
    except (InvalidOperation, ValueError, ArithmeticError):
        return 0


def parse_amount_cents(raw) -> int | None:
    """Parse a form amount to integer cents; None if not exact to the cent."""
    try:
        cents = Decimal((raw or "").strip()) * 100
    except (InvalidOperation, AttributeError, ArithmeticError):
        return None
    if not cents.is_finite() or abs(cents) > 10**12:
        return None
    if cents != cents.to_integral_value():
        return None
    return int(cents)


def fine_rows(db: sqlite3.Connection, member_id: int) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT * FROM (
            SELECT f.id, f.loan_id, f.member_id, f.assessed_cents,
                   f.rate_cents, f.billable_days, f.assessed_on,
                   l.due_on, l.returned_on, b.title, c.accession_no,
                   COALESCE(SUM(CASE WHEN t.kind = 'payment'
                                     THEN t.amount_cents END), 0) AS paid_cents,
                   COALESCE(SUM(CASE WHEN t.kind = 'waiver'
                                     THEN t.amount_cents END), 0) AS waived_cents
            FROM fines f
            JOIN loans l ON l.id = f.loan_id
            JOIN copies c ON c.id = l.copy_id
            JOIN books b ON b.id = c.book_id
            LEFT JOIN fine_transactions t ON t.fine_id = f.id
            WHERE f.member_id = ?
            GROUP BY f.id
        )
        ORDER BY assessed_on DESC, id DESC
        """,
        (member_id,),
    ).fetchall()


# ---------------------------------------------------------------------------
# Audit log (append-only; helper is one call per mutation site)
# ---------------------------------------------------------------------------
#
# Transaction semantics: call sites that already run inside an explicit
# BEGIN IMMEDIATE block call log_event() before COMMIT with the default
# guarded=False, so the audit row commits or rolls back with the mutation
# (atomic by design; a failed audit insert rolls the mutation back).
# Call sites with no transaction (single autocommit statement) call
# log_event(..., guarded=True) after success, so an audit failure cannot
# turn a successful action into a 500. Refused mutations write no row;
# the only logged refusal is a failed login (auth.login_failed).
# Secrets are never logged: keys hinting at passwords/hashes/tokens are
# dropped here as a backstop, and callers pass only small safe fields.

_SECRET_KEY_HINTS = ("password", "hash", "token", "secret", "session")


def _actor_field(actor, key):
    if actor is None:
        return None
    try:
        return actor[key]
    except (KeyError, IndexError, TypeError):
        return getattr(actor, key, None)


def log_event(db, action, target_type=None, target_id=None, details=None,
              actor="__current__", guarded=False):
    if actor == "__current__":
        actor = g.get("user")
    safe_details = {
        str(key): value
        for key, value in (details or {}).items()
        if not any(hint in str(key).lower() for hint in _SECRET_KEY_HINTS)
    }
    try:
        db.execute(
            """
            INSERT INTO audit_events
                (actor_id, actor_username, actor_role, action,
                 target_type, target_id, details)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _actor_field(actor, "id"),
                _actor_field(actor, "username") or "",
                _actor_field(actor, "role") or "",
                action,
                target_type or "",
                target_id,
                json.dumps(safe_details),
            ),
        )
    except sqlite3.Error:
        if not guarded:
            raise


# ---------------------------------------------------------------------------
# Template filters and helpers
# ---------------------------------------------------------------------------

@app.template_filter("datefmt")
def datefmt(value) -> str:
    if value is None or value == "":
        return "—"
    try:
        return date.fromisoformat(str(value)).strftime("%b %d, %Y")
    except ValueError:
        return str(value)


@app.template_filter("auditfmt")
def auditfmt(value) -> str:
    if value is None or value == "":
        return "—"
    text = str(value)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).strftime("%b %d, %Y %I:%M %p")
        except ValueError:
            continue
    return text


@app.template_filter("mid")
def mid(value) -> str:
    return f"M{int(value):02d}"


@app.template_filter("bid")
def bid(value) -> str:
    return f"B{int(value):02d}"


@app.template_filter("cid")
def cid(value) -> str:
    return f"A{int(value):04d}"


@app.template_filter("comma")
def comma(value) -> str:
    return f"{int(value):,}"


@app.template_filter("money")
def money(value) -> str:
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return str(value)


@app.template_filter("money_cents")
def money_cents(value) -> str:
    try:
        return f"{int(value) / 100:,.2f}"
    except (TypeError, ValueError):
        return str(value)


@app.template_filter("initials")
def initials(value) -> str:
    parts = [part for part in str(value or "").replace(",", " ").split() if part]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def safe_next(target: str | None, fallback: str) -> str:
    if (
        target
        and target.startswith("/")
        and not target.startswith("//")
        and "\\" not in target
    ):
        return target
    return fallback


def isbn_shape_ok(isbn: str) -> bool:
    """True when isbn (hyphens/spaces ignored) has ISBN-10/13 shape.

    Shape only, no check digit: the seeded ISBNs (97800000xxxxx) all pass
    ISBN-13 shape but only 5 of 40 pass the check digit, so a checksum
    rule would reject legitimate seeded data.
    """
    cleaned = isbn.replace("-", "").replace(" ", "")
    if len(cleaned) == 13:
        return cleaned.isascii() and cleaned.isdigit()
    if len(cleaned) == 10:
        return (
            cleaned[:9].isascii()
            and cleaned[:9].isdigit()
            and (cleaned[9].isascii() and cleaned[9].isdigit() or cleaned[9] in "Xx")
        )
    return False


def book_field_error(title: str, author: str, isbn: str, category: str) -> str | None:
    if len(title) > MAX_BOOK_TITLE_LENGTH:
        return f"title must be at most {MAX_BOOK_TITLE_LENGTH} characters."
    if len(author) > MAX_BOOK_AUTHOR_LENGTH:
        return f"author must be at most {MAX_BOOK_AUTHOR_LENGTH} characters."
    if len(isbn) > MAX_ISBN_LENGTH:
        return f"ISBN must be at most {MAX_ISBN_LENGTH} characters."
    if not isbn_shape_ok(isbn):
        return "ISBN must be a valid ISBN-10 or ISBN-13."
    if len(category) > MAX_BOOK_CATEGORY_LENGTH:
        return f"category must be at most {MAX_BOOK_CATEGORY_LENGTH} characters."
    return None


def member_field_error(name: str, course: str) -> str | None:
    if len(name) > MAX_MEMBER_NAME_LENGTH:
        return f"member name must be at most {MAX_MEMBER_NAME_LENGTH} characters."
    if len(course) > MAX_MEMBER_COURSE_LENGTH:
        return f"course must be at most {MAX_MEMBER_COURSE_LENGTH} characters."
    return None


def _like_pattern(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _csv_safe_cell(value):
    # Spreadsheet formula injection: a text cell whose first character (or
    # first non-whitespace character) is =, +, -, @, tab, or CR can be
    # executed as a formula when opened. Prefix it with a single quote so
    # the spreadsheet renders it as text. Non-text values pass through,
    # so genuine numbers stay numeric.
    if value is None:
        return ""
    if not isinstance(value, str):
        return value
    if value[:1] in ("=", "+", "-", "@", "\t", "\r") or (
        value.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@")
    ):
        return "'" + value
    return value


def _stash_old_form(key: str, culprit: str, record_id: str = "") -> None:
    """Keep typed (never password) values + culprit field for one render."""
    fields = {
        name: value
        for name, value in request.form.items()
        if "password" not in name.lower() and name != "csrf_token"
    }
    stored = dict(session.get("old_input") or {})
    stored[key] = {"fields": fields, "culprit": culprit, "record_id": record_id}
    session["old_input"] = stored


def _take_old_form(key: str) -> tuple[dict[str, str], str, str]:
    stored = dict(session.get("old_input") or {})
    data = stored.pop(key, None)
    if stored:
        session["old_input"] = stored
    else:
        session.pop("old_input", None)
    if not isinstance(data, dict):
        return {}, "", ""
    return (
        dict(data.get("fields") or {}),
        str(data.get("culprit") or ""),
        str(data.get("record_id") or ""),
    )


def _refuse(key: str, culprit: str, target: str, record_id: str = ""):
    _stash_old_form(key, culprit, record_id)
    return redirect(target)


def _first_missing(*pairs: tuple[str, str]) -> str:
    return next((name for name, value in pairs if not value), "")


def _csv_response(filename: str, columns: list, rows) -> Response:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([_csv_safe_cell(column) for column in columns])
    for row in rows:
        writer.writerow([_csv_safe_cell(value) for value in row])
    payload = "\ufeff" + buffer.getvalue()
    response = Response(payload, mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="{filename}"'
    )
    response.headers["Cache-Control"] = "no-store"
    return response


def get_current_member() -> sqlite3.Row | None:
    if g.get("user") is None or g.user["member_id"] is None:
        return None
    return get_db().execute(
        "SELECT * FROM members WHERE id = ?", (g.user["member_id"],)
    ).fetchone()


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

def generate_csrf_token() -> str:
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


def rotate_csrf_token() -> str:
    # Call after login and after a password change so a token issued to the
    # pre-auth session cannot be replayed. PR-6 seam: when its session
    # rotation in change_password lands, keep this call right after its
    # session.clear()/user_id reset there and after login's session.clear().
    session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


@app.before_request
def validate_csrf_token():
    # Every POST, no exemptions: registered before load_current_user so a
    # forged request dies here with no state change (and, after PR-6, no
    # login-throttle stamp) before any user-loading DB work.
    if request.method != "POST":
        return
    expected = session.get("_csrf_token") or ""
    supplied = request.form.get("csrf_token") or ""
    # Compare as bytes: compare_digest on str raises TypeError for
    # non-ASCII input, which must be a plain 400 like any bad token.
    if not expected or not compare_digest(
        expected.encode(), supplied.encode()
    ):
        abort(400)


@app.before_request
def load_current_user() -> None:
    g.user = None
    if request.endpoint in ("static", "healthz"):
        return

    db = get_db()
    user_id = session.get("user_id")
    if user_id is not None:
        g.user = db.execute(
            """
            SELECT u.id, u.username, u.role, u.member_id, u.display_name,
                   m.name AS member_name, m.course, m.year_level
            FROM users u
            LEFT JOIN members m ON m.id = u.member_id
            WHERE u.id = ?
            """,
            (user_id,),
        ).fetchone()
        if g.user is None:
            session.clear()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("login", next=request.full_path))
        return view(*args, **kwargs)

    return wrapped


def _user_role(user) -> str | None:
    if user is None:
        return None
    try:
        return user["role"]
    except (KeyError, IndexError, TypeError):
        return getattr(user, "role", None)


_CURRENT_USER = object()


def is_staff(user=_CURRENT_USER) -> bool:
    """True for librarian/admin; defaults to the current request user.

    An explicit None means "no user" (False), never the current user.
    """
    if user is _CURRENT_USER:
        user = g.get("user")
    return _user_role(user) in ("librarian", "admin")


def is_admin(user=_CURRENT_USER) -> bool:
    """True only for admin; defaults to the current request user."""
    if user is _CURRENT_USER:
        user = g.get("user")
    return _user_role(user) == "admin"


def staff_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("login", next=request.full_path))
        if not is_staff(g.user):
            flash("That area is for library staff.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)

    return wrapped


def librarian_required(view):
    # Historical name kept on every desk route: admin is a strict
    # superset of librarian, so this now accepts staff (either role).
    return staff_required(view)


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("login", next=request.full_path))
        if not is_admin(g.user):
            flash("That area is for administrators.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)

    return wrapped


@app.context_processor
def inject_layout() -> dict:
    db = get_db()
    user = g.get("user")
    overdue_badge = 0
    notification_badge = 0
    if user is not None and is_staff(user):
        overdue_badge = db.execute(
            """
            SELECT COUNT(*) FROM loans
            WHERE returned_on IS NULL AND due_on < date('now', 'localtime')
            """
        ).fetchone()[0]
    elif (
        user is not None
        and user["member_id"] is not None
        and db.execute(
            "SELECT 1 FROM members WHERE id = ?", (user["member_id"],)
        ).fetchone()
    ):
        # Student portal: lazily generate this member's notifications, then
        # count unread for the nav badge. Librarians and unlinked accounts
        # get no student feed.
        generate_notifications(db, user["member_id"], date.today())
        notification_badge = db.execute(
            """
            SELECT COUNT(*) FROM notifications
            WHERE member_id = ? AND read_on IS NULL
            """,
            (user["member_id"],),
        ).fetchone()[0]
    return {
        "current_user": user,
        "library": get_settings(db),
        "overdue_badge": overdue_badge,
        "notification_badge": notification_badge,
        "csrf_token": generate_csrf_token(),
        "today": date.today(),
        "loan_lengths": LOAN_LENGTHS,
    }


# Verified against on the unknown-user path so it costs one real hash check,
# like a wrong password for an existing user. Never authenticates anyone:
# login still requires a user row.
DUMMY_PASSWORD_HASH = generate_password_hash(
    "libdesk-dummy-password-for-login-timing-only", method="pbkdf2:sha256"
)

# ---------------------------------------------------------------------------
# Login throttling and password policy
# ---------------------------------------------------------------------------
# Failure counters are in-process only: they reset on restart and are not
# shared between processes. That fits the single-VM, single-process
# deployment; a multi-process deploy needs a shared store behind these
# helpers. A key is throttled once it reaches LOGIN_MAX_FAILURES failures
# inside a sliding LOGIN_WINDOW_SECONDS window.

LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 300
LOGIN_THROTTLED_MESSAGE = (
    "Too many failed sign-in attempts. Wait a few minutes, then try again."
)
MIN_PASSWORD_LENGTH = 12

_login_failures: dict[str, list[float]] = {}
_login_lock = threading.Lock()


def _login_throttle_keys(username: str) -> tuple[str, str]:
    # Key on remote_addr only: X-Forwarded-For is client-spoofable unless a
    # trusted proxy strips and sets it, so trusting it would let an attacker
    # rotate fake IPs and dodge the IP counter. Behind a reverse proxy every
    # client shares the proxy's address and the IP counter collapses into one
    # bucket; the per-username counter still protects each account. The
    # username key uses the attempted string, normalized, so unknown users
    # are throttled exactly like known ones.
    ip = request.remote_addr or "unknown"
    return (f"ip:{ip}", f"user:{username.strip().lower()}")


def _prune_login_failures(key: str, now: float) -> list[float]:
    stamps = [
        t for t in _login_failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS
    ]
    if stamps:
        _login_failures[key] = stamps
    else:
        _login_failures.pop(key, None)
    return stamps


def _reserve_login_attempt(keys: tuple[str, str]) -> bool:
    # Check-and-stamp atomically, before credential verification: recording
    # only after a failed verify would let a parallel burst of guesses all
    # pass the check first. Returns True when throttled (no stamp taken).
    # A stamp taken here stands for a failed attempt; a successful sign-in
    # clears both keys.
    now = time.monotonic()
    with _login_lock:
        if any(
            len(_prune_login_failures(key, now)) >= LOGIN_MAX_FAILURES
            for key in keys
        ):
            return True
        for key in keys:
            stamps = _prune_login_failures(key, now)
            stamps.append(now)
            _login_failures[key] = stamps
        return False


def _clear_login_failures(keys: tuple[str, str]) -> None:
    with _login_lock:
        for key in keys:
            _login_failures.pop(key, None)


def _flagship_demo_admin_exists() -> bool:
    # The demo box's admin row is a dev-seeded FULL credential; show
    # it only when that account actually exists (SMALL dev seeds no
    # admin). Fail closed on any DB error.
    try:
        row = get_db().execute(
            "SELECT 1 FROM users WHERE username = 'admin' COLLATE NOCASE "
            "AND role = 'admin' LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return False
    return row is not None


@app.route("/login", methods=["GET", "POST"])
def login():
    if g.get("user") is not None:
        return redirect(url_for("dashboard"))

    error = None
    username = ""
    next_url = request.args.get("next", "")

    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        next_url = request.form.get("next", "")

        if not username or not password:
            error = "Enter both your username and password."
        else:
            throttle_keys = _login_throttle_keys(username)
            if _reserve_login_attempt(throttle_keys):
                # Same status and message whether or not the username
                # exists, so throttling cannot be used to enumerate users.
                return (
                    render_template(
                        "login.html",
                        error=LOGIN_THROTTLED_MESSAGE,
                        username=username,
                        next_url=next_url,
                    ),
                    429,
                )
            user = get_db().execute(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone()
            # Always verify one hash: unknown users check the dummy hash, so
            # both failure paths pay the same verification cost and return
            # the same message. The stamp from _reserve_login_attempt stands
            # as the recorded failure.
            password_hash = (
                user["password_hash"] if user is not None else DUMMY_PASSWORD_HASH
            )
            verified = check_password_hash(password_hash, password)
            if user is None or not verified:
                error = "Invalid username or password."
                log_event(
                    get_db(), "auth.login_failed", actor={
                        "id": None, "username": username, "role": None,
                    }, guarded=True,
                )
            else:
                _clear_login_failures(throttle_keys)
                session.clear()
                session["user_id"] = user["id"]
                session.permanent = True
                rotate_csrf_token()
                log_event(
                    get_db(), "auth.login", actor=user, guarded=True,
                )
                flash(f"Signed in as {user['display_name']}.", "success")
                return redirect(
                    safe_next(next_url, url_for("dashboard"))
                )

    return render_template(
        "login.html",
        error=error,
        username=username,
        next_url=next_url,
        show_demo_accounts=bool(app.config.get("DEV_MODE", False)),
        show_demo_admin=(
            bool(app.config.get("DEV_MODE", False))
            and _flagship_demo_admin_exists()
        ),
    )


@app.post("/logout")
def logout():
    if g.get("user") is not None:
        log_event(get_db(), "auth.logout", guarded=True)
    session.clear()
    flash("You have been signed out.", "success")
    generate_csrf_token()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------

def _requested_page() -> int:
    return max(request.args.get("page", type=int) or 1, 1)


def paginate(total: int, requested: int) -> dict:
    total_pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(requested, 1), total_pages)
    return {
        "page": page,
        "total_pages": total_pages,
        "total": total,
        "offset": (page - 1) * PAGE_SIZE,
        "has_prev": page > 1,
        "has_next": page < total_pages,
    }


def _page_for_id(ordered_ids: list[int], target_id: int | None, requested: int) -> int:
    if target_id is None or target_id not in ordered_ids:
        return requested
    return ordered_ids.index(target_id) // PAGE_SIZE + 1


def _loan_clauses(
    member_id: int | None, query: str, status: str
) -> tuple[str, list[object]]:
    clauses = ["l.returned_on IS NULL"]
    params: list[object] = []

    if member_id is not None:
        clauses.append("l.member_id = ?")
        params.append(member_id)

    if query:
        like = _like_pattern(query)
        clauses.append(
            "(m.name LIKE ? ESCAPE '\\' OR b.title LIKE ? ESCAPE '\\' "
            "OR b.author LIKE ? ESCAPE '\\' OR c.accession_no LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like, like])

    if status == "overdue":
        clauses.append("l.due_on < date('now', 'localtime')")
    elif status == "due_soon":
        clauses.append(
            "l.due_on >= date('now', 'localtime') "
            "AND l.due_on <= date('now', 'localtime', '+3 day')"
        )
    elif status == "current":
        clauses.append("l.due_on >= date('now', 'localtime')")

    return " AND ".join(clauses), params


def loan_rows(
    db: sqlite3.Connection,
    member_id: int | None = None,
    query: str = "",
    status: str = "all",
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    where, params = _loan_clauses(member_id, query, status)

    sql = f"""
        SELECT l.id, l.copy_id, l.member_id, l.borrowed_on, l.due_on,
               l.renewal_count,
               m.name AS member_name, m.course,
               b.id AS book_id, b.title, b.author, b.category,
               c.accession_no,
               CAST(julianday(date('now', 'localtime')) - julianday(l.due_on)
                    AS INTEGER) AS days_late
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        JOIN members m ON m.id = l.member_id
        WHERE {where}
        ORDER BY l.due_on, l.id
    """
    if limit is not None:
        sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
    return db.execute(sql, params).fetchall()


def loan_count(
    db: sqlite3.Connection,
    member_id: int | None = None,
    query: str = "",
    status: str = "all",
) -> int:
    where, params = _loan_clauses(member_id, query, status)
    sql = ("SELECT COUNT(*) FROM loans l JOIN copies c ON c.id = l.copy_id "
           "JOIN books b ON b.id = c.book_id JOIN members m ON m.id = l.member_id "
           f"WHERE {where}")
    return db.execute(sql, params).fetchone()[0]


def _table_exists(db: sqlite3.Connection, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone() is not None


def member_fine_balance_cents(db: sqlite3.Connection, member_id: int) -> int:
    """Unpaid fine balance in cents per the PR #28 ledger arithmetic.

    Balance is derived, never stored: per fine, assessed_cents minus all
    fine_transactions (payments and waivers), clamped per fine at 0 so an
    overpaid fine cannot cancel another fine's unpaid balance. When the
    fines tables do not
    exist yet (PR #28 merges before this PR), the balance is vacuously 0 —
    the same absent-table pattern as PR #24's holds hook.
    """
    if not _table_exists(db, "fines"):
        return 0
    if not _table_exists(db, "fine_transactions"):
        row = db.execute(
            "SELECT COALESCE(SUM(assessed_cents), 0) AS balance "
            "FROM fines WHERE member_id = ?",
            (member_id,),
        ).fetchone()
        return int(row["balance"] or 0)
    row = db.execute(
        """
        SELECT COALESCE(
                   SUM(CASE WHEN balance > 0 THEN balance ELSE 0 END), 0
               ) AS balance FROM (
            SELECT f.assessed_cents
                 - COALESCE(SUM(t.amount_cents), 0) AS balance
            FROM fines f
            LEFT JOIN fine_transactions t ON t.fine_id = f.id
            WHERE f.member_id = ?
            GROUP BY f.id
        )
        """,
        (member_id,),
    ).fetchone()
    return int(row["balance"] or 0)


def member_borrow_state(db: sqlite3.Connection, member_id: int) -> dict:
    """Cosmetic mirror of the loan-limit policy for display surfaces.

    The server-side refusal in borrow() re-checks inside the write
    transaction; this only feeds counters and the blocked reason shown to
    desk staff. Overdue uses the app-wide boundary: due_on < today (a loan
    due today does not block, matching PR #24 renewals).
    """
    active = db.execute(
        "SELECT COUNT(*) FROM loans WHERE member_id = ? AND returned_on IS NULL",
        (member_id,),
    ).fetchone()[0]
    overdue = db.execute(
        """
        SELECT COUNT(*) FROM loans
        WHERE member_id = ? AND returned_on IS NULL
          AND due_on < date('now', 'localtime')
        """,
        (member_id,),
    ).fetchone()[0]
    fine_cents = member_fine_balance_cents(db, member_id)
    reason = ""
    if active >= MAX_ACTIVE_LOANS:
        reason = f"At the {MAX_ACTIVE_LOANS}-loan limit"
    elif overdue:
        reason = "Has an overdue loan"
    elif fine_cents > 0:
        reason = f"Owes {fine_cents / 100:,.2f} in unpaid fines"
    return {
        "active_loans": active,
        "max_active_loans": MAX_ACTIVE_LOANS,
        "overdue_loans": overdue,
        "fine_balance_cents": fine_cents,
        "blocked_reason": reason,
    }


def _borrow_limit_refusal(db: sqlite3.Connection, member) -> str | None:
    """First loan-limit refusal for this member, or None when borrowing is allowed.

    Precedence within the limits: cap, then overdue, then fines. Callers run
    the existing copy/held/title refusals first (see borrow()), so a copy
    problem is always reported as that copy problem.
    """
    state = member_borrow_state(db, member["id"])
    name = member["name"]
    if state["active_loans"] >= MAX_ACTIVE_LOANS:
        return (
            f"Borrow refused: {name} has reached the limit of "
            f"{MAX_ACTIVE_LOANS} active loans "
            f"({state['active_loans']} active loans). "
            "Return a loan before borrowing more."
        )
    if state["overdue_loans"]:
        earliest = db.execute(
            """
            SELECT b.title, l.due_on
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            JOIN books b ON b.id = c.book_id
            WHERE l.member_id = ? AND l.returned_on IS NULL
              AND l.due_on < date('now', 'localtime')
            ORDER BY l.due_on, l.id
            LIMIT 1
            """,
            (member["id"],),
        ).fetchone()
        count = state["overdue_loans"]
        what = "an overdue loan" if count == 1 else f"{count} overdue loans"
        detail = ""
        if earliest is not None:
            detail = f" Earliest: '{earliest['title']}' due {earliest['due_on']}."
        return (
            f"Borrow refused: {name} has {what}.{detail} "
            "Return overdue loans before borrowing more."
        )
    if state["fine_balance_cents"] > 0:
        owed = state["fine_balance_cents"] / 100
        return (
            f"Borrow refused: {name} owes {owed:,.2f} in unpaid fines. "
            "Settle the fine balance before borrowing more."
        )
    return None


def history_rows(
    db: sqlite3.Connection, member_id: int, limit: int = 20
) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT l.id, l.borrowed_on, l.due_on, l.returned_on,
               b.title, b.author, c.accession_no
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        WHERE l.member_id = ? AND l.returned_on IS NOT NULL
        ORDER BY l.returned_on DESC, l.id DESC
        LIMIT ?
        """,
        (member_id, limit),
    ).fetchall()


MAX_ACTIVE_HOLDS = 3
HOLD_PICKUP_DAYS = 7
ACTIVE_HOLD_STATUSES = ("queued", "ready")


def _assign_copy_to_first_queued(db, copy_id, book_id, today):
    """Bind a free copy to the first queued hold for its title.

    Sets that hold ready with a fresh pickup window (ready today, expires
    today + HOLD_PICKUP_DAYS) and marks the copy held. Returns the holder
    name, or None when nobody is queued (caller frees the copy).
    """
    nxt = db.execute(
        """
        SELECT h.id, m.name AS member_name FROM holds h
        JOIN members m ON m.id = h.member_id
        WHERE h.book_id = ? AND h.status = 'queued'
        ORDER BY h.placed_on, h.id
        LIMIT 1
        """,
        (book_id,),
    ).fetchone()
    if nxt is None:
        return None
    expires_on = today + timedelta(days=HOLD_PICKUP_DAYS)
    changed = db.execute(
        "UPDATE holds SET status = 'ready', copy_id = ?, ready_on = ?, "
        "expires_on = ? WHERE id = ? AND status = 'queued'",
        (copy_id, today.isoformat(), expires_on.isoformat(), nxt["id"]),
    )
    if changed.rowcount != 1:
        return None
    db.execute(
        "UPDATE copies SET status = 'held' WHERE id = ?", (copy_id,)
    )
    return nxt["member_name"]


def _free_or_reassign_copy(db, copy_id, book_id, today):
    """After a copy leaves a ready hold: next queued hold takes it, else shelf."""
    holder = _assign_copy_to_first_queued(db, copy_id, book_id, today)
    if holder is None:
        db.execute(
            "UPDATE copies SET status = 'available' WHERE id = ?", (copy_id,)
        )
    return holder


def expire_ready_holds(db, today=None):
    """Lazily expire ready holds past their pickup window (no cron).

    An expired ready hold frees its copy to the next queued hold with a
    fresh window starting today, or back to the shelf when the queue ends.
    Safe to call at the top of every relevant read/action.
    """
    day = today or date.today()
    own_transaction = not db.in_transaction
    if own_transaction:
        try:
            db.execute("BEGIN IMMEDIATE")
        except sqlite3.Error:
            # Locked DB (another writer holds BEGIN IMMEDIATE): expiry is
            # lazy, so defer to the next unlocked call instead of failing
            # the read/action that merely piggybacks on it. The caller's
            # own write path still hits the lock and refuses as before.
            return 0
    try:
        stale = db.execute(
            """
            SELECT h.id, h.copy_id, h.book_id FROM holds h
            WHERE h.status = 'ready' AND h.expires_on < ?
            ORDER BY h.expires_on, h.id
            """,
            (day.isoformat(),),
        ).fetchall()
        count = 0
        for hold in stale:
            changed = db.execute(
                "UPDATE holds SET status = 'expired' "
                "WHERE id = ? AND status = 'ready'",
                (hold["id"],),
            )
            if changed.rowcount != 1:
                continue
            count += 1
            if hold["copy_id"] is not None:
                _free_or_reassign_copy(
                    db, hold["copy_id"], hold["book_id"], day
                )
    except sqlite3.Error:
        if own_transaction and db.in_transaction:
            db.execute("ROLLBACK")
        raise
    if own_transaction:
        db.execute("COMMIT")
    return count


def active_hold_by_another_member(db, member_id, book_id, copy_id=None):
    """PR #24 seam: another member's queued/ready hold on this title/copy.

    Title-level queued holds (copy_id NULL) block too, so a renewal can be
    refused while the other member is still waiting for a copy to return.
    """
    sql = (
        "SELECT 1 FROM holds WHERE member_id <> ? "
        "AND status IN ('queued', 'ready') AND (book_id = ?"
    )
    params: list[object] = [member_id, book_id]
    if copy_id is not None:
        sql += " OR copy_id = ?"
        params.append(copy_id)
    sql += ") LIMIT 1"
    return db.execute(sql, params).fetchone() is not None


def hold_queue(db, book_id):
    """Active holds for a title in FIFO order, with 1-based positions."""
    rows = db.execute(
        """
        SELECT h.id, h.member_id, h.book_id, h.copy_id, h.status,
               h.placed_on, h.ready_on, h.expires_on,
               m.name AS member_name, c.accession_no
        FROM holds h
        JOIN members m ON m.id = h.member_id
        LEFT JOIN copies c ON c.id = h.copy_id
        WHERE h.book_id = ? AND h.status IN ('queued', 'ready')
        ORDER BY h.placed_on, h.id
        """,
        (book_id,),
    ).fetchall()
    return [
        {**dict(row), "position": index}
        for index, row in enumerate(rows, start=1)
    ]


def my_hold_rows(db, member_id):
    """A member's active holds with title, copy, and queue position."""
    rows = db.execute(
        """
        SELECT h.id, h.member_id, h.book_id, h.copy_id, h.status,
               h.placed_on, h.ready_on, h.expires_on,
               b.title, c.accession_no
        FROM holds h
        JOIN books b ON b.id = h.book_id
        LEFT JOIN copies c ON c.id = h.copy_id
        WHERE h.member_id = ? AND h.status IN ('queued', 'ready')
        ORDER BY h.placed_on, h.id
        """,
        (member_id,),
    ).fetchall()
    positions = {}
    for book_id in {row["book_id"] for row in rows}:
        for item in hold_queue(db, book_id):
            positions[item["id"]] = item["position"]
    return [
        {**dict(row), "position": positions.get(row["id"])} for row in rows
    ]


# PR-S8a (Decision D-S8a-1): pre-aggregate loan counts in one pass. The
# direct ``LEFT JOIN loans ON l.copy_id = c.id`` measured 24.5s at FULL
# scale (dashboard 24.1s) because returned loans have no copy_id index, so
# SQLite rescans loans once per copy ("SCAN l LEFT-JOIN"). Counting per
# book before the join -- the D-S6-7 TOP_FIVE_SQL shape -- returns
# identical rows and order (zero-loan books included via COALESCE).
POPULAR_BOOKS_SQL = """
    SELECT b.id, b.title, b.author, b.category,
           COALESCE(pop.loans, 0) AS loans,
           (SELECT COUNT(*) FROM copies c WHERE c.book_id = b.id) AS owned,
           (SELECT COUNT(*) FROM copies c
            WHERE c.book_id = b.id AND c.status = 'available') AS available
    FROM books b
    LEFT JOIN (
        SELECT c.book_id AS book_id, COUNT(*) AS loans
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        GROUP BY c.book_id
    ) pop ON pop.book_id = b.id
    ORDER BY loans DESC, b.title COLLATE NOCASE
    LIMIT ?
"""


def popular_books(
    db: sqlite3.Connection, limit: int = 5
) -> list[sqlite3.Row]:
    return db.execute(POPULAR_BOOKS_SQL, (limit,)).fetchall()


def related_books(
    db: sqlite3.Connection, book_id: int, limit: int = 4
) -> list[sqlite3.Row]:
    """Titles borrowed by readers who also borrowed *book_id*."""
    return db.execute(
        """
        SELECT b.id, b.title, b.author, b.category,
               COUNT(*) AS score,
               (SELECT COUNT(*) FROM copies c
                WHERE c.book_id = b.id AND c.status = 'available') AS available
        FROM loans anchor
        JOIN copies ac ON ac.id = anchor.copy_id
        JOIN loans peer ON peer.member_id = anchor.member_id
                       AND peer.copy_id <> anchor.copy_id
        JOIN copies pc ON pc.id = peer.copy_id
        JOIN books b ON b.id = pc.book_id
        WHERE ac.book_id = ? AND b.id <> ?
        GROUP BY b.id
        HAVING (SELECT COUNT(*) FROM copies c
                WHERE c.book_id = b.id AND c.status = 'available') > 0
        ORDER BY score DESC, b.title COLLATE NOCASE
        LIMIT ?
        """,
        (book_id, book_id, limit),
    ).fetchall()


# --- Member-detail suggestions (Decision 9, PR-S7b) ------------------------
# Ready-to-borrow and recommendations are SQL predicates over the catalog,
# paged PAGE_SIZE rows at a time, never Python loops over the whole
# population. The member x title product is arithmetic only.

_READY_TO_BORROW_FROM = """
    FROM books b
    WHERE EXISTS (
        SELECT 1 FROM copies free
        WHERE free.book_id = b.id AND free.status = 'available')
      AND NOT EXISTS (
        SELECT 1 FROM loans held
        JOIN copies held_copy ON held_copy.id = held.copy_id
        WHERE held.member_id = ? AND held.returned_on IS NULL
          AND held_copy.book_id = b.id)
"""

_MEMBER_PEER_CTE = """
    WITH peers AS (
            SELECT DISTINCT peer.member_id AS member_id
            FROM loans mine
            JOIN copies mine_copy ON mine_copy.id = mine.copy_id
            JOIN loans peer ON peer.returned_on IS NULL
                           AND peer.member_id <> mine.member_id
            JOIN copies peer_copy ON peer_copy.id = peer.copy_id
                               AND peer_copy.book_id = mine_copy.book_id
            WHERE mine.member_id = ? AND mine.returned_on IS NULL
        ),
        read_books AS (
            SELECT DISTINCT c.book_id AS book_id
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            WHERE l.member_id = ?
        ),
        peer_books AS (
            SELECT c.book_id AS book_id, COUNT(*) AS score
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            JOIN peers p ON p.member_id = l.member_id
            WHERE l.returned_on IS NULL
              AND c.book_id NOT IN (SELECT book_id FROM read_books)
            GROUP BY c.book_id
        )
"""

_MEMBER_READ_CTE = """
    WITH read_books AS (
            SELECT DISTINCT c.book_id AS book_id
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            WHERE l.member_id = ?
        )
"""

# Ranking rule: co-borrower picks first, by how many peers currently hold
# the title (score DESC), then title, then id so the order is total.
_MEMBER_PEER_ROWS = """
    SELECT b.id, b.title, b.author, b.category, pb.score,
           (SELECT COUNT(*) FROM copies free
            WHERE free.book_id = b.id AND free.status = 'available') AS available
    FROM peer_books pb
    JOIN books b ON b.id = pb.book_id
    WHERE EXISTS (
        SELECT 1 FROM copies free
        WHERE free.book_id = b.id AND free.status = 'available')
    ORDER BY pb.score DESC, b.title COLLATE NOCASE, b.id
"""

# Fallback pool when no co-borrower pick survives the exclusions: titles
# this member has never read, ranked by all-time loans, then title and id.
_MEMBER_POPULAR_ROWS = """
    SELECT b.id, b.title, b.author, b.category,
           COALESCE(pop.loans, 0) AS score,
           (SELECT COUNT(*) FROM copies free
            WHERE free.book_id = b.id AND free.status = 'available') AS available
    FROM books b
    LEFT JOIN (
        SELECT c.book_id AS book_id, COUNT(*) AS loans
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        GROUP BY c.book_id
    ) pop ON pop.book_id = b.id
    WHERE b.id NOT IN (SELECT book_id FROM read_books)
      AND EXISTS (
        SELECT 1 FROM copies free
        WHERE free.book_id = b.id AND free.status = 'available')
    ORDER BY score DESC, b.title COLLATE NOCASE, b.id
"""


def _member_ready_total(db: sqlite3.Connection, member_id: int) -> int:
    return db.execute(
        "SELECT COUNT(*) " + _READY_TO_BORROW_FROM, (member_id,)
    ).fetchone()[0]


def _member_ready_rows(
    db: sqlite3.Connection, member_id: int, limit: int, offset: int
) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT b.id, b.title, b.author, b.category "
        + _READY_TO_BORROW_FROM
        + " ORDER BY b.title COLLATE NOCASE, b.id LIMIT ? OFFSET ?",
        (member_id, int(limit), int(offset)),
    ).fetchall()


def member_recommendation_basis(
    db: sqlite3.Connection, member_id: int
) -> tuple[str, int]:
    """(basis, candidate total) for this member's recommendation pool.

    "peers" = books held right now by readers who share a current title;
    "popular" = the library-wide fallback, used only when the shared
    pool is empty. Both totals are SQL counts, never truncated.
    """
    peers_total = db.execute(
        _MEMBER_PEER_CTE
        + """
        SELECT COUNT(*) FROM peer_books pb
        WHERE EXISTS (
            SELECT 1 FROM copies free
            WHERE free.book_id = pb.book_id AND free.status = 'available')
        """,
        (member_id, member_id),
    ).fetchone()[0]
    if peers_total:
        return "peers", peers_total
    popular_total = db.execute(
        _MEMBER_READ_CTE
        + """
        SELECT COUNT(*)
        FROM books b
        WHERE b.id NOT IN (SELECT book_id FROM read_books)
          AND EXISTS (
            SELECT 1 FROM copies free
            WHERE free.book_id = b.id AND free.status = 'available')
        """,
        (member_id,),
    ).fetchone()[0]
    return "popular", popular_total


def member_recommendation_rows(
    db: sqlite3.Connection,
    member_id: int,
    basis: str,
    limit: int,
    offset: int,
) -> list[sqlite3.Row]:
    if basis == "peers":
        return db.execute(
            _MEMBER_PEER_CTE
            + _MEMBER_PEER_ROWS
            + " LIMIT ? OFFSET ?",
            (member_id, member_id, int(limit), int(offset)),
        ).fetchall()
    return db.execute(
        _MEMBER_READ_CTE
        + _MEMBER_POPULAR_ROWS
        + " LIMIT ? OFFSET ?",
        (member_id, int(limit), int(offset)),
    ).fetchall()


def recommendations_for_member(
    db: sqlite3.Connection, member_id: int, limit: int = 4
) -> list[dict]:
    """Books held by readers who share at least one current title.

    Kept for the student dashboard's short list; the member page pages the
    same SQL pool through member_suggestions.
    """
    basis, total = member_recommendation_basis(db, member_id)
    reason = (
        "Readers who share your titles also borrowed this"
        if basis == "peers"
        else "Popular across the library right now"
    )
    rows = (
        member_recommendation_rows(db, member_id, basis, limit, 0)
        if total
        else []
    )
    return [{**dict(row), "reason": reason} for row in rows]


def member_suggestions(
    db: sqlite3.Connection,
    member_id: int,
    ready_page: int = 1,
    rec_page: int = 1,
) -> dict:
    """Paged member-detail candidates: ready-to-borrow and recommendations."""
    ready_total = _member_ready_total(db, member_id)
    ready_pager = paginate(ready_total, ready_page)
    ready_rows = _member_ready_rows(
        db, member_id, PAGE_SIZE, ready_pager["offset"]
    )

    rec_basis, rec_total = member_recommendation_basis(db, member_id)
    rec_pager = paginate(rec_total, rec_page)
    rec_rows = (
        member_recommendation_rows(
            db, member_id, rec_basis, PAGE_SIZE, rec_pager["offset"]
        )
        if rec_total
        else []
    )

    product_count = db.execute(
        "SELECT (SELECT COUNT(*) FROM members) * (SELECT COUNT(*) FROM books)"
    ).fetchone()[0]
    return {
        "ready": {
            "rows": ready_rows,
            "pager": ready_pager,
            "total": ready_total,
        },
        "recommendations": {
            "rows": rec_rows,
            "pager": rec_pager,
            "total": rec_total,
            "basis": rec_basis,
        },
        "product_count": product_count,
    }


def _catalog_query(
    query: str, category: str, availability: str, sort: str
) -> tuple[str, str, str, list[object]]:
    where = ["1 = 1"]
    params: list[object] = []

    if query:
        like = _like_pattern(query)
        where.append(
            "(b.title LIKE ? ESCAPE '\\' OR b.author LIKE ? ESCAPE '\\' "
            "OR b.isbn LIKE ? ESCAPE '\\')"
        )
        params.extend([like, like, like])
    if category:
        where.append("b.category = ?")
        params.append(category)

    having = ""
    if availability == "available":
        having = "HAVING available > 0"
    elif availability == "unavailable":
        having = "HAVING available = 0"
    elif availability == "low":
        having = "HAVING available > 0 AND available <= 1"

    order = {
        "title": "b.title COLLATE NOCASE, b.id",
        "author": "b.author COLLATE NOCASE, b.id",
        "newest": "b.id DESC",
        "available": "available DESC, b.title COLLATE NOCASE, b.id",
    }.get(sort, "b.title COLLATE NOCASE, b.id")

    return " AND ".join(where), having, order, params


_CATALOG_COLUMNS = ("b.id, b.title, b.author, b.isbn, b.category, COUNT(c.id) AS owned,"
                    " SUM(CASE WHEN c.status = 'available' THEN 1 ELSE 0 END) AS available")


def catalog_rows(
    db: sqlite3.Connection,
    query: str = "",
    category: str = "",
    availability: str = "",
    sort: str = "title",
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    where, having, order, params = _catalog_query(query, category, availability, sort)
    sql = f"""
        SELECT {_CATALOG_COLUMNS}
        FROM books b
        LEFT JOIN copies c ON c.book_id = b.id
        WHERE {where}
        GROUP BY b.id
        {having}
        ORDER BY {order}
    """
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = [*params, int(limit), int(offset)]
    return db.execute(sql, params).fetchall()


def catalog_count(
    db: sqlite3.Connection,
    query: str = "",
    category: str = "",
    availability: str = "",
) -> int:
    where, having, _order, params = _catalog_query(query, category, availability, "title")
    sql = (f"SELECT COUNT(*) FROM (SELECT {_CATALOG_COLUMNS} FROM books b "
           f"LEFT JOIN copies c ON c.book_id = b.id WHERE {where} GROUP BY b.id {having})")
    return db.execute(sql, params).fetchone()[0]


def _catalog_ids(db, query="", category="", availability="", sort="title"):
    where, having, order, params = _catalog_query(query, category, availability, sort)
    sql = ("SELECT b.id, SUM(CASE WHEN c.status = 'available' THEN 1 ELSE 0 END) "
           f"AS available FROM books b LEFT JOIN copies c ON c.book_id = b.id "
           f"WHERE {where} GROUP BY b.id {having} ORDER BY {order}")
    return [row[0] for row in db.execute(sql, params)]


def _member_query(
    query: str, course: str, year_level: int, status: str
) -> tuple[str, str, list[object]]:
    where = ["1 = 1"]
    params: list[object] = []

    if query:
        like = _like_pattern(query)
        where.append("(m.name LIKE ? ESCAPE '\\' OR m.course LIKE ? ESCAPE '\\')")
        params.extend([like, like])
    if course:
        where.append("m.course = ?")
        params.append(course)
    if year_level:
        where.append("m.year_level = ?")
        params.append(year_level)

    having = ""
    if status == "active":
        having = "HAVING SUM(CASE WHEN l.id IS NOT NULL AND l.returned_on IS NULL THEN 1 ELSE 0 END) > 0"
    elif status == "overdue":
        having = (
            "HAVING SUM(CASE WHEN l.id IS NOT NULL AND l.returned_on IS NULL "
            "AND l.due_on < date('now', 'localtime') THEN 1 ELSE 0 END) > 0"
        )
    elif status == "none":
        having = "HAVING SUM(CASE WHEN l.id IS NOT NULL AND l.returned_on IS NULL THEN 1 ELSE 0 END) = 0"

    return " AND ".join(where), having, params


_MEMBER_COLUMNS = ("m.id, m.name, m.course, m.year_level, COUNT(l.id) AS total_loans,"
                   " SUM(CASE WHEN l.id IS NOT NULL AND l.returned_on IS NULL THEN 1 ELSE 0 END) AS active_loans,"
                   " SUM(CASE WHEN l.id IS NOT NULL AND l.returned_on IS NULL AND l.due_on < date('now', 'localtime')"
                   " THEN 1 ELSE 0 END) AS overdue,"
                   " (SELECT u.username FROM users u"
                   " WHERE u.member_id = m.id ORDER BY u.id LIMIT 1) AS portal_username")


def member_rows(
    db: sqlite3.Connection,
    query: str = "",
    course: str = "",
    year_level: int = 0,
    status: str = "all",
    limit: int | None = None,
    offset: int = 0,
) -> list[sqlite3.Row]:
    where, having, params = _member_query(query, course, year_level, status)
    sql = f"""
        SELECT {_MEMBER_COLUMNS}
        FROM members m
        LEFT JOIN loans l ON l.member_id = m.id
        WHERE {where}
        GROUP BY m.id
        {having}
        ORDER BY m.name COLLATE NOCASE, m.id
    """
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params = [*params, int(limit), int(offset)]
    return db.execute(sql, params).fetchall()


def member_count(
    db: sqlite3.Connection,
    query: str = "",
    course: str = "",
    year_level: int = 0,
    status: str = "all",
) -> int:
    where, having, params = _member_query(query, course, year_level, status)
    sql = (f"SELECT COUNT(*) FROM (SELECT {_MEMBER_COLUMNS} FROM members m "
           f"LEFT JOIN loans l ON l.member_id = m.id WHERE {where} GROUP BY m.id {having})")
    return db.execute(sql, params).fetchone()[0]


def _member_ids(db, query="", course="", year_level=0, status="all"):
    where, having, params = _member_query(query, course, year_level, status)
    sql = (f"SELECT m.id FROM members m LEFT JOIN loans l ON l.member_id = m.id "
           f"WHERE {where} GROUP BY m.id {having} ORDER BY m.name COLLATE NOCASE, m.id")
    return [row[0] for row in db.execute(sql, params)]


def dashboard_stats(db: sqlite3.Connection) -> dict:
    row = db.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM books) AS titles,
            (SELECT COUNT(*) FROM copies) AS copies,
            (SELECT COUNT(*) FROM copies WHERE status = 'available') AS available,
            (SELECT COUNT(*) FROM copies WHERE status = 'on_loan') AS on_loan,
            (SELECT COUNT(*) FROM members) AS members,
            (SELECT COUNT(DISTINCT member_id) FROM loans
             WHERE returned_on IS NULL) AS active_members,
            (SELECT COUNT(*) FROM loans WHERE returned_on IS NULL) AS active_loans,
            (SELECT COUNT(*) FROM loans WHERE returned_on IS NULL
             AND due_on < date('now', 'localtime')) AS overdue,
            (SELECT COUNT(*) FROM loans WHERE returned_on IS NULL
             AND due_on = date('now', 'localtime')) AS due_today,
            (SELECT COUNT(*) FROM loans) AS total_loans
        """
    ).fetchone()
    stats = dict(row)
    stats["availability_pct"] = (
        round(stats["available"] / stats["copies"] * 100)
        if stats["copies"]
        else 0
    )
    return stats


# ---------------------------------------------------------------------------
# Notifications (in-app only; no mailer, no cron/worker in this offline app)
# ---------------------------------------------------------------------------
# Kinds (fixed): due_soon, overdue, hold_ready, hold_expired, fine_assessed.
# Generated lazily and idempotently on portal loads (INSERT OR IGNORE on
# dedupe_key). due_soon/overdue keys embed due_on, so a renewal moving
# due_on re-arms a fresh notice while an unchanged date never repeats;
# returned loans are never selected. Boundary: due_soon is
# today <= due_on <= today+3 days (inclusive); overdue is due_on < today.
# hold_ready/hold_expired read the holds table and fine_assessed the fines
# ledger from earlier chain PRs: guarded, vacuous here, live at merge.

def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def generate_notifications(db: sqlite3.Connection, member_id: int, today: date) -> None:
    """Create this member's missing notifications from observable rows."""
    created = today.isoformat()

    def add(kind, title, body, key, loan_id=None, hold_id=None, fine_id=None, due_on=None):
        db.execute(
            "INSERT OR IGNORE INTO notifications (member_id, kind, title, body, "
            "loan_id, hold_id, fine_id, due_on, dedupe_key, created_on) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (member_id, kind, title, body, loan_id, hold_id, fine_id, due_on, key, created),
        )

    for loan in db.execute(
        """
        SELECT l.id, l.due_on, b.title FROM loans l
        JOIN copies c ON c.id = l.copy_id JOIN books b ON b.id = c.book_id
        WHERE l.member_id = ? AND l.returned_on IS NULL
          AND l.due_on <= ?
        """,
        (member_id, (today + timedelta(days=3)).isoformat()),
    ):
        title, due = loan["title"], loan["due_on"]
        if due < created:
            add("overdue", f"Overdue: {title}",
                f"'{title}' was due on {due} and is now overdue. Please return it at the circulation desk.",
                f"overdue:{member_id}:{loan['id']}:{due}", loan_id=loan["id"], due_on=due)
        else:
            add("due_soon", f"Due soon: {title}",
                f"'{title}' is due on {due}. Return it at the desk by then.",
                f"due_soon:{member_id}:{loan['id']}:{due}", loan_id=loan["id"], due_on=due)

    # Merge-composed holds seam: vacuous until the holds table exists.
    if {"member_id", "status", "book_id", "expires_on"} <= _table_columns(db, "holds"):
        for hold in db.execute(
            "SELECT h.id, h.expires_on, b.title FROM holds h "
            "JOIN books b ON b.id = h.book_id "
            "WHERE h.member_id = ? AND h.status = 'ready'", (member_id,),
        ):
            until = f" until {hold['expires_on']}" if hold["expires_on"] else ""
            add("hold_ready", f"Ready for pickup: {hold['title']}",
                f"'{hold['title']}' is held for you at the desk{until}.",
                f"hold_ready:{member_id}:{hold['id']}", hold_id=hold["id"])
        for hold in db.execute(
            "SELECT h.id, b.title FROM holds h JOIN books b ON b.id = h.book_id "
            "WHERE h.member_id = ? AND h.status = 'expired'", (member_id,),
        ):
            add("hold_expired", f"Hold expired: {hold['title']}",
                f"Your hold on '{hold['title']}' expired before pickup. Place a new hold from the catalog if you still want it.",
                f"hold_expired:{member_id}:{hold['id']}", hold_id=hold["id"])

    # Merge-composed fines seam: vacuous until the fines ledger exists.
    if {"member_id", "loan_id", "assessed_cents", "assessed_on"} <= _table_columns(db, "fines"):
        for fine in db.execute(
            "SELECT f.id, f.loan_id, f.assessed_cents, f.assessed_on, b.title "
            "FROM fines f JOIN loans l ON l.id = f.loan_id "
            "JOIN copies c ON c.id = l.copy_id JOIN books b ON b.id = c.book_id "
            "WHERE f.member_id = ?", (member_id,),
        ):
            add("fine_assessed", f"Fine assessed: {fine['title']}",
                f"A fine of {fine['assessed_cents'] / 100:.2f} was assessed on {fine['assessed_on']} for '{fine['title']}'. See My loans for the balance.",
                f"fine_assessed:{member_id}:{fine['id']}", loan_id=fine["loan_id"], fine_id=fine["id"])


def _notification_member() -> sqlite3.Row | None:
    """Current student member for notification endpoints, else None."""
    if g.get("user") is None or g.user["role"] != "student":
        return None
    return get_current_member()


@app.get("/notifications")
@login_required
def notifications():
    if g.user["role"] != "student":
        flash("Notifications are in the student portal.", "error")
        return redirect(url_for("dashboard"))

    member = get_current_member()
    if member is None:
        return render_template("no_member.html")

    db = get_db()
    generate_notifications(db, member["id"], date.today())
    rows = db.execute(
        """
        SELECT id, kind, title, body, loan_id, hold_id, fine_id, due_on,
               created_on, read_on
        FROM notifications
        WHERE member_id = ?
        ORDER BY created_on DESC, id DESC
        """,
        (member["id"],),
    ).fetchall()
    return render_template(
        "notifications.html", member=member, notifications=rows
    )


@app.post("/notifications/<int:notification_id>/read")
@login_required
def mark_notification_read(notification_id: int):
    member = _notification_member()
    if member is None:
        flash("Notifications are in the student portal.", "error")
        return redirect(url_for("dashboard"))

    db = get_db()
    # Own only; re-marking keeps the first read_on (idempotent). A miss --
    # unknown id or another member's -- changes nothing and reports the
    # same generic message, so notification ids cannot be probed.
    changed = db.execute(
        """
        UPDATE notifications
        SET read_on = COALESCE(read_on, date('now', 'localtime'))
        WHERE id = ? AND member_id = ?
        """,
        (notification_id, member["id"]),
    )
    if changed.rowcount != 1:
        flash("That notification was not found.", "error")
    else:
        flash("Marked as read.", "success")
    return redirect(url_for("notifications"))


@app.post("/notifications/read-all")
@login_required
def mark_all_notifications_read():
    member = _notification_member()
    if member is None:
        flash("Notifications are in the student portal.", "error")
        return redirect(url_for("dashboard"))

    db = get_db()
    db.execute(
        """
        UPDATE notifications SET read_on = date('now', 'localtime')
        WHERE member_id = ? AND read_on IS NULL
        """,
        (member["id"],),
    )
    flash("All notifications marked as read.", "success")
    return redirect(url_for("notifications"))


# ---------------------------------------------------------------------------
# Dashboards
# ---------------------------------------------------------------------------

@app.get("/")
@login_required
def dashboard():
    expire_ready_holds(get_db())
    if is_staff(g.user):
        return librarian_dashboard()
    return student_dashboard()


def librarian_dashboard():
    db = get_db()
    stats = dashboard_stats(db)

    # Show the most overdue loans next to the soonest returns, so the table
    # reflects the whole active shelf instead of only the red rows.
    overdue_loans = loan_rows(db, status="overdue", limit=4)
    on_time_loans = loan_rows(db, status="current", limit=4)
    active_loans = overdue_loans + on_time_loans

    category_load = []
    for row in db.execute(
        """
        SELECT b.category,
               COUNT(c.id) AS copies,
               SUM(CASE WHEN c.status = 'available' THEN 1 ELSE 0 END) AS available
        FROM books b
        JOIN copies c ON c.book_id = b.id
        GROUP BY b.category
        ORDER BY copies DESC, b.category
        LIMIT 6
        """
    ):
        item = dict(row)
        item["pct"] = (
            round(item["copies"] / stats["copies"] * 100)
            if stats["copies"]
            else 0
        )
        category_load.append(item)

    recent = db.execute(
        """
        SELECT l.id, l.borrowed_on, l.returned_on,
               m.name AS member_name, b.title, c.accession_no
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        JOIN members m ON m.id = l.member_id
        ORDER BY COALESCE(l.returned_on, l.borrowed_on) DESC, l.id DESC
        LIMIT 6
        """
    ).fetchall()

    shown, total = active_announcements(db)
    return render_template(
        "dashboard.html",
        stats=stats,
        active_loans=active_loans,
        overdue_loans=overdue_loans,
        category_load=category_load,
        popular=popular_books(db, limit=5),
        recent=recent,
        announcements=shown,
        announcements_total=total,
    )


def student_dashboard():
    db = get_db()
    member = get_current_member()
    if member is None:
        return render_template("no_member.html")

    active_loans = loan_rows(db, member_id=member["id"])
    history = history_rows(db, member["id"], limit=6)
    recommendations = recommendations_for_member(db, member["id"], limit=4)

    totals = db.execute(
        """
        SELECT COUNT(*) AS total_loans,
               COUNT(DISTINCT CASE WHEN l.returned_on IS NOT NULL
                                   THEN c.book_id END) AS books_read
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        WHERE l.member_id = ?
        """,
        (member["id"],),
    ).fetchone()

    stats = {
        "active": len(active_loans),
        "overdue": sum(1 for loan in active_loans if loan["days_late"] > 0),
        "due_soon": sum(
            1 for loan in active_loans if -3 <= loan["days_late"] <= 0
        ),
        "total_loans": totals["total_loans"],
        "books_read": totals["books_read"],
    }

    shown, total = active_announcements(db)
    return render_template(
        "student_dashboard.html",
        member=member,
        active_loans=active_loans,
        history=history,
        recommendations=recommendations,
        stats=stats,
        announcements=shown,
        announcements_total=total,
    )


def _renewals_used(loan) -> int:
    try:
        return int(loan["renewal_count"] or 0)
    except (IndexError, KeyError, TypeError, ValueError):
        return 0


def _loan_due_date(loan) -> date | None:
    try:
        return date.fromisoformat(str(loan["due_on"]))
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def _active_hold_by_another_member(db: sqlite3.Connection, loan) -> bool:
    """True when another member holds this loan's title/copy.

    Holds land in PR-26 (Wave 4). Until then there is no ``holds`` table
    and this is a vacuous pass. PR-26 merge expectation: a ``holds``
    table with ``member_id`` plus ``book_id`` and/or ``copy_id`` and an
    optional ``status`` (active unless cancelled/fulfilled/expired);
    tighten this seam to that schema at rebase, do not guess further.
    """
    has_holds = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'holds'"
    ).fetchone()
    if has_holds is None:
        return False
    columns = {row[1] for row in db.execute("PRAGMA table_info(holds)")}
    if "member_id" not in columns:
        return False
    conditions = ["member_id <> ?"]
    params: list[object] = [loan["member_id"]]
    matches: list[str] = []
    if "copy_id" in columns:
        matches.append("copy_id = ?")
        params.append(loan["copy_id"])
    if "book_id" in columns and "book_id" in loan.keys():
        matches.append("book_id = ?")
        params.append(loan["book_id"])
    if not matches:
        return False
    conditions.append("(" + " OR ".join(matches) + ")")
    if "status" in columns:
        conditions.append(
            "LOWER(COALESCE(status, 'active')) NOT IN "
            "('cancelled', 'canceled', 'fulfilled', 'expired')"
        )
    return db.execute(
        f"SELECT 1 FROM holds WHERE {' AND '.join(conditions)} LIMIT 1", params
    ).fetchone() is not None


def _renewal_availability(db: sqlite3.Connection, loan) -> dict:
    """UI mirror of the server renewal policy for one active loan row.

    Cosmetic only: renew_loan re-checks every rule server-side. Boundary:
    a loan due today is still renewable; yesterday is overdue.
    """
    used = _renewals_used(loan)
    remaining = max(0, MAX_RENEWALS - used)
    base = {"remaining": remaining, "used": used, "eligible": True, "reason": ""}
    if "returned_on" in loan.keys() and loan["returned_on"] is not None:
        return {**base, "eligible": False, "reason": "Already returned"}
    due = _loan_due_date(loan)
    if due is None:
        return {**base, "eligible": False, "reason": "Due date unclear"}
    if due < date.today():
        return {**base, "eligible": False, "reason": "Overdue — return at the desk"}
    if used >= MAX_RENEWALS:
        return {**base, "eligible": False, "reason": "Renewal limit reached"}
    if _active_hold_by_another_member(db, loan):
        return {**base, "eligible": False, "reason": "On hold for another member"}
    return base


# ---------------------------------------------------------------------------
# Announcements (librarian-authored broadcast; students read-only)
# ---------------------------------------------------------------------------
# Boundary with PR #31 notifications: those are per-member, generated from
# observable events, with per-user read state. Announcements are ambient
# notices a librarian writes once for everyone: no read state, no
# notification rows are created here. Text is plain text rendered through
# Jinja autoescaping (no raw-HTML/markdown processing). Create/delete only:
# there is no inline-edit pattern in this app, and a short-lived notice is
# honestly replaced by delete + recreate rather than a new edit surface.
# Expiry semantics: empty = no expiry; a date is active through that day
# (expires_on >= today); a past date at creation is refused, not stored.

ANNOUNCEMENT_TITLE_MAX = 120
ANNOUNCEMENT_BODY_MAX = 2000
ANNOUNCEMENT_DASHBOARD_MAX = 5


def active_announcements(db: sqlite3.Connection) -> tuple[list, int]:
    """Latest active rows newest-first, plus the honest active total."""
    today = date.today().isoformat()
    rows = db.execute(
        """
        SELECT id, title, body, created_by, created_on, expires_on
        FROM announcements
        WHERE expires_on IS NULL OR expires_on >= ?
        ORDER BY created_on DESC, id DESC
        LIMIT ?
        """,
        (today, ANNOUNCEMENT_DASHBOARD_MAX),
    ).fetchall()
    total = db.execute(
        """
        SELECT COUNT(*) FROM announcements
        WHERE expires_on IS NULL OR expires_on >= ?
        """,
        (today,),
    ).fetchone()[0]
    return rows, total


def render_announcements(db: sqlite3.Connection, form: dict | None = None):
    rows = db.execute(
        """
        SELECT id, title, body, created_by, created_on, expires_on
        FROM announcements
        ORDER BY created_on DESC, id DESC
        """
    ).fetchall()
    return render_template(
        "announcements.html",
        announcements=rows,
        ann_today=date.today().isoformat(),
        form=form or {"title": "", "body": "", "expires_on": ""},
        csrf_token=generate_csrf_token(),
        title_max=ANNOUNCEMENT_TITLE_MAX,
        body_max=ANNOUNCEMENT_BODY_MAX,
    )


@app.get("/announcements")
@librarian_required
def announcements():
    return render_announcements(get_db())


@app.post("/announcements")
@librarian_required
def create_announcement():
    db = get_db()
    form = {
        "title": (request.form.get("title") or "").strip(),
        "body": (request.form.get("body") or "").strip(),
        "expires_on": (request.form.get("expires_on") or "").strip(),
    }
    error = None
    expires_on = None
    if not form["title"]:
        error = "Announcement not posted: a title is required."
    elif len(form["title"]) > ANNOUNCEMENT_TITLE_MAX:
        error = (
            "Announcement not posted: title must be "
            f"{ANNOUNCEMENT_TITLE_MAX} characters or fewer."
        )
    elif not form["body"]:
        error = "Announcement not posted: a body is required."
    elif len(form["body"]) > ANNOUNCEMENT_BODY_MAX:
        error = (
            "Announcement not posted: body must be "
            f"{ANNOUNCEMENT_BODY_MAX} characters or fewer."
        )
    elif form["expires_on"]:
        try:
            parsed = date.fromisoformat(form["expires_on"])
        except ValueError:
            error = "Announcement not posted: expiry must be a date (YYYY-MM-DD)."
        else:
            if parsed < date.today():
                error = "Announcement not posted: expiry date is in the past."
            else:
                expires_on = parsed.isoformat()

    if error:
        # PR-22-style preservation: reopen the manage page with the
        # librarian's submitted values still in the form, no row created.
        flash(error, "error")
        return render_announcements(db, form)

    _cursor = db.execute(
        """
        INSERT INTO announcements (title, body, created_by, created_on, expires_on)
        VALUES (?, ?, ?, ?, ?)
        """,
        (form["title"], form["body"], g.user["username"],
         date.today().isoformat(), expires_on),
    )
    log_event(db, "announcement.created", "announcement", _cursor.lastrowid, {
        "title": form["title"],
    }, guarded=True)
    flash("Announcement posted for students.", "success")
    return redirect(url_for("announcements"))


@app.post("/announcements/<int:announcement_id>/delete")
@librarian_required
def delete_announcement(announcement_id: int):
    db = get_db()
    row = db.execute(
        "SELECT id, title FROM announcements WHERE id = ?", (announcement_id,)
    ).fetchone()
    if row is None:
        abort(404)
    db.execute("DELETE FROM announcements WHERE id = ?", (announcement_id,))
    log_event(db, "announcement.deleted", "announcement", announcement_id, {
        "title": row["title"],
    }, guarded=True)
    flash(f"Announcement '{row['title']}' deleted.", "success")
    return redirect(url_for("announcements"))


@app.get("/my-loans")
@login_required
def my_loans():
    if g.user["role"] != "student":
        return redirect(url_for("circulation"))

    db = get_db()
    expire_ready_holds(db)
    member = get_current_member()
    if member is None:
        return render_template("no_member.html")

    active_loans = loan_rows(db, member_id=member["id"])
    history = history_rows(db, member["id"], limit=40)

    return render_template(
        "my_loans.html",
        member=member,
        active_loans=active_loans,
        history=history,
        csrf_token=generate_csrf_token(),
        renewal_states={
            loan["id"]: _renewal_availability(db, loan) for loan in active_loans
        },
        my_holds=my_hold_rows(db, member["id"]),
        fines=fine_rows(db, member["id"]),
        fines_balance=member_fine_balance_cents(db, member["id"]),
        receipt_fines=receipt_fine_rows(db, member["id"]),
        borrow_state=member_borrow_state(db, member["id"]),
    )


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

@app.get("/catalog")
@login_required
def catalog():
    db = get_db()
    expire_ready_holds(db)
    query = (request.args.get("q") or "").strip()
    category = (request.args.get("category") or "").strip()
    availability = (request.args.get("availability") or "").strip()
    sort = (request.args.get("sort") or "title").strip()

    edit_id = request.args.get("edit", type=int)
    ids = _catalog_ids(db, query, category, availability, sort) if edit_id else []
    pager = paginate(catalog_count(db, query, category, availability),
                     _page_for_id(ids, edit_id, _requested_page()))
    books = catalog_rows(
        db, query, category, availability, sort,
        limit=PAGE_SIZE, offset=pager["offset"],
    )
    categories = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT category FROM books ORDER BY category COLLATE NOCASE"
        )
    ]
    total_titles = db.execute("SELECT COUNT(*) FROM books").fetchone()[0]
    book_add_old, book_add_field, _add_id = _take_old_form("book_add")
    book_edit_old, book_edit_field, book_edit_id = _take_old_form("book_edit")

    return render_template(
        "catalog.html",
        books=books,
        categories=categories,
        query=query,
        category=category,
        availability=availability,
        sort=sort,
        total_titles=total_titles,
        pager=pager,
        is_staff=is_staff(g.user),
        book_add_old=book_add_old,
        book_add_field=book_add_field,
        book_edit_old=book_edit_old,
        book_edit_field=book_edit_field,
        book_edit_id=book_edit_id,
        import_csrf_token=generate_csrf_token(),
    )


@app.get("/catalog/<int:book_id>")
@login_required
def book_detail(book_id: int):
    db = get_db()
    expire_ready_holds(db)
    book = db.execute(
        """
        SELECT b.id, b.title, b.author, b.isbn, b.category,
               COUNT(c.id) AS owned,
               SUM(CASE WHEN c.status = 'available' THEN 1 ELSE 0 END) AS available
        FROM books b
        LEFT JOIN copies c ON c.book_id = b.id
        WHERE b.id = ?
        GROUP BY b.id
        """,
        (book_id,),
    ).fetchone()
    if book is None:
        abort(404)

    owned, on_loan, available = dm.available_copies(db, book_id)
    copy_labels = {
        row["id"]: row["accession_no"]
        for row in db.execute(
            "SELECT id, accession_no FROM copies WHERE book_id = ?", (book_id,)
        )
    }

    staff = is_staff(g.user)
    if staff:
        copies = db.execute(
            """
            SELECT c.id, c.accession_no, c.status,
                   c.status_changed_on, c.status_changed_by,
                   l.id AS loan_id, l.borrowed_on, l.due_on,
                   m.name AS borrower,
                   held_hold.id AS held_hold_id,
                   held_member.name AS held_for,
                   held_hold.expires_on AS held_expires_on,
                   CAST(julianday(date('now', 'localtime')) - julianday(l.due_on)
                        AS INTEGER) AS days_late
            FROM copies c
            LEFT JOIN loans l ON l.copy_id = c.id AND l.returned_on IS NULL
            LEFT JOIN members m ON m.id = l.member_id
            LEFT JOIN holds held_hold
                   ON held_hold.copy_id = c.id AND held_hold.status = 'ready'
            LEFT JOIN members held_member ON held_member.id = held_hold.member_id
            WHERE c.book_id = ?
            ORDER BY c.accession_no
            """,
            (book_id,),
        ).fetchall()

        history = db.execute(
            """
            SELECT l.id, l.borrowed_on, l.due_on, l.returned_on,
                   m.name AS member_name, c.accession_no
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            JOIN members m ON m.id = l.member_id
            WHERE c.book_id = ?
            ORDER BY l.id DESC
            LIMIT 10
            """,
            (book_id,),
        ).fetchall()
    else:
        # Students never receive borrower identities or due dates: shape the
        # data here instead of only hiding it in the template.
        copies = db.execute(
            """
            SELECT c.id, c.accession_no, c.status
            FROM copies c
            WHERE c.book_id = ?
            ORDER BY c.accession_no
            """,
            (book_id,),
        ).fetchall()
        history = []

    available_copy_id = next(
        (row["id"] for row in copies if row["status"] == "available"), None
    )
    copies_old, copies_field, _copies_id = _take_old_form("add_copies")

    held_ids = {
        row["id"] for row in copies if row["status"] == "held"
    }
    queue = hold_queue(db, book_id)
    current_member = get_current_member()
    own_hold = next(
        (
            item
            for item in queue
            if current_member is not None
            and item["member_id"] == current_member["id"]
        ),
        None,
    )
    # Cosmetic mirror of the place-hold policy; the POST re-checks server-side.
    own_active = (
        len(my_hold_rows(db, current_member["id"]))
        if current_member is not None
        else 0
    )
    on_loan_here = current_member is not None and db.execute(
        """
        SELECT 1 FROM loans l
        JOIN copies c ON c.id = l.copy_id
        WHERE l.member_id = ? AND c.book_id = ? AND l.returned_on IS NULL
        LIMIT 1
        """,
        (current_member["id"], book_id),
    ).fetchone() is not None
    can_place_hold = (
        current_member is not None
        and own_hold is None
        and own_active < MAX_ACTIVE_HOLDS
        and not on_loan_here
    )
    member_list = (
        db.execute(
            "SELECT id, name, course FROM members ORDER BY name COLLATE NOCASE"
        ).fetchall()
        if staff
        else []
    )

    return render_template(
        "book_detail.html",
        book=book,
        copies=copies,
        copies_old=copies_old,
        copies_field=copies_field,
        history=history,
        queue=queue,
        own_hold=own_hold,
        can_place_hold=can_place_hold,
        own_active_holds=own_active,
        has_title_on_loan=on_loan_here,
        members=member_list,
        csrf_token=generate_csrf_token(),
        related=related_books(db, book_id, limit=4),
        owned_labels=[copy_labels[i] for i in sorted(owned)],
        on_loan_labels=[copy_labels[i] for i in sorted(on_loan)],
        available_labels=[
            copy_labels[i] for i in sorted(available) if i not in held_ids
        ],
        held_labels=[copy_labels[i] for i in sorted(held_ids)],
        unavailable_labels=[
            copy_labels[i] for i in sorted(owned - on_loan - available)
        ],
        available_copy_id=available_copy_id,
        is_staff=staff,
    )


@app.post("/catalog/add")
@librarian_required
def add_book():
    db = get_db()
    title = (request.form.get("title") or "").strip()
    author = (request.form.get("author") or "").strip()
    isbn = (request.form.get("isbn") or "").strip()
    category = (request.form.get("category") or "").strip()
    copies_count = request.form.get("copies", type=int) or 0

    missing = _first_missing(
        ("title", title), ("author", author), ("isbn", isbn), ("category", category)
    )
    if missing:
        flash("Add book refused: title, author, ISBN, and category are required.", "error")
        return _refuse("book_add", missing, f"{url_for('catalog')}#add-book")
    field_error = book_field_error(title, author, isbn, category)
    if field_error:
        flash(f"Add book refused: {field_error}", "error")
        # PR-9 cap converted to _refuse: culprit is the message's field word.
        culprit = field_error.split(" ", 1)[0].lower()
        return _refuse("book_add", culprit, f"{url_for('catalog')}#add-book")
    if not 1 <= copies_count <= 20:
        flash("Add book refused: copies must be between 1 and 20.", "error")
        return _refuse("book_add", "copies", f"{url_for('catalog')}#add-book")

    try:
        db.execute("BEGIN IMMEDIATE")
        cursor = db.execute(
            "INSERT INTO books (title, author, isbn, category) VALUES (?, ?, ?, ?)",
            (title, author, isbn, category),
        )
        book_id = cursor.lastrowid
        next_copy_id = db.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM copies"
        ).fetchone()[0]
        for offset in range(copies_count):
            copy_id = next_copy_id + offset
            db.execute(
                "INSERT INTO copies (id, book_id, accession_no, status) "
                "VALUES (?, ?, ?, 'available')",
                (copy_id, book_id, f"A{copy_id:04d}"),
            )
        log_event(db, "book.created", "book", book_id,
                  {"title": title, "isbn": isbn, "copies": copies_count})
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        flash("Add book refused: that ISBN already exists.", "error")
        return _refuse("book_add", "isbn", f"{url_for('catalog')}#add-book")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Add book refused: the database rejected the record.", "error")
        return redirect(url_for("catalog"))

    flash(f"Added '{title}' with {copies_count} copies.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


@app.post("/catalog/<int:book_id>/edit")
@librarian_required
def edit_book(book_id: int):
    db = get_db()
    book = db.execute("SELECT id, title FROM books WHERE id = ?", (book_id,)).fetchone()
    if book is None:
        abort(404)

    title = (request.form.get("title") or "").strip()
    author = (request.form.get("author") or "").strip()
    isbn = (request.form.get("isbn") or "").strip()
    category = (request.form.get("category") or "").strip()

    missing = _first_missing(
        ("title", title), ("author", author), ("isbn", isbn), ("category", category)
    )
    if missing:
        flash("Update refused: all book fields are required.", "error")
        return _refuse("book_edit", missing, url_for("catalog", edit=book_id), str(book_id))
    field_error = book_field_error(title, author, isbn, category)
    if field_error:
        flash(f"Update refused: {field_error}", "error")
        culprit = field_error.split(" ", 1)[0].lower()
        return _refuse("book_edit", culprit, url_for("catalog", edit=book_id), str(book_id))

    try:
        db.execute(
            "UPDATE books SET title = ?, author = ?, isbn = ?, category = ? "
            "WHERE id = ?",
            (title, author, isbn, category, book_id),
        )
    except sqlite3.IntegrityError:
        flash("Update refused: that ISBN already belongs to another title.", "error")
        return _refuse("book_edit", "isbn", url_for("catalog", edit=book_id), str(book_id))

    log_event(db, "book.edited", "book", book_id, {"title": title}, guarded=True)
    flash(f"Updated '{title}'.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


@app.post("/catalog/<int:book_id>/copies")
@librarian_required
def add_copies(book_id: int):
    db = get_db()
    expire_ready_holds(db)
    book = db.execute("SELECT id, title FROM books WHERE id = ?", (book_id,)).fetchone()
    if book is None:
        abort(404)

    copies_count = request.form.get("copies", type=int) or 0
    if not 1 <= copies_count <= 20:
        flash("Add copies refused: enter a number between 1 and 20.", "error")
        return _refuse("add_copies", "copies", url_for("book_detail", book_id=book_id))

    try:
        db.execute("BEGIN IMMEDIATE")
        next_copy_id = db.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM copies"
        ).fetchone()[0]
        for offset in range(copies_count):
            copy_id = next_copy_id + offset
            db.execute(
                "INSERT INTO copies (id, book_id, accession_no, status) "
                "VALUES (?, ?, ?, 'available')",
                (copy_id, book_id, f"A{copy_id:04d}"),
            )
            _assign_copy_to_first_queued(
                db, copy_id, book_id, date.today()
            )
        log_event(db, "book.copies_added", "book", book_id,
                  {"title": book["title"], "copies": copies_count})
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Add copies refused: the database rejected the record.", "error")
        return redirect(url_for("book_detail", book_id=book_id))

    flash(f"Added {copies_count} copies to '{book['title']}'.", "success")
    return redirect(url_for("book_detail", book_id=book_id))


@app.post("/catalog/<int:book_id>/delete")
@librarian_required
def delete_book(book_id: int):
    db = get_db()
    book = db.execute("SELECT id, title FROM books WHERE id = ?", (book_id,)).fetchone()
    if book is None:
        abort(404)

    active = db.execute(
        """
        SELECT COUNT(*)
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        WHERE c.book_id = ? AND l.returned_on IS NULL
        """,
        (book_id,),
    ).fetchone()[0]
    if active:
        flash(
            f"Remove refused: '{book['title']}' still has {active} active loan(s).",
            "error",
        )
        return redirect(url_for("catalog"))

    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM holds WHERE book_id = ?", (book_id,))
        db.execute(
            "DELETE FROM loans WHERE copy_id IN "
            "(SELECT id FROM copies WHERE book_id = ?)",
            (book_id,),
        )
        db.execute("DELETE FROM copies WHERE book_id = ?", (book_id,))
        db.execute("DELETE FROM books WHERE id = ?", (book_id,))
        log_event(db, "book.deleted", "book", book_id, {"title": book["title"]})
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Remove refused: the database rejected the change.", "error")
        return redirect(url_for("catalog"))

    flash(f"Removed '{book['title']}' from the catalog.", "success")
    return redirect(url_for("catalog"))


# Copy lifecycle: lost/withdrawn are terminal (no restore; a found copy
# re-enters via Add copies). Marking a loaned copy lost is out of scope:
# an on-loan copy must be returned first.
COPY_LIFECYCLE_ACTIONS = {
    "damage": ({"available"}, "damaged", "marked damaged and taken out of circulation"),
    "repair": ({"damaged"}, "available", "repaired and back on the shelf"),
    "lose": ({"available", "damaged"}, "lost", "marked lost; this copy cannot be restored here"),
    "withdraw": ({"available", "damaged"}, "withdrawn", "withdrawn from the collection; this cannot be undone here"),
}
COPY_STATUS_LABELS = {
    "available": "available",
    "on_loan": "on loan",
    "held": "held for pickup",
    "damaged": "damaged",
    "lost": "lost",
    "withdrawn": "withdrawn",
}


@app.post("/catalog/<int:book_id>/copies/<int:copy_id>/lifecycle")
@librarian_required
def copy_lifecycle(book_id: int, copy_id: int):
    db = get_db()
    copy = db.execute(
        """
        SELECT c.id, c.book_id, c.accession_no, c.status,
               m.name AS borrower
        FROM copies c
        LEFT JOIN loans l ON l.copy_id = c.id AND l.returned_on IS NULL
        LEFT JOIN members m ON m.id = l.member_id
        WHERE c.id = ? AND c.book_id = ?
        """,
        (copy_id, book_id),
    ).fetchone()
    if copy is None:
        abort(404)

    back = redirect(url_for("book_detail", book_id=book_id))
    action = (request.form.get("action") or "").strip()
    spec = COPY_LIFECYCLE_ACTIONS.get(action)
    if spec is None:
        flash("Lifecycle refused: unknown copy action.", "error")
        return back
    allowed_from, target, done_text = spec
    accession = copy["accession_no"]
    current = copy["status"]

    if current == "on_loan":
        who = f" to {copy['borrower']}" if copy["borrower"] else ""
        flash(f"Lifecycle refused: copy {accession} is on loan{who}. "
              "Return it first; a loaned copy cannot be marked damaged, lost, or withdrawn.", "error")
        return back
    if current == "held":
        flash(f"Lifecycle refused: copy {accession} is held for pickup. "
              "The holds desk path (collect or expire) owns this copy.", "error")
        return back
    if current in ("lost", "withdrawn"):
        flash(f"Lifecycle refused: copy {accession} is {current} and out of "
              "circulation. Lifecycle changes are closed for it.", "error")
        return back
    if current not in allowed_from:
        flash(
            f"Lifecycle refused: copy {accession} is already "
            f"{COPY_STATUS_LABELS.get(current, current)}, so this action "
            "does not apply.",
            "error",
        )
        return back

    try:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(
            "UPDATE copies SET status = ?, status_changed_on = ?, "
            "status_changed_by = ? WHERE id = ? AND status IN (%s)"
            % ", ".join("?" for _ in allowed_from),
            (target, date.today().isoformat(), g.user["username"], copy_id,
             *sorted(allowed_from)),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            flash(
                f"Lifecycle refused: copy {accession} changed just now; "
                "reload the page and try again.",
                "error",
            )
            return back
        log_event(
            db,
            "copy.restored" if target == "available" else "copy.retired",
            "copy", copy_id, {
                "book_id": book_id, "accession_no": accession,
                "status": target, "action": action,
            },
        )
        db.execute("COMMIT")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        flash("Lifecycle refused: the database rejected the change.", "error")
        return back

    flash(f"Copy {accession} {done_text}.", "success")
    return back


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------

@app.get("/members")
@librarian_required
def members():
    db = get_db()
    query = (request.args.get("q") or "").strip()
    course = (request.args.get("course") or "").strip()
    year_level = request.args.get("year", type=int) or 0
    status = (request.args.get("status") or "all").strip()

    edit_id = request.args.get("edit", type=int)
    ids = _member_ids(db, query, course, year_level, status) if edit_id else []
    pager = paginate(member_count(db, query, course, year_level, status),
                     _page_for_id(ids, edit_id, _requested_page()))
    rows = member_rows(
        db, query, course, year_level, status,
        limit=PAGE_SIZE, offset=pager["offset"],
    )
    where, having, tile_params = _member_query(query, course, year_level, status)
    tile_sub = (
        f"SELECT {_MEMBER_COLUMNS} FROM members m LEFT JOIN loans l "
        f"ON l.member_id = m.id WHERE {where} GROUP BY m.id {having}"
    )
    tile_row = db.execute(
        "SELECT COALESCE(SUM(active_loans > 0), 0), "
        f"COALESCE(SUM(overdue > 0), 0) FROM ({tile_sub})",
        tile_params,
    ).fetchone()
    courses = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT course FROM members ORDER BY course COLLATE NOCASE"
        )
    ]

    member_add_old, member_add_field, _member_add_id = _take_old_form("member_add")
    member_edit_old, member_edit_field, member_edit_id = _take_old_form("member_edit")
    return render_template(
        "members.html",
        members=rows,
        courses=courses,
        query=query,
        course=course,
        year_level=year_level,
        status=status,
        pager=pager,
        members_open_loans=tile_row[0],
        members_overdue=tile_row[1],
        total_members=db.execute("SELECT COUNT(*) FROM members").fetchone()[0],
        member_add_old=member_add_old,
        member_add_field=member_add_field,
        member_edit_old=member_edit_old,
        member_edit_field=member_edit_field,
        member_edit_id=member_edit_id,
        import_csrf_token=generate_csrf_token(),
    )


def _member_detail_page(member_id: int, portal_old=None, portal_field=None):
    db = get_db()
    member = db.execute(
        "SELECT * FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        abort(404)

    active_loans = loan_rows(db, member_id=member_id)
    history = history_rows(db, member_id, limit=10)
    suggestions = member_suggestions(
        db,
        member_id,
        ready_page=request.args.get("ready_page", type=int) or 1,
        rec_page=request.args.get("rec_page", type=int) or 1,
    )

    totals = db.execute(
        """
        SELECT COUNT(*) AS total_loans,
               COUNT(DISTINCT CASE WHEN l.returned_on IS NOT NULL
                                   THEN c.book_id END) AS books_read
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        WHERE l.member_id = ?
        """,
        (member_id,),
    ).fetchone()

    account = db.execute(
        "SELECT id, username, role FROM users WHERE member_id = ? "
        "ORDER BY id LIMIT 1",
        (member_id,),
    ).fetchone()

    return render_template(
        "member_detail.html",
        member=member,
        active_loans=active_loans,
        history=history,
        suggestions=suggestions,
        totals=totals,
        borrow_state=member_borrow_state(db, member_id),
        overdue=sum(1 for loan in active_loans if loan["days_late"] > 0),
        product_count=suggestions["product_count"],
        account=account,
        portal_old=portal_old or {},
        portal_field=portal_field,
        min_password_length=MIN_PASSWORD_LENGTH,
        fines=fine_rows(db, member_id),
        fines_balance=member_fine_balance_cents(db, member_id),
        receipt_fines=receipt_fine_rows(db, member_id),
    )


@app.get("/members/<int:member_id>")
@librarian_required
def member_detail(member_id: int):
    return _member_detail_page(member_id)


# ---------------------------------------------------------------------------
# Fine receipts (GET views; figures derived server-side from ledger rows)
# Ledger schema is owned by PR #28; helpers degrade to no receipts until
# it lands, so this also runs on a clean origin/main database.
# ---------------------------------------------------------------------------

def _fine_tables_exist(db: sqlite3.Connection) -> bool:
    row = db.execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('fines', 'fine_transactions')"
    ).fetchone()
    return row["n"] == 2


def receipt_fine_rows(db: sqlite3.Connection, member_id: int) -> list:
    """(fine, [transactions]) pairs for entry-point links on member views."""
    if not _fine_tables_exist(db):
        return []
    fines = db.execute(
        """
        SELECT f.id, f.loan_id, f.assessed_cents, f.assessed_on, b.title,
               c.accession_no, l.due_on, l.returned_on,
               COALESCE(SUM(t.amount_cents), 0) AS settled_cents
        FROM fines f
        JOIN loans l ON l.id = f.loan_id
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        LEFT JOIN fine_transactions t ON t.fine_id = f.id
        WHERE f.member_id = ?
        GROUP BY f.id
        ORDER BY f.assessed_on DESC, f.id DESC
        """,
        (member_id,),
    ).fetchall()
    pairs = []
    for fine in fines:
        txs = db.execute(
            "SELECT * FROM fine_transactions WHERE fine_id = ? "
            "ORDER BY created_on, id",
            (fine["id"],),
        ).fetchall()
        pairs.append((fine, txs))
    return pairs


def _receipt_fine(db: sqlite3.Connection, fine_id: int):
    if not _fine_tables_exist(db):
        return None
    return db.execute(
        """
        SELECT f.id, f.loan_id, f.member_id, f.assessed_cents, f.rate_cents,
               f.billable_days, f.assessed_on, l.due_on, l.returned_on,
               l.borrowed_on, m.name AS member_name, m.course, b.title,
               b.author, c.accession_no
        FROM fines f
        JOIN loans l ON l.id = f.loan_id
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        JOIN members m ON m.id = f.member_id
        WHERE f.id = ?
        """,
        (fine_id,),
    ).fetchone()


def _authorize_receipt(fine) -> None:
    if is_staff(g.user):
        return
    if g.user["role"] == "student" and g.user["member_id"] == fine["member_id"]:
        return
    abort(404)


def _render_receipt(db: sqlite3.Connection, fine, tx=None):
    txs = db.execute(
        "SELECT * FROM fine_transactions WHERE fine_id = ? "
        "ORDER BY created_on, id",
        (fine["id"],),
    ).fetchall()
    if tx is None:
        # Balance after assessment: only earlier-dated txs precede it.
        upto = [t for t in txs if t["created_on"] < fine["assessed_on"]]
        kind, label, amount = None, "Fine assessment", fine["assessed_cents"]
        receipt_no = f"FINE-{fine['id']:06d}"
        receipt_date = fine["assessed_on"]
    else:
        upto = [
            t for t in txs
            if (t["created_on"], t["id"]) <= (tx["created_on"], tx["id"])
        ]
        kind = tx["kind"]
        label = "Payment receipt" if kind == "payment" else "Waiver receipt"
        amount = tx["amount_cents"]
        receipt_no = f"FTX-{tx['id']:06d}"
        receipt_date = tx["created_on"]
    paid_after = sum(t["amount_cents"] for t in upto if t["kind"] == "payment")
    waived_after = sum(t["amount_cents"] for t in upto if t["kind"] == "waiver")
    rate = fine["rate_cents"] or 0
    capped = bool(rate) and fine["assessed_cents"] < fine["billable_days"] * rate
    charged_days = fine["assessed_cents"] // rate if capped else fine["billable_days"]
    receipt = {
        "label": label,
        "kind": kind,
        "receipt_no": receipt_no,
        "date": receipt_date,
        "amount_cents": amount,
        "paid_after_cents": paid_after,
        "waived_after_cents": waived_after,
        "balance_after_cents": fine["assessed_cents"] - paid_after - waived_after,
        "capped": capped,
        "charged_days": charged_days,
        "transactions": upto,
    }
    return render_template("receipt.html", fine=fine, receipt=receipt)


@app.get("/fines/<int:fine_id>/receipt")
@login_required
def fine_receipt(fine_id: int):
    db = get_db()
    fine = _receipt_fine(db, fine_id)
    if fine is None:
        abort(404)
    _authorize_receipt(fine)
    return _render_receipt(db, fine)


@app.get("/fines/<int:fine_id>/transactions/<int:tx_id>/receipt")
@login_required
def fine_transaction_receipt(fine_id: int, tx_id: int):
    db = get_db()
    fine = _receipt_fine(db, fine_id)
    if fine is None:
        abort(404)
    _authorize_receipt(fine)
    tx = db.execute(
        "SELECT * FROM fine_transactions WHERE id = ? AND fine_id = ?",
        (tx_id, fine_id),
    ).fetchone()
    if tx is None:
        abort(404)
    return _render_receipt(db, fine, tx)


@app.post("/members/add")
@librarian_required
def add_member():
    db = get_db()
    name = (request.form.get("name") or "").strip()
    course = (request.form.get("course") or "").strip()
    year_level = request.form.get("year_level", type=int) or 0

    if not name or not course or year_level not in (1, 2, 3, 4):
        culprit = "name" if not name else "course" if not course else "year_level"
        flash("Add member refused: name, course, and year are required.", "error")
        return _refuse("member_add", culprit, f"{url_for('members')}#add-member")
    field_error = member_field_error(name, course)
    if field_error:
        flash(f"Add member refused: {field_error}", "error")
        culprit = "name" if field_error.startswith("member name") else "course"
        return _refuse("member_add", culprit, f"{url_for('members')}#add-member")

    cursor = db.execute(
        "INSERT INTO members (name, course, year_level) VALUES (?, ?, ?)",
        (name, course, year_level),
    )
    log_event(db, "member.created", "member", cursor.lastrowid,
              {"name": name, "course": course, "year_level": year_level},
              guarded=True)
    flash(f"Added member {name}.", "success")
    return redirect(url_for("members"))


@app.post("/members/<int:member_id>/edit")
@librarian_required
def edit_member(member_id: int):
    db = get_db()
    member = db.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        abort(404)

    name = (request.form.get("name") or "").strip()
    course = (request.form.get("course") or "").strip()
    year_level = request.form.get("year_level", type=int) or 0

    if not name or not course or year_level not in (1, 2, 3, 4):
        culprit = "name" if not name else "course" if not course else "year_level"
        flash("Update refused: name, course, and year are required.", "error")
        return _refuse("member_edit", culprit, url_for("members", edit=member_id), str(member_id))
    field_error = member_field_error(name, course)
    if field_error:
        flash(f"Update refused: {field_error}", "error")
        culprit = "name" if field_error.startswith("member name") else "course"
        return _refuse("member_edit", culprit, url_for("members", edit=member_id), str(member_id))

    db.execute(
        "UPDATE members SET name = ?, course = ?, year_level = ? WHERE id = ?",
        (name, course, year_level, member_id),
    )
    log_event(db, "member.edited", "member", member_id,
              {"name": name, "course": course, "year_level": year_level},
              guarded=True)
    flash(f"Updated member {name}.", "success")
    return redirect(url_for("member_detail", member_id=member_id))


@app.post("/members/<int:member_id>/delete")
@librarian_required
def delete_member(member_id: int):
    db = get_db()
    member = db.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        abort(404)

    account = db.execute(
        "SELECT id FROM users WHERE member_id = ?", (member_id,)
    ).fetchone()
    if account is not None:
        flash(
            f"Remove refused: {member['name']} has a portal account. "
            "Remove the account first.",
            "error",
        )
        return redirect(url_for("members"))

    active = db.execute(
        "SELECT COUNT(*) FROM loans WHERE member_id = ? AND returned_on IS NULL",
        (member_id,),
    ).fetchone()[0]
    if active:
        flash(
            f"Remove refused: {member['name']} still has {active} active loan(s).",
            "error",
        )
        return redirect(url_for("members"))

    active_holds = db.execute(
        """
        SELECT COUNT(*) FROM holds
        WHERE member_id = ? AND status IN ('queued', 'ready')
        """,
        (member_id,),
    ).fetchone()[0]
    if active_holds:
        flash(
            f"Remove refused: {member['name']} still has "
            f"{active_holds} active hold(s).",
            "error",
        )
        return redirect(url_for("members"))

    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            DELETE FROM holds
            WHERE member_id = ?
              AND status IN ('fulfilled', 'expired', 'cancelled')
            """,
            (member_id,),
        )
        db.execute("DELETE FROM loans WHERE member_id = ?", (member_id,))
        db.execute("DELETE FROM members WHERE id = ?", (member_id,))
        log_event(db, "member.deleted", "member", member_id,
                  {"name": member["name"]})
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Remove refused: the database rejected the change.", "error")
        return redirect(url_for("members"))

    flash(f"Removed member {member['name']}.", "success")
    return redirect(url_for("members"))


# ---------------------------------------------------------------------------
# Portal account admin (librarian-only; student accounts linked to members)
# ---------------------------------------------------------------------------

def _portal_account(db, member_id: int):
    return db.execute(
        "SELECT id, username, role, password_hash FROM users "
        "WHERE member_id = ? ORDER BY id LIMIT 1",
        (member_id,),
    ).fetchone()


def _portal_refused(member_id: int, message: str, field=None, username: str = ""):
    # PR-22-style: re-render keeping the typed username and marking the
    # culprit field; passwords are never passed to the template.
    flash(message, "error")
    return _member_detail_page(member_id, {"username": username}, field)


@app.post("/members/<int:member_id>/portal/create")
@librarian_required
def create_portal_account(member_id: int):
    db = get_db()
    member = db.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        abort(404)

    username = (request.form.get("username") or "").strip()
    password = request.form.get("password") or ""
    confirm = request.form.get("confirm_password") or ""

    existing = _portal_account(db, member_id)
    if existing is not None:
        return _portal_refused(member_id, f"Create refused: {member['name']} already has a portal account ({existing['username']}); '{username}' was not created.", username=username)
    if not username:
        return _portal_refused(member_id, "Create refused: a username is required.", "username", username)
    if len(username) > MAX_PORTAL_USERNAME_LENGTH:
        return _portal_refused(member_id, f"Create refused: username must be at most {MAX_PORTAL_USERNAME_LENGTH} characters.", "username", username)
    if any(char.isspace() for char in username):
        return _portal_refused(member_id, "Create refused: username cannot contain spaces.", "username", username)
    taken = db.execute(
        "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if taken is not None:
        return _portal_refused(member_id, "Create refused: that username is already taken.", "username", username)
    if len(password) < MIN_PASSWORD_LENGTH:
        return _portal_refused(member_id, f"Create refused: use at least {MIN_PASSWORD_LENGTH} characters.", "password", username)
    if password != confirm:
        return _portal_refused(member_id, "Create refused: the passwords do not match.", "confirm_password", username)

    # Hash before BEGIN IMMEDIATE so pbkdf2 time holds no write lock.
    password_hash = generate_password_hash(password, method="pbkdf2:sha256")
    try:
        # Re-check inside the write transaction (add_book pattern):
        # users.member_id has no uniqueness, so without this two
        # concurrent creates could both link accounts to one member.
        db.execute("BEGIN IMMEDIATE")
        linked_now = _portal_account(db, member_id)
        taken_now = db.execute(
            "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
        if linked_now is not None or taken_now is not None:
            db.execute("ROLLBACK")
            if linked_now is not None:
                return _portal_refused(member_id, f"Create refused: {member['name']} already has a portal account ({linked_now['username']}); '{username}' was not created.", username=username)
            return _portal_refused(member_id, "Create refused: that username is already taken.", "username", username)
        cursor = db.execute(
            "INSERT INTO users (username, password_hash, role, member_id, "
            "display_name) VALUES (?, ?, 'student', ?, ?)",
            (username, password_hash, member_id, member["name"]),
        )
        log_event(db, "user.created", "user", cursor.lastrowid, {
            "username": username, "member_id": member_id,
        })
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        return _portal_refused(member_id, "Create refused: that username is already taken.", "username", username)
    except sqlite3.Error:
        # BEGIN IMMEDIATE itself may have failed (locked DB): no
        # transaction to roll back, still refuse gracefully, never 500.
        if db.in_transaction:
            db.execute("ROLLBACK")
        return _portal_refused(member_id, "Create refused: the database rejected the record.", "username", username)

    flash(f"Portal account created for {member['name']} ({username}). They can sign in with the temporary password now.", "success")
    return redirect(url_for("member_detail", member_id=member_id))


@app.post("/members/<int:member_id>/portal/reset")
@librarian_required
def reset_portal_password(member_id: int):
    db = get_db()
    member = db.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        abort(404)
    account = _portal_account(db, member_id)
    if account is None:
        return _portal_refused(member_id, f"Reset refused: {member['name']} has no portal account.", "password")
    if account["role"] != "student":
        return _portal_refused(member_id, "Reset refused: this surface manages student portal accounts only.", "password")

    password = request.form.get("password") or ""
    confirm = request.form.get("confirm_password") or ""
    if len(password) < MIN_PASSWORD_LENGTH:
        return _portal_refused(member_id, f"Reset refused: use at least {MIN_PASSWORD_LENGTH} characters.", "password")
    if password != confirm:
        return _portal_refused(member_id, "Reset refused: the passwords do not match.", "confirm_password")
    if check_password_hash(account["password_hash"], password):
        return _portal_refused(member_id, "Reset refused: the new password must differ from the current one.", "password")

    # Cookie sessions have no version/epoch: existing sessions stay valid
    # until expiry; new logins need the new password. No cheap invalidation.
    db.execute(
        "UPDATE users SET password_hash = ? WHERE id = ?",
        (generate_password_hash(password, method="pbkdf2:sha256"), account["id"]),
    )
    log_event(db, "user.password_reset", "user", account["id"], {
        "username": account["username"], "member_id": member_id,
    }, guarded=True)
    flash(f"Temporary password reset for {account['username']}. The old password no longer works.", "success")
    return redirect(url_for("member_detail", member_id=member_id))


@app.post("/members/<int:member_id>/portal/remove")
@librarian_required
def remove_portal_account(member_id: int):
    db = get_db()
    member = db.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        abort(404)
    account = _portal_account(db, member_id)
    if account is None:
        return _portal_refused(member_id, f"Remove refused: {member['name']} has no portal account.")
    if account["id"] == g.user["id"]:
        return _portal_refused(member_id, "Remove refused: you cannot remove your own account.")
    if account["role"] != "student":
        # Never deletes staff accounts, so the last admin/librarian is safe here.
        return _portal_refused(member_id, "Remove refused: staff accounts are not removed from a member record.")

    # Deleting the row ends that login (load_current_user re-reads users
    # by id and clears dead sessions); member and loans are untouched.
    db.execute("DELETE FROM users WHERE id = ?", (account["id"],))
    log_event(db, "user.deleted", "user", account["id"], {
        "username": account["username"], "member_id": member_id,
    }, guarded=True)
    flash(f"Removed the portal account for {member['name']}. Their member record and loan history remain.", "success")
    return redirect(url_for("member_detail", member_id=member_id))


# ---------------------------------------------------------------------------
# Staff account admin (admin-only; librarian/admin rows, member_id NULL)
# ---------------------------------------------------------------------------

def _staff_accounts(db):
    return db.execute(
        "SELECT id, username, role, member_id, display_name FROM users "
        "WHERE role IN ('librarian', 'admin') AND member_id IS NULL "
        "ORDER BY username COLLATE NOCASE, id"
    ).fetchall()


def _staff_target(db, user_id):
    return db.execute(
        "SELECT id, username, role, member_id, display_name, password_hash "
        "FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()


def _render_staff(db, old=None, field=None):
    return render_template(
        "staff.html",
        staff_accounts=_staff_accounts(db),
        staff_old=old or {},
        staff_field=field,
        min_password_length=MIN_PASSWORD_LENGTH,
        max_username_length=MAX_PORTAL_USERNAME_LENGTH,
    )


def _staff_create_refused(message, field):
    flash(message, "error")
    return _refuse("staff_create", field, url_for("staff"))


def _staff_refused(message):
    flash(message, "error")
    return redirect(url_for("staff"))


@app.get("/staff")
@admin_required
def staff():
    old, field, _record_id = _take_old_form("staff_create")
    return _render_staff(get_db(), old, field)


@app.post("/staff/create")
@admin_required
def create_staff():
    db = get_db()
    username = (request.form.get("username") or "").strip()
    display_name = (request.form.get("display_name") or "").strip()
    role = (request.form.get("role") or "").strip()
    password = request.form.get("password") or ""
    confirm = request.form.get("confirm_password") or ""

    if not username:
        return _staff_create_refused("Create refused: a username is required.", "username")
    if len(username) > MAX_PORTAL_USERNAME_LENGTH:
        return _staff_create_refused(f"Create refused: username must be at most {MAX_PORTAL_USERNAME_LENGTH} characters.", "username")
    if any(char.isspace() for char in username):
        return _staff_create_refused("Create refused: username cannot contain spaces.", "username")
    if role not in ("librarian", "admin"):
        return _staff_create_refused("Create refused: role must be librarian or admin.", "role")
    if len(display_name) > MAX_MEMBER_NAME_LENGTH:
        return _staff_create_refused(f"Create refused: display name must be at most {MAX_MEMBER_NAME_LENGTH} characters.", "display_name")
    taken = db.execute(
        "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)
    ).fetchone()
    if taken is not None:
        return _staff_create_refused("Create refused: that username is already taken.", "username")
    if len(password) < MIN_PASSWORD_LENGTH:
        return _staff_create_refused(f"Create refused: use at least {MIN_PASSWORD_LENGTH} characters.", "password")
    if password != confirm:
        return _staff_create_refused("Create refused: the passwords do not match.", "confirm_password")

    display_name = display_name or username
    # Hash before BEGIN IMMEDIATE so pbkdf2 time holds no write lock.
    password_hash = generate_password_hash(password, method="pbkdf2:sha256")
    try:
        db.execute("BEGIN IMMEDIATE")
        taken_now = db.execute(
            "SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,)
        ).fetchone()
        if taken_now is not None:
            db.execute("ROLLBACK")
            return _staff_create_refused("Create refused: that username is already taken.", "username")
        cursor = db.execute(
            "INSERT INTO users (username, password_hash, role, member_id, "
            "display_name) VALUES (?, ?, ?, NULL, ?)",
            (username, password_hash, role, display_name),
        )
        log_event(db, "staff.created", "user", cursor.lastrowid, {
            "username": username, "role": role,
        })
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        return _staff_create_refused("Create refused: that username is already taken.", "username")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        return _staff_create_refused("Create refused: the database rejected the record.", "username")

    flash(f"Created {role} account {username}. They can sign in now.", "success")
    return redirect(url_for("staff"))


@app.post("/staff/<int:user_id>/password-reset")
@admin_required
def reset_staff_password(user_id: int):
    db = get_db()
    target = _staff_target(db, user_id)
    if target is None:
        return _staff_refused("Reset refused: no such staff account.")
    if target["id"] == g.user["id"]:
        return _staff_refused("Reset refused: you cannot reset your own password here; change it in Settings.")
    if target["role"] not in ("librarian", "admin") or target["member_id"] is not None:
        return _staff_refused("Reset refused: this surface manages staff accounts only.")

    password = request.form.get("password") or ""
    confirm = request.form.get("confirm_password") or ""
    if len(password) < MIN_PASSWORD_LENGTH:
        return _staff_refused(f"Reset refused: use at least {MIN_PASSWORD_LENGTH} characters.")
    if password != confirm:
        return _staff_refused("Reset refused: the passwords do not match.")
    if check_password_hash(target["password_hash"], password):
        return _staff_refused("Reset refused: the new password must differ from the current one.")

    password_hash = generate_password_hash(password, method="pbkdf2:sha256")
    try:
        db.execute("BEGIN IMMEDIATE")
        current = _staff_target(db, user_id)
        if (
            current is None
            or current["id"] == g.user["id"]
            or current["role"] not in ("librarian", "admin")
            or current["member_id"] is not None
            or check_password_hash(current["password_hash"], password)
        ):
            db.execute("ROLLBACK")
            return _staff_refused("Reset refused: that staff account is no longer available.")
        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (password_hash, current["id"]),
        )
        log_event(db, "staff.password_reset", "user", current["id"], {
            "username": current["username"], "role": current["role"],
        })
        db.execute("COMMIT")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        return _staff_refused("Reset refused: the database rejected the change.")

    flash(f"Password reset for {target['username']}. The old password no longer works.", "success")
    return redirect(url_for("staff"))


@app.post("/staff/<int:user_id>/remove")
@admin_required
def remove_staff(user_id: int):
    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        target = _staff_target(db, user_id)
        if target is None:
            db.execute("ROLLBACK")
            return _staff_refused("Remove refused: no such staff account.")
        if target["role"] not in ("librarian", "admin") or target["member_id"] is not None:
            db.execute("ROLLBACK")
            return _staff_refused("Remove refused: this surface manages staff accounts only.")
        if target["role"] == "admin":
            admin_count = db.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                db.execute("ROLLBACK")
                return _staff_refused("Remove refused: you cannot remove the last admin.")
        if target["id"] == g.user["id"]:
            db.execute("ROLLBACK")
            return _staff_refused("Remove refused: you cannot remove yourself here.")
        db.execute("DELETE FROM users WHERE id = ?", (target["id"],))
        log_event(db, "staff.deleted", "user", target["id"], {
            "username": target["username"], "role": target["role"],
        })
        db.execute("COMMIT")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        return _staff_refused("Remove refused: the database rejected the change.")

    flash(f"Removed staff account {target['username']}.", "success")
    return redirect(url_for("staff"))


# ---------------------------------------------------------------------------
# Holds
# ---------------------------------------------------------------------------

def _hold_back_url(fallback_book_id=None):
    next_url = request.form.get("next") or ""
    if fallback_book_id is not None:
        return redirect(
            safe_next(
                next_url, url_for("book_detail", book_id=fallback_book_id)
            )
        )
    return redirect(safe_next(next_url, url_for("my_loans")))


@app.post("/holds")
@login_required
def place_hold():
    """Place a title-level hold (Decision D3: FIFO queue, max 3 active).

    Students place for themselves; a librarian at the desk places for the
    member named in the form. Every refusal is decided here, server-side,
    inside one immediate transaction; the buttons on book detail only
    mirror this policy.
    """
    db = get_db()
    expire_ready_holds(db)
    book_id = request.form.get("book_id", type=int)
    book = (
        db.execute("SELECT id, title FROM books WHERE id = ?", (book_id,))
        .fetchone()
        if book_id is not None
        else None
    )
    if book is None:
        abort(404)

    back = _hold_back_url(book_id)
    supplied_member = request.form.get("member_id", type=int)
    if is_staff(g.user):
        holder_id = supplied_member
    else:
        holder_id = g.user["member_id"]
        if supplied_member is not None and supplied_member != holder_id:
            flash(
                "Hold refused: students can only place holds for themselves.",
                "error",
            )
            return back
    if holder_id is None:
        flash("Hold refused: choose a valid member first.", "error")
        return back

    try:
        db.execute("BEGIN IMMEDIATE")
        holder = db.execute(
            "SELECT id, name FROM members WHERE id = ?", (holder_id,)
        ).fetchone()
        if holder is None:
            db.execute("ROLLBACK")
            flash("Hold refused: choose a valid member first.", "error")
            return back

        duplicate = db.execute(
            """
            SELECT 1 FROM holds
            WHERE member_id = ? AND book_id = ?
              AND status IN ('queued', 'ready')
            LIMIT 1
            """,
            (holder_id, book_id),
        ).fetchone()
        if duplicate is not None:
            db.execute("ROLLBACK")
            flash(
                f"Hold refused: {holder['name']} already has an active "
                f"hold on '{book['title']}'.",
                "error",
            )
            return back

        on_loan = db.execute(
            """
            SELECT 1 FROM loans l
            JOIN copies c ON c.id = l.copy_id
            WHERE l.member_id = ? AND c.book_id = ? AND l.returned_on IS NULL
            LIMIT 1
            """,
            (holder_id, book_id),
        ).fetchone()
        if on_loan is not None:
            db.execute("ROLLBACK")
            flash(
                f"Hold refused: {holder['name']} already has "
                f"'{book['title']}' on loan.",
                "error",
            )
            return back

        active_count = db.execute(
            """
            SELECT COUNT(*) FROM holds
            WHERE member_id = ? AND status IN ('queued', 'ready')
            """,
            (holder_id,),
        ).fetchone()[0]
        if active_count >= MAX_ACTIVE_HOLDS:
            db.execute("ROLLBACK")
            flash(
                f"Hold refused: {holder['name']} already has "
                f"{MAX_ACTIVE_HOLDS} active holds (the maximum).",
                "error",
            )
            return back

        today = date.today()
        cursor = db.execute(
            """
            INSERT INTO holds (member_id, book_id, copy_id, status, placed_on)
            VALUES (?, ?, NULL, 'queued', ?)
            """,
            (holder_id, book_id, today.isoformat()),
        )
        hold_id = cursor.lastrowid
        # A copy already on the shelf goes straight to the front of the
        # queue; otherwise the hold waits for the next return.
        free_copy = db.execute(
            """
            SELECT id FROM copies
            WHERE book_id = ? AND status = 'available'
            ORDER BY accession_no
            LIMIT 1
            """,
            (book_id,),
        ).fetchone()
        if free_copy is not None:
            _assign_copy_to_first_queued(
                db, free_copy["id"], book_id, today
            )
        log_event(db, "hold.placed", "hold", hold_id, {
            "member_id": holder_id, "book_id": book_id,
            "title": book["title"],
        })
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Hold refused: the database rejected the hold.", "error")
        return back

    hold = db.execute(
        "SELECT status, expires_on FROM holds WHERE id = ?", (hold_id,)
    ).fetchone()
    if hold["status"] == "ready":
        ready_until = date.fromisoformat(hold["expires_on"]).strftime(
            "%b %d, %Y"
        )
        flash(
            f"Hold placed on '{book['title']}' for {holder['name']}: "
            f"ready at the desk until {ready_until}.",
            "success",
        )
    else:
        flash(
            f"Hold placed on '{book['title']}' for {holder['name']}: "
            "queued for the next returned copy.",
            "success",
        )
    return back


@app.post("/holds/<int:hold_id>/cancel")
@login_required
def cancel_hold(hold_id: int):
    """Cancel a hold. Owner any time; a librarian may cancel any hold."""
    db = get_db()
    expire_ready_holds(db)
    hold = db.execute(
        """
        SELECT h.id, h.member_id, h.book_id, h.copy_id, h.status,
               b.title, m.name AS member_name
        FROM holds h
        JOIN books b ON b.id = h.book_id
        JOIN members m ON m.id = h.member_id
        WHERE h.id = ?
        """,
        (hold_id,),
    ).fetchone()
    if hold is None:
        abort(404)

    staff = is_staff(g.user)
    back = _hold_back_url(hold["book_id"])
    if not staff and hold["member_id"] != g.user["member_id"]:
        flash(
            "Cancel refused: that hold belongs to another member.", "error"
        )
        return back
    if hold["status"] not in ACTIVE_HOLD_STATUSES:
        flash(
            f"Cancel refused: that hold is already {hold['status']}.",
            "error",
        )
        return back

    try:
        db.execute("BEGIN IMMEDIATE")
        fresh = db.execute(
            "SELECT status, copy_id, book_id FROM holds WHERE id = ?",
            (hold_id,),
        ).fetchone()
        if fresh is None or fresh["status"] not in ACTIVE_HOLD_STATUSES:
            db.execute("ROLLBACK")
            flash("Cancel refused: that hold is no longer active.", "error")
            return back
        changed = db.execute(
            "UPDATE holds SET status = 'cancelled' "
            "WHERE id = ? AND status IN ('queued', 'ready')",
            (hold_id,),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            flash("Cancel refused: that hold is no longer active.", "error")
            return back
        if fresh["status"] == "ready" and fresh["copy_id"] is not None:
            _free_or_reassign_copy(
                db, fresh["copy_id"], fresh["book_id"], date.today()
            )
        log_event(db, "hold.cancelled", "hold", hold_id, {
            "member_id": hold["member_id"], "book_id": hold["book_id"],
            "title": hold["title"],
        })
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Cancel refused: the database rejected the change.", "error")
        return back

    flash(
        f"Cancelled the hold on '{hold['title']}' for "
        f"{hold['member_name']}.",
        "success",
    )
    return back


# CSV import: books and members
# ---------------------------------------------------------------------------
# Librarian-only multipart uploads (separate routes mirror /catalog/add and
# /members/add, and the PR-32 export routes). Every row is validated before
# anything is written, then all rows insert in one transaction: any bad row
# refuses the whole file and nothing is imported. Decoded as utf-8-sig so a
# BOM is tolerated. Cells are stored as literal data; nothing is executed
# (spreadsheet formula safety belongs to the export side, PR-10 / PR-32).

def _read_import(raw: bytes, accepted_headers, canonical):
    """Return (layout, rows, errors) for an uploaded CSV body.

    layout maps canonical names to cell indexes (``copies`` resolves to the
    export header's ``total_copies``); rows are (line_number, stripped
    cells) for non-blank data rows (blank rows are skipped); errors holds
    fatal whole-file refusals and per-row column-count errors.
    """
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return {}, [], ["file is not valid UTF-8 text."]
    expected = ",".join(canonical)
    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader, None)
        if header is None:
            return {}, [], [f'line 1: expected header "{expected}".']
        header = [cell.strip() for cell in header]
        if header not in accepted_headers:
            return {}, [], [f'line 1: expected header "{expected}".']
        layout = {name: header.index(name) for name in canonical if name != "copies"}
        if "copies" in canonical:
            layout["copies"] = header.index(
                "copies" if "copies" in header else "total_copies"
            )
        rows, errors, seen_rows = [], [], 0
        prev_line_num = reader.line_num
        for row in reader:
            # Start line of this record (line_num is its last physical line,
            # which differs only for quoted multiline fields).
            line_no = prev_line_num + 1
            prev_line_num = reader.line_num
            cells = [cell.strip() for cell in row]
            if not cells or not any(cells):
                continue
            seen_rows += 1
            if seen_rows > MAX_IMPORT_ROWS:
                return layout, [], errors + [
                    f"file has more than {MAX_IMPORT_ROWS} data rows "
                    f"(limit {MAX_IMPORT_ROWS})."
                ]
            if len(row) != len(header):
                errors.append(
                    f"line {line_no}: expected {len(header)} columns, "
                    f"found {len(row)}."
                )
                continue
            rows.append((line_no, cells))
    except csv.Error:
        return {}, [], [f"line {reader.line_num}: could not parse CSV."]
    return layout, rows, errors


def _prepare_import(accepted_headers, canonical):
    upload = request.files.get("csv_file")
    if upload is None or not upload.filename:
        return {}, [], ["choose a CSV file to upload."]
    raw = upload.read(MAX_IMPORT_FILE_BYTES + 1)
    if len(raw) > MAX_IMPORT_FILE_BYTES:
        return {}, [], [
            f"file exceeds the {MAX_IMPORT_FILE_BYTES // 1024} KiB limit."
        ]
    return _read_import(raw, accepted_headers, canonical)


def _import_refusal(errors) -> None:
    shown = errors[:MAX_IMPORT_ERRORS_SHOWN]
    detail = "; ".join(shown)
    if len(errors) > len(shown):
        detail += f"; ... and {len(errors) - len(shown)} more"
    flash(f"Import refused: nothing was imported. {detail}", "error")


def _validate_book_rows(db, layout, rows):
    parsed, errors = [], []
    existing = {row[0] for row in db.execute("SELECT isbn FROM books")}
    seen = set()
    for line_no, cells in rows:
        title, author, isbn, category = (
            cells[layout["title"]], cells[layout["author"]],
            cells[layout["isbn"]], cells[layout["category"]],
        )
        missing = next(
            (name for name, value in (
                ("title", title), ("author", author),
                ("isbn", isbn), ("category", category),
            ) if not value),
            "",
        )
        if missing:
            errors.append(f"line {line_no}: {missing} is required.")
            continue
        field_error = book_field_error(title, author, isbn, category)
        if field_error:
            errors.append(f"line {line_no}: {field_error}")
            continue
        try:
            copies = int(cells[layout["copies"]])
        except ValueError:
            copies = 0
        if not 1 <= copies <= 20:
            errors.append(
                f"line {line_no}: copies must be a whole number "
                "between 1 and 20."
            )
            continue
        if isbn in existing or isbn in seen:
            errors.append(f"line {line_no}: ISBN {isbn} already exists.")
            continue
        seen.add(isbn)
        parsed.append((title, author, isbn, category, copies))
    return parsed, errors


def _validate_member_rows(layout, rows):
    parsed, errors = [], []
    for line_no, cells in rows:
        name, course = cells[layout["name"]], cells[layout["course"]]
        missing = next(
            (name_ for name_, value in (("name", name), ("course", course))
             if not value),
            "",
        )
        if missing:
            errors.append(f"line {line_no}: {missing} is required.")
            continue
        field_error = member_field_error(name, course)
        if field_error:
            errors.append(f"line {line_no}: {field_error}")
            continue
        try:
            year_level = int(cells[layout["year_level"]])
        except ValueError:
            year_level = 0
        if year_level not in (1, 2, 3, 4):
            errors.append(f"line {line_no}: year_level must be 1, 2, 3, or 4.")
            continue
        parsed.append((name, course, year_level))
    return parsed, errors


@app.post("/catalog/import")
@librarian_required
def import_books():
    db = get_db()
    layout, rows, errors = _prepare_import(
        [BOOK_IMPORT_HEADERS, BOOK_EXPORT_HEADERS], BOOK_IMPORT_HEADERS
    )
    parsed, validation_errors = _validate_book_rows(db, layout, rows)
    errors += validation_errors
    if errors:
        _import_refusal(errors)
        return redirect(url_for("catalog"))
    if not parsed:
        _import_refusal(["no data rows found."])
        return redirect(url_for("catalog"))

    copies_total, first_id, last_id = 0, None, None
    try:
        db.execute("BEGIN IMMEDIATE")
        next_copy_id = db.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM copies"
        ).fetchone()[0]
        for title, author, isbn, category, copies in parsed:
            cursor = db.execute(
                "INSERT INTO books (title, author, isbn, category) "
                "VALUES (?, ?, ?, ?)",
                (title, author, isbn, category),
            )
            book_id = cursor.lastrowid
            first_id = first_id or book_id
            last_id = book_id
            for offset in range(copies):
                copy_id = next_copy_id + copies_total + offset
                db.execute(
                    "INSERT INTO copies (id, book_id, accession_no, status) "
                    "VALUES (?, ?, ?, 'available')",
                    (copy_id, book_id, f"A{copy_id:04d}"),
                )
            copies_total += copies
        log_event(db, "catalog.imported", "import", None, {
            "books": len(parsed), "copies": copies_total,
        })
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        _import_refusal(["the database rejected the file (duplicate ISBN?)."])
        return redirect(url_for("catalog"))
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        _import_refusal(["the database rejected the file."])
        return redirect(url_for("catalog"))

    flash(
        f"Imported {len(parsed)} book(s) with {copies_total} copies "
        f"(new book ids {first_id}-{last_id}).",
        "success",
    )
    return redirect(url_for("catalog"))


@app.post("/members/import")
@librarian_required
def import_members():
    # Member rows only: creating members never creates portal accounts.
    layout, rows, errors = _prepare_import(
        [MEMBER_IMPORT_HEADERS, MEMBER_EXPORT_HEADERS], MEMBER_IMPORT_HEADERS
    )
    parsed, validation_errors = _validate_member_rows(layout, rows)
    errors += validation_errors
    if errors:
        _import_refusal(errors)
        return redirect(url_for("members"))
    if not parsed:
        _import_refusal(["no data rows found."])
        return redirect(url_for("members"))

    db = get_db()
    first_id, last_id = None, None
    try:
        db.execute("BEGIN IMMEDIATE")
        for name, course, year_level in parsed:
            cursor = db.execute(
                "INSERT INTO members (name, course, year_level) VALUES (?, ?, ?)",
                (name, course, year_level),
            )
            first_id = first_id or cursor.lastrowid
            last_id = cursor.lastrowid
        log_event(db, "catalog.imported", "import", None, {
            "members": len(parsed),
        })
        db.execute("COMMIT")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        _import_refusal(["the database rejected the file."])
        return redirect(url_for("members"))

    flash(
        f"Imported {len(parsed)} member(s) (new member ids {first_id}-{last_id}).",
        "success",
    )
    return redirect(url_for("members"))


# ---------------------------------------------------------------------------
# Circulation
# ---------------------------------------------------------------------------

@app.get("/circulation")
@librarian_required
def circulation():
    db = get_db()
    expire_ready_holds(db)
    query = (request.args.get("q") or "").strip()
    status = (request.args.get("status") or "all").strip()
    selected_member = request.args.get("member", type=int)
    selected_copy = request.args.get("copy", type=int)
    requested_book = request.args.get("book", type=int)
    borrow_old, borrow_field, _borrow_id = _take_old_form("borrow")
    if borrow_old.get("member_id"):
        try:
            selected_member = int(borrow_old["member_id"])
        except ValueError:
            pass
    if borrow_old.get("copy_id"):
        try:
            selected_copy = int(borrow_old["copy_id"])
        except ValueError:
            pass

    member_list = db.execute(
        "SELECT id, name, course, year_level FROM members ORDER BY name COLLATE NOCASE"
    ).fetchall()
    if selected_member not in {row["id"] for row in member_list}:
        selected_member = None

    available_copies = db.execute(
        """
        SELECT c.id, c.accession_no, c.status,
               b.id AS book_id, b.title, b.author, b.category
        FROM copies c
        JOIN books b ON b.id = c.book_id
        WHERE c.status = 'available'
        ORDER BY b.title COLLATE NOCASE, c.accession_no
        """
    ).fetchall()
    available_by_title: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for copy in available_copies:
        available_by_title[copy["title"]].append(copy)

    held_copies = db.execute(
        """
        SELECT c.id, c.accession_no, c.status,
               b.id AS book_id, b.title, b.author, b.category,
               h.member_id AS holder_id, m.name AS holder_name,
               h.expires_on AS held_expires_on
        FROM copies c
        JOIN books b ON b.id = c.book_id
        JOIN holds h ON h.copy_id = c.id AND h.status = 'ready'
        JOIN members m ON m.id = h.member_id
        WHERE c.status = 'held'
        ORDER BY b.title COLLATE NOCASE, c.accession_no
        """
    ).fetchall()
    held_by_title: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for copy in held_copies:
        held_by_title[copy["title"]].append(copy)

    selectable_ids = {row["id"] for row in available_copies} | {
        row["id"] for row in held_copies
    }
    if selected_copy not in selectable_ids:
        selected_copy = None
    if selected_copy is None and requested_book is not None:
        selected_copy = next(
            (
                row["id"]
                for row in available_copies
                if row["book_id"] == requested_book
            ),
            None,
        )
    if selected_copy is None and requested_book is not None:
        selected_copy = next(
            (
                row["id"]
                for row in held_copies
                if row["book_id"] == requested_book
            ),
            None,
        )

    pager = paginate(loan_count(db, query=query, status=status), _requested_page())
    loans = loan_rows(
        db, query=query, status=status, limit=PAGE_SIZE, offset=pager["offset"]
    )
    stats = db.execute(
        """
        SELECT
            (SELECT COUNT(*) FROM loans WHERE returned_on IS NULL) AS active,
            (SELECT COUNT(*) FROM loans WHERE returned_on IS NULL
             AND due_on < date('now', 'localtime')) AS overdue,
            (SELECT COUNT(*) FROM loans WHERE returned_on IS NULL
             AND due_on = date('now', 'localtime')) AS due_today,
            (SELECT COUNT(*) FROM copies WHERE status = 'available') AS available
        """
    ).fetchone()

    selected_state = (
        member_borrow_state(db, selected_member)
        if selected_member is not None
        else None
    )

    return render_template(
        "circulation.html",
        members=member_list,
        selected_borrow_state=selected_state,
        max_active_loans=MAX_ACTIVE_LOANS,
        available_by_title=available_by_title,
        held_by_title=held_by_title,
        selected_member=selected_member,
        selected_copy=selected_copy,
        loans=loans,
        stats=stats,
        query=query,
        status=status,
        borrow_old=borrow_old,
        borrow_field=borrow_field,
        renewal_states={
            loan["id"]: _renewal_availability(db, loan) for loan in loans
        },
        pager=pager,
    )


@app.post("/borrow")
@login_required
def borrow():
    # The handler reads before its transaction starts, so a locked
    # database can fail those reads too. Convert any sqlite3.Error the
    # inner transaction handling did not already refuse (specific
    # IntegrityError and busy messages there) into the same kind of
    # refusal flash + redirect, never a 500 or partial loan state.
    try:
        return _borrow_impl()
    except sqlite3.Error:
        try:
            db = get_db()
            if db.in_transaction:
                db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        flash("Borrow refused: the database is busy; please try again.", "error")
        member_id = request.form.get("member_id", type=int)
        return redirect(
            safe_next(
                request.form.get("next") or "",
                url_for("circulation", member=member_id)
                if member_id
                else url_for("circulation"),
            )
        )


def _borrow_impl():
    if not is_staff(g.user):
        flash("Only library staff can issue loans.", "error")
        return redirect(url_for("dashboard"))

    db = get_db()
    expire_ready_holds(db)
    member_id = request.form.get("member_id", type=int)
    days = request.form.get("days", type=int)
    copy_id = request.form.get("copy_id", type=int)
    accession = (request.form.get("accession_no") or "").strip().upper()
    next_url = request.form.get("next") or ""

    back_url = safe_next(
        next_url,
        url_for(
            "circulation",
            member=member_id,
        )
        if member_id
        else url_for("circulation"),
    )
    back = redirect(back_url)

    if member_id is None:
        flash("Borrow refused: choose a valid member first.", "error")
        return _refuse("borrow", "member_id", url_for("circulation"))

    member = db.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        flash("Borrow refused: choose a valid member first.", "error")
        return _refuse("borrow", "member_id", url_for("circulation"))

    if days not in LOAN_LENGTHS:
        days = int(get_settings(db).get("default_loan_days", 14))
    if days not in LOAN_LENGTHS:
        flash("Borrow refused: loan length must be 7, 14, or 21 days.", "error")
        return _refuse("borrow", "days", back_url)

    if copy_id is None and not accession:
        flash(
            "Borrow refused: choose an available copy or enter an accession number.",
            "error",
        )
        return _refuse("borrow", "copy_id", back_url)

    copy = None
    if copy_id is not None:
        copy = db.execute(
            """
            SELECT c.id, c.book_id, c.accession_no, c.status, b.title
            FROM copies c
            JOIN books b ON b.id = c.book_id
            WHERE c.id = ?
            """,
            (copy_id,),
        ).fetchone()
    elif accession:
        copy = db.execute(
            """
            SELECT c.id, c.book_id, c.accession_no, c.status, b.title
            FROM copies c
            JOIN books b ON b.id = c.book_id
            WHERE c.accession_no = ?
            """,
            (accession,),
        ).fetchone()

    copy_culprit = "copy_id" if copy_id is not None else "accession_no"
    if copy is None:
        flash(
            f"Borrow refused: copy {accession or copy_id} was not found.",
            "error",
        )
        return _refuse("borrow", copy_culprit, back_url)

    ready_hold = db.execute(
        """
        SELECT id, member_id FROM holds
        WHERE copy_id = ? AND status = 'ready'
        ORDER BY placed_on, id
        LIMIT 1
        """,
        (copy["id"],),
    ).fetchone()
    if ready_hold is not None and ready_hold["member_id"] != member["id"]:
        flash(
            f"Borrow refused: copy {copy['accession_no']} is on hold "
            "for another member.",
            "error",
        )
        return back

    ready_elsewhere = db.execute(
        """
        SELECT c.accession_no FROM holds h
        JOIN copies c ON c.id = h.copy_id
        WHERE h.member_id = ? AND h.book_id = ? AND h.status = 'ready'
          AND h.copy_id <> ?
        LIMIT 1
        """,
        (member["id"], copy["book_id"], copy["id"]),
    ).fetchone()
    if ready_elsewhere is not None:
        flash(
            f"Borrow refused: {member['name']} already has copy "
            f"{ready_elsewhere['accession_no']} of '{copy['title']}' "
            "ready for pickup.",
            "error",
        )
        return back

    if copy["status"] not in ("available", "held"):
        if copy["status"] == "on_loan":
            reason = "is already on loan"
        else:
            reason = (
                f"is {COPY_STATUS_LABELS.get(copy['status'], copy['status'])} "
                "and out of circulation"
            )
        flash(
            f"Borrow refused: copy {copy['accession_no']} {reason}.",
            "error",
        )
        return _refuse("borrow", copy_culprit, back_url)
    if copy["status"] == "held" and (
        ready_hold is None or ready_hold["member_id"] != member["id"]
    ):
        flash(
            f"Borrow refused: copy {copy['accession_no']} is on hold "
            "for another member.",
            "error",
        )
        return _refuse("borrow", copy_culprit, back_url)

    already_holds = db.execute(
        """
        SELECT 1
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        WHERE l.member_id = ? AND c.book_id = ? AND l.returned_on IS NULL
        LIMIT 1
        """,
        (member["id"], copy["book_id"]),
    ).fetchone()
    if already_holds:
        flash(
            f"Borrow refused: {member['name']} already holds a copy of "
            f"'{copy['title']}'.",
            "error",
        )
        return _refuse("borrow", "", back_url)

    try:
        db.execute("BEGIN IMMEDIATE")
        # Re-check inside the write transaction: the ready holder may have
        # changed since the pre-check read above.
        ready_hold = db.execute(
            """
            SELECT id, member_id FROM holds
            WHERE copy_id = ? AND status = 'ready'
            ORDER BY placed_on, id
            LIMIT 1
            """,
            (copy["id"],),
        ).fetchone()
        if ready_hold is not None and ready_hold["member_id"] != member["id"]:
            db.execute("ROLLBACK")
            flash(
                f"Borrow refused: copy {copy['accession_no']} is on hold "
                "for another member.",
                "error",
            )
            return back
        ready_elsewhere = db.execute(
            """
            SELECT 1 FROM holds
            WHERE member_id = ? AND book_id = ? AND status = 'ready'
              AND copy_id <> ?
            LIMIT 1
            """,
            (member["id"], copy["book_id"], copy["id"]),
        ).fetchone()
        if ready_elsewhere is not None:
            db.execute("ROLLBACK")
            flash(
                f"Borrow refused: {member['name']} already has another "
                f"copy of '{copy['title']}' ready for pickup.",
                "error",
            )
            return back
        # Loan limits (D5) re-check inside the borrow transaction, after the
        # copy/title refusals above and before any mutation: at the cap, any
        # overdue loan, or any unpaid fine balance refuses the borrow. PR #27
        # composition: this is the same transaction that fulfills a ready
        # hold on pickup, so a refused pickup leaves the hold ready within
        # its window. Renewals (PR #24) are not new borrows and never come
        # through here.
        refusal = _borrow_limit_refusal(db, member)
        if refusal is not None:
            db.execute("ROLLBACK")
            flash(refusal, "error")
            return back
        changed = db.execute(
            "UPDATE copies SET status = 'on_loan' "
            "WHERE id = ? AND status IN ('available', 'held')",
            (copy["id"],),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            flash(
                f"Borrow refused: copy {copy['accession_no']} is no longer available.",
                "error",
            )
            return _refuse("borrow", copy_culprit, back_url)
        if ready_hold is not None:
            db.execute(
                "UPDATE holds SET status = 'fulfilled' "
                "WHERE id = ? AND status = 'ready'",
                (ready_hold["id"],),
            )
            log_event(db, "hold.fulfilled", "hold", ready_hold["id"], {
                "copy_id": copy["id"], "accession_no": copy["accession_no"],
                "member_id": member["id"], "book_id": copy["book_id"],
                "title": copy["title"],
            })

        borrowed_on = date.today()
        due_on = borrowed_on + timedelta(days=days)
        cursor = db.execute(
            """
            INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on)
            VALUES (?, ?, ?, ?, NULL)
            """,
            (copy["id"], member["id"], borrowed_on.isoformat(), due_on.isoformat()),
        )
        log_event(db, "loan.borrowed", "loan", cursor.lastrowid, {
            "copy_id": copy["id"], "accession_no": copy["accession_no"],
            "member_id": member["id"], "book_id": copy["book_id"],
            "title": copy["title"], "due_on": due_on.isoformat(),
        })
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        flash(
            "Borrow refused: this copy already has an active loan.",
            "error",
        )
        return _refuse("borrow", "", back_url)
    except sqlite3.Error:
        # BEGIN IMMEDIATE itself fails here when another writer holds the
        # lock past busy_timeout; no transaction is open then, so only
        # roll back when one actually is. Refuse, never 500 partial.
        if db.in_transaction:
            db.execute("ROLLBACK")
        flash(
            "Borrow refused: the database is busy; please try again.",
            "error",
        )
        return _refuse("borrow", "", back_url)

    # The loan is committed; a failure rereading availability for the
    # success message must not be reported by the outer wrapper as a
    # refusal. Flash success without counts in that rare case.
    try:
        owned, _on_loan, _available = dm.available_copies(db, copy["book_id"])
        available_now = db.execute(
            "SELECT COUNT(*) FROM copies WHERE book_id = ? AND status = 'available'",
            (copy["book_id"],),
        ).fetchone()[0]
    except sqlite3.Error:
        flash(
            f"Borrowed '{copy['title']}' ({copy['accession_no']}) for "
            f"{member['name']}.",
            "success",
        )
    else:
        flash(
            f"Borrowed '{copy['title']}' ({copy['accession_no']}) for "
            f"{member['name']} · {available_now} of {len(owned)} available.",
            "success",
        )
    return back


@app.post("/return")
@librarian_required
def return_loan():
    # Same refusal conversion as borrow(): the loan lookup happens before
    # the transaction, and a locked database must refuse, not 500.
    try:
        return _return_loan_impl()
    except sqlite3.Error:
        try:
            db = get_db()
            if db.in_transaction:
                db.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        flash("Return refused: the database is busy; please try again.", "error")
        return redirect(
            safe_next(request.form.get("next") or "", url_for("circulation"))
        )


def _return_loan_impl():
    db = get_db()
    expire_ready_holds(db)
    loan_id = request.form.get("loan_id", type=int)
    next_url = request.form.get("next") or ""

    loan = db.execute(
        """
        SELECT l.id, l.copy_id, l.member_id, l.returned_on, l.due_on,
               c.accession_no, b.id AS book_id, b.title, m.name AS member_name
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        JOIN members m ON m.id = l.member_id
        WHERE l.id = ?
        """,
        (loan_id,),
    ).fetchone()

    back = redirect(
        safe_next(
            next_url,
            url_for("circulation", member=loan["member_id"])
            if loan is not None
            else url_for("circulation"),
        )
    )

    if loan is None:
        flash("Return refused: that loan was not found.", "error")
        return back

    if loan["returned_on"] is not None:
        flash("Return refused: that loan was already returned.", "error")
        return back

    held_for = None
    held_expires_on = None
    returned_on = date.today()
    fine_cents = 0
    billable_days = 0
    try:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(
            "UPDATE loans SET returned_on = ? "
            "WHERE id = ? AND returned_on IS NULL",
            (returned_on.isoformat(), loan["id"]),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            flash("Return refused: the loan was already returned.", "error")
            return back
        db.execute(
            "UPDATE copies SET status = 'available' WHERE id = ?",
            (loan["copy_id"],),
        )
        held_for = _assign_copy_to_first_queued(
            db, loan["copy_id"], loan["book_id"], date.today()
        )
        if held_for is not None:
            held_expires_on = db.execute(
                """
                SELECT expires_on FROM holds
                WHERE copy_id = ? AND status = 'ready'
                ORDER BY placed_on, id DESC
                LIMIT 1
                """,
                (loan["copy_id"],),
            ).fetchone()[0]
        # Assess in this transaction vs current due_on (renewals applied):
        # 3 grace days free, then settings rate, capped at 10 days per loan.
        # On-time / grace-only / zero-rate returns get no row.
        rate_cents = settings_rate_cents(db)
        fresh = db.execute(
            "SELECT due_on FROM loans WHERE id = ?", (loan["id"],)
        ).fetchone()
        try:
            due_on = date.fromisoformat(
                str(fresh["due_on"] if fresh else loan["due_on"])
            )
        except ValueError:
            due_on = returned_on
        billable_days = max(0, (returned_on - due_on).days - FINE_GRACE_DAYS)
        if billable_days > 0 and rate_cents > 0:
            fine_cents = min(billable_days, FINE_CAP_DAYS) * rate_cents
            inserted = db.execute(
                """
                INSERT INTO fines
                    (loan_id, member_id, assessed_cents, rate_cents,
                     billable_days, assessed_on)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(loan_id) DO NOTHING
                """,
                (
                    loan["id"],
                    loan["member_id"],
                    fine_cents,
                    rate_cents,
                    billable_days,
                    returned_on.isoformat(),
                ),
            )
            if inserted.rowcount != 1:
                fine_cents = 0
                billable_days = 0
        log_event(db, "loan.returned", "loan", loan["id"], {
            "copy_id": loan["copy_id"], "accession_no": loan["accession_no"],
            "member_id": loan["member_id"], "book_id": loan["book_id"],
            "title": loan["title"],
        })
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        flash("Return refused: the database rejected the update.", "error")
        return back
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        flash("Return refused: the database is busy; please try again.", "error")
        return back

    # Committed already; see borrow(): never let a reread failure for
    # the success message masquerade as a refusal.
    try:
        owned, _on_loan, _available = dm.available_copies(db, loan["book_id"])
        available_now = db.execute(
            "SELECT COUNT(*) FROM copies WHERE book_id = ? AND status = 'available'",
            (loan["book_id"],),
        ).fetchone()[0]
    except sqlite3.Error:
        message = (
            f"Returned '{loan['title']}' ({loan['accession_no']}) from "
            f"{loan['member_name']}."
        )
    else:
        if held_for is not None:
            message = (
                f"Returned '{loan['title']}' ({loan['accession_no']}) from "
                f"{loan['member_name']} · on hold at the desk for {held_for} "
                f"until {held_expires_on}."
            )
        else:
            message = (
                f"Returned '{loan['title']}' ({loan['accession_no']}) from "
                f"{loan['member_name']} · {available_now} of {len(owned)} available."
            )
    if fine_cents > 0:
        message += (
            f" Fine assessed: {fine_cents / 100:,.2f} "
            f"({billable_days} billable day(s) beyond the 3 grace days)."
        )
    flash(message, "success")
    return back


@app.post("/renew")
@login_required
def renew_loan():
    """Renew a loan once, extending its due date from the old due date.

    Server-side policy, in order: the loan exists; the actor owns it or
    is a librarian (same belongs-to-another flash convention as
    return_loan on this base); it is not returned; it is not overdue
    (due today still renews, yesterday does not); fewer than
    MAX_RENEWALS renewals used; no other member holds the title/copy.
    """
    db = get_db()
    loan_id = request.form.get("loan_id", type=int)
    next_url = request.form.get("next") or ""
    fallback = (
        url_for("my_loans")
        if g.user["role"] == "student"
        else url_for("circulation")
    )
    back = redirect(safe_next(next_url, fallback))

    loan = None
    if loan_id is not None:
        loan = db.execute(
            """
            SELECT l.id, l.copy_id, l.member_id, l.borrowed_on, l.due_on,
                   l.returned_on, l.renewal_count,
                   c.accession_no, b.id AS book_id, b.title
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            JOIN books b ON b.id = c.book_id
            WHERE l.id = ?
            """,
            (loan_id,),
        ).fetchone()
    if loan is None:
        flash("Renewal refused: that loan was not found.", "error")
        return back

    if g.user["role"] == "student" and loan["member_id"] != g.user["member_id"]:
        flash("Renewal refused: that loan belongs to another member.", "error")
        return back

    if loan["returned_on"] is not None:
        flash("Renewal refused: that loan was already returned.", "error")
        return back

    due = _loan_due_date(loan)
    today = date.today()
    if due is None:
        flash("Renewal refused: that loan's due date is unclear.", "error")
        return back
    if due < today:
        flash(
            "Renewal refused: that loan is overdue — "
            "return it at the desk first.",
            "error",
        )
        return back

    used = _renewals_used(loan)
    if used >= MAX_RENEWALS:
        flash(
            f"Renewal refused: that loan has reached the renewal "
            f"limit ({MAX_RENEWALS}).",
            "error",
        )
        return back

    if _active_hold_by_another_member(db, loan):
        flash(
            "Renewal refused: another member has that title on hold.",
            "error",
        )
        return back

    try:
        extension_days = int(get_settings(db).get("default_loan_days", "14"))
    except (TypeError, ValueError):
        extension_days = 14
    if extension_days < 1:
        extension_days = 14
    new_due = due + timedelta(days=extension_days)

    try:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(
            """
            UPDATE loans
            SET due_on = ?, renewal_count = renewal_count + 1
            WHERE id = ? AND returned_on IS NULL
              AND renewal_count = ? AND due_on >= ?
            """,
            (new_due.isoformat(), loan["id"], used, today.isoformat()),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            flash(
                "Renewal refused: that loan changed while renewing — "
                "check its due date and try again.",
                "error",
            )
            return back
        log_event(db, "loan.renewed", "loan", loan["id"], {
            "copy_id": loan["copy_id"], "accession_no": loan["accession_no"],
            "member_id": loan["member_id"], "book_id": loan["book_id"],
            "title": loan["title"], "new_due_on": new_due.isoformat(),
            "renewal_count": used + 1,
        })
        db.execute("COMMIT")
    except sqlite3.Error:
        if db.in_transaction:
            db.execute("ROLLBACK")
        flash("Renewal refused: the database rejected the update.", "error")
        return back

    remaining = MAX_RENEWALS - (used + 1)
    flash(
        f"Renewed '{loan['title']}' ({loan['accession_no']}) · "
        f"new due date {new_due.strftime('%b %d, %Y')} · "
        f"{remaining} renewal(s) left.",
        "success",
    )
    return back


# ---------------------------------------------------------------------------
# Fines desk actions (librarian-only, CSRF; partial pay/waive allowed)
# ---------------------------------------------------------------------------

def _apply_fine_action(fine_id: int, kind: str):
    db = get_db()
    fine = db.execute(
        "SELECT id, member_id, assessed_cents FROM fines WHERE id = ?",
        (fine_id,),
    ).fetchone()
    if fine is None:
        abort(404)
    back = redirect(url_for("member_detail", member_id=fine["member_id"]))
    amount_cents = parse_amount_cents(request.form.get("amount"))
    label = "Payment" if kind == "payment" else "Waiver"
    if amount_cents is None or amount_cents <= 0:
        flash(f"{label} refused: enter an amount greater than zero.", "error")
        return back
    try:
        db.execute("BEGIN IMMEDIATE")
        settled = db.execute(
            """
            SELECT COALESCE(SUM(amount_cents), 0) AS settled
            FROM fine_transactions WHERE fine_id = ?
            """,
            (fine_id,),
        ).fetchone()["settled"]
        balance = fine["assessed_cents"] - int(settled)
        if balance <= 0:
            db.execute("ROLLBACK")
            flash(f"{label} refused: this fine is already settled.", "error")
            return back
        if amount_cents > balance:
            db.execute("ROLLBACK")
            flash(
                f"{label} refused: {amount_cents / 100:,.2f} exceeds the "
                f"outstanding balance of {balance / 100:,.2f}.",
                "error",
            )
            return back
        db.execute(
            "INSERT INTO fine_transactions (fine_id, kind, amount_cents, created_on) "
            "VALUES (?, ?, ?, ?)",
            (fine_id, kind, amount_cents, date.today().isoformat()),
        )
        log_event(db, "fine.paid" if kind == "payment" else "fine.waived",
                  "fine", fine_id, {
            "kind": kind, "amount_cents": amount_cents,
            "member_id": fine["member_id"],
        })
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash(f"{label} refused: the database rejected the change.", "error")
        return back
    flash(
        f"{label} recorded: {amount_cents / 100:,.2f}. "
        f"Balance now {(balance - amount_cents) / 100:,.2f}.",
        "success",
    )
    return back


@app.post("/fines/<int:fine_id>/pay")
@librarian_required
def pay_fine(fine_id: int):
    return _apply_fine_action(fine_id, "payment")


@app.post("/fines/<int:fine_id>/waive")
@librarian_required
def waive_fine(fine_id: int):
    return _apply_fine_action(fine_id, "waiver")


# ---------------------------------------------------------------------------
# Insights (math, presented as practical signals)
# ---------------------------------------------------------------------------

# Decision 9 (PR-S7a): the math core reads whole tables -- O(members x books)
# for the grid, O(members^2 x books) for reader connections and O(authors^3)
# for the closure -- so at library scale the route renders a bounded,
# LABELLED slice instead. libdesk_math keeps its signatures and keeps reading
# `members`, `books`, `copies` and `loans`; this caller scopes those four
# names by shadowing them with TEMP tables built from filtered, LIMITed SQL
# (SQLite resolves an unqualified name in temp before main on the same
# connection, so every math call below sees only the slice).
INSIGHTS_MEMBER_SLICE = 100
INSIGHTS_BOOK_SLICE = 100
INSIGHTS_AUTHOR_CAP = 120

_INSIGHTS_TEMP_TABLES = ("loans", "copies", "books", "members")


def _insights_drop_temp(db: sqlite3.Connection) -> None:
    for name in _INSIGHTS_TEMP_TABLES:
        db.execute(f"DROP TABLE IF EXISTS temp.{name}")


def _insights_search(column: str, term: str) -> tuple[str, list[str]]:
    """WHERE fragment for one search box, using the app's escaped-LIKE rule."""
    if column not in ("name", "title", "author"):
        raise ValueError(f"unsupported search column: {column}")
    if not term:
        return "", []
    like = _like_pattern(term)
    return f" WHERE {column} LIKE ? ESCAPE '\\'", [like]


def insights_scope(
    db: sqlite3.Connection, member_q: str = "", book_q: str = ""
) -> dict:
    """Build the bounded input slice the Insights math runs on.

    Defaults to the first INSIGHTS_MEMBER_SLICE members and first
    INSIGHTS_BOOK_SLICE books by id; the search terms narrow those with the
    same escaped-LIKE semantics as the catalog and members pages. Returns the
    counts the page must show, totals included, so nothing is truncated
    silently.
    """
    _insights_drop_temp(db)
    totals = {
        "members": db.execute("SELECT COUNT(*) FROM main.members").fetchone()[0],
        "books": db.execute("SELECT COUNT(*) FROM main.books").fetchone()[0],
        "authors": db.execute(
            "SELECT COUNT(DISTINCT author) FROM main.books"
        ).fetchone()[0],
        "copies": db.execute("SELECT COUNT(*) FROM main.copies").fetchone()[0],
    }

    member_where, member_params = _insights_search("name", member_q)
    book_where, book_params = "", []
    if book_q:
        book_where = (
            " WHERE title LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\'"
        )
        like = _like_pattern(book_q)
        book_params = [like, like]

    db.execute(
        "CREATE TEMP TABLE members AS "
        "SELECT id, name, course, year_level FROM main.members"
        + member_where
        + " ORDER BY id LIMIT ?",
        [*member_params, INSIGHTS_MEMBER_SLICE],
    )
    db.execute(
        "CREATE TEMP TABLE books AS "
        "SELECT id, title, author, category FROM main.books"
        + book_where
        + " ORDER BY id LIMIT ?",
        [*book_params, INSIGHTS_BOOK_SLICE],
    )
    db.execute(
        "CREATE TEMP TABLE copies AS SELECT * FROM main.copies "
        "WHERE book_id IN (SELECT id FROM temp.books)"
    )
    # Grid and connection inputs: the sliced members' loans. Every later view
    # re-scopes loans below, so no reader outside the slice reaches a mapping.
    db.execute(
        "CREATE TEMP TABLE loans AS SELECT l.* FROM main.loans l "
        "JOIN temp.copies c ON c.id = l.copy_id "
        "WHERE l.member_id IN (SELECT id FROM temp.members)"
    )

    def count(sql: str, params: list[str]) -> int:
        return db.execute(sql, params).fetchone()[0]

    return {
        "member_q": member_q,
        "book_q": book_q,
        "members_shown": count("SELECT COUNT(*) FROM temp.members", []),
        "members_total": totals["members"],
        "members_matched": count(
            "SELECT COUNT(*) FROM main.members" + member_where, member_params
        ),
        "books_shown": count("SELECT COUNT(*) FROM temp.books", []),
        "books_total": totals["books"],
        "books_matched": count(
            "SELECT COUNT(*) FROM main.books" + book_where, book_params
        ),
        "authors_total": totals["authors"],
        "authors_matched": count(
            "SELECT COUNT(DISTINCT author) FROM main.books" + book_where,
            book_params,
        ),
        "copies_total": totals["copies"],
        "member_cap": INSIGHTS_MEMBER_SLICE,
        "book_cap": INSIGHTS_BOOK_SLICE,
        "author_cap": INSIGHTS_AUTHOR_CAP,
    }


def _insights_scope_titles(db: sqlite3.Connection) -> None:
    """Widen loans to every member's loans of the sliced titles.

    Demand and "most borrowed" are per-title facts, so they count real
    circulation rather than only the sliced readers' loans.
    """
    db.execute("DROP TABLE IF EXISTS temp.loans")
    db.execute(
        "CREATE TEMP TABLE loans AS SELECT l.* FROM main.loans l "
        "JOIN temp.copies c ON c.id = l.copy_id"
    )


def _insights_scope_authors(db: sqlite3.Connection, book_q: str = "") -> list[str]:
    """Reslice books to the capped author set the closure runs on.

    Warshall is cubic, so the node set is bounded by INSIGHTS_AUTHOR_CAP
    authors (deterministic: author name, then the raw author string); the
    books are those authors' titles and the loans are those books'.
    """
    where, params = "", []
    if book_q:
        like = _like_pattern(book_q)
        where = " WHERE title LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\'"
        params = [like, like]
    authors = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT author FROM main.books"
            + where
            + " ORDER BY author COLLATE NOCASE, author LIMIT ?",
            [*params, INSIGHTS_AUTHOR_CAP],
        )
    ]
    for name in ("loans", "copies", "books"):
        db.execute(f"DROP TABLE IF EXISTS temp.{name}")
    if authors:
        marks = ", ".join("?" for _ in authors)
        db.execute(
            "CREATE TEMP TABLE books AS SELECT id, title, author, category "
            f"FROM main.books WHERE author IN ({marks})",
            authors,
        )
    else:
        db.execute(
            "CREATE TEMP TABLE books AS SELECT id, title, author, category "
            "FROM main.books WHERE 0"
        )
    db.execute(
        "CREATE TEMP TABLE copies AS SELECT * FROM main.copies "
        "WHERE book_id IN (SELECT id FROM temp.books)"
    )
    db.execute(
        "CREATE TEMP TABLE loans AS SELECT l.* FROM main.loans l "
        "JOIN temp.copies c ON c.id = l.copy_id"
    )
    return authors


def insights_data(
    db: sqlite3.Connection,
    member_q: str = "",
    book_q: str = "",
    timings: dict | None = None,
) -> dict:
    """Everything the Insights template renders, computed on the slice.

    ``timings`` is filled with the measured seconds of each view (check.py
    reads it); it changes no behaviour.
    """
    def mark(name: str, started: float) -> None:
        if timings is not None:
            timings[name] = round(time.perf_counter() - started, 4)

    # A caller may hand over a connection that still carries a previous
    # slice; drop it before the whole-library mapping cards read the tables.
    _insights_drop_temp(db)

    # The two mapping cards are linear and cheap (measured 0.05s at FULL), so
    # they stay whole-library: the concept is copy -> title over the catalog.
    started = time.perf_counter()
    copy_function = dm.copy_to_book(db)
    member_function = dm.member_to_active_loans(db)
    mark("mappings", started)

    started = time.perf_counter()
    scope = insights_scope(db, member_q, book_q)
    mark("scope", started)

    started = time.perf_counter()
    relation = dm.borrow_relation(db)
    mark("grid", started)

    started = time.perf_counter()
    co_relation = dm.co_borrow_relation(db, relation)
    properties = dm.relation_properties(
        co_relation["matrix"], co_relation["member_ids"]
    )
    mark("connections", started)

    started = time.perf_counter()
    _insights_scope_titles(db)
    product = dm.product_rule(db)
    popular = popular_books(db, limit=5)
    mark("state_space", started)

    started = time.perf_counter()
    shortage = dm.shortage_cases(db)
    mark("demand", started)

    started = time.perf_counter()
    _insights_scope_authors(db, book_q)
    closure = dm.author_transitive_closure(db)
    mark("closure", started)

    member_names = {member["id"]: member["name"] for member in relation["members"]}
    book_titles = {book["id"]: book["title"] for book in relation["books"]}
    titles_by_member: dict[int, set[int]] = defaultdict(set)
    for member_id, book_id in relation["pairs"]:
        titles_by_member[member_id].add(book_id)

    def common_titles(first: int, second: int) -> list[str]:
        return [
            book_titles[book_id]
            for book_id in sorted(titles_by_member[first] & titles_by_member[second])
        ]

    witness = None
    if properties["transitive_witness"] is not None:
        first, second, third = properties["transitive_witness"]
        witness = {
            "a": {"id": first, "name": member_names[first]},
            "b": {"id": second, "name": member_names[second]},
            "c": {"id": third, "name": member_names[third]},
            "ab_titles": common_titles(first, second),
            "bc_titles": common_titles(second, third),
            "ac_titles": common_titles(first, third),
        }

    top_readers = []
    for index, member in enumerate(relation["members"]):
        connections = sum(
            1
            for other in range(len(co_relation["member_ids"]))
            if other != index and co_relation["matrix"][index][other]
        )
        top_readers.append(
            {
                "id": member["id"],
                "name": member["name"],
                "connections": connections,
            }
        )
    top_readers.sort(key=lambda row: (-row["connections"], row["name"]))

    return {
        "relation": relation,
        "co_relation": co_relation,
        "properties": properties,
        "product": product,
        "shortage": shortage,
        "closure": closure,
        "copy_function": copy_function,
        "member_function": member_function,
        "witness": witness,
        "member_names": member_names,
        "top_readers": top_readers,
        "popular": popular,
        "scope": scope,
    }


@app.get("/insights")
@librarian_required
def insights():
    db = get_db()
    member_q = (request.args.get("member_q") or "").strip()
    book_q = (request.args.get("book_q") or "").strip()
    try:
        data = insights_data(db, member_q, book_q)
    finally:
        # The slice shadowed four table names on this connection; drop them so
        # nothing after the render can read a half-scoped database.
        _insights_drop_temp(db)
    return render_template("insights.html", **data)


@app.get("/matrix")
@librarian_required
def matrix_redirect():
    return redirect(url_for("insights"))


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@app.get("/reports")
@librarian_required
def reports():
    db = get_db()
    rendered = []

    for report in REPORTS:
        cursor = db.execute(report["sql"])
        columns = [description[0] for description in cursor.description]
        rows = [dict(row) for row in cursor.fetchall()]

        summary_columns: list[str] = []
        summary_rows: list[dict] = []
        if report["summary_sql"]:
            summary_cursor = db.execute(report["summary_sql"])
            summary_columns = [
                description[0] for description in summary_cursor.description
            ]
            summary_rows = [dict(row) for row in summary_cursor.fetchall()]

        rendered.append(
            {
                **report,
                "columns": columns,
                "rows": rows,
                "row_count": len(rows),
                "summary_columns": summary_columns,
                "summary_rows": summary_rows,
            }
        )

    return render_template("reports.html", reports=rendered)


@app.get("/reports/<number>/export")
@librarian_required
def export_report(number: str):
    report = REPORT_BY_NUMBER.get(number)
    if report is None:
        abort(404)

    db = get_db()
    cursor = db.execute(report["sql"])
    columns = [description[0] for description in cursor.description]
    rows = cursor.fetchall()

    return _csv_response(f"libdesk-report-{number}.csv", columns, rows)


# ---------------------------------------------------------------------------
# CSV downloads: catalog, members, circulation
# ---------------------------------------------------------------------------
# Librarian-only GET downloads (no mutation, so no CSRF surface; same auth
# convention as the report export above). Each export is always the full
# set -- never a filtered page -- so a download never silently claims
# completeness for a partial list. The users table is never exported.

@app.get("/catalog/export")
@librarian_required
def export_catalog():
    db = get_db()
    columns = [
        "book_id", "title", "author", "isbn", "category",
        "total_copies", "available_copies", "on_loan_copies",
    ]
    rows = db.execute(
        """
        SELECT b.id, b.title, b.author, b.isbn, b.category,
               COUNT(c.id) AS total_copies,
               COALESCE(SUM(CASE WHEN c.status = 'available'
                                 THEN 1 ELSE 0 END), 0) AS available_copies,
               COALESCE(SUM(CASE WHEN c.status = 'on_loan'
                                 THEN 1 ELSE 0 END), 0) AS on_loan_copies
        FROM books b
        LEFT JOIN copies c ON c.book_id = b.id
        GROUP BY b.id
        ORDER BY b.title COLLATE NOCASE, b.id
        """
    ).fetchall()
    return _csv_response("libdesk-catalog.csv", columns, rows)


@app.get("/members/export")
@librarian_required
def export_members():
    db = get_db()
    columns = [
        "member_id", "name", "course", "year_level",
        "total_loans", "active_loans", "overdue_loans",
    ]
    rows = db.execute(
        """
        SELECT m.id, m.name, m.course, m.year_level,
               COUNT(l.id) AS total_loans,
               COALESCE(SUM(CASE WHEN l.id IS NOT NULL
                                 AND l.returned_on IS NULL
                                 THEN 1 ELSE 0 END), 0) AS active_loans,
               COALESCE(SUM(CASE WHEN l.id IS NOT NULL
                                 AND l.returned_on IS NULL
                                 AND l.due_on < date('now', 'localtime')
                                 THEN 1 ELSE 0 END), 0) AS overdue_loans
        FROM members m
        LEFT JOIN loans l ON l.member_id = m.id
        GROUP BY m.id
        ORDER BY m.name COLLATE NOCASE, m.id
        """
    ).fetchall()
    return _csv_response("libdesk-members.csv", columns, rows)


@app.get("/circulation/export")
@librarian_required
def export_circulation():
    db = get_db()
    columns = [
        "loan_id", "borrowed_on", "due_on", "returned_on", "status",
        "member_id", "member_name", "member_course",
        "book_id", "title", "author", "category",
        "copy_id", "accession_no",
    ]
    rows = db.execute(
        """
        SELECT l.id, l.borrowed_on, l.due_on, l.returned_on,
               CASE WHEN l.returned_on IS NOT NULL THEN 'returned'
                    WHEN l.due_on < date('now', 'localtime') THEN 'overdue'
                    ELSE 'on_loan' END AS status,
               m.id, m.name, m.course,
               b.id, b.title, b.author, b.category,
               c.id, c.accession_no
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        JOIN members m ON m.id = l.member_id
        ORDER BY l.borrowed_on, l.id
        """
    ).fetchall()
    return _csv_response("libdesk-circulation.csv", columns, rows)


# ---------------------------------------------------------------------------
# Audit log (librarian-only, append-only: no edit or delete route exists)
# ---------------------------------------------------------------------------

AUDIT_PAGE_SIZE = 50


@app.get("/audit-log")
@librarian_required
def audit_log():
    db = get_db()
    query = (request.args.get("q") or "").strip()
    page = request.args.get("page", type=int) or 1
    page = max(page, 1)

    clauses: list[str] = []
    params: list[object] = []
    if query:
        like = f"%{query}%"
        clauses.append(
            "(actor_username LIKE ? OR action LIKE ? OR target_type LIKE ?)"
        )
        params.extend([like, like, like])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    total = db.execute(
        f"SELECT COUNT(*) FROM audit_events {where}", params
    ).fetchone()[0]
    total_pages = max(1, (total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE)
    page = min(page, total_pages)

    rows = db.execute(
        f"""
        SELECT * FROM audit_events {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, AUDIT_PAGE_SIZE, (page - 1) * AUDIT_PAGE_SIZE],
    ).fetchall()

    events = []
    for row in rows:
        try:
            parsed = json.loads(row["details"] or "{}")
        except ValueError:
            parsed = {}
        details_text = ", ".join(
            f"{key}={value}" for key, value in parsed.items()
        )
        events.append({**dict(row), "details_text": details_text})

    return render_template(
        "audit_log.html",
        events=events,
        total=total,
        page=page,
        total_pages=total_pages,
        query=query,
    )


# ---------------------------------------------------------------------------
# Settings and account
# ---------------------------------------------------------------------------

@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    staff = is_staff(g.user)
    values = get_settings(db)

    if request.method == "POST":
        if not staff:
            flash("Only library staff can change library settings.", "error")
            return redirect(url_for("settings"))

        new_values = {
            "library_name": (request.form.get("library_name") or "").strip(),
            "default_loan_days": (request.form.get("default_loan_days") or "").strip(),
            "fine_per_day": (request.form.get("fine_per_day") or "").strip(),
            "academic_year": (request.form.get("academic_year") or "").strip(),
            "semester": (request.form.get("semester") or "").strip(),
            "announcement": (request.form.get("announcement") or "").strip(),
        }

        if not new_values["library_name"]:
            flash("Settings not saved: library name is required.", "error")
            return _refuse("settings_save", "library_name", url_for("settings"))
        elif len(new_values["library_name"]) > MAX_LIBRARY_NAME_LENGTH:
            flash(f"Settings not saved: library name must be at most {MAX_LIBRARY_NAME_LENGTH} characters.", "error")
            return _refuse("settings_save", "library_name", url_for("settings"))
        elif len(new_values["academic_year"]) > MAX_ACADEMIC_YEAR_LENGTH:
            flash(f"Settings not saved: academic year must be at most {MAX_ACADEMIC_YEAR_LENGTH} characters.", "error")
            return _refuse("settings_save", "academic_year", url_for("settings"))
        elif len(new_values["semester"]) > MAX_SEMESTER_LENGTH:
            flash(f"Settings not saved: semester must be at most {MAX_SEMESTER_LENGTH} characters.", "error")
            return _refuse("settings_save", "semester", url_for("settings"))
        elif len(new_values["announcement"]) > MAX_ANNOUNCEMENT_LENGTH:
            flash(f"Settings not saved: announcement must be at most {MAX_ANNOUNCEMENT_LENGTH} characters.", "error")
            return _refuse("settings_save", "announcement", url_for("settings"))
        elif new_values["default_loan_days"] not in {"7", "14", "21"}:
            flash("Settings not saved: default loan length must be 7, 14, or 21.", "error")
            return _refuse("settings_save", "default_loan_days", url_for("settings"))
        else:
            try:
                fine = float(new_values["fine_per_day"])
            except ValueError:
                fine = -1
            if fine < 0 or not math.isfinite(fine) or fine > MAX_FINE_PER_DAY:
                flash(f"Settings not saved: fine per day must be between 0 and {MAX_FINE_PER_DAY:.0f}.", "error")
                return _refuse("settings_save", "fine_per_day", url_for("settings"))
            else:
                new_values["fine_per_day"] = f"{fine:.2f}"
                try:
                    set_settings(db, new_values)
                except sqlite3.Error:
                    # Sole set_settings caller: a locked database (the
                    # BEGIN IMMEDIATE outcome set_settings now reports)
                    # gets the same "Settings not saved" refusal pattern
                    # as the validation failures above, not a 500.
                    flash(
                        "Settings not saved: the database is busy; please try again.",
                        "error",
                    )
                else:
                    log_event(db, "settings.updated", "settings", None,
                              {"changed": sorted(new_values)},
                              guarded=True)
                    flash("Library settings saved.", "success")
                    return redirect(url_for("settings"))

    settings_old, settings_field, _settings_id = _take_old_form("settings_save")
    if settings_old:
        keys = ("library_name", "default_loan_days", "fine_per_day",
                "academic_year", "semester", "announcement")
        values.update({k: settings_old[k] for k in keys if k in settings_old})
    _password_old, password_field, _password_id = _take_old_form("password_change")

    member = get_current_member()
    member_stats = None
    if member is not None:
        member_stats = db.execute(
            """
            SELECT COUNT(*) AS total_loans,
                   (SELECT COUNT(*) FROM loans
                    WHERE member_id = ? AND returned_on IS NULL) AS active_loans
            FROM loans WHERE member_id = ?
            """,
            (member["id"], member["id"]),
        ).fetchone()

    # System counts and the database filename are staff-only details:
    # students do not receive them in the render context at all.
    system_counts = None
    db_name = None
    if staff:
        system_counts = db.execute(
            """
            SELECT (SELECT COUNT(*) FROM books) AS books,
                   (SELECT COUNT(*) FROM copies) AS copies,
                   (SELECT COUNT(*) FROM members) AS members,
                   (SELECT COUNT(*) FROM loans) AS loans
            """
        ).fetchone()
        db_name = Path(app.config["DB_PATH"]).name

    return render_template(
        "settings.html",
        values=values,
        settings_field=settings_field,
        password_field=password_field,
        is_staff=staff,
        member=member,
        member_stats=member_stats,
        system_counts=system_counts,
        db_name=db_name,
    )


@app.post("/settings/password")
@login_required
def change_password():
    db = get_db()
    current = request.form.get("current_password") or ""
    new = request.form.get("new_password") or ""
    confirm = request.form.get("confirm_password") or ""

    user = db.execute(
        "SELECT id, password_hash FROM users WHERE id = ?", (g.user["id"],)
    ).fetchone()

    if user is None or not check_password_hash(user["password_hash"], current):
        flash("Password not changed: current password is incorrect.", "error")
        return _refuse("password_change", "current_password", url_for("settings"))
    elif len(new) < MIN_PASSWORD_LENGTH:
        flash(
            f"Password not changed: use at least {MIN_PASSWORD_LENGTH} characters.",
            "error",
        )
        return _refuse("password_change", "new_password", url_for("settings"))
    elif new != confirm:
        flash("Password not changed: the new passwords do not match.", "error")
        return _refuse("password_change", "confirm_password", url_for("settings"))
    elif check_password_hash(user["password_hash"], new):
        flash(
            "Password not changed: the new password must differ from "
            "your current password.",
            "error",
        )
        return _refuse("password_change", "new_password", url_for("settings"))
    else:
        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new, method="pbkdf2:sha256"), user["id"]),
        )
        # Rotate the session: drop everything the old session carried and
        # re-issue only the fresh auth keys, then rotate the CSRF token so
        # the re-issued session carries a fresh one. Limitation: sessions
        # are client-side signed cookies, so a copy of the pre-change
        # cookie stays cryptographically valid until it expires; clearing
        # the session here cannot revoke copies already handed out.
        session.clear()
        session["user_id"] = user["id"]
        session.permanent = True
        rotate_csrf_token()
        log_event(db, "account.password_changed", "user", user["id"],
                  guarded=True)
        flash("Password changed.", "success")

    return redirect(url_for("settings"))


# ---------------------------------------------------------------------------
# Security headers and health check
# ---------------------------------------------------------------------------

@app.after_request
def set_security_headers(response):
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "img-src 'self' data:; "
        "style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    if response.content_type and response.content_type.startswith("text/html"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
def healthz():
    """Unauthenticated probe: 200 only when the app and database answer."""
    get_db().execute("SELECT 1").fetchone()
    return {"status": "ok"}, 200


# ---------------------------------------------------------------------------
# Compatibility redirect and error handling
# ---------------------------------------------------------------------------

@app.get("/desk")
@librarian_required
def desk_redirect():
    return redirect(url_for("circulation"))


@app.errorhandler(404)
def not_found(_error):
    if g.get("user") is None:
        return redirect(url_for("login"))
    return render_template("404.html"), 404


@app.errorhandler(403)
def forbidden(_error):
    if g.get("user") is None:
        return redirect(url_for("login"))
    return render_template("403.html"), 403


@app.errorhandler(500)
def internal_error(_error):
    # Flask has already logged the traceback. The health probe and the login
    # page must answer without the database: a DB failure raises in
    # load_current_user before either view runs, so redirecting or rendering
    # (base.html re-queries the DB) would fail again or loop.
    if request.endpoint == "healthz":
        return {"status": "error"}, 500
    if g.get("user") is None and request.endpoint != "login":
        return redirect(url_for("login"))
    try:
        return render_template("500.html"), 500
    except Exception:
        return "LibDesk ran into a problem. Please try again shortly.", 500


# ---------------------------------------------------------------------------
# Development entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    db_path = Path(app.config["DB_PATH"])
    if not db_path.exists() or db_path.stat().st_size == 0:
        if not dev_mode_enabled() and bootstrap_credentials() is None:
            # Never silently seed demo accounts outside dev mode.
            raise SystemExit(
                "Refusing to start: no database exists, LIBDESK_DEV is not "
                f"1, and {BOOTSTRAP_PASSWORD_ENV} is not set to a usable "
                "value. Set LIBDESK_BOOTSTRAP_PASSWORD (see README) to "
                "create the first admin, or LIBDESK_DEV=1 for local "
                "demo data."
            )
        import seed
        import seed_data

        seed.seed_database(db_path, scale=seed_data.SMALL)
    # Same names as wsgi.py: LIBDESK_HOST/LIBDESK_PORT, with PORT kept as a
    # fallback for the long-standing local-dev spelling. The default bind
    # stays loopback; public exposure is via the TLS proxy (see README).
    host = os.environ.get("LIBDESK_HOST") or "127.0.0.1"
    port = int(os.environ.get("LIBDESK_PORT") or os.environ.get("PORT") or "5050")
    app.run(host=host, port=port, debug=False)
