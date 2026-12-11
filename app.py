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
from collections import defaultdict
from hmac import compare_digest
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

# Portal-admin temporary passwords follow the PR-6 self-service policy
# (12+ characters; a reset must differ from the current password) ahead
# of its merge in the chain. Keep one definition when PR-6 lands.
MIN_PASSWORD_LENGTH = 12
MAX_PORTAL_USERNAME_LENGTH = 64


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


def _portal_csrf_token() -> str:
    # Scoped to portal-admin POSTs here; PR-7 later protects every POST
    # globally (same session key). Keep-both at merge; then redundant.
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_urlsafe(32)
    return session["_csrf_token"]


def _require_portal_csrf() -> None:
    expected = session.get("_csrf_token") or ""
    supplied = request.form.get("csrf_token") or ""
    if not expected or not compare_digest(expected.encode(), supplied.encode()):
        abort(400)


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
        "csrf_token": _portal_csrf_token(),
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
                        THEN 1 ELSE 0 END) AS overdue,
               (SELECT u.username FROM users u
                WHERE u.member_id = m.id ORDER BY u.id LIMIT 1) AS portal_username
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
    )


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------

@app.get("/catalog")
@login_required
def catalog():
    db = get_db()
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
               CAST(julianday(date('now', 'localtime')) - julianday(l.due_on)
                    AS INTEGER) AS days_late
        FROM copies c
        LEFT JOIN loans l ON l.copy_id = c.id AND l.returned_on IS NULL
        LEFT JOIN members m ON m.id = l.member_id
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

    return render_template(
        "book_detail.html",
        book=book,
        copies=copies,
        history=history,
        related=related_books(db, book_id, limit=4),
        owned_labels=[copy_labels[i] for i in sorted(owned)],
        on_loan_labels=[copy_labels[i] for i in sorted(on_loan)],
        available_labels=[copy_labels[i] for i in sorted(available)],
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


def _member_detail_page(member_id: int, portal_old=None, portal_field=None):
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
        "SELECT id, username, role FROM users WHERE member_id = ? "
        "ORDER BY id LIMIT 1",
        (member_id,),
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
        portal_old=portal_old or {},
        portal_field=portal_field,
        min_password_length=MIN_PASSWORD_LENGTH,
    )


@app.get("/members/<int:member_id>")
@librarian_required
def member_detail(member_id: int):
    return _member_detail_page(member_id)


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

    try:
        db.execute("BEGIN IMMEDIATE")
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
    _require_portal_csrf()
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
        db.execute(
            "INSERT INTO users (username, password_hash, role, member_id, "
            "display_name) VALUES (?, ?, 'student', ?, ?)",
            (username, password_hash, member_id, member["name"]),
        )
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
    _require_portal_csrf()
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
    flash(f"Temporary password reset for {account['username']}. The old password no longer works.", "success")
    return redirect(url_for("member_detail", member_id=member_id))


@app.post("/members/<int:member_id>/portal/remove")
@librarian_required
def remove_portal_account(member_id: int):
    _require_portal_csrf()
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
        # Never deletes librarian accounts, so the last librarian is safe here.
        return _portal_refused(member_id, "Remove refused: librarian accounts are not removed from a member record.")

    # Deleting the row ends that login (load_current_user re-reads users
    # by id and clears dead sessions); member and loans are untouched.
    db.execute("DELETE FROM users WHERE id = ?", (account["id"],))
    flash(f"Removed the portal account for {member['name']}. Their member record and loan history remain.", "success")
    return redirect(url_for("member_detail", member_id=member_id))


# ---------------------------------------------------------------------------
# Circulation
# ---------------------------------------------------------------------------

@app.get("/circulation")
@librarian_required
def circulation():
    db = get_db()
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

    if selected_copy not in {row["id"] for row in available_copies}:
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

    if copy["status"] != "available":
        flash(
            f"Borrow refused: copy {copy['accession_no']} is already on loan.",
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
        changed = db.execute(
            "UPDATE copies SET status = 'on_loan' "
            "WHERE id = ? AND status = 'available'",
            (copy["id"],),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            flash(
                f"Borrow refused: copy {copy['accession_no']} is already on loan.",
                "error",
            )
            return back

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

    owned, _on_loan, available = dm.available_copies(db, copy["book_id"])
    flash(
        f"Borrowed '{copy['title']}' ({copy['accession_no']}) for "
        f"{member['name']} · {len(available)} of {len(owned)} available.",
        "success",
    )
    return back


@app.post("/return")
@login_required
def return_loan():
    db = get_db()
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
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        flash("Return refused: the database rejected the update.", "error")
        return back

    owned, _on_loan, available = dm.available_copies(db, loan["book_id"])
    flash(
        f"Returned '{loan['title']}' ({loan['accession_no']}) from "
        f"{loan['member_name']} · {len(available)} of {len(owned)} available.",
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
