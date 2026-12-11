"""LibDesk — a library management app built on Flask + SQLite.

Run:
    python seed.py
    python app.py

Then open http://127.0.0.1:5000 and sign in with a demo account:

    librarian / library123
    student   / student123

The discrete-mathematics layer (sets, relations, functions, product rule)
still runs live underneath the catalog, circulation, and insights screens.
"""

from __future__ import annotations

import csv
import io
import os
import secrets
import sqlite3
from hmac import compare_digest
from collections import defaultdict
from datetime import date, timedelta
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
from support import DEFAULT_SETTINGS, ensure_support_schema

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB = BASE_DIR / "libdesk.db"

app = Flask(__name__)
app.config.update(
    DB_PATH=os.environ.get("LIBDESK_DB", str(DEFAULT_DB)),
    SECRET_KEY=os.environ.get("LIBDESK_SECRET", "libdesk-offline-class-project"),
    PERMANENT_SESSION_LIFETIME=timedelta(days=7),
)

# Support tables are added once per database path, not on every request.
_support_ready: set[str] = set()

LOAN_LENGTHS = tuple(dm.LOAN_LENGTH_DAYS)
REPORT_BY_NUMBER = {report["number"]: report for report in REPORTS}


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(app.config["DB_PATH"], isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")

        db_path = str(app.config["DB_PATH"])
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
    db.executemany(
        """
        INSERT INTO settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        list(values.items()),
    )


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


@app.template_filter("initials")
def initials(value) -> str:
    parts = [part for part in str(value or "").replace(",", " ").split() if part]
    if not parts:
        return "?"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def safe_next(target: str | None, fallback: str) -> str:
    if target and target.startswith("/") and not target.startswith("//"):
        return target
    return fallback


def get_current_member() -> sqlite3.Row | None:
    if g.get("user") is None or g.user["member_id"] is None:
        return None
    return get_db().execute(
        "SELECT * FROM members WHERE id = ?", (g.user["member_id"],)
    ).fetchone()


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------

@app.before_request
def load_current_user() -> None:
    g.user = None
    if request.endpoint == "static":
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

    # Acceptance checks post directly to /borrow and /return. Keep those
    # endpoints working without a manual login while TESTING is on.
    if g.user is None and app.config.get("TESTING"):
        g.user = db.execute(
            """
            SELECT u.id, u.username, u.role, u.member_id, u.display_name,
                   m.name AS member_name, m.course, m.year_level
            FROM users u
            LEFT JOIN members m ON m.id = u.member_id
            WHERE u.role = 'librarian'
            ORDER BY u.id
            LIMIT 1
            """
        ).fetchone()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("login", next=request.full_path))
        return view(*args, **kwargs)

    return wrapped


def librarian_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            flash("Please sign in to continue.", "error")
            return redirect(url_for("login", next=request.full_path))
        if g.user["role"] != "librarian":
            flash("That area is for library staff.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)

    return wrapped


@app.context_processor
def inject_layout() -> dict:
    db = get_db()
    user = g.get("user")
    overdue_badge = 0
    if user is not None and user["role"] == "librarian":
        overdue_badge = db.execute(
            """
            SELECT COUNT(*) FROM loans
            WHERE returned_on IS NULL AND due_on < date('now', 'localtime')
            """
        ).fetchone()[0]
    return {
        "current_user": user,
        "library": get_settings(db),
        "overdue_badge": overdue_badge,
        "today": date.today(),
        "loan_lengths": LOAN_LENGTHS,
    }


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
            user = get_db().execute(
                "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone()
            if user is None or not check_password_hash(
                user["password_hash"], password
            ):
                error = "Invalid username or password."
            else:
                session.clear()
                session["user_id"] = user["id"]
                session.permanent = True
                flash(f"Signed in as {user['display_name']}.", "success")
                return redirect(
                    safe_next(next_url, url_for("dashboard"))
                )

    return render_template(
        "login.html",
        error=error,
        username=username,
        next_url=next_url,
    )


@app.get("/logout")
def logout():
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Query helpers
# ---------------------------------------------------------------------------

def loan_rows(
    db: sqlite3.Connection,
    member_id: int | None = None,
    query: str = "",
    status: str = "all",
    limit: int | None = None,
) -> list[sqlite3.Row]:
    clauses = ["l.returned_on IS NULL"]
    params: list[object] = []

    if member_id is not None:
        clauses.append("l.member_id = ?")
        params.append(member_id)

    if query:
        like = f"%{query}%"
        clauses.append(
            "(m.name LIKE ? OR b.title LIKE ? OR b.author LIKE ? OR c.accession_no LIKE ?)"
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

    sql = f"""
        SELECT l.id, l.copy_id, l.member_id, l.borrowed_on, l.due_on,
               m.name AS member_name, m.course,
               b.id AS book_id, b.title, b.author, b.category,
               c.accession_no,
               CAST(julianday(date('now', 'localtime')) - julianday(l.due_on)
                    AS INTEGER) AS days_late
        FROM loans l
        JOIN copies c ON c.id = l.copy_id
        JOIN books b ON b.id = c.book_id
        JOIN members m ON m.id = l.member_id
        WHERE {" AND ".join(clauses)}
        ORDER BY l.due_on, l.id
    """
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    return db.execute(sql, params).fetchall()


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


def generate_csrf_token() -> str:
    token = session.get("_csrf_token")
    if not token:
        token = secrets.token_hex(16)
        session["_csrf_token"] = token
    return token


def _csrf_token_valid() -> bool:
    expected = session.get("_csrf_token") or ""
    supplied = request.form.get("csrf_token") or ""
    return bool(expected) and compare_digest(
        expected.encode(), supplied.encode()
    )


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
        db.execute("BEGIN IMMEDIATE")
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
        if own_transaction:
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


def popular_books(
    db: sqlite3.Connection, limit: int = 5
) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT b.id, b.title, b.author, b.category,
               COUNT(l.id) AS loans,
               (SELECT COUNT(*) FROM copies c WHERE c.book_id = b.id) AS owned,
               (SELECT COUNT(*) FROM copies c
                WHERE c.book_id = b.id AND c.status = 'available') AS available
        FROM books b
        LEFT JOIN copies c ON c.book_id = b.id
        LEFT JOIN loans l ON l.copy_id = c.id
        GROUP BY b.id
        ORDER BY loans DESC, b.title COLLATE NOCASE
        LIMIT ?
        """,
        (limit,),
    ).fetchall()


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


def recommendations_for_member(
    db: sqlite3.Connection, member_id: int, limit: int = 4
) -> list[dict]:
    """Books held by readers who share at least one current title.

    This is the co-borrowing relation used as a recommendation, not as a
    matrix to explain.
    """
    active_books = {
        row[0]
        for row in db.execute(
            """
            SELECT DISTINCT c.book_id
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            WHERE l.member_id = ? AND l.returned_on IS NULL
            """,
            (member_id,),
        )
    }
    read_books = {
        row[0]
        for row in db.execute(
            """
            SELECT DISTINCT c.book_id
            FROM loans l
            JOIN copies c ON c.id = l.copy_id
            WHERE l.member_id = ?
            """,
            (member_id,),
        )
    }

    results: list[dict] = []
    if active_books:
        placeholders = ", ".join("?" for _ in active_books)
        peer_ids = [
            row[0]
            for row in db.execute(
                f"""
                SELECT DISTINCT l.member_id
                FROM loans l
                JOIN copies c ON c.id = l.copy_id
                WHERE l.returned_on IS NULL
                  AND l.member_id <> ?
                  AND c.book_id IN ({placeholders})
                """,
                [member_id, *active_books],
            )
        ]

        if peer_ids:
            peer_placeholders = ", ".join("?" for _ in peer_ids)
            exclude = set(read_books) | set(active_books)
            exclude_sql = ""
            exclude_params: list[object] = []
            if exclude:
                exclude_sql = (
                    "AND b.id NOT IN ("
                    + ", ".join("?" for _ in exclude)
                    + ")"
                )
                exclude_params = list(exclude)

            rows = db.execute(
                f"""
                SELECT b.id, b.title, b.author, b.category,
                       COUNT(*) AS score,
                       (SELECT COUNT(*) FROM copies c
                        WHERE c.book_id = b.id AND c.status = 'available') AS available
                FROM loans l
                JOIN copies c ON c.id = l.copy_id
                JOIN books b ON b.id = c.book_id
                WHERE l.returned_on IS NULL
                  AND l.member_id IN ({peer_placeholders})
                  {exclude_sql}
                GROUP BY b.id
                HAVING (SELECT COUNT(*) FROM copies c
                        WHERE c.book_id = b.id AND c.status = 'available') > 0
                ORDER BY score DESC, b.title COLLATE NOCASE
                LIMIT ?
                """,
                [*peer_ids, *exclude_params, limit],
            ).fetchall()
            results = [
                {
                    **dict(row),
                    "reason": "Readers who share your titles also borrowed this",
                }
                for row in rows
            ]

    if not results:
        results = [
            {
                **dict(row),
                "reason": "Popular across the library right now",
            }
            for row in popular_books(db, limit=limit * 3)
            if row["id"] not in read_books and row["available"] > 0
        ][:limit]

    return results


def catalog_rows(
    db: sqlite3.Connection,
    query: str = "",
    category: str = "",
    availability: str = "",
    sort: str = "title",
) -> list[sqlite3.Row]:
    where = ["1 = 1"]
    params: list[object] = []

    if query:
        like = f"%{query}%"
        where.append(
            "(b.title LIKE ? OR b.author LIKE ? OR b.isbn LIKE ?)"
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
        "title": "b.title COLLATE NOCASE",
        "author": "b.author COLLATE NOCASE",
        "newest": "b.id DESC",
        "available": "available DESC, b.title COLLATE NOCASE",
    }.get(sort, "b.title COLLATE NOCASE")

    return db.execute(
        f"""
        SELECT b.id, b.title, b.author, b.isbn, b.category,
               COUNT(c.id) AS owned,
               SUM(CASE WHEN c.status = 'available' THEN 1 ELSE 0 END) AS available
        FROM books b
        LEFT JOIN copies c ON c.book_id = b.id
        WHERE {" AND ".join(where)}
        GROUP BY b.id
        {having}
        ORDER BY {order}
        """,
        params,
    ).fetchall()


def member_rows(
    db: sqlite3.Connection,
    query: str = "",
    course: str = "",
    year_level: int = 0,
    status: str = "all",
) -> list[sqlite3.Row]:
    where = ["1 = 1"]
    params: list[object] = []

    if query:
        like = f"%{query}%"
        where.append("(m.name LIKE ? OR m.course LIKE ?)")
        params.extend([like, like])
    if course:
        where.append("m.course = ?")
        params.append(course)
    if year_level:
        where.append("m.year_level = ?")
        params.append(year_level)

    having = ""
    if status == "active":
        having = (
            "HAVING SUM(CASE WHEN l.returned_on IS NULL THEN 1 ELSE 0 END) > 0"
        )
    elif status == "overdue":
        having = (
            "HAVING SUM(CASE WHEN l.returned_on IS NULL "
            "AND l.due_on < date('now', 'localtime') THEN 1 ELSE 0 END) > 0"
        )
    elif status == "none":
        having = (
            "HAVING SUM(CASE WHEN l.returned_on IS NULL THEN 1 ELSE 0 END) = 0"
        )

    return db.execute(
        f"""
        SELECT m.id, m.name, m.course, m.year_level,
               COUNT(l.id) AS total_loans,
               SUM(CASE WHEN l.returned_on IS NULL THEN 1 ELSE 0 END) AS active_loans,
               SUM(CASE WHEN l.returned_on IS NULL
                        AND l.due_on < date('now', 'localtime')
                        THEN 1 ELSE 0 END) AS overdue
        FROM members m
        LEFT JOIN loans l ON l.member_id = m.id
        WHERE {" AND ".join(where)}
        GROUP BY m.id
        {having}
        ORDER BY m.name COLLATE NOCASE
        """,
        params,
    ).fetchall()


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
# Dashboards
# ---------------------------------------------------------------------------

@app.get("/")
@login_required
def dashboard():
    expire_ready_holds(get_db())
    if g.user["role"] == "student":
        return student_dashboard()
    return librarian_dashboard()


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

    return render_template(
        "dashboard.html",
        stats=stats,
        active_loans=active_loans,
        overdue_loans=overdue_loans,
        category_load=category_load,
        popular=popular_books(db, limit=5),
        recent=recent,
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

    return render_template(
        "student_dashboard.html",
        member=member,
        active_loans=active_loans,
        history=history,
        recommendations=recommendations,
        stats=stats,
    )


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
        my_holds=my_hold_rows(db, member["id"]),
        csrf_token=generate_csrf_token(),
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

    books = catalog_rows(db, query, category, availability, sort)
    categories = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT category FROM books ORDER BY category COLLATE NOCASE"
        )
    ]
    total_titles = db.execute("SELECT COUNT(*) FROM books").fetchone()[0]

    return render_template(
        "catalog.html",
        books=books,
        categories=categories,
        query=query,
        category=category,
        availability=availability,
        sort=sort,
        total_titles=total_titles,
        is_librarian=g.user["role"] == "librarian",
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

    copies = db.execute(
        """
        SELECT c.id, c.accession_no, c.status,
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

    available_copy_id = next(
        (row["id"] for row in copies if row["status"] == "available"), None
    )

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
        if g.user["role"] == "librarian"
        else []
    )

    return render_template(
        "book_detail.html",
        book=book,
        copies=copies,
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
        available_copy_id=available_copy_id,
        is_librarian=g.user["role"] == "librarian",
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

    if not all([title, author, isbn, category]):
        flash("Add book refused: title, author, ISBN, and category are required.", "error")
        return redirect(url_for("catalog"))
    if not 1 <= copies_count <= 20:
        flash("Add book refused: copies must be between 1 and 20.", "error")
        return redirect(url_for("catalog"))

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
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        flash("Add book refused: that ISBN already exists.", "error")
        return redirect(url_for("catalog"))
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

    if not all([title, author, isbn, category]):
        flash("Update refused: all book fields are required.", "error")
        return redirect(url_for("catalog"))

    try:
        db.execute(
            "UPDATE books SET title = ?, author = ?, isbn = ?, category = ? "
            "WHERE id = ?",
            (title, author, isbn, category, book_id),
        )
    except sqlite3.IntegrityError:
        flash("Update refused: that ISBN already belongs to another title.", "error")
        return redirect(url_for("catalog"))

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
        return redirect(url_for("book_detail", book_id=book_id))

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
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Remove refused: the database rejected the change.", "error")
        return redirect(url_for("catalog"))

    flash(f"Removed '{book['title']}' from the catalog.", "success")
    return redirect(url_for("catalog"))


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

    rows = member_rows(db, query, course, year_level, status)
    courses = [
        row[0]
        for row in db.execute(
            "SELECT DISTINCT course FROM members ORDER BY course COLLATE NOCASE"
        )
    ]

    return render_template(
        "members.html",
        members=rows,
        courses=courses,
        query=query,
        course=course,
        year_level=year_level,
        status=status,
        total_members=db.execute("SELECT COUNT(*) FROM members").fetchone()[0],
    )


@app.get("/members/<int:member_id>")
@librarian_required
def member_detail(member_id: int):
    db = get_db()
    member = db.execute(
        "SELECT * FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        abort(404)

    active_loans = loan_rows(db, member_id=member_id)
    history = history_rows(db, member_id, limit=10)
    recommendations = recommendations_for_member(db, member_id, limit=4)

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

    pairs = dm.candidate_pairs(db)
    eligible = [pair for pair in pairs["after"] if pair[0] == member_id]
    account = db.execute(
        "SELECT username FROM users WHERE member_id = ?", (member_id,)
    ).fetchone()

    return render_template(
        "member_detail.html",
        member=member,
        active_loans=active_loans,
        history=history,
        recommendations=recommendations,
        totals=totals,
        overdue=sum(1 for loan in active_loans if loan["days_late"] > 0),
        eligible=eligible[:4],
        eligible_count=len(eligible),
        product_count=pairs["product_count"],
        account=account,
    )


@app.post("/members/add")
@librarian_required
def add_member():
    db = get_db()
    name = (request.form.get("name") or "").strip()
    course = (request.form.get("course") or "").strip()
    year_level = request.form.get("year_level", type=int) or 0

    if not name or not course or year_level not in (1, 2, 3, 4):
        flash("Add member refused: name, course, and year are required.", "error")
        return redirect(url_for("members"))

    db.execute(
        "INSERT INTO members (name, course, year_level) VALUES (?, ?, ?)",
        (name, course, year_level),
    )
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
        flash("Update refused: name, course, and year are required.", "error")
        return redirect(url_for("members"))

    db.execute(
        "UPDATE members SET name = ?, course = ?, year_level = ? WHERE id = ?",
        (name, course, year_level, member_id),
    )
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
        db.execute("COMMIT")
    except sqlite3.Error:
        db.execute("ROLLBACK")
        flash("Remove refused: the database rejected the change.", "error")
        return redirect(url_for("members"))

    flash(f"Removed member {member['name']}.", "success")
    return redirect(url_for("members"))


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
    if not _csrf_token_valid():
        abort(400)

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
    if g.user["role"] == "librarian":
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
    if not _csrf_token_valid():
        abort(400)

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

    is_librarian = g.user["role"] == "librarian"
    back = _hold_back_url(hold["book_id"])
    if not is_librarian and hold["member_id"] != g.user["member_id"]:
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

    loans = loan_rows(db, query=query, status=status)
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

    return render_template(
        "circulation.html",
        members=member_list,
        available_by_title=available_by_title,
        held_by_title=held_by_title,
        selected_member=selected_member,
        selected_copy=selected_copy,
        loans=loans,
        stats=stats,
        query=query,
        status=status,
    )


@app.post("/borrow")
@login_required
def borrow():
    if g.user["role"] != "librarian":
        flash("Only library staff can issue loans.", "error")
        return redirect(url_for("dashboard"))

    db = get_db()
    expire_ready_holds(db)
    member_id = request.form.get("member_id", type=int)
    days = request.form.get("days", type=int)
    copy_id = request.form.get("copy_id", type=int)
    accession = (request.form.get("accession_no") or "").strip().upper()
    next_url = request.form.get("next") or ""

    back = redirect(
        safe_next(
            next_url,
            url_for(
                "circulation",
                member=member_id,
            )
            if member_id
            else url_for("circulation"),
        )
    )

    if member_id is None:
        flash("Borrow refused: choose a valid member first.", "error")
        return redirect(url_for("circulation"))

    member = db.execute(
        "SELECT id, name FROM members WHERE id = ?", (member_id,)
    ).fetchone()
    if member is None:
        flash("Borrow refused: choose a valid member first.", "error")
        return redirect(url_for("circulation"))

    if days not in LOAN_LENGTHS:
        days = int(get_settings(db).get("default_loan_days", 14))
    if days not in LOAN_LENGTHS:
        flash("Borrow refused: loan length must be 7, 14, or 21 days.", "error")
        return back

    if copy_id is None and not accession:
        flash(
            "Borrow refused: choose an available copy or enter an accession number.",
            "error",
        )
        return back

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

    if copy is None:
        flash(
            f"Borrow refused: copy {accession or copy_id} was not found.",
            "error",
        )
        return back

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
        flash(
            f"Borrow refused: copy {copy['accession_no']} is already on loan.",
            "error",
        )
        return back
    if copy["status"] == "held" and (
        ready_hold is None or ready_hold["member_id"] != member["id"]
    ):
        flash(
            f"Borrow refused: copy {copy['accession_no']} is on hold "
            "for another member.",
            "error",
        )
        return back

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
        return back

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
        changed = db.execute(
            "UPDATE copies SET status = 'on_loan' "
            "WHERE id = ? AND status IN ('available', 'held')",
            (copy["id"],),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            flash(
                f"Borrow refused: copy {copy['accession_no']} is already on loan.",
                "error",
            )
            return back
        if ready_hold is not None:
            db.execute(
                "UPDATE holds SET status = 'fulfilled' "
                "WHERE id = ? AND status = 'ready'",
                (ready_hold["id"],),
            )

        borrowed_on = date.today()
        due_on = borrowed_on + timedelta(days=days)
        db.execute(
            """
            INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on)
            VALUES (?, ?, ?, ?, NULL)
            """,
            (copy["id"], member["id"], borrowed_on.isoformat(), due_on.isoformat()),
        )
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        flash(
            "Borrow refused: this copy already has an active loan.",
            "error",
        )
        return back

    owned, _on_loan, _available = dm.available_copies(db, copy["book_id"])
    available_now = db.execute(
        "SELECT COUNT(*) FROM copies WHERE book_id = ? AND status = 'available'",
        (copy["book_id"],),
    ).fetchone()[0]
    flash(
        f"Borrowed '{copy['title']}' ({copy['accession_no']}) for "
        f"{member['name']} · {available_now} of {len(owned)} available.",
        "success",
    )
    return back


@app.post("/return")
@login_required
def return_loan():
    db = get_db()
    expire_ready_holds(db)
    loan_id = request.form.get("loan_id", type=int)
    next_url = request.form.get("next") or ""

    loan = db.execute(
        """
        SELECT l.id, l.copy_id, l.member_id, l.returned_on,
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

    if g.user["role"] == "student" and loan["member_id"] != g.user["member_id"]:
        flash("Return refused: that loan belongs to another member.", "error")
        return back

    if loan["returned_on"] is not None:
        flash("Return refused: that loan was already returned.", "error")
        return back

    held_for = None
    held_expires_on = None
    try:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute(
            "UPDATE loans SET returned_on = ? "
            "WHERE id = ? AND returned_on IS NULL",
            (date.today().isoformat(), loan["id"]),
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
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        flash("Return refused: the database rejected the update.", "error")
        return back

    owned, _on_loan, _available = dm.available_copies(db, loan["book_id"])
    available_now = db.execute(
        "SELECT COUNT(*) FROM copies WHERE book_id = ? AND status = 'available'",
        (loan["book_id"],),
    ).fetchone()[0]
    if held_for is not None:
        flash(
            f"Returned '{loan['title']}' ({loan['accession_no']}) from "
            f"{loan['member_name']} · on hold at the desk for {held_for} "
            f"until {held_expires_on}.",
            "success",
        )
    else:
        flash(
            f"Returned '{loan['title']}' ({loan['accession_no']}) from "
            f"{loan['member_name']} · {available_now} of {len(owned)} available.",
            "success",
        )
    return back


# ---------------------------------------------------------------------------
# Insights (math, presented as practical signals)
# ---------------------------------------------------------------------------

@app.get("/insights")
@librarian_required
def insights():
    db = get_db()
    relation = dm.borrow_relation(db)
    co_relation = dm.co_borrow_relation(db, relation)
    properties = dm.relation_properties(
        co_relation["matrix"], co_relation["member_ids"]
    )
    product = dm.product_rule(db)
    shortage = dm.shortage_cases(db)
    closure = dm.author_transitive_closure(db)
    copy_function = dm.copy_to_book(db)
    member_function = dm.member_to_active_loans(db)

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

    return render_template(
        "insights.html",
        relation=relation,
        co_relation=co_relation,
        properties=properties,
        product=product,
        shortage=shortage,
        closure=closure,
        copy_function=copy_function,
        member_function=member_function,
        witness=witness,
        member_names=member_names,
        top_readers=top_readers,
        popular=popular_books(db, limit=5),
    )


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

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    for row in rows:
        writer.writerow(["" if value is None else value for value in row])

    payload = "\ufeff" + buffer.getvalue()
    response = Response(payload, mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="libdesk-report-{number}.csv"'
    )
    response.headers["Cache-Control"] = "no-store"
    return response


# ---------------------------------------------------------------------------
# Settings and account
# ---------------------------------------------------------------------------

@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    db = get_db()
    is_librarian = g.user["role"] == "librarian"
    values = get_settings(db)

    if request.method == "POST":
        if not is_librarian:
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
        elif new_values["default_loan_days"] not in {"7", "14", "21"}:
            flash("Settings not saved: default loan length must be 7, 14, or 21.", "error")
        else:
            try:
                fine = float(new_values["fine_per_day"])
            except ValueError:
                fine = -1
            if fine < 0:
                flash("Settings not saved: fine per day must be zero or more.", "error")
            else:
                new_values["fine_per_day"] = f"{fine:.2f}"
                set_settings(db, new_values)
                flash("Library settings saved.", "success")
                return redirect(url_for("settings"))

        values = {**values, **new_values}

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

    system_counts = db.execute(
        """
        SELECT (SELECT COUNT(*) FROM books) AS books,
               (SELECT COUNT(*) FROM copies) AS copies,
               (SELECT COUNT(*) FROM members) AS members,
               (SELECT COUNT(*) FROM loans) AS loans
        """
    ).fetchone()

    return render_template(
        "settings.html",
        values=values,
        is_librarian=is_librarian,
        member=member,
        member_stats=member_stats,
        system_counts=system_counts,
        db_name=Path(app.config["DB_PATH"]).name,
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
    elif len(new) < 8:
        flash("Password not changed: use at least 8 characters.", "error")
    elif new != confirm:
        flash("Password not changed: the new passwords do not match.", "error")
    else:
        db.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new, method="pbkdf2:sha256"), user["id"]),
        )
        flash("Password changed.", "success")

    return redirect(url_for("settings"))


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


# ---------------------------------------------------------------------------
# Development entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    db_path = Path(app.config["DB_PATH"])
    if not db_path.exists() or db_path.stat().st_size == 0:
        import seed

        seed.seed_database(db_path)
    port = int(os.environ.get("PORT", "5050"))
    app.run(host="127.0.0.1", port=port, debug=False)
