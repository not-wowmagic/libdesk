"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

import csv
import io
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

# Testing seam (PR-4 revisits the TESTING bypass): importing the app must not
# require LIBDESK_SECRET here. Production paths never set this variable.
os.environ["LIBDESK_TESTING"] = "1"
# Cookie assertions below are about defaults; caller env must not skew them.
os.environ.pop("LIBDESK_SECURE_COOKIE", None)

from werkzeug.security import check_password_hash, generate_password_hash

import app as app_module
import libdesk_math as dm
import seed
import seed_data
import support
from support import ensure_support_schema
from reports import (
    BONUS_JOIN_SQL,
    LOANS_PER_MEMBER_SQL,
    OVERDUE_SQL,
    OVERDUE_SUMMARY_SQL,
    TOP_FIVE_SQL,
    ZERO_AVAILABLE_SQL,
)

# Hand-computed from the deterministic seed:
#   M01 and M02 both hold B01.
#   M02 and M03 both hold B11.
#   M01 and M03 share no active title.
# Therefore R(1,2)=1, R(2,3)=1, and R(1,3)=0.
EXPECTED_PROPERTIES = {
    "reflexive": True,
    "symmetric": True,
    "transitive": False,
}
HAND_COMPUTED_TRANSITIVE_WITNESS = (1, 2, 3)

passed = 0
failed = 0


def record(name: str, ok: bool, detail: str = "") -> None:
    global passed, failed
    status = "PASS" if ok else "FAIL"
    print(f"[{status}] {name}")
    if detail:
        print(f"       {detail}")
    if ok:
        passed += 1
    else:
        failed += 1


def run_test(name: str, function) -> None:
    try:
        ok, detail = function()
    except Exception as exc:  # keep going so every test gets a line
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    record(name, ok, detail)


def main() -> int:
    global passed, failed

    print("LibDesk acceptance checks")
    print("=" * 72)

    with tempfile.TemporaryDirectory(prefix="libdesk-check-") as temp_dir:
        db_path = Path(temp_dir) / "check.db"
        # Dev-mode test configuration: LIBDESK_DEV=1 is the ONLY way demo
        # accounts are seeded, so the checks below run with it on for the
        # main database. Non-dev records further down flip it off locally
        # (and restore it), never relying on any TESTING bypass.
        os.environ["LIBDESK_DEV"] = "1"
        seed.seed_database(db_path, verbose=False, scale=seed_data.SMALL)

        app_module.app.config.update(
            TESTING=True,
            DEV_MODE=True,
            DB_PATH=str(db_path),
            SECRET_KEY="libdesk-check-secret",
        )
        # PR #1 (merged ahead of this PR) registers /__check_boom after this
        # line and its hardening tests call client.get(...); log this client
        # in just before the run-test block, after that registration.
        client = app_module.app.test_client()

        # Registered before the first request so the 500 handler can be
        # exercised end to end. Exists only in this check process.
        @app_module.app.get("/__check_boom")
        def _check_boom():
            raise RuntimeError("check boom")
        # CSRF helpers: fetch a page/token first, then post with it.
        # PR-4 seam: its real_login() must adopt login_with_csrf()'s shape
        # (GET /login, take token, post it) and these flows then run on
        # that authed client instead of the TESTING-bypass client.
        # PR-6 seam: tokenless/wrong-token posts die in before_request
        # (400, no throttle stamp); the one valid-token failed login below
        # uses a unique username and a successful login clears counters.
        def fetch_csrf_token(c, path="/circulation"):
            page = c.get(path, follow_redirects=True)
            match = re.search(
                r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)
            )
            return match.group(1) if match else ""

        def csrf_post(c, path, data, token_page="/circulation"):
            payload = dict(data, csrf_token=fetch_csrf_token(c, token_page))
            return c.post(path, data=payload, follow_redirects=True)

        def login_with_csrf(c, username="librarian", password="library123"):
            # Real login even while the TESTING bypass is on this base: it
            # short-circuits /login, so switch it off for these requests.
            was_testing = app_module.app.config.get("TESTING")
            app_module.app.config["TESTING"] = False
            try:
                token = fetch_csrf_token(c, "/login")
                return c.post(
                    "/login",
                    data={"username": username, "password": password,
                          "csrf_token": token},
                    follow_redirects=False,
                )
            finally:
                app_module.app.config["TESTING"] = was_testing

        def logged_client():
            c = app_module.app.test_client()
            return c, login_with_csrf(c)

        conn = sqlite3.connect(db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")

        seed_counts = {
            row[0]: row[1]
            for row in conn.execute(
                """
                SELECT 'books', COUNT(*) FROM books
                UNION ALL SELECT 'copies', COUNT(*) FROM copies
                UNION ALL SELECT 'members', COUNT(*) FROM members
                UNION ALL SELECT 'loans', COUNT(*) FROM loans
                UNION ALL SELECT 'active', COUNT(*)
                    FROM loans WHERE returned_on IS NULL
                UNION ALL SELECT 'overdue', COUNT(*)
                    FROM loans
                    WHERE returned_on IS NULL
                      AND due_on < date('now', 'localtime')
                """
            )
        }
        # Decision 11: SMALL keeps today's numbers as its expectation
        # table (single source in seed_data); FULL recomputation is S8.
        expected_seed_counts = dict(seed_data.SMALL.expected_counts)
        record(
            "seed counts match the brief",
            seed_counts == expected_seed_counts,
            f"actual={seed_counts}",
        )
        # Captured before any HTTP action: a seeded database must hold
        # zero audit rows (the table exists only via the support schema).
        try:
            seeded_audit_count = conn.execute(
                "SELECT COUNT(*) FROM audit_events"
            ).fetchone()[0]
        except sqlite3.Error:
            seeded_audit_count = None
        print()

        member_ids = [row[0] for row in conn.execute("SELECT id FROM members ORDER BY id")]
        book_ids = [row[0] for row in conn.execute("SELECT id FROM books ORDER BY id")]
        copy_ids = [row[0] for row in conn.execute("SELECT id FROM copies ORDER BY id")]

        # ------------------------------------------------------------------
        # Sets
        # ------------------------------------------------------------------
        def test_sets():
            mismatches = []
            example = ""
            for book_id in book_ids:
                owned, on_loan, available = dm.available_copies(conn, book_id)
                sql_available = {
                    row[0]
                    for row in conn.execute(
                        "SELECT id FROM copies "
                        "WHERE book_id = ? AND status = 'available'",
                        (book_id,),
                    )
                }
                sql_count = conn.execute(
                    "SELECT COUNT(*) FROM copies "
                    "WHERE book_id = ? AND status = 'available'",
                    (book_id,),
                ).fetchone()[0]
                if not (
                    on_loan <= owned
                    and available.isdisjoint(on_loan)
                    and available == sql_available
                    and len(available) == sql_count
                ):
                    mismatches.append(book_id)
                if book_id == 3:
                    example = (
                        f"B03: |O|={len(owned)}, |L|={len(on_loan)}, "
                        f"|A|={len(available)}, SQL count={sql_count}"
                    )
            return (
                not mismatches,
                (example or "no example") if not mismatches
                else f"titles with mismatches: {mismatches}",
            )

        # ------------------------------------------------------------------
        # Cartesian product
        # ------------------------------------------------------------------
        def test_cartesian():
            pairs = dm.candidate_pairs(conn)
            active = {
                (row[0], row[1])
                for row in conn.execute(
                    """
                    SELECT DISTINCT l.member_id, c.book_id
                    FROM loans l
                    JOIN copies c ON c.id = l.copy_id
                    WHERE l.returned_on IS NULL
                    """
                )
            }
            zero_available = {
                book_id
                for book_id in book_ids
                if not dm.available_copies(conn, book_id)[2]
            }
            expected_after = 0
            for member_id in member_ids:
                for book_id in book_ids:
                    if (member_id, book_id) not in active and book_id not in zero_available:
                        expected_after += 1

            # The final equality checks the partition: removed reasons +
            # survivors must equal the product.
            ok = (
                pairs["before_count"] == len(member_ids) * len(book_ids)
                and pairs["before_count"] == pairs["product_count"]
                and pairs["after_count"] == expected_after
                and pairs["excluded_already_holding"]
                + pairs["excluded_no_copy"]
                + pairs["after_count"]
                == pairs["before_count"]
            )
            return (
                ok,
                f"|M| x |T| = {pairs['before_count']}; after policy = "
                f"{pairs['after_count']}; removed = "
                f"{pairs['excluded_already_holding']} already holding + "
                f"{pairs['excluded_no_copy']} unavailable",
            )

        # ------------------------------------------------------------------
        # Matrix
        # ------------------------------------------------------------------
        relation = dm.borrow_relation(conn)

        def test_matrix():
            member_order = [member["id"] for member in relation["members"]]
            book_order = [book["id"] for book in relation["books"]]
            copy_to_book = {
                row[0]: row[1]
                for row in conn.execute("SELECT id, book_id FROM copies")
            }
            active_rows = [
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT member_id, copy_id FROM loans WHERE returned_on IS NULL"
                )
            ]

            # Independent nested-loop recomputation: no call into the matrix
            # builder, only the raw members, books, copies, and active loans.
            expected = []
            for member_id in member_order:
                row = []
                for book_id in book_order:
                    hit = 0
                    for loan_member, loan_copy in active_rows:
                        if loan_member == member_id and copy_to_book[loan_copy] == book_id:
                            hit = 1
                            break
                    row.append(hit)
                expected.append(row)

            ids_match = (
                member_order == member_ids
                and book_order == book_ids
                and len(relation["matrix"]) == len(member_ids)
                and all(len(row) == len(book_ids) for row in relation["matrix"])
            )
            equal = ids_match and relation["matrix"] == expected
            return (
                equal,
                f"{len(member_order)} x {len(book_order)} cells, "
                f"{sum(map(sum, expected))} ones, identical nested-loop result"
                if equal else "matrix differs from independent recomputation",
            )

        # ------------------------------------------------------------------
        # Functions
        # ------------------------------------------------------------------
        def test_copy_function():
            function = dm.copy_to_book(conn)
            ok = (
                function["domain_size"] == len(copy_ids)
                and function["range_size"] == len(book_ids)
                and not function["one_to_one"]
                and function["example_collision"] is not None
            )
            collision = function["example_collision"]
            detail = (
                f"domain={function['domain_size']} copies, "
                f"range={function['range_size']} books, "
                f"{function['classification']}"
            )
            if collision:
                detail += (
                    f"; collision: copy ids {collision['copy_ids']} "
                    f"-> {collision['book_id']} ({collision['book_title']})"
                )
            return ok, detail

        def test_member_function():
            function = dm.member_to_active_loans(conn)
            ok = (
                function["domain_size"] == len(member_ids)
                and function["range_size"] == len(member_ids)
                and function["one_to_one"]
                and function["example_collision"] is None
            )
            return (
                ok,
                f"domain={function['domain_size']} members, "
                f"range={function['range_size']} distinct loan sets, "
                f"{function['classification']}; no collision",
            )

        # ------------------------------------------------------------------
        # Product rule
        # ------------------------------------------------------------------
        def test_product_rule():
            rule = dm.product_rule(conn)
            brute_force = 0
            for _copy_id in copy_ids:
                for _length in dm.LOAN_LENGTH_DAYS:
                    brute_force += 1
            states_ok = (
                len(rule["states"]) == brute_force
                and all(state[0] in copy_ids and state[1] in dm.LOAN_LENGTH_DAYS
                        for state in rule["states"])
            )
            ok = (
                rule["count"] == brute_force
                and rule["copy_count"] == len(copy_ids)
                and rule["length_count"] == len(dm.LOAN_LENGTH_DAYS)
                and states_ok
            )
            return (
                ok,
                f"|C| x |L| = {rule['copy_count']} x {rule['length_count']} "
                f"= {rule['count']}; brute-force enumeration = {brute_force}",
            )

        # ------------------------------------------------------------------
        # Shortage arithmetic
        # ------------------------------------------------------------------
        def test_shortage():
            shortage = dm.shortage_cases(conn)
            demand_rows = {
                row[0]: row[1]
                for row in conn.execute(
                    """
                    SELECT c.book_id, COUNT(DISTINCT l.member_id)
                    FROM loans l
                    JOIN copies c ON c.id = l.copy_id
                    GROUP BY c.book_id
                    """
                )
            }
            expected = []
            for book_id in book_ids:
                available = len(dm.available_copies(conn, book_id)[2])
                requested = demand_rows.get(book_id, 0)
                if requested > available:
                    expected.append((book_id, requested, available, requested - available))
            actual = [
                (case["book_id"], case["demand"], case["available"], case["shortfall"])
                for case in shortage["cases"]
            ]
            arithmetic_ok = all(
                case["demand"] > case["available"]
                and case["shortfall"] == case["demand"] - case["available"]
                and case["expression"]
                == f"{case['demand']} - {case['available']} = {case['shortfall']}"
                for case in shortage["cases"]
            )
            ok = (
                sorted(actual) == sorted(expected)
                and arithmetic_ok
                and shortage["total_shortfall"]
                == sum(case["shortfall"] for case in shortage["cases"])
            )
            return (
                ok,
                f"{shortage['total_cases']} shortage cases, "
                f"total shortfall={shortage['total_shortfall']}; "
                f"example: {shortage['cases'][0]['expression']} "
                f"for {shortage['cases'][0]['title']}"
                if shortage["cases"] else "no shortage cases",
            )

        # ------------------------------------------------------------------
        # Relation properties
        # ------------------------------------------------------------------
        co_relation = dm.co_borrow_relation(conn, relation)
        properties = dm.relation_properties(
            co_relation["matrix"], co_relation["member_ids"]
        )
        member_index = {
            member_id: index
            for index, member_id in enumerate(co_relation["member_ids"])
        }

        def test_reflexive():
            actual = properties["reflexive"]
            expected = EXPECTED_PROPERTIES["reflexive"]
            return (
                actual == expected,
                f"hand-computed expected={expected}, actual={actual}; "
                f"diagonal ones={properties['diagonal_ones']}/{properties['size']}",
            )

        def test_symmetric():
            actual = properties["symmetric"]
            expected = EXPECTED_PROPERTIES["symmetric"]
            return (
                actual == expected,
                f"hand-computed expected={expected}, actual={actual}; "
                f"R equals its transpose" if actual else "symmetry counterexample found",
            )

        def test_transitive():
            actual = properties["transitive"]
            expected = EXPECTED_PROPERTIES["transitive"]
            first, second, third = HAND_COMPUTED_TRANSITIVE_WITNESS
            witness_ok = (
                co_relation["matrix"][member_index[first]][member_index[second]] == 1
                and co_relation["matrix"][member_index[second]][member_index[third]] == 1
                and co_relation["matrix"][member_index[first]][member_index[third]] == 0
            )
            ok = actual == expected and (actual or witness_ok)
            return (
                ok,
                f"hand-computed expected={expected}, actual={actual}; "
                f"stored witness ({first},{second},{third}) verified",
            )

        # ------------------------------------------------------------------
        # Optional extension: author co-borrowing transitive closure
        # ------------------------------------------------------------------
        def test_author_closure():
            data = dm.author_transitive_closure(conn)
            original = data["matrix"]
            closure = data["closure"]
            contains_original = all(
                original[i][j] <= closure[i][j]
                for i in range(data["author_count"])
                for j in range(data["author_count"])
            )
            closure_properties = dm.relation_properties(closure, data["authors"])
            counts_ok = (
                data["original_ones"] == sum(sum(row) for row in original)
                and data["closure_ones"] == sum(sum(row) for row in closure)
                and data["added_ones"] == data["closure_ones"] - data["original_ones"]
                and data["added_ones"] == 2 * data["new_pair_count"]
            )
            ok = (
                contains_original
                and closure_properties["transitive"]
                and counts_ok
            )
            return (
                ok,
                f"authors={data['author_count']}, "
                f"1-entries {data['original_ones']} -> {data['closure_ones']}, "
                f"new unordered pairs={data['new_pair_count']}, "
                f"Warshall transitive={closure_properties['transitive']}",
            )

        # ------------------------------------------------------------------
        # Reports
        # ------------------------------------------------------------------
        def test_reports():
            zero_rows = [dict(row) for row in conn.execute(ZERO_AVAILABLE_SQL)]
            expected_zero = sorted(
                book_id
                for book_id in book_ids
                if not dm.available_copies(conn, book_id)[2]
            )
            got_zero = sorted(row["book_id"] for row in zero_rows)

            top_rows = [dict(row) for row in conn.execute(TOP_FIVE_SQL)]
            top_counts = [row["times_borrowed"] for row in top_rows]

            overdue_rows = [dict(row) for row in conn.execute(OVERDUE_SQL)]
            summary = dict(conn.execute(OVERDUE_SUMMARY_SQL).fetchone())
            overdue_ok = (
                summary["overdue_loans"] == len(overdue_rows)
                and summary["total_days_late"]
                == sum(row["days_late"] for row in overdue_rows)
                and all(row["days_late"] > 0 for row in overdue_rows)
            )

            member_rows = [dict(row) for row in conn.execute(LOANS_PER_MEMBER_SQL)]
            bonus_rows = [dict(row) for row in conn.execute(BONUS_JOIN_SQL)]

            ok = (
                got_zero == expected_zero
                and len(top_rows) == 5
                and top_counts == sorted(top_counts, reverse=True)
                and overdue_ok
                and len(overdue_rows) == 12
                and all(row["loan_count"] > 1 for row in member_rows)
                and len(bonus_rows) == 10
            )
            return (
                ok,
                f"zero-available={len(zero_rows)}, top5={top_counts}, "
                f"overdue={len(overdue_rows)} loans/{summary['total_days_late']} days, "
                f"members>1={len(member_rows)}, bonus join={len(bonus_rows)} rows",
            )

        # ------------------------------------------------------------------
        # Secret gate, cookie policy, and request-size bound (PR-2)
        # ------------------------------------------------------------------
        def _import_probe(code: str, extra_env: dict):
            env = {
                key: value
                for key, value in os.environ.items()
                if key
                not in {
                    "LIBDESK_SECRET",
                    "LIBDESK_DEV",
                    "LIBDESK_TESTING",
                    "LIBDESK_SECURE_COOKIE",
                }
            }
            env.update(extra_env)
            return subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                env=env,
                cwd=str(Path(__file__).resolve().parent),
                timeout=60,
            )

        def test_secret_gate():
            refused = _import_probe("import app", {})
            dev = _import_probe(
                "import app; print('IMPORT_OK')", {"LIBDESK_DEV": "1"}
            )
            dummy = _import_probe(
                "import app; print('IMPORT_OK')",
                {"LIBDESK_SECRET": "dummy-throwaway-check-secret"},
            )
            source = Path(app_module.__file__).read_text(encoding="utf-8")
            fallback_gone = "libdesk-offline-class-project" not in source
            refused_ok = (
                refused.returncode != 0 and "LIBDESK_SECRET" in refused.stderr
            )
            ok = (
                refused_ok
                and dev.returncode == 0
                and "IMPORT_OK" in dev.stdout
                and dummy.returncode == 0
                and "IMPORT_OK" in dummy.stdout
                and fallback_gone
            )
            return (
                ok,
                f"no-secret exit={refused.returncode} names LIBDESK_SECRET={refused_ok}; "
                f"LIBDESK_DEV=1 starts={'IMPORT_OK' in dev.stdout}; "
                f"dummy secret starts={'IMPORT_OK' in dummy.stdout}; "
                f"published fallback absent={fallback_gone}",
            )

        def test_cookie_policy():
            cfg = app_module.app.config
            config_ok = (
                cfg.get("SESSION_COOKIE_HTTPONLY") is True
                and cfg.get("SESSION_COOKIE_SAMESITE") == "Lax"
                and cfg.get("SESSION_COOKIE_SECURE") is False
                and cfg.get("MAX_CONTENT_LENGTH") == 1024 * 1024
            )
            # Real login with the TESTING auto-librarian bypass off, so the
            # response carries the actual session Set-Cookie header.
            app_module.app.config["TESTING"] = False
            try:
                cookie_client = app_module.app.test_client()
                cookie_token = fetch_csrf_token(cookie_client, "/login")
                response = cookie_client.post(
                    "/login",
                    data={
                        "username": "librarian",
                        "password": "library123",
                        "csrf_token": cookie_token,
                    },
                )
                cookie = response.headers.get("Set-Cookie", "")
            finally:
                app_module.app.config["TESTING"] = True
            cookie_ok = (
                response.status_code in (301, 302)
                and "HttpOnly" in cookie
                and "SameSite=Lax" in cookie
                and "Secure" not in cookie
            )
            secure_probe = _import_probe(
                "import app; print(app.app.config['SESSION_COOKIE_SECURE'])",
                {
                    "LIBDESK_SECRET": "dummy-throwaway-check-secret",
                    "LIBDESK_SECURE_COOKIE": "1",
                },
            )
            secure_ok = (
                secure_probe.returncode == 0
                and secure_probe.stdout.strip() == "True"
            )
            return (
                config_ok and cookie_ok and secure_ok,
                f"config HttpOnly/SameSite=Lax/Secure-off/1MiB={config_ok}; "
                f"login Set-Cookie flags ok={cookie_ok} (status {response.status_code}); "
                f"LIBDESK_SECURE_COOKIE=1 flips Secure on={secure_ok}",
            )

        def test_request_size_bound():
            from werkzeug.exceptions import RequestEntityTooLarge

            payload = {
                "username": "librarian",
                "password": "library123",
                "pad": "x" * (2 * 1024 * 1024),
            }
            # TESTING off so /login reads the form (the auto-librarian bypass
            # would redirect before the body is ever parsed).
            previous = app_module.app.config.get("PROPAGATE_EXCEPTIONS")
            app_module.app.config["TESTING"] = False
            app_module.app.config["PROPAGATE_EXCEPTIONS"] = False
            try:
                try:
                    response = app_module.app.test_client().post(
                        "/login", data=payload
                    )
                    status = response.status_code
                except RequestEntityTooLarge:
                    status = 413
            finally:
                app_module.app.config["TESTING"] = True
                app_module.app.config["PROPAGATE_EXCEPTIONS"] = previous
            return (
                status == 413,
                f"2 MiB POST /login status={status}, "
                f"MAX_CONTENT_LENGTH={app_module.app.config.get('MAX_CONTENT_LENGTH')}",
            )

        # Migrations and seed safety (PR-12)
        # ------------------------------------------------------------------
        def _make_legacy_db(path, *, with_returned_on=True, duplicate=False):
            """Pre-support core-only DB: no users/settings, no indexes, v0."""
            conn_l = sqlite3.connect(path, isolation_level=None)
            conn_l.execute("PRAGMA foreign_keys = ON")
            returned_col = "returned_on TEXT," if with_returned_on else ""
            returned_check = (
                "CHECK (returned_on IS NULL OR returned_on >= borrowed_on)"
                if with_returned_on else ""
            )
            conn_l.executescript(f"""
                CREATE TABLE books (
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                    author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE,
                    category TEXT NOT NULL);
                CREATE TABLE copies (
                    id INTEGER PRIMARY KEY,
                    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                    accession_no TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL
                        CHECK (status IN ('available', 'on_loan')));
                CREATE TABLE members (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    course TEXT NOT NULL,
                    year_level INTEGER NOT NULL CHECK (year_level BETWEEN 1 AND 4));
                CREATE TABLE loans (
                    id INTEGER PRIMARY KEY,
                    copy_id INTEGER NOT NULL REFERENCES copies(id),
                    member_id INTEGER NOT NULL REFERENCES members(id),
                    borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL,
                    {returned_col}
                    CHECK (due_on >= borrowed_on) {returned_check});
                INSERT INTO books VALUES
                    (1, 'Sentinel Title', 'Sentinel Author',
                     '978-sentinel', 'SentinelCat');
                INSERT INTO copies VALUES (1, 1, 'A0001', 'on_loan');
                INSERT INTO members VALUES
                    (1, 'Sentinel Member', 'BS Sentinel', 2),
                    (2, 'Second Member', 'BS Sentinel', 3);
            """)
            if with_returned_on:
                conn_l.execute(
                    "INSERT INTO loans VALUES "
                    "(1, 1, 1, '2026-01-01', '2026-01-15', NULL)"
                )
                if duplicate:
                    conn_l.execute(
                        "INSERT INTO loans VALUES "
                        "(2, 1, 2, '2026-01-02', '2026-01-16', NULL)"
                    )
            else:
                conn_l.execute(
                    "INSERT INTO loans "
                    "(id, copy_id, member_id, borrowed_on, due_on) VALUES "
                    "(1, 1, 1, '2026-01-01', '2026-01-15')"
                )
            return conn_l

        def _table_names(conn_l):
            return {
                row[0]
                for row in conn_l.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }

        def _index_sql(conn_l, name):
            row = conn_l.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'index' AND name = ?",
                (name,),
            ).fetchone()
            return row[0] if row else ""

        def test_migration_legacy():
            from support import (
                SCHEMA_VERSION,
                MigrationError,
                ensure_support_schema,
            )

            conn_l = _make_legacy_db(
                Path(temp_dir) / "legacy.db", with_returned_on=False
            )
            try:
                before_version = conn_l.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                ensure_support_schema(conn_l)
                version = conn_l.execute("PRAGMA user_version").fetchone()[0]
                loan_cols = {
                    row[1] for row in conn_l.execute("PRAGMA table_info(loans)")
                }
                partial_sql = _index_sql(
                    conn_l, "idx_loans_one_active_per_copy"
                )
                indexes_ok = all(
                    _index_sql(conn_l, name)
                    for name in (
                        "idx_copies_book_id",
                        "idx_loans_member_id",
                        "idx_loans_returned_on",
                        "idx_loans_one_active_per_copy",
                    )
                ) and (
                    "UNIQUE" in partial_sql.upper()
                    and "WHERE returned_on IS NULL" in partial_sql
                )
                sentinel = conn_l.execute(
                    "SELECT b.title, m.name, l.copy_id, l.member_id, "
                    "l.borrowed_on, l.due_on, l.returned_on "
                    "FROM loans l JOIN books b ON b.id = 1 "
                    "JOIN members m ON m.id = l.member_id WHERE l.id = 1"
                ).fetchone()
                settings_name = conn_l.execute(
                    "SELECT value FROM settings WHERE key = 'library_name'"
                ).fetchone()
                student_link = conn_l.execute(
                    "SELECT member_id FROM users WHERE username = 'student'"
                ).fetchone()
                ok = (
                    before_version == 0
                    and version == SCHEMA_VERSION
                    and {"users", "settings"} <= _table_names(conn_l)
                    and "returned_on" in loan_cols
                    and indexes_ok
                    and tuple(sentinel) == (
                        "Sentinel Title", "Sentinel Member", 1, 1,
                        "2026-01-01", "2026-01-15", None,
                    )
                    and settings_name is not None
                    and student_link == (1,)
                )

                # A same-named but wrong index must not be rubber-stamped.
                wrong = _make_legacy_db(
                    Path(temp_dir) / "legacy-wrong-index.db"
                )
                try:
                    wrong.execute(
                        "CREATE INDEX idx_loans_one_active_per_copy "
                        "ON loans(copy_id)"
                    )
                    wrong_error = None
                    try:
                        ensure_support_schema(wrong)
                    except MigrationError as exc:
                        wrong_error = exc
                    wrong_ok = (
                        wrong_error is not None
                        and wrong.execute(
                            "PRAGMA user_version"
                        ).fetchone()[0] == 1
                        and wrong.execute(
                            "SELECT COUNT(*) FROM loans"
                        ).fetchone()[0] == 1
                    )
                finally:
                    wrong.close()

                # A unique partial index on the wrong column likewise.
                wrong2 = _make_legacy_db(
                    Path(temp_dir) / "legacy-wrong-index2.db"
                )
                try:
                    wrong2.execute(
                        "CREATE UNIQUE INDEX idx_loans_one_active_per_copy "
                        "ON loans(member_id) WHERE returned_on IS NULL"
                    )
                    wrong2_error = None
                    try:
                        ensure_support_schema(wrong2)
                    except MigrationError as exc:
                        wrong2_error = exc
                    wrong2_ok = (
                        wrong2_error is not None
                        and wrong2.execute(
                            "PRAGMA user_version"
                        ).fetchone()[0] == 1
                    )
                finally:
                    wrong2.close()
                return ok and wrong_ok and wrong2_ok, (
                    f"user_version {before_version}->{version}, "
                    f"returned_on added, partial index: {partial_sql.strip()}"
                    f"; wrong same-named indexes rejected="
                    f"{wrong_ok and wrong2_ok}"
                )
            finally:
                conn_l.close()

        def test_migration_idempotent():
            from support import SCHEMA_VERSION, ensure_support_schema

            conn_l = _make_legacy_db(Path(temp_dir) / "legacy-idem.db")
            try:
                ensure_support_schema(conn_l)

                def snapshot():
                    return (
                        conn_l.execute("PRAGMA user_version").fetchone()[0],
                        {
                            table: conn_l.execute(
                                f"SELECT * FROM {table} ORDER BY 1, 2"
                            ).fetchall()
                            for table in (
                                "books", "copies", "members", "loans",
                                "users", "settings",
                            )
                        },
                    )

                first = snapshot()
                ensure_support_schema(conn_l)
                ensure_support_schema(conn_l)
                second = snapshot()

                seeded = sqlite3.connect(db_path, isolation_level=None)
                try:
                    ensure_support_schema(seeded)
                    seeded_ok = (
                        seeded.execute("PRAGMA user_version").fetchone()[0]
                        == SCHEMA_VERSION
                        and seeded.execute(
                            "SELECT COUNT(*) FROM books"
                        ).fetchone()[0] == 40
                    )
                finally:
                    seeded.close()
                ok = first == second and seeded_ok
                return ok, (
                    f"version and all rows identical after two re-runs "
                    f"(version={first[0]}); fresh seed DB also at target"
                )
            finally:
                conn_l.close()

        def test_migration_duplicate_active_loans():
            from support import (
                SCHEMA_VERSION,
                MigrationError,
                ensure_support_schema,
            )

            conn_l = _make_legacy_db(
                Path(temp_dir) / "legacy-dup.db", duplicate=True
            )
            try:
                rows_before = conn_l.execute(
                    "SELECT * FROM loans ORDER BY id"
                ).fetchall()
                error = None
                try:
                    ensure_support_schema(conn_l)
                except MigrationError as exc:
                    error = exc
                rows_after = conn_l.execute(
                    "SELECT * FROM loans ORDER BY id"
                ).fetchall()
                version = conn_l.execute("PRAGMA user_version").fetchone()[0]
                ok = (
                    error is not None
                    and "duplicate active loans" in str(error)
                    and "copy 1" in str(error)
                    and rows_before == rows_after
                    and len(rows_after) == 2
                    and version == 1 and version < SCHEMA_VERSION
                    and not _index_sql(conn_l, "idx_loans_one_active_per_copy")
                    and "users" not in _table_names(conn_l)
                )
                detail = (
                    f"{type(error).__name__ if error else 'no error'}: "
                    f"{error}; rows untouched={rows_before == rows_after}, "
                    f"user_version={version}"
                )
                if not ok:
                    return False, detail
                # Hand-resolving the duplicate (the documented remedy)
                # lets a later open finish the migration.
                conn_l.execute("DELETE FROM loans WHERE id = 2")
                ensure_support_schema(conn_l)
                recovered = (
                    conn_l.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and bool(
                        _index_sql(conn_l, "idx_loans_one_active_per_copy")
                    )
                    and conn_l.execute(
                        "SELECT copy_id FROM loans WHERE id = 1"
                    ).fetchone() == (1,)
                )
                # A malformed legacy loans table (no copy_id) must surface
                # as the named MigrationError, not a raw sqlite error.
                bad = sqlite3.connect(
                    Path(temp_dir) / "malformed.db", isolation_level=None
                )
                try:
                    bad.executescript("""
                        CREATE TABLE books (
                            id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                            author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE,
                            category TEXT NOT NULL);
                        CREATE TABLE copies (
                            id INTEGER PRIMARY KEY,
                            book_id INTEGER NOT NULL, accession_no TEXT NOT NULL,
                            status TEXT NOT NULL);
                        CREATE TABLE members (
                            id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                            course TEXT NOT NULL, year_level INTEGER NOT NULL);
                        CREATE TABLE loans (
                            id INTEGER PRIMARY KEY, member_id INTEGER NOT NULL,
                            borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL,
                            returned_on TEXT);
                        INSERT INTO loans VALUES
                            (1, 1, '2026-01-01', '2026-01-15', NULL);
                    """)
                    bad_error = None
                    try:
                        ensure_support_schema(bad)
                    except MigrationError as exc:
                        bad_error = exc
                    malformed_ok = (
                        bad_error is not None
                        and bad.execute(
                            "PRAGMA user_version"
                        ).fetchone()[0] == 1
                        and bad.execute(
                            "SELECT COUNT(*) FROM loans"
                        ).fetchone()[0] == 1
                    )
                finally:
                    bad.close()
                return recovered and malformed_ok, (
                    detail
                    + f"; manual fix then re-open OK; malformed loans "
                      f"schema rejected as MigrationError={malformed_ok}"
                )
            finally:
                conn_l.close()

        def test_migration_caller_transaction():
            from support import (
                SCHEMA_VERSION,
                MigrationError,
                ensure_support_schema,
            )

            # Success path: default isolation, caller transaction open
            # (the SAVEPOINT path seed.py uses); caller commit persists.
            ok_path = Path(temp_dir) / "caller-ok.db"
            _make_legacy_db(ok_path).close()
            conn_c = sqlite3.connect(ok_path)  # default isolation level
            try:
                conn_c.execute(
                    "INSERT INTO books VALUES "
                    "(2, 'Caller Row', 'Caller Author', '978-caller', 'CallerCat')"
                )
                assert conn_c.in_transaction
                ensure_support_schema(conn_c)
                inside_ok = (
                    conn_c.in_transaction
                    and conn_c.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and bool(_index_sql(conn_c, "idx_loans_one_active_per_copy"))
                    and conn_c.execute(
                        "SELECT title FROM books WHERE id = 2"
                    ).fetchone() == ("Caller Row",)
                )
                conn_c.commit()
            finally:
                conn_c.close()
            check_c = sqlite3.connect(ok_path, isolation_level=None)
            try:
                persisted_ok = (
                    inside_ok
                    and check_c.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0] == SCHEMA_VERSION
                    and check_c.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0] == 2
                )
            finally:
                check_c.close()

            # Failure path: duplicate active loans inside a caller
            # transaction roll the step back to its SAVEPOINT, leaving
            # the caller's inserts and version untouched in that
            # transaction; the caller's own rollback reverts step 1 too.
            dup_path = Path(temp_dir) / "caller-dup.db"
            _make_legacy_db(dup_path, duplicate=True).close()
            conn_d = sqlite3.connect(dup_path)  # default isolation level
            try:
                conn_d.execute(
                    "INSERT INTO books VALUES "
                    "(2, 'Caller Row', 'Caller Author', '978-caller', 'CallerCat')"
                )
                error = None
                try:
                    ensure_support_schema(conn_d)
                except MigrationError as exc:
                    error = exc
                inside_version = conn_d.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                failure_ok = (
                    error is not None
                    and conn_d.in_transaction
                    and inside_version == 1
                    and not _index_sql(conn_d, "idx_copies_book_id")
                    and not _index_sql(conn_d, "idx_loans_returned_on")
                    and not _index_sql(
                        conn_d, "idx_loans_one_active_per_copy"
                    )
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM loans"
                    ).fetchone()[0] == 2
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0] == 2
                )
                conn_d.rollback()
                after_rollback_ok = (
                    failure_ok
                    and conn_d.execute("PRAGMA user_version").fetchone()[0] == 0
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0] == 1
                    and conn_d.execute(
                        "SELECT COUNT(*) FROM loans"
                    ).fetchone()[0] == 2
                )
            finally:
                conn_d.close()
            return persisted_ok and after_rollback_ok, (
                f"caller-txn success persists after commit={persisted_ok}; "
                f"duplicate step rolls back to savepoint, caller rollback "
                f"reverts version/inserts={after_rollback_ok}"
            )

        def test_migration_memory_and_wal():
            from support import SCHEMA_VERSION, ensure_support_schema

            memory = sqlite3.connect(":memory:", isolation_level=None)
            memory.execute("PRAGMA foreign_keys = ON")
            try:
                ensure_support_schema(memory)  # used to fail: no members
                memory_ok = (
                    memory.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and {"books", "copies", "members", "loans", "users"}
                    <= _table_names(memory)
                    and memory.execute(
                        "SELECT COUNT(*) FROM users"
                    ).fetchone()[0] == 2
                )
            finally:
                memory.close()

            wal_path = Path(temp_dir) / "legacy-wal.db"
            wal = _make_legacy_db(wal_path)
            try:
                wal.execute("PRAGMA journal_mode = WAL").fetchone()
                ensure_support_schema(wal)
                journal = wal.execute("PRAGMA journal_mode").fetchone()[0]
                wal_ok = (
                    str(journal).lower() == "wal"
                    and wal.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and wal.execute(
                        "SELECT title FROM books WHERE id = 1"
                    ).fetchone() == ("Sentinel Title",)
                )
            finally:
                wal.close()
            return memory_ok and wal_ok, (
                f"empty :memory: bootstraps core tables first "
                f"({memory_ok}); WAL file DB migrates and stays WAL "
                f"({wal_ok})"
            )

        def test_seed_backup():
            probe_dir = Path(temp_dir) / "seed-probe"
            probe_dir.mkdir()

            def sentinel_value(db_file):
                probe = sqlite3.connect(db_file)
                try:
                    return probe.execute(
                        "SELECT value FROM sentinel"
                    ).fetchone()
                finally:
                    probe.close()

            # Fresh-directory seeding creates no spurious backup.
            seed.seed_database(probe_dir / "fresh.db", verbose=False, scale=seed_data.SMALL)
            fresh_backups = list(probe_dir.glob("fresh.backup-*.db"))

            target = probe_dir / "sentinel.db"
            original = sqlite3.connect(target)
            original.execute("CREATE TABLE sentinel (value TEXT)")
            original.execute("INSERT INTO sentinel VALUES ('keep-me')")
            original.commit()
            original.close()

            # Pin the backup timestamp so both seeds below land in the
            # same second: the second must take a counter suffix rather
            # than overwrite the first backup.
            from datetime import datetime as _real_datetime

            class _FixedDatetime(_real_datetime):
                @classmethod
                def now(cls, tz=None):
                    return cls(2026, 1, 1, 1, 1, 1)

            _real_seed_datetime = seed.datetime
            seed.datetime = _FixedDatetime
            seed.seed_database(target, verbose=False, scale=seed_data.SMALL)
            backups = sorted(probe_dir.glob("sentinel.backup-*.db"))
            backup_bytes = backups[0].read_bytes() if backups else b""
            backup_sentinel = (
                sentinel_value(backups[0]) if len(backups) == 1 else None
            )
            counts_conn = sqlite3.connect(target)
            try:
                counts = {
                    row[0]: row[1]
                    for row in counts_conn.execute(
                        """
                        SELECT 'books', COUNT(*) FROM books
                        UNION ALL SELECT 'copies', COUNT(*) FROM copies
                        UNION ALL SELECT 'members', COUNT(*) FROM members
                        UNION ALL SELECT 'loans', COUNT(*) FROM loans
                        UNION ALL SELECT 'active', COUNT(*) FROM loans
                            WHERE returned_on IS NULL
                        UNION ALL SELECT 'overdue', COUNT(*) FROM loans
                            WHERE returned_on IS NULL
                            AND due_on < date('now', 'localtime')
                        """
                    )
                }
            finally:
                counts_conn.close()
            expected = dict(seed_data.SMALL.expected_counts)

            # A second seed must not overwrite the first backup.
            seed.seed_database(target, verbose=False, scale=seed_data.SMALL)
            seed.datetime = _real_seed_datetime
            backups_after = sorted(probe_dir.glob("sentinel.backup-*.db"))
            first_backup = probe_dir / "sentinel.backup-20260101-010101.db"
            first_preserved = (
                len(backups_after) >= 2
                and first_backup.exists()
                and first_backup.read_bytes() == backup_bytes
                and sentinel_value(first_backup) == ("keep-me",)
            )
            sidecars_left = [
                name for name in ("sentinel.db-wal", "sentinel.db-shm")
                if (probe_dir / name).exists()
            ]

            # Corrupt existing file: reseeding is the recovery path, so
            # the raw bytes are preserved and the rebuild proceeds.
            corrupt = probe_dir / "corrupt.db"
            corrupt.write_bytes(b"this is not a sqlite database")
            seed.seed_database(corrupt, verbose=False, scale=seed_data.SMALL)
            corrupt_backups = sorted(probe_dir.glob("corrupt.backup-*.db"))
            corrupt_conn = sqlite3.connect(corrupt)
            try:
                corrupt_fresh = corrupt_conn.execute(
                    "SELECT COUNT(*) FROM books"
                ).fetchone()
            finally:
                corrupt_conn.close()
            corrupt_ok = (
                len(corrupt_backups) == 1
                and corrupt_backups[0].read_bytes()
                == b"this is not a sqlite database"
                and corrupt_fresh == (seed_data.SMALL.books_target,)
            )

            # WAL database with an uncheckpointed committed row, left by
            # a writer that exited without closing (hot -wal/-shm): the
            # backup must contain that row -- a raw main-file copy
            # would lose it -- and the sidecars must be gone afterwards.
            import subprocess

            wal_target = probe_dir / "wal-sentinel.db"
            child_code = (
                "import os, sqlite3\n"
                f"c = sqlite3.connect({str(wal_target)!r})\n"
                "c.execute('PRAGMA journal_mode=WAL').fetchone()\n"
                "c.execute('PRAGMA wal_autocheckpoint=0')\n"
                "c.execute('CREATE TABLE sentinel (value TEXT)')\n"
                "c.execute(\"INSERT INTO sentinel VALUES ('wal-keep-me')\")\n"
                "c.commit()\n"
                "os._exit(0)\n"
            )
            subprocess.run(
                [sys.executable, "-c", child_code], check=True
            )
            wal_before = sorted(
                p.name for p in probe_dir.glob("wal-sentinel.db-*")
            )
            seed.seed_database(wal_target, verbose=False, scale=seed_data.SMALL)
            wal_backups = sorted(probe_dir.glob("wal-sentinel.backup-*.db"))
            wal_ok = (
                "wal-sentinel.db-wal" in wal_before
                and len(wal_backups) == 1
                and sentinel_value(wal_backups[0]) == ("wal-keep-me",)
                and not (probe_dir / "wal-sentinel.db-wal").exists()
                and not (probe_dir / "wal-sentinel.db-shm").exists()
            )
            ok = (
                not fresh_backups
                and len(backups) == 1
                and backup_sentinel == ("keep-me",)
                and counts == expected
                and first_preserved
                and {b.name for b in backups_after} == {
                    "sentinel.backup-20260101-010101.db",
                    "sentinel.backup-20260101-010101-1.db",
                }
                and not sidecars_left
                and corrupt_ok
                and wal_ok
            )
            return ok, (
                f"backups={[b.name for b in backups_after]}, "
                f"sentinel in backup={backup_sentinel}, "
                f"fresh counts intact={counts == expected}, "
                f"first backup preserved={first_preserved}, "
                f"corrupt file raw-preserved={corrupt_ok}, "
                f"hot-WAL row in backup + sidecars gone={wal_ok}"
            )

        # WCAG contrast of the served stylesheet (computed, not eyeballed)
        # ------------------------------------------------------------------
        def _css_tokens(css):
            return {
                name.lower(): value.lower()
                for name, value in re.findall(r"--([\w-]+)\s*:\s*(#[0-9a-fA-F]{6})\b", css)
            }

        def _css_block(css, selector_pattern):
            match = re.search(selector_pattern + r"\s*\{([^}]*)\}", css)
            if match is None:
                raise ValueError(f"CSS rule not found: {selector_pattern}")
            return match.group(1)

        def _css_decl(block, prop):
            match = re.search(r"(?<![\w-])" + re.escape(prop) + r"\s*:\s*([^;]+);", block)
            if match is None:
                raise ValueError(f"CSS declaration not found: {prop}")
            return match.group(1).strip()

        def _resolve_color(value, tokens):
            var = re.search(r"var\(--([\w-]+)\)", value)
            if var:
                return tokens[var.group(1).lower()]
            hex_match = re.search(r"#([0-9a-fA-F]{6}|[0-9a-fA-F]{3})\b", value)
            if hex_match:
                digits = hex_match.group(1).lower()
                if len(digits) == 3:
                    digits = "".join(char * 2 for char in digits)
                return f"#{digits}"
            raise ValueError(f"cannot resolve color value: {value!r}")

        def _luminance(hex_color):
            total = 0.0
            for start, weight in ((1, 0.2126), (3, 0.7152), (5, 0.0722)):
                channel = int(hex_color[start:start + 2], 16) / 255
                total += weight * (
                    channel / 12.92
                    if channel <= 0.04045
                    else ((channel + 0.055) / 1.055) ** 2.4
                )
            return total

        def _contrast(fg, bg):
            hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
            return (hi + 0.05) / (lo + 0.05)

        def _blend_over(fg, alpha, bg):
            channels = []
            for start in (1, 3, 5):
                top = int(fg[start:start + 2], 16)
                bottom = int(bg[start:start + 2], 16)
                channels.append(round(alpha * top + (1 - alpha) * bottom))
            return "#%02x%02x%02x" % tuple(channels)

        def _lightest_gradient_stop(block, tokens):
            expanded = block
            for name, value in tokens.items():
                expanded = expanded.replace(f"var(--{name})", value)
            stops = re.findall(r"#[0-9a-fA-F]{6}\b", expanded)
            if not stops:
                raise ValueError("no gradient color stops found")
            return max((stop.lower() for stop in stops), key=_luminance)

        def test_contrast():
            response = client.get("/static/style.css")
            if response.status_code != 200:
                return False, f"stylesheet served with status {response.status_code}"
            css = response.get_data(as_text=True)
            tokens = _css_tokens(css)

            nav_block = _css_block(css, r"\.nav-section")
            alpha_match = re.search(
                r"rgba\(\s*255\s*,\s*255\s*,\s*255\s*,\s*([\d.]+)\s*\)",
                _css_decl(nav_block, "color"),
            )
            if alpha_match is None:
                raise ValueError("nav-section color is not rgba(255, 255, 255, alpha)")
            sidebar_block = _css_block(css, r"\.sidebar")
            lightest_stop = _lightest_gradient_stop(sidebar_block, tokens)
            nav_cases = []
            for bg_label, bg in (("navy", tokens["navy"]), ("lightest-stop", lightest_stop)):
                fg = _blend_over("#ffffff", float(alpha_match.group(1)), bg)
                nav_cases.append((f"nav-section vs sidebar {bg_label}", fg, bg))
            radial = re.search(
                r"rgba\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([\d.]+)\s*\)",
                _css_decl(sidebar_block, "background"),
            )
            if radial is None:
                raise ValueError("sidebar radial glow not found")
            glow_hex = "#%02x%02x%02x" % tuple(
                int(radial.group(index)) for index in (1, 2, 3)
            )
            glow_bg = _blend_over(glow_hex, float(radial.group(4)), lightest_stop)
            glow_fg = _blend_over("#ffffff", float(alpha_match.group(1)), glow_bg)
            nav_cases.append(("nav-section vs sidebar glow composite", glow_fg, glow_bg))
            footer_fg = _resolve_color(
                _css_decl(_css_block(css, r"\.app-footer"), "color"), tokens
            )
            badge_block = _css_block(css, r"\.badge\.grey")
            badge_fg = _resolve_color(_css_decl(badge_block, "color"), tokens)
            badge_bg = _resolve_color(_css_decl(badge_block, "background"), tokens)
            placeholder_block = _css_block(css, r"::placeholder[^{]*")
            placeholder_fg = _resolve_color(
                _css_decl(placeholder_block, "color"), tokens
            )
            placeholder_opacity = _css_decl(placeholder_block, "opacity")
            field_bg = _resolve_color(
                _css_decl(_css_block(css, r"\.field textarea"), "background"), tokens
            )
            search_bg = _resolve_color(
                _css_decl(_css_block(css, r"\.search-field input"), "background"), tokens
            )

            pairs = nav_cases + [
                ("footer muted text vs page bg", footer_fg, tokens["bg"]),
                ("grey badge vs badge bg", badge_fg, badge_bg),
                ("placeholder vs field bg", placeholder_fg, field_bg),
                ("placeholder vs search bg", placeholder_fg, search_bg),
            ]
            parts = []
            ok = True
            for label, fg, bg in pairs:
                ratio = _contrast(fg, bg)
                ok = ok and ratio >= 4.5
                parts.append(f"{label}: {fg} on {bg} = {ratio:.2f}:1")
            opacity_ok = placeholder_opacity == "1"
            ok = ok and opacity_ok
            parts.append(f"placeholder opacity={placeholder_opacity}")
            return ok, "; ".join(parts)

        def test_focus_contrast():
            response = client.get("/static/style.css")
            if response.status_code != 200:
                return False, f"stylesheet served with status {response.status_code}"
            css = response.get_data(as_text=True)
            tokens = _css_tokens(css)
            focus_fg = _resolve_color(
                _css_decl(_css_block(css, r"(?<![\w-]):focus-visible"), "outline"),
                tokens,
            )
            dark_fg = _resolve_color(
                _css_decl(
                    _css_block(css, r"\.student-hero\s+:focus-visible"), "outline-color"
                ),
                tokens,
            )
            hero_block = _css_block(css, r"\.student-hero")
            pairs = [
                ("focus vs card white", focus_fg, "#ffffff"),
                ("focus vs page bg", focus_fg, tokens["bg"]),
                ("focus vs navy-soft", focus_fg, tokens["navy-soft"]),
                ("dark-surface focus vs navy", dark_fg, tokens["navy"]),
                ("dark-surface focus vs navy-light", dark_fg, tokens["navy-light"]),
                (
                    "dark-surface focus vs hero lightest stop",
                    dark_fg,
                    _lightest_gradient_stop(hero_block, tokens),
                ),
            ]
            parts = []
            ok = True
            for label, fg, bg in pairs:
                ratio = _contrast(fg, bg)
                ok = ok and ratio >= 3.0
                parts.append(f"{label}: {fg} on {bg} = {ratio:.2f}:1")
            control_suppressed = []
            for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
                if not re.search(r"(?<![\w-])outline\s*:\s*(none|0)\b", body):
                    continue
                cleaned = re.sub(r"/\*.*?\*/", "", selector, flags=re.S).strip()
                # main:focus (the skip-link target, PR #15) is focused
                # programmatically, never by Tab, and is not a control.
                if cleaned == "main:focus":
                    continue
                if ":focus" in cleaned:
                    control_suppressed.append(cleaned.splitlines()[-1].strip())
            ok = ok and not control_suppressed
            parts.append(
                "no outline suppression on focus rules"
                if not control_suppressed
                else f"outline suppressed on: {control_suppressed}"
            )
            return ok, "; ".join(parts)

        # Tap targets in the served stylesheet (row actions, toast close,
        # password toggle). Browser bounding boxes are the primary evidence;
        # this record guards the CSS values themselves.
        # ------------------------------------------------------------------
        def test_tap_targets():
            response = client.get("/static/style.css")
            if response.status_code != 200:
                return False, f"stylesheet served with status {response.status_code}"
            css = response.get_data(as_text=True)
            rules = re.findall(r"([^{}]+)\{([^{}]*)\}", css)

            def block_for(selector):
                for selectors, body in rules:
                    cleaned = re.sub(r"/\*.*?\*/", "", selectors, flags=re.S)
                    if selector in [part.strip() for part in cleaned.split(",")]:
                        return body
                raise ValueError(f"CSS rule not found: {selector}")

            def px(body, prop):
                match = re.search(
                    r"(?<![\w-])" + re.escape(prop) + r"\s*:\s*([\d.]+)px", body
                )
                if match is None:
                    raise ValueError(f"CSS declaration not found: {prop}")
                return float(match.group(1))

            def size(body, width_prop, height_prop):
                return px(body, width_prop), px(body, height_prop)

            row_icon = block_for(".row-actions .icon-btn")
            cell_icon = block_for(".data-table td form .icon-btn")
            cell_small = block_for(".data-table td form .btn.small")
            row_gap = px(block_for(".row-actions"), "gap")
            toast_close = block_for(".toast-close")
            pw_toggle = block_for(".password-toggle")

            cases = [
                ("row-actions gap", row_gap, 6),
                ("row-actions .icon-btn width", px(row_icon, "width"), 40),
                ("row-actions .icon-btn height", px(row_icon, "height"), 40),
                ("data-table td form .icon-btn width", px(cell_icon, "width"), 40),
                ("data-table td form .icon-btn height", px(cell_icon, "height"), 40),
                ("data-table td form .btn.small min-width", px(cell_small, "min-width"), 40),
                ("data-table td form .btn.small min-height", px(cell_small, "min-height"), 40),
                ("toast-close width", size(toast_close, "width", "height")[0], 32),
                ("toast-close height", size(toast_close, "width", "height")[1], 32),
                ("password-toggle width", size(pw_toggle, "width", "height")[0], 40),
                ("password-toggle height", size(pw_toggle, "width", "height")[1], 40),
                (
                    "password-wrap input padding-right",
                    px(block_for(".password-wrap input"), "padding-right"),
                    52,
                ),
            ]
            ok = all(actual >= minimum for _, actual, minimum in cases)
            detail = "; ".join(
                f"{label}={actual:g}px (min {minimum:g})" for label, actual, minimum in cases
            )
            return ok, detail

        # ------------------------------------------------------------------
        # Borrow and return through the real HTTP endpoints
        # ------------------------------------------------------------------
        def real_login(username="librarian", password="library123", auth_client=None):
            """Log in through the real /login route on a fresh client.

            The session cookie comes only from the login response itself;
            a fresh client stays logged out. Works whether or not a secret
            gate guards the import, because it relies only on the app
            config set above (TESTING/DB_PATH). PR-7 seam: fetch a CSRF
            token here and add it to the login data, in this one place.
            """
            if auth_client is None:
                auth_client = app_module.app.test_client()
            # PR-6 seam adopted: fetch a CSRF token first, then post it.
            token = fetch_csrf_token(auth_client, "/login")
            response = auth_client.post(
                "/login",
                data={
                    "username": username,
                    "password": password,
                    "csrf_token": token,
                },
                follow_redirects=False,
            )
            return auth_client, response

        def test_testing_never_authenticates():
            # TESTING=True is set on the app config above. On its own it
            # must authenticate nobody: every gated page redirects a fresh
            # client to /login, and an unauthenticated POST /borrow books
            # nothing.
            fresh = app_module.app.test_client()
            outcomes = {}
            for path in ("/", "/catalog", "/members", "/circulation"):
                page = fresh.get(path)
                outcomes[path] = (
                    page.status_code,
                    page.headers.get("Location", ""),
                )
            active_before = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]
            borrow = fresh.post(
                "/borrow",
                data={"member_id": member_ids[0], "copy_id": copy_ids[0], "days": 14},
                follow_redirects=False,
            )
            active_after = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]
            # PR-6 changed the unauthenticated-POST outcome: the CSRF guard
            # runs before auth loading, so a tokenless POST now dies with
            # 400 (still no state change, still never authenticated).
            ok = all(
                status in (301, 302) and "/login" in location
                for status, location in outcomes.values()
            ) and (
                borrow.status_code in (301, 302, 400)
                and (
                    "/login" in borrow.headers.get("Location", "")
                    or borrow.status_code == 400
                )
                and active_after == active_before
            )
            return (
                ok,
                f"TESTING=True fresh client: {outcomes}, "
                f"unauthenticated POST /borrow -> {borrow.status_code}, "
                f"active loans stayed {active_before}",
            )

        def test_real_login_session():
            auth_client, response = real_login()
            dashboard = auth_client.get("/")
            catalog = auth_client.get("/catalog")
            stranger = app_module.app.test_client().get("/catalog")
            ok = (
                response.status_code in (301, 302)
                and "session=" in response.headers.get("Set-Cookie", "")
                and dashboard.status_code == 200
                and catalog.status_code == 200
                and stranger.status_code in (301, 302)
                and "/login" in stranger.headers.get("Location", "")
            )
            return (
                ok,
                f"POST /login -> {response.status_code}, "
                f"same client GET / -> {dashboard.status_code}, "
                f"/catalog -> {catalog.status_code}; "
                f"fresh client /catalog -> {stranger.status_code}",
            )

        def test_login_failure_paths():
            # Count hash verifications instead of trusting wall-clock
            # timing: an unknown username must still pay one verification
            # (against the dummy hash), and both failures must show the
            # same message so accounts cannot be enumerated.
            original = app_module.check_password_hash
            dummy_hash = getattr(app_module, "DUMMY_PASSWORD_HASH", None)
            seen: list[str] = []

            def counting(stored_hash, password):
                seen.append(stored_hash)
                return original(stored_hash, password)

            app_module.check_password_hash = counting
            try:
                results = {}
                for label, data in (
                    ("unknown", {"username": "no-such-user-xyz", "password": "whatever123"}),
                    ("wrong-password", {"username": "librarian", "password": "wrong-password-xyz"}),
                    ("correct", {"username": "librarian", "password": "library123"}),
                ):
                    seen.clear()
                    _client, page = real_login(data["username"], data["password"])
                    text = page.get_data(as_text=True)
                    results[label] = (
                        page.status_code,
                        "Invalid username or password." in text,
                        list(seen),
                    )
            finally:
                app_module.check_password_hash = original
            unknown_status, unknown_msg, unknown_hashes = results["unknown"]
            wrong_status, wrong_msg, wrong_hashes = results["wrong-password"]
            correct_status, _correct_msg, correct_hashes = results["correct"]
            ok = (
                unknown_status == 200
                and wrong_status == 200
                and unknown_msg
                and wrong_msg
                and len(unknown_hashes) == 1
                and unknown_hashes[0] == dummy_hash
                and len(wrong_hashes) == 1
                and wrong_hashes[0] != dummy_hash
                and correct_status in (301, 302)
                and len(correct_hashes) == 1
            )
            return (
                ok,
                f"unknown user: status={unknown_status}, hash checks={len(unknown_hashes)}, "
                f"dummy hash used={unknown_hashes == [dummy_hash]}, "
                f"message shown={unknown_msg}; wrong password: status={wrong_status}, "
                f"hash checks={len(wrong_hashes)}, message shown={wrong_msg}; "
                f"correct password: status={correct_status}, hash checks={len(correct_hashes)}",
            )

        def test_borrow_return():
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, c.book_id, c.accession_no, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'available'
                  AND m.id <> 2
                  AND NOT EXISTS (
                      SELECT 1
                      FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id
                        AND l.returned_on IS NULL
                        AND c2.book_id = c.book_id
                  )
                  AND (SELECT COUNT(*) FROM loans al
                        WHERE al.member_id = m.id
                          AND al.returned_on IS NULL) < 5
                  AND NOT EXISTS (
                      SELECT 1 FROM loans ol
                      WHERE ol.member_id = m.id
                        AND ol.returned_on IS NULL
                        AND ol.due_on < date('now', 'localtime')
                  )
                ORDER BY c.id, m.id
                LIMIT 1
                """
            ).fetchone()
            if candidate is None:
                return False, "no eligible available copy found"

            copy_id = candidate["copy_id"]
            book_id = candidate["book_id"]
            member_id = candidate["member_id"]
            accession = candidate["accession_no"]

            auth_client, login_response = real_login()
            if login_response.status_code not in (301, 302):
                return False, (
                    f"real /login failed with status {login_response.status_code}"
                )
            before = len(dm.available_copies(conn, book_id)[2])
            borrow_page = csrf_post(
                auth_client, "/borrow",
                {"member_id": member_id, "copy_id": copy_id, "days": 14},
            )
            borrow_text = borrow_page.get_data(as_text=True)
            loan = conn.execute(
                "SELECT id, returned_on FROM loans "
                "WHERE copy_id = ? AND member_id = ? AND returned_on IS NULL",
                (copy_id, member_id),
            ).fetchone()
            after_borrow = len(dm.available_copies(conn, book_id)[2])
            status_after_borrow = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]

            borrow_ok = (
                borrow_page.status_code == 200
                and "Borrowed" in borrow_text
                and loan is not None
                and loan["returned_on"] is None
                and after_borrow == before - 1
                and status_after_borrow == "on_loan"
            )
            if not borrow_ok:
                return False, (
                    f"borrow failed for {accession} (M{member_id:02d}): "
                    f"before={before}, after={after_borrow}, status={status_after_borrow}"
                )

            return_page = csrf_post(
                auth_client, "/return", {"loan_id": loan["id"], "member_id": member_id}
            )
            return_text = return_page.get_data(as_text=True)
            after_return = len(dm.available_copies(conn, book_id)[2])
            returned_row = conn.execute(
                "SELECT returned_on FROM loans WHERE id = ?", (loan["id"],)
            ).fetchone()
            status_after_return = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]

            return_ok = (
                return_page.status_code == 200
                and "Returned" in return_text
                and after_return == before
                and returned_row["returned_on"] is not None
                and status_after_return == "available"
            )
            return (
                borrow_ok and return_ok,
                f"{accession} (B{book_id:02d}, M{member_id:02d}): "
                f"{before} -> {after_borrow} -> {after_return} available",
            )

        def test_refused_borrow():
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, c.book_id, c.accession_no, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'on_loan'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id
                        AND l.returned_on IS NULL
                        AND c2.book_id = c.book_id
                  )
                ORDER BY c.id, m.id
                LIMIT 1
                """
            ).fetchone()
            if candidate is None:
                return False, "no on-loan copy and eligible member found"

            copy_id = candidate["copy_id"]
            book_id = candidate["book_id"]
            member_id = candidate["member_id"]
            accession = candidate["accession_no"]

            auth_client, login_response = real_login()
            if login_response.status_code not in (301, 302):
                return False, (
                    f"real /login failed with status {login_response.status_code}"
                )
            before_available = len(dm.available_copies(conn, book_id)[2])
            before_active = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]
            response = csrf_post(
                auth_client, "/borrow",
                {"member_id": member_id, "copy_id": copy_id, "days": 14},
            )
            text = response.get_data(as_text=True).lower()
            after_available = len(dm.available_copies(conn, book_id)[2])
            after_active = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]

            ok = (
                response.status_code == 200
                and "already on loan" in text
                and "refused" in text
                and after_available == before_available
                and after_active == before_active
            )
            return (
                ok,
                f"{accession} (B{book_id:02d}) by M{member_id:02d}: "
                f"refusal message shown, availability stayed {after_available}, "
                f"active loans stayed {after_active}",
            )

        def test_hardening():
            health = client.get("/healthz")
            health_body = health.get_json() or {}
            page = client.get("/catalog")
            headers_ok = (
                health.headers.get("X-Content-Type-Options") == "nosniff"
                and health.headers.get("X-Frame-Options") == "DENY"
                and health.headers.get("Referrer-Policy") == "same-origin"
                and "default-src 'self'" in health.headers.get(
                    "Content-Security-Policy", ""
                )
                and page.headers.get("Cache-Control") == "no-store"
            )
            # Unauthenticated probe with TESTING off: a fresh client has no
            # session, so the auto-librarian bypass cannot mask a gated route.
            # Then point DB_PATH at a directory (unopenable) to prove the
            # probe and login fail cleanly instead of redirect-looping.
            app_module.app.config["TESTING"] = False
            try:
                probe = app_module.app.test_client().get("/healthz")
                previous_db = app_module.app.config["DB_PATH"]
                app_module.app.config["DB_PATH"] = temp_dir
                try:
                    broken_probe = app_module.app.test_client().get("/healthz")
                    broken_login = app_module.app.test_client().get("/login")
                finally:
                    app_module.app.config["DB_PATH"] = previous_db
            finally:
                app_module.app.config["TESTING"] = True
            probe_body = probe.get_json() or {}
            broken_body = broken_probe.get_json() or {}
            ok = (
                health.status_code == 200
                and health_body.get("status") == "ok"
                and page.status_code == 200
                and headers_ok
                and probe.status_code == 200
                and probe_body.get("status") == "ok"
                and broken_probe.status_code == 500
                and broken_body.get("status") == "error"
                and broken_login.status_code == 500
            )
            return (
                ok,
                f"/healthz -> {health.status_code} {health_body}, "
                f"/catalog Cache-Control: {page.headers.get('Cache-Control')}, "
                f"unauth /healthz -> {probe.status_code}, "
                f"DB-down /healthz -> {broken_probe.status_code}, "
                f"/login -> {broken_login.status_code}",
            )

        def test_error_page():
            previous = app_module.app.config.get("PROPAGATE_EXCEPTIONS")
            app_module.app.config["PROPAGATE_EXCEPTIONS"] = False
            try:
                response = client.get("/__check_boom")
            finally:
                app_module.app.config["PROPAGATE_EXCEPTIONS"] = previous
            text = response.get_data(as_text=True)
            # Unauthenticated branch: TESTING off + fresh client (no session)
            # must redirect to login instead of rendering the page.
            app_module.app.config["PROPAGATE_EXCEPTIONS"] = False
            app_module.app.config["TESTING"] = False
            try:
                anon = app_module.app.test_client().get("/__check_boom")
            finally:
                app_module.app.config["TESTING"] = True
                app_module.app.config["PROPAGATE_EXCEPTIONS"] = previous
            ok = (
                response.status_code == 500
                and "Something went wrong" in text
                and "RuntimeError" not in text
                and "Traceback" not in text
                and anon.status_code == 302
                and anon.headers.get("Location", "").endswith("/login")
            )
            return (
                ok,
                f"/__check_boom -> {response.status_code}, "
                f"500 page shown, exception details hidden: "
                f"{'RuntimeError' not in text and 'Traceback' not in text}, "
                f"unauthenticated -> {anon.status_code} "
                f"{anon.headers.get('Location', '')}",
            )

        # ------------------------------------------------------------------
        # Demo gating (LIBDESK_DEV=1 only) and first-librarian bootstrap
        # ------------------------------------------------------------------
        _GATE_ENV_KEYS = (
            "LIBDESK_DEV",
            "LIBDESK_BOOTSTRAP_USERNAME",
            "LIBDESK_BOOTSTRAP_PASSWORD",
            "LIBDESK_BOOTSTRAP_DISPLAY_NAME",
        )

        def _save_gate_env():
            return {key: os.environ.get(key) for key in _GATE_ENV_KEYS}

        def _restore_gate_env(saved):
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

        def _fresh_user_rows(filename, env):
            """Ensure support schema on a fresh DB under *env*; return rows.

            *env* values of None remove the variable. Rows are
            (username, role, password_hash, display_name).
            """
            from support import ensure_support_schema

            saved = _save_gate_env()
            try:
                for key, value in env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                conn_fresh = sqlite3.connect(Path(temp_dir) / filename)
                try:
                    ensure_support_schema(conn_fresh)
                    conn_fresh.commit()
                    return conn_fresh.execute(
                        "SELECT username, role, password_hash, display_name "
                        "FROM users ORDER BY id"
                    ).fetchall()
                finally:
                    conn_fresh.close()
            finally:
                _restore_gate_env(saved)

        def test_demo_seeding_gate():
            dev_rows = _fresh_user_rows(
                "gate-dev.db",
                {
                    "LIBDESK_DEV": "1",
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            nondev_rows = _fresh_user_rows(
                "gate-nondeven.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            # Only exactly "1" enables demo mode; other truthy-looking
            # values must not seed demo accounts either.
            also_rows = _fresh_user_rows(
                "gate-notone.db",
                {
                    "LIBDESK_DEV": "true",
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            dev_names = [row[0] for row in dev_rows]
            ok = (
                dev_names == ["librarian", "student"]
                and [row[1] for row in dev_rows] == ["librarian", "student"]
                and nondev_rows == []
                and also_rows == []
            )
            return (
                ok,
                f"LIBDESK_DEV=1 users={dev_names}; non-dev users="
                f"{[row[0] for row in nondev_rows]}; LIBDESK_DEV=true users="
                f"{[row[0] for row in also_rows]}",
            )

        def test_login_demo_box_dev_only():
            # TESTING is forced off so no test bypass can mask the real
            # login page; DEV_MODE alone drives the demo box.
            saved_testing = app_module.app.config.get("TESTING")
            saved_dev = app_module.app.config.get("DEV_MODE")
            app_module.app.config["TESTING"] = False
            try:
                app_module.app.config["DEV_MODE"] = False
                nondev_page = app_module.app.test_client().get("/login")
                nondev_text = nondev_page.get_data(as_text=True)
                app_module.app.config["DEV_MODE"] = True
                dev_page = app_module.app.test_client().get("/login")
                dev_text = dev_page.get_data(as_text=True)
            finally:
                app_module.app.config["TESTING"] = saved_testing
                app_module.app.config["DEV_MODE"] = saved_dev
            ok = (
                nondev_page.status_code == 200
                and "Demo accounts" not in nondev_text
                and "library123" not in nondev_text
                and dev_page.status_code == 200
                and "Demo accounts" in dev_text
                and "library123" in dev_text
            )
            return (
                ok,
                f"non-dev /login -> {nondev_page.status_code}, demo box "
                f"shown={'Demo accounts' in nondev_text}; dev /login -> "
                f"{dev_page.status_code}, demo box shown="
                f"{'Demo accounts' in dev_text}",
            )

        def test_demo_credentials_rejected_nondeven():
            nondb = Path(temp_dir) / "gate-login.db"
            rows = _fresh_user_rows(
                "gate-login.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            saved_env = _save_gate_env()
            saved_config = {
                key: app_module.app.config.get(key)
                for key in ("DB_PATH", "TESTING", "DEV_MODE")
            }
            try:
                os.environ.pop("LIBDESK_DEV", None)
                os.environ.pop("LIBDESK_BOOTSTRAP_PASSWORD", None)
                app_module.app.config.update(
                    DB_PATH=str(nondb), TESTING=False, DEV_MODE=False
                )
                fresh = app_module.app.test_client()
                login_page = fresh.get("/login")
                attempt = fresh.post(
                    "/login",
                    data={
                        "username": "librarian",
                        "password": "library123",
                        "csrf_token": fetch_csrf_token(fresh, "/login"),
                    },
                    follow_redirects=False,
                )
                text = attempt.get_data(as_text=True)
            finally:
                _restore_gate_env(saved_env)
                app_module.app.config.update(saved_config)
            ok = (
                rows == []
                and login_page.status_code == 200
                and "Demo accounts" not in login_page.get_data(as_text=True)
                and attempt.status_code == 200
                and "Invalid username or password." in text
            )
            return (
                ok,
                f"non-dev DB users={[row[0] for row in rows]}; demo login "
                f"attempt -> {attempt.status_code}, rejected="
                f"{'Invalid username or password.' in text}",
            )

        def test_bootstrap_first_admin():
            # Decision 7 case table: zero admins (librarians may exist)
            # plus a usable password creates one admin; every no-op case
            # asserts exact rows/hashes, never a weaker claim.
            absent_rows = _fresh_user_rows(
                "boot-absent.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": None,
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            short_rows = _fresh_user_rows(
                "boot-short.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": "short7!",
                    "LIBDESK_BOOTSTRAP_USERNAME": None,
                },
            )
            created = _fresh_user_rows(
                "boot-created.db",
                {
                    "LIBDESK_DEV": None,
                    "LIBDESK_BOOTSTRAP_PASSWORD": "bootstrap-check-pass-1",
                    "LIBDESK_BOOTSTRAP_USERNAME": "chief",
                    "LIBDESK_BOOTSTRAP_DISPLAY_NAME": "Chief Admin",
                },
            )
            # Admin-exists no-op: rerunning with a DIFFERENT password
            # and username must keep exactly the chief admin row/hash.
            saved = _save_gate_env()
            try:
                os.environ.pop("LIBDESK_DEV", None)
                os.environ["LIBDESK_BOOTSTRAP_PASSWORD"] = (
                    "bootstrap-check-pass-2"
                )
                os.environ["LIBDESK_BOOTSTRAP_USERNAME"] = "other-admin"
                os.environ["LIBDESK_BOOTSTRAP_DISPLAY_NAME"] = "Other Admin"
                conn_boot = sqlite3.connect(Path(temp_dir) / "boot-created.db")
                try:
                    ensure_support_schema(conn_boot)
                    conn_boot.commit()
                    rerun_rows = conn_boot.execute(
                        "SELECT username, role, password_hash, display_name "
                        "FROM users ORDER BY id"
                    ).fetchall()
                finally:
                    conn_boot.close()
            finally:
                _restore_gate_env(saved)

            def _boot_steps(filename, steps):
                """User rows after each env step on one throwaway DB."""
                snapshots = []
                for env in steps:
                    step_saved = _save_gate_env()
                    try:
                        for key, value in env.items():
                            if value is None:
                                os.environ.pop(key, None)
                            else:
                                os.environ[key] = value
                        conn_b = sqlite3.connect(Path(temp_dir) / filename)
                        try:
                            ensure_support_schema(conn_b)
                            conn_b.commit()
                            snapshots.append(
                                conn_b.execute(
                                    "SELECT username, role, password_hash, "
                                    "display_name FROM users ORDER BY id"
                                ).fetchall()
                            )
                        finally:
                            conn_b.close()
                    finally:
                        _restore_gate_env(step_saved)
                return snapshots

            dev_step = {
                "LIBDESK_DEV": "1",
                "LIBDESK_BOOTSTRAP_PASSWORD": None,
                "LIBDESK_BOOTSTRAP_USERNAME": None,
                "LIBDESK_BOOTSTRAP_DISPLAY_NAME": None,
            }
            # Librarians exist, zero admins: valid password creates the
            # admin and leaves the dev rows byte-identical.
            lib_steps = _boot_steps(
                "boot-lib.db",
                [
                    dev_step,
                    {
                        "LIBDESK_DEV": None,
                        "LIBDESK_BOOTSTRAP_PASSWORD": "bootstrap-check-pass-3",
                        "LIBDESK_BOOTSTRAP_USERNAME": "chief",
                        "LIBDESK_BOOTSTRAP_DISPLAY_NAME": "Chief Admin",
                    },
                ],
            )
            # Username collisions (default "librarian", then "student"):
            # nothing created, no existing hash overwritten.
            collide_default = _boot_steps(
                "boot-collide.db",
                [
                    dev_step,
                    {
                        "LIBDESK_DEV": None,
                        "LIBDESK_BOOTSTRAP_PASSWORD": "bootstrap-check-pass-3",
                        "LIBDESK_BOOTSTRAP_USERNAME": None,
                        "LIBDESK_BOOTSTRAP_DISPLAY_NAME": None,
                    },
                ],
            )
            collide_custom = _boot_steps(
                "boot-collide2.db",
                [
                    dev_step,
                    {
                        "LIBDESK_DEV": None,
                        "LIBDESK_BOOTSTRAP_PASSWORD": "bootstrap-check-pass-3",
                        "LIBDESK_BOOTSTRAP_USERNAME": "student",
                        "LIBDESK_BOOTSTRAP_DISPLAY_NAME": "Chief Admin",
                    },
                ],
            )

            created_ok = (
                len(created) == 1
                and created[0][0] == "chief"
                and created[0][1] == "admin"
                and created[0][3] == "Chief Admin"
                and check_password_hash(
                    created[0][2], "bootstrap-check-pass-1"
                )
                and not check_password_hash(
                    created[0][2], "wrong-password-xyz"
                )
            )
            admin_noop_ok = (
                len(rerun_rows) == 1
                and rerun_rows[0][0] == "chief"
                and rerun_rows[0][1] == "admin"
                and rerun_rows[0][2] == created[0][2]
                and not check_password_hash(
                    rerun_rows[0][2], "bootstrap-check-pass-2"
                )
            ) if created and rerun_rows else False
            lib_ok = (
                len(lib_steps) == 2
                and len(lib_steps[0]) == 2
                and lib_steps[1][:2] == lib_steps[0]
                and len(lib_steps[1]) == 3
                and lib_steps[1][2][0] == "chief"
                and lib_steps[1][2][1] == "admin"
                and lib_steps[1][2][3] == "Chief Admin"
                and check_password_hash(
                    lib_steps[1][2][2], "bootstrap-check-pass-3"
                )
            )
            collide_ok = (
                len(collide_default) == 2
                and collide_default[1] == collide_default[0]
                and len(collide_custom) == 2
                and collide_custom[1] == collide_custom[0]
                and not any(
                    row[1] == "admin"
                    for rows in collide_default + collide_custom
                    for row in rows
                )
            )
            ok = (
                absent_rows == []
                and short_rows == []
                and created_ok
                and admin_noop_ok
                and lib_ok
                and collide_ok
            )
            return (
                ok,
                f"absent={[r[0] for r in absent_rows]} short="
                f"{[r[0] for r in short_rows]} created="
                f"{[(r[0], r[1]) for r in created]} admin_noop="
                f"{admin_noop_ok} librarians_exist_admin_created={lib_ok} "
                f"collisions_noop={collide_ok}",
            )

        def test_local_startup_refuses_nondeven_seeding():
            # Throwaway subprocesses: the local entrypoints must refuse
            # loudly in non-dev mode without a bootstrap password. The
            # Vercel entrypoint is the exception: it must import and seed
            # its ephemeral /tmp database (raising at import 500s every
            # route), and the seed must create no user accounts -- demo
            # accounts are dev-only, the bootstrap librarian env-only.
            # LIBDESK_TESTING is deliberately left inherited if present:
            # it is only an import seam after PR #2, never a seeding gate.
            repo = Path(__file__).resolve().parent
            base_env = dict(os.environ)
            for key in _GATE_ENV_KEYS:
                base_env.pop(key, None)

            app_db = Path(temp_dir) / "startup-app.db"
            app_run = subprocess.run(
                [sys.executable, "app.py"],
                cwd=repo,
                env={**base_env, "LIBDESK_DB": str(app_db), "PORT": "5199"},
                capture_output=True, text=True, timeout=30,
            )
            seed_run = subprocess.run(
                [sys.executable, "seed.py"],
                cwd=repo, env=base_env,
                capture_output=True, text=True, timeout=30,
            )
            api_tmp = Path(temp_dir) / "api-tmp"
            api_tmp.mkdir(exist_ok=True)
            api_run = subprocess.run(
                [sys.executable, "-c", "import api.index"],
                cwd=repo,
                env={
                    **base_env,
                    "TMP": str(api_tmp),
                    "TEMP": str(api_tmp),
                    "TMPDIR": str(api_tmp),
                },
                capture_output=True, text=True, timeout=30,
            )

            app_out = app_run.stdout + app_run.stderr
            seed_out = seed_run.stdout + seed_run.stderr
            api_out = api_run.stdout + api_run.stderr
            api_db = api_tmp / "libdesk.db"
            api_users = None
            api_books = None
            if api_db.exists():
                probe = sqlite3.connect(api_db)
                try:
                    api_users = probe.execute(
                        "SELECT COUNT(*) FROM users"
                    ).fetchone()[0]
                    api_books = probe.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0]
                finally:
                    probe.close()
            ok = (
                app_run.returncode != 0
                and "Refusing to start" in app_out
                and not app_db.exists()
                and seed_run.returncode != 0
                and "Refusing to seed" in seed_out
                and api_run.returncode == 0
                and api_users == 0
                and bool(api_books)
            )
            return (
                ok,
                f"app.py rc={app_run.returncode} refused="
                f"{'Refusing to start' in app_out} db_created={app_db.exists()}; "
                f"seed.py rc={seed_run.returncode} refused="
                f"{'Refusing to seed' in seed_out}; api import rc="
                f"{api_run.returncode} users={api_users} books={api_books} "
                f"out={api_out.strip()[-200:] if api_run.returncode else ''}",
            )

        # ------------------------------------------------------------------
        # Login throttling and password policy (PR-6)
        # These records log in for real: TESTING is switched off so they pass
        # both while the TESTING auto-login bypass exists and after it is
        # removed. Every record uses its own attempted username and source
        # IP (TEST-NET-2, RFC 5737) so throttle keys never pollute each other
        # or the shared harness logins. Passwords below are fake fixtures
        # for this throwaway database only.
        # ------------------------------------------------------------------
        def pr6_login(c, username, password, ip):
            # PR-6 seam adopted: a GET first (no throttle stamp) to obtain
            # the session CSRF token, then the real POST with its IP intact.
            token = fetch_csrf_token(c, "/login")
            return c.post(
                "/login",
                data={
                    "username": username,
                    "password": password,
                    "csrf_token": token,
                },
                environ_overrides={"REMOTE_ADDR": ip},
            )

        def pr6_create_user(username, password):
            from werkzeug.security import generate_password_hash

            conn.execute(
                "INSERT INTO users (username, password_hash, role, display_name) "
                "VALUES (?, ?, 'student', ?)",
                (
                    username,
                    generate_password_hash(password, method="pbkdf2:sha256"),
                    username,
                ),
            )
            return conn.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()[0]

        def pr6_password_hash(user_id):
            return conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()[0]

        def pr6_login_and_change(username, current, new, confirm, ip):
            c = app_module.app.test_client()
            pr6_login(c, username, current, ip)
            return c, csrf_post(
                c, "/settings/password",
                {
                    "current_password": current,
                    "new_password": new,
                    "confirm_password": confirm,
                },
            )

        def test_login_throttle_unknown_user():
            app_module.app.config["TESTING"] = False
            try:
                c = app_module.app.test_client()
                failures = [
                    pr6_login(c, "pr6ghostthrottle", "pr6-wrong-fixture",
                              "198.51.100.11")
                    for _ in range(app_module.LOGIN_MAX_FAILURES)
                ]
                throttled = pr6_login(c, "pr6ghostthrottle",
                                      "pr6-wrong-fixture", "198.51.100.11")
                body = throttled.get_data(as_text=True)
                ok = (
                    all(r.status_code == 200 for r in failures)
                    and all(
                        "Invalid username or password." in r.get_data(as_text=True)
                        for r in failures
                    )
                    and throttled.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE in body
                )
                return (
                    ok,
                    f"max={app_module.LOGIN_MAX_FAILURES}; attempt "
                    f"{app_module.LOGIN_MAX_FAILURES + 1} status="
                    f"{throttled.status_code}, throttled message shown",
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_blocks_correct_password():
            app_module.app.config["TESTING"] = False
            try:
                pr6_create_user("pr6knownthrottle", "Pr6KnownFixture!1")
                c = app_module.app.test_client()
                for _ in range(app_module.LOGIN_MAX_FAILURES):
                    pr6_login(c, "pr6knownthrottle", "pr6-wrong-fixture",
                              "198.51.100.22")
                throttled = pr6_login(c, "pr6knownthrottle",
                                      "Pr6KnownFixture!1", "198.51.100.22")
                body = throttled.get_data(as_text=True)
                ok = (
                    throttled.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE in body
                )
                return ok, (
                    f"correct password while throttled: status="
                    f"{throttled.status_code}"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_does_not_enumerate_users():
            app_module.app.config["TESTING"] = False
            try:
                pr6_create_user("pr6enumknown", "Pr6EnumFixture!1")
                c = app_module.app.test_client()
                for _ in range(app_module.LOGIN_MAX_FAILURES):
                    pr6_login(c, "pr6enumghost", "pr6-wrong-fixture",
                              "198.51.100.33")
                    pr6_login(c, "pr6enumknown", "pr6-wrong-fixture",
                              "198.51.100.34")
                unknown = pr6_login(c, "pr6enumghost", "pr6-wrong-fixture",
                                    "198.51.100.33")
                known = pr6_login(c, "pr6enumknown", "pr6-wrong-fixture",
                                  "198.51.100.34")
                unknown_body = unknown.get_data(as_text=True)
                known_body = known.get_data(as_text=True)
                ok = (
                    unknown.status_code == known.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE in unknown_body
                    and app_module.LOGIN_THROTTLED_MESSAGE in known_body
                    and "Invalid username or password." not in unknown_body
                    and "Invalid username or password." not in known_body
                )
                return ok, (
                    "unknown and known both status 429 with the same "
                    "throttle message"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_success_clears_failures():
            app_module.app.config["TESTING"] = False
            try:
                pr6_create_user("pr6clearuser", "Pr6ClearFixture!1")
                ip = "198.51.100.44"
                near_limit = app_module.LOGIN_MAX_FAILURES - 1
                c = app_module.app.test_client()
                for _ in range(near_limit):
                    pr6_login(c, "pr6clearuser", "pr6-wrong-fixture", ip)
                signed_in = pr6_login(c, "pr6clearuser", "Pr6ClearFixture!1", ip)
                fresh = app_module.app.test_client()
                after = [
                    pr6_login(fresh, "pr6clearuser", "pr6-wrong-fixture", ip)
                    for _ in range(near_limit)
                ]
                ok = (
                    signed_in.status_code == 302
                    and all(r.status_code == 200 for r in after)
                    and all(
                        "Invalid username or password." in r.get_data(as_text=True)
                        for r in after
                    )
                )
                return ok, (
                    f"{near_limit} failures, sign-in status="
                    f"{signed_in.status_code}, then {near_limit} more failures "
                    f"without throttling"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_rejects_short():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6shortuser", "Pr6CurrentFixture!1")
                before = pr6_password_hash(user_id)
                _, page = pr6_login_and_change(
                    "pr6shortuser", "Pr6CurrentFixture!1",
                    "Abcdefg1!xy", "Abcdefg1!xy", "198.51.100.55",
                )
                text = page.get_data(as_text=True)
                ok = (
                    f"at least {app_module.MIN_PASSWORD_LENGTH} characters" in text
                    and pr6_password_hash(user_id) == before
                )
                return ok, "11-character new password rejected, hash unchanged"
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_rejects_reuse():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6reuseuser", "Pr6CurrentFixture!2")
                before = pr6_password_hash(user_id)
                _, page = pr6_login_and_change(
                    "pr6reuseuser", "Pr6CurrentFixture!2",
                    "Pr6CurrentFixture!2", "Pr6CurrentFixture!2",
                    "198.51.100.56",
                )
                text = page.get_data(as_text=True)
                ok = (
                    "must differ from your current password" in text
                    and pr6_password_hash(user_id) == before
                )
                return ok, "reused current password rejected, hash unchanged"
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_absent_current_and_mismatch_still_refused():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6guarduser", "Pr6CurrentFixture!3")
                before = pr6_password_hash(user_id)
                c = app_module.app.test_client()
                pr6_login(c, "pr6guarduser", "Pr6CurrentFixture!3",
                          "198.51.100.57")
                wrong_current = csrf_post(
                    c, "/settings/password",
                    {
                        "current_password": "pr6-wrong-fixture",
                        "new_password": "Pr6NewValidFixture!3",
                        "confirm_password": "Pr6NewValidFixture!3",
                    },
                ).get_data(as_text=True)
                mismatch = csrf_post(
                    c, "/settings/password",
                    {
                        "current_password": "Pr6CurrentFixture!3",
                        "new_password": "Pr6NewValidFixture!3",
                        "confirm_password": "Pr6NewValidFixture!4",
                    },
                ).get_data(as_text=True)
                ok = (
                    "current password is incorrect" in wrong_current
                    and "do not match" in mismatch
                    and pr6_password_hash(user_id) == before
                )
                return ok, "wrong current and mismatched confirm still refused"
            finally:
                app_module.app.config["TESTING"] = True

        def test_password_change_valid_rotates_session():
            app_module.app.config["TESTING"] = False
            try:
                user_id = pr6_create_user("pr6rotateuser", "Pr6CurrentFixture!5")
                before = pr6_password_hash(user_id)
                c = app_module.app.test_client()
                pr6_login(c, "pr6rotateuser", "Pr6CurrentFixture!5",
                          "198.51.100.58")
                with c.session_transaction() as sess:
                    sess["pr6_sentinel"] = "planted-before-change"
                page = csrf_post(
                    c, "/settings/password",
                    {
                        "current_password": "Pr6CurrentFixture!5",
                        "new_password": "Pr6RotatedFixture!5",
                        "confirm_password": "Pr6RotatedFixture!5",
                    },
                )
                text = page.get_data(as_text=True)
                with c.session_transaction() as sess:
                    rotated = (
                        "pr6_sentinel" not in sess
                        and sess.get("user_id") == user_id
                    )
                old_login = pr6_login(
                    app_module.app.test_client(), "pr6rotateuser",
                    "Pr6CurrentFixture!5", "198.51.100.59",
                )
                new_login = pr6_login(
                    app_module.app.test_client(), "pr6rotateuser",
                    "Pr6RotatedFixture!5", "198.51.100.60",
                )
                ok = (
                    "Password changed." in text
                    and rotated
                    and pr6_password_hash(user_id) != before
                    and old_login.status_code == 200
                    and "Invalid username or password."
                    in old_login.get_data(as_text=True)
                    and new_login.status_code == 302
                )
                return ok, (
                    "valid >=12 change accepted, sentinel session key gone, "
                    "fresh user_id only, old password refused, new accepted"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_ip_and_username_keys():
            app_module.app.config["TESTING"] = False
            try:
                c = app_module.app.test_client()
                for _ in range(app_module.LOGIN_MAX_FAILURES):
                    pr6_login(c, "pr6keyusera", "pr6-wrong-fixture",
                              "198.51.100.71")
                # A different attempted username from the same IP is
                # throttled by the IP key alone.
                by_ip = pr6_login(c, "pr6keyuserb", "pr6-wrong-fixture",
                                  "198.51.100.71")
                # The first username from a fresh IP is throttled by the
                # username key alone.
                by_user = pr6_login(c, "pr6keyusera", "pr6-wrong-fixture",
                                    "198.51.100.72")
                ok = (
                    by_ip.status_code == 429
                    and by_user.status_code == 429
                    and app_module.LOGIN_THROTTLED_MESSAGE
                    in by_ip.get_data(as_text=True)
                    and app_module.LOGIN_THROTTLED_MESSAGE
                    in by_user.get_data(as_text=True)
                )
                return ok, (
                    "same IP/new username throttled; new IP/same username "
                    "throttled"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_login_throttle_concurrent_burst_capped():
            app_module.app.config["TESTING"] = False
            try:
                from concurrent.futures import ThreadPoolExecutor

                pr6_create_user("pr6burstuser", "Pr6BurstFixture!1")

                def attempt(_n):
                    c = app_module.app.test_client()
                    return pr6_login(
                        c, "pr6burstuser", "pr6-wrong-fixture", "198.51.100.73"
                    ).status_code

                total = 20
                with ThreadPoolExecutor(max_workers=10) as pool:
                    codes = list(pool.map(attempt, range(total)))
                allowed = codes.count(200)
                throttled = codes.count(429)
                ok = (
                    allowed == app_module.LOGIN_MAX_FAILURES
                    and throttled == total - app_module.LOGIN_MAX_FAILURES
                )
                return ok, (
                    f"{total} concurrent wrong attempts: {allowed} verified, "
                    f"{throttled} throttled"
                )
            finally:
                app_module.app.config["TESTING"] = True

        # ------------------------------------------------------------------
        # CSRF: every POST route class rejects tokenless/wrong-token posts
        # with 400 and no state change; valid tokens behave as before.
        # ------------------------------------------------------------------
        def test_csrf_rejected_everywhere():
            cand = conn.execute(
                "SELECT c.id AS copy_id, m.id AS member_id FROM copies c "
                "CROSS JOIN members m WHERE c.status = 'available' AND NOT EXISTS "
                "(SELECT 1 FROM loans l JOIN copies c2 ON c2.id = l.copy_id "
                "WHERE l.member_id = m.id AND l.returned_on IS NULL "
                "AND c2.book_id = c.book_id) ORDER BY c.id, m.id LIMIT 1"
            ).fetchone()
            loan = conn.execute(
                "SELECT id FROM loans WHERE returned_on IS NULL ORDER BY id LIMIT 1"
            ).fetchone()
            book = conn.execute(
                "SELECT id, title, author, isbn, category FROM books ORDER BY id LIMIT 1"
            ).fetchone()
            member = conn.execute(
                "SELECT id, name, course, year_level FROM members ORDER BY id LIMIT 1"
            ).fetchone()

            def snapshot():
                return (
                    conn.execute("SELECT COUNT(*) FROM books").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM members").fetchone()[0],
                    conn.execute("SELECT COUNT(*) FROM copies").fetchone()[0],
                    conn.execute(
                        "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
                    ).fetchone()[0],
                    conn.execute(
                        "SELECT returned_on FROM loans WHERE id = ?", (loan["id"],)
                    ).fetchone()[0],
                    conn.execute(
                        "SELECT title FROM books WHERE id = ?", (book["id"],)
                    ).fetchone()[0],
                    conn.execute(
                        "SELECT name FROM members WHERE id = ?", (member["id"],)
                    ).fetchone()[0],
                    conn.execute(
                        "SELECT value FROM settings WHERE key = 'library_name'"
                    ).fetchone()[0],
                    conn.execute(
                        "SELECT password_hash FROM users WHERE username = 'librarian'"
                    ).fetchone()[0],
                )

            settings_data = {
                "library_name": "Pwned Library", "default_loan_days": "14",
                "fine_per_day": "0.50", "academic_year": "2025-2026",
                "semester": "Second Semester", "announcement": "pwned",
            }
            cases = [
                ("borrow", "/borrow",
                 {"member_id": cand["member_id"], "copy_id": cand["copy_id"], "days": 14}),
                ("return", "/return", {"loan_id": loan["id"]}),
                ("add_book", "/catalog/add",
                 {"title": "CSRF Probe", "author": "Probe", "isbn": "978csrfprobe001",
                  "category": "Probe", "copies": 1}),
                ("edit_book", f"/catalog/{book['id']}/edit",
                 {"title": "Pwned Title", "author": book["author"],
                  "isbn": book["isbn"], "category": book["category"]}),
                ("add_copies", f"/catalog/{book['id']}/copies", {"copies": 1}),
                ("delete_book", f"/catalog/{book['id']}/delete", {}),
                ("add_member", "/members/add",
                 {"name": "CSRF Probe", "course": "BS Computer Science", "year_level": 1}),
                ("edit_member", f"/members/{member['id']}/edit",
                 {"name": "Pwned Name", "course": member["course"],
                  "year_level": member["year_level"]}),
                ("delete_member", f"/members/{member['id']}/delete", {}),
                ("settings", "/settings", settings_data),
                ("password", "/settings/password",
                 {"current_password": "library123", "new_password": "PwnedProbe12345",
                  "confirm_password": "PwnedProbe12345"}),
            ]
            bad = []
            for label, path, data in cases:
                before = snapshot()
                tokenless = client.post(path, data=data)
                wrong = client.post(path, data=dict(data, csrf_token="wrong-token"))
                if (tokenless.status_code, wrong.status_code) != (400, 400) or snapshot() != before:
                    bad.append(
                        f"{label}: tokenless={tokenless.status_code} wrong={wrong.status_code} "
                        f"state_changed={snapshot() != before}"
                    )
            # A non-ASCII wrong token must be a plain 400, not a 500.
            before = snapshot()
            non_ascii = client.post(
                "/borrow",
                data={"member_id": cand["member_id"], "copy_id": cand["copy_id"],
                      "days": 14, "csrf_token": "tökén-✓"},
            )
            if non_ascii.status_code != 400 or snapshot() != before:
                bad.append(f"borrow non-ascii token: status={non_ascii.status_code} "
                           f"state_changed={snapshot() != before}")
            return (not bad), (
                "11 POST routes: tokenless and wrong-token both 400, state unchanged"
                if not bad else "; ".join(bad)
            )

        def test_csrf_valid_flows():
            c, login_resp = logged_client()
            if login_resp.status_code not in (301, 302):
                return False, f"valid login failed: {login_resp.status_code}"
            steps = []

            # Catalog: add -> edit -> add copies -> delete (throwaway book).
            csrf_post(c, "/catalog/add",
                      {"title": "CSRF Probe Book", "author": "Probe",
                       "isbn": "9789999999999", "category": "Probe", "copies": 1},
                      token_page="/catalog")
            row = conn.execute(
                "SELECT id FROM books WHERE isbn = '9789999999999'"
            ).fetchone()
            book_id = row["id"] if row else None
            steps.append(("add_book", book_id is not None))
            if book_id:
                csrf_post(c, f"/catalog/{book_id}/edit",
                          {"title": "CSRF Probe Edited", "author": "Probe",
                           "isbn": "9789999999999", "category": "Probe"},
                          token_page="/catalog")
                steps.append(("edit_book", conn.execute(
                    "SELECT title FROM books WHERE id = ?", (book_id,)).fetchone()[0]
                    == "CSRF Probe Edited"))
                csrf_post(c, f"/catalog/{book_id}/copies", {"copies": 1},
                          token_page=f"/catalog/{book_id}")
                steps.append(("add_copies", conn.execute(
                    "SELECT COUNT(*) FROM copies WHERE book_id = ?", (book_id,)
                ).fetchone()[0] == 2))
                csrf_post(c, f"/catalog/{book_id}/delete", {}, token_page="/catalog")
                steps.append(("delete_book", conn.execute(
                    "SELECT COUNT(*) FROM books WHERE id = ?", (book_id,)
                ).fetchone()[0] == 0))

            # Members: add -> edit -> delete (throwaway member).
            csrf_post(c, "/members/add",
                      {"name": "CSRF Probe Member", "course": "BS Computer Science",
                       "year_level": 2}, token_page="/members")
            row = conn.execute(
                "SELECT id FROM members WHERE name = 'CSRF Probe Member'"
            ).fetchone()
            member_id = row["id"] if row else None
            steps.append(("add_member", member_id is not None))
            if member_id:
                csrf_post(c, f"/members/{member_id}/edit",
                          {"name": "CSRF Probe Member Edited",
                           "course": "BS Computer Science", "year_level": 3},
                          token_page="/members")
                steps.append(("edit_member", conn.execute(
                    "SELECT name FROM members WHERE id = ?", (member_id,)
                ).fetchone()[0] == "CSRF Probe Member Edited"))
                csrf_post(c, f"/members/{member_id}/delete", {}, token_page="/members")
                steps.append(("delete_member", conn.execute(
                    "SELECT COUNT(*) FROM members WHERE id = ?", (member_id,)
                ).fetchone()[0] == 0))

            # Settings: change then restore the original values.
            saved = dict(conn.execute("SELECT key, value FROM settings"))
            changed = dict(saved, library_name="CSRF Probe Library")
            csrf_post(c, "/settings", changed, token_page="/settings")
            steps.append(("settings_save", conn.execute(
                "SELECT value FROM settings WHERE key = 'library_name'"
            ).fetchone()[0] == "CSRF Probe Library"))
            csrf_post(c, "/settings", saved, token_page="/settings")
            steps.append(("settings_restore", conn.execute(
                "SELECT value FROM settings WHERE key = 'library_name'"
            ).fetchone()[0] == saved["library_name"]))

            failed = [name for name, ok in steps if not ok]
            return (not failed), (
                ", ".join(name for name, _ok in steps) + " all worked with valid tokens"
                if not failed else f"failed steps: {failed}"
            )

        def test_csrf_login_and_logout():
            c = app_module.app.test_client()
            was_testing = app_module.app.config.get("TESTING")
            app_module.app.config["TESTING"] = False

            def session_user():
                with c.session_transaction() as sess:
                    return sess.get("user_id")

            try:
                tokenless = c.post(
                    "/login",
                    data={"username": "librarian", "password": "library123"},
                )
                pre_login_token = fetch_csrf_token(c, "/login")
                wrong = c.post(
                    "/login",
                    data={"username": "librarian", "password": "library123",
                          "csrf_token": "wrong-token"},
                )
                # One valid-token failed login (unique username): reaches
                # the handler, shows the generic message, and the success
                # below clears any PR-6 throttle counters.
                failed_login = c.post(
                    "/login",
                    data={"username": "csrf-no-such-user", "password": "whatever123",
                          "csrf_token": pre_login_token},
                )
                failed_text = failed_login.get_data(as_text=True)
                ok_login = login_with_csrf(c)
                # The pre-login token must be dead after rotation.
                name_before = conn.execute(
                    "SELECT value FROM settings WHERE key = 'library_name'"
                ).fetchone()[0]
                replay = c.post(
                    "/settings",
                    data={"library_name": "Pwned Library", "default_loan_days": "14",
                          "fine_per_day": "0.50", "academic_year": "2025-2026",
                          "semester": "Second", "announcement": "x",
                          "csrf_token": pre_login_token},
                )
                get_logout = c.get("/logout")
                tokenless_logout = c.post("/logout", data={})
                still_in = session_user() is not None
                fresh = fetch_csrf_token(c, "/settings")
                post_logout = c.post("/logout", data={"csrf_token": fresh})
                logged_out = session_user() is None
                name_unchanged = conn.execute(
                    "SELECT value FROM settings WHERE key = 'library_name'"
                ).fetchone()[0] == name_before
            finally:
                app_module.app.config["TESTING"] = was_testing
            ok = (
                tokenless.status_code == 400
                and wrong.status_code == 400
                and failed_login.status_code == 200
                and "Invalid username or password." in failed_text
                and ok_login.status_code in (301, 302)
                and replay.status_code == 400
                and name_unchanged
                and get_logout.status_code == 405
                and tokenless_logout.status_code == 400
                and still_in
                and post_logout.status_code in (301, 302)
                and logged_out
            )
            return ok, (
                f"login tokenless={tokenless.status_code} wrong={wrong.status_code} "
                f"valid-wrong-pw={failed_login.status_code} valid={ok_login.status_code} "
                f"pre-login-token-replay={replay.status_code} GET/logout={get_logout.status_code} "
                f"tokenless-logout={tokenless_logout.status_code} POST/logout={post_logout.status_code}"
            )

        def test_csrf_password_change_valid():
            c, login_resp = logged_client()
            if login_resp.status_code not in (301, 302):
                return False, f"valid login failed: {login_resp.status_code}"
            probe_pw = "CsrfProbePw12345"
            old_token = fetch_csrf_token(c, "/settings")
            csrf_post(c, "/settings/password",
                      {"current_password": "library123", "new_password": probe_pw,
                       "confirm_password": probe_pw}, token_page="/settings")
            stored = conn.execute(
                "SELECT password_hash FROM users WHERE username = 'librarian'"
            ).fetchone()[0]
            changed_ok = app_module.check_password_hash(stored, probe_pw)
            replay = c.post(
                "/settings/password",
                data={"current_password": probe_pw, "new_password": "ReplayPw123456",
                      "confirm_password": "ReplayPw123456", "csrf_token": old_token},
            )
            rejected_ok = replay.status_code == 400 and app_module.check_password_hash(stored, probe_pw)
            # Always restore the demo password before reporting. The HTTP
            # restore cannot be used once PR-5's 12-char policy is merged:
            # the 10-char demo password is (correctly) refused by the form,
            # so reset the hash directly on this throwaway check DB.
            from werkzeug.security import generate_password_hash as _gen_pw
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE username = 'librarian'",
                (_gen_pw("library123", method="pbkdf2:sha256"),),
            )
            restored = app_module.check_password_hash(
                conn.execute(
                    "SELECT password_hash FROM users WHERE username = 'librarian'"
                ).fetchone()[0],
                "library123",
            )
            return (changed_ok and rejected_ok and restored), (
                f"valid change took effect={changed_ok}, old-token replay={replay.status_code} "
                f"rejected={rejected_ok}, demo password restored={restored}"
            )

        # ------------------------------------------------------------------
        # PR-8: desk-only returns and student-facing exposure limits.
        # Real logins through /login with TESTING switched off for the login
        # request (seeded demo accounts, successful logins only), so these
        # records keep passing once the TESTING bypass and ungated demo
        # seeding are gone. Merge seam: after the CSRF PR merges, replace
        # _csrf_token_if_present/real_post with its csrf_post helper.
        # ------------------------------------------------------------------
        # Merge seam applied: the CSRF PR's csrf_post replaces the local
        # _csrf_token_if_present/real_post shape, and the single shared
        # real_login (defined above) replaces this PR's duplicate helper.
        def real_post(c, path, data, token_page="/settings"):
            return csrf_post(c, path, data, token_page=token_page)

        def test_student_book_detail():
            from datetime import date as _date

            student_member = 1  # the seeded "student" account links to M01
            others = conn.execute(
                """
                SELECT DISTINCT m.name, l.due_on
                FROM loans l
                JOIN copies c ON c.id = l.copy_id
                JOIN members m ON m.id = l.member_id
                WHERE c.book_id = 1 AND l.member_id != ?
                """,
                (student_member,),
            ).fetchall()
            other_names = sorted({row["name"] for row in others})
            # Only active-loan due dates are shown anywhere (copies table);
            # history rows show borrowed/returned dates, even to librarians.
            active_dues = conn.execute(
                """
                SELECT l.due_on, m.name FROM loans l
                JOIN copies c ON c.id = l.copy_id
                JOIN members m ON m.id = l.member_id
                WHERE c.book_id = 1 AND l.member_id != ? AND l.returned_on IS NULL
                """,
                (student_member,),
            ).fetchall()
            other_due_dates = sorted(
                {
                    _date.fromisoformat(row["due_on"]).strftime("%b %d, %Y")
                    for row in active_dues
                    if row["due_on"]
                }
            )
            # The librarian copies table shows active borrowers; history is
            # capped at the latest 10 rows, so only active borrowers are
            # asserted on the librarian side (student leak check above still
            # covers every other borrower name, history included).
            active_names = sorted({row["name"] for row in active_dues})
            c, login_resp = real_login("student", "student123")
            if login_resp.status_code not in (301, 302):
                return False, f"student login failed: {login_resp.status_code}"
            page = c.get("/catalog/1")
            html = page.get_data(as_text=True)
            leaked_names = [name for name in other_names if name in html]
            leaked_dues = [due for due in other_due_dates if due in html]
            shelf_ok = "A0001" in html and "On loan" in html
            lib_client, lib_login = real_login("librarian", "library123")
            lib_html = (
                lib_client.get("/catalog/1").get_data(as_text=True)
                if lib_login.status_code in (301, 302)
                else ""
            )
            librarian_ok = all(name in lib_html for name in active_names) and all(
                due in lib_html for due in other_due_dates
            )
            ok = (
                page.status_code == 200
                and not leaked_names
                and not leaked_dues
                and shelf_ok
                and librarian_ok
            )
            return (
                ok,
                f"student: leaked names={leaked_names}, leaked dues={leaked_dues}, "
                f"shelf info kept={shelf_ok}; librarian still sees borrowers={librarian_ok}",
            )

        def test_student_return_refused():
            loan = conn.execute(
                """
                SELECT l.id, l.copy_id FROM loans l
                WHERE l.member_id = 1 AND l.returned_on IS NULL ORDER BY l.id LIMIT 1
                """
            ).fetchone()
            if loan is None:
                return False, "student member has no active loan to probe"
            c, login_resp = real_login("student", "student123")
            if login_resp.status_code not in (301, 302):
                return False, f"student login failed: {login_resp.status_code}"
            resp = real_post(c, "/return", {"loan_id": loan["id"]})
            text = resp.get_data(as_text=True)
            after = conn.execute(
                "SELECT returned_on FROM loans WHERE id = ?", (loan["id"],)
            ).fetchone()
            copy_status = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (loan["copy_id"],)
            ).fetchone()[0]
            unchanged = after["returned_on"] is None and copy_status == "on_loan"
            refused = "library staff" in text and "Returned '" not in text
            # The desk flow itself must still work for a librarian.
            lib_client, lib_login = real_login("librarian", "library123")
            lib_ok = False
            if lib_login.status_code in (301, 302):
                real_post(
                    lib_client, "/return", {"loan_id": loan["id"]},
                    token_page="/circulation",
                )
                lib_row = conn.execute(
                    "SELECT returned_on FROM loans WHERE id = ?", (loan["id"],)
                ).fetchone()
                lib_ok = lib_row["returned_on"] is not None
            ok = refused and unchanged and lib_ok
            return (
                ok,
                f"student POST /return refused={refused}, loan unchanged={unchanged} "
                f"(copy={copy_status}); librarian desk return works={lib_ok}",
            )

        def test_student_settings():
            db_name = Path(db_path).name
            c, login_resp = real_login("student", "student123")
            if login_resp.status_code not in (301, 302):
                return False, f"student login failed: {login_resp.status_code}"
            html = c.get("/settings").get_data(as_text=True)
            student_ok = (
                db_name not in html
                and "Library status" not in html
                and "Physical copies" not in html
            )
            lib_client, lib_login = real_login("librarian", "library123")
            lib_html = (
                lib_client.get("/settings").get_data(as_text=True)
                if lib_login.status_code in (301, 302)
                else ""
            )
            librarian_ok = (
                db_name in lib_html
                and "Library status" in lib_html
                and "Physical copies" in lib_html
            )
            ok = student_ok and librarian_ok
            return (
                ok,
                f"student settings hide counts/db={student_ok}; "
                f"librarian settings show them={librarian_ok} (db={db_name})",
            )

        # ------------------------------------------------------------------
        # PR-9 validation caps: oversized/malformed input is refused with
        # no DB state change; valid boundary input is accepted.
        # MERGE NOTE (campaign order #1..#6 -> #8 -> PR-9): repoint
        # pr9_post at csrf_post(client, ...) on a real_login(...) librarian
        # client once PR #3 (real_login), PR #4 (dev seeding), PR #5
        # (throttle-safe pr6_login) and PR #6 (csrf_post) have merged.
        # Keep both this block and theirs.
        # ------------------------------------------------------------------
        pr9_ids = {}

        def pr9_post(path, data):
            # Merge note applied: token-carrying post on the logged-in
            # harness client (CSRF guard from PR-6).
            return csrf_post(client, path, data)

        def pr9_count(table):
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

        def pr9_setting(key):
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row else None

        def test_oversized_book_add_refused():
            before_books, before_copies = pr9_count("books"), pr9_count("copies")
            base = {"author": "A U Thor", "isbn": "9780306406157",
                    "category": "Fiction", "copies": 1}
            cases = [
                {**base, "title": "T" * 201},
                {**base, "title": "Ok", "author": "A" * 121},
                {**base, "title": "Ok", "category": "C" * 81},
                # 33 raw chars but shape-valid once hyphens are ignored:
                # rejected by the raw ISBN length cap alone.
                {**base, "title": "Ok", "isbn": "9780306406157" + "-" * 20},
            ]
            for data in cases:
                page = pr9_post("/catalog/add", data)
                text = page.get_data(as_text=True)
                if page.status_code != 200 or "refused" not in text:
                    return False, f"oversized add not refused for {sorted(data)}"
            unchanged = (
                pr9_count("books") == before_books
                and pr9_count("copies") == before_copies
            )
            return unchanged, (
                f"4 oversized adds refused; books={pr9_count('books')}, "
                f"copies={pr9_count('copies')} (unchanged={unchanged})"
            )

        def test_malformed_isbn_refused_and_seeded_isbn_edit_ok():
            before = pr9_count("books")
            for bad_isbn in ("12345", "97803064061AB", "030640615Y"):
                page = pr9_post("/catalog/add", {
                    "title": "Bad ISBN", "author": "A U Thor",
                    "isbn": bad_isbn, "category": "Fiction", "copies": 1,
                })
                if "ISBN must be a valid" not in page.get_data(as_text=True):
                    return False, f"malformed ISBN {bad_isbn!r} not refused"
            if pr9_count("books") != before:
                return False, "malformed ISBN add changed the book count"
            # Seeded ISBNs are shape-valid but mostly checksum-invalid;
            # re-submitting book 1 unchanged must still be accepted.
            book1 = conn.execute(
                "SELECT title, author, isbn, category FROM books WHERE id = 1"
            ).fetchone()
            page = pr9_post("/catalog/1/edit", dict(book1))
            ok = "Updated" in page.get_data(as_text=True)
            return ok, (
                "malformed ISBNs refused; seeded book 1 (shape-only ISBN "
                "9780000000001) edit accepted" if ok else "seeded edit refused"
            )

        def test_boundary_book_adds_accepted():
            cases = [
                ("boundary_a", {"title": "T" * 200, "author": "A" * 120,
                                "isbn": "978-0-306-40615-7",
                                "category": "C" * 80, "copies": 1}),
                ("boundary_b", {"title": "Boundary Ten X", "author": "A U Thor",
                                "isbn": "080442957X", "category": "Fiction",
                                "copies": 1}),
                ("boundary_c", {"title": "Boundary Ten", "author": "A U Thor",
                                "isbn": "0-306-40615-2", "category": "Fiction",
                                "copies": 1}),
            ]
            for key, data in cases:
                page = pr9_post("/catalog/add", data)
                if "Added" not in page.get_data(as_text=True):
                    return False, f"boundary add {key} not accepted"
                row = conn.execute(
                    "SELECT id, isbn FROM books WHERE title = ?", (data["title"],)
                ).fetchone()
                if row is None or row["isbn"] != data["isbn"]:
                    return False, f"boundary add {key} stored wrong ISBN"
                pr9_ids[key] = row["id"]
            return True, "at-cap fields, hyphenated ISBN-13, ISBN-10 X and hyphenated ISBN-10 stored as entered"

        def test_book_edit_refusal_then_valid_edit():
            book_id = pr9_ids.get("boundary_a")
            if book_id is None:
                return False, "boundary book missing (earlier record failed)"
            before = dict(conn.execute(
                "SELECT title, author, isbn, category FROM books WHERE id = ?",
                (book_id,),
            ).fetchone())
            page = pr9_post(f"/catalog/{book_id}/edit",
                            {**before, "title": "T" * 201})
            refused = "refused" in page.get_data(as_text=True)
            after = dict(conn.execute(
                "SELECT title, author, isbn, category FROM books WHERE id = ?",
                (book_id,),
            ).fetchone())
            page = pr9_post(f"/catalog/{book_id}/edit",
                            {**before, "title": "Boundary Edited"})
            accepted = "Updated" in page.get_data(as_text=True)
            title_now = conn.execute(
                "SELECT title FROM books WHERE id = ?", (book_id,)
            ).fetchone()[0]
            ok = refused and after == before and accepted and title_now == "Boundary Edited"
            return ok, f"oversized edit refused unchanged={after == before}; valid edit accepted={accepted}"

        def test_member_validation():
            before = pr9_count("members")
            for data in (
                {"name": "N" * 121, "course": "BS Computer Science", "year_level": 2},
                {"name": "Ok Name", "course": "C" * 81, "year_level": 2},
            ):
                page = pr9_post("/members/add", data)
                if "refused" not in page.get_data(as_text=True):
                    return False, "oversized member add not refused"
            if pr9_count("members") != before:
                return False, "oversized member add changed the member count"
            page = pr9_post("/members/add", {
                "name": "N" * 120, "course": "C" * 80, "year_level": 2})
            if "Added member" not in page.get_data(as_text=True):
                return False, "boundary member add not accepted"
            member_id = conn.execute(
                "SELECT id FROM members WHERE name = ?", ("N" * 120,)
            ).fetchone()[0]
            page = pr9_post(f"/members/{member_id}/edit", {
                "name": "N" * 121, "course": "BS Computer Science", "year_level": 2})
            refused = "refused" in page.get_data(as_text=True)
            name_now = conn.execute(
                "SELECT name FROM members WHERE id = ?", (member_id,)
            ).fetchone()[0]
            page = pr9_post(f"/members/{member_id}/edit", {
                "name": "Boundary Member", "course": "BS Computer Science",
                "year_level": 3})
            accepted = "Updated member" in page.get_data(as_text=True)
            ok = refused and name_now == "N" * 120 and accepted
            return ok, f"oversized add/edit refused; boundary add + valid edit accepted={accepted}"

        def test_settings_fine_validation():
            original = {row["key"]: row["value"] for row in conn.execute(
                "SELECT key, value FROM settings")}
            base_form = {
                "library_name": original.get("library_name", "LibDesk Library"),
                "default_loan_days": "14", "fine_per_day": "5.00",
                "academic_year": original.get("academic_year", "2025-2026"),
                "semester": original.get("semester", "Second Semester"),
                "announcement": original.get("announcement", ""),
            }

            def post_settings(**overrides):
                return pr9_post("/settings", {**base_form, **overrides})

            for bad in ("nan", "inf", "-inf", "-5", "1000.01", "1e999"):
                page = post_settings(fine_per_day=bad)
                if "Settings not saved" not in page.get_data(as_text=True):
                    return False, f"fine {bad!r} not refused"
                if pr9_setting("fine_per_day") != original["fine_per_day"]:
                    return False, f"fine {bad!r} changed the stored setting"
            page = post_settings(announcement="x" * 501)
            if "Settings not saved" not in page.get_data(as_text=True):
                return False, "oversized announcement not refused"
            if pr9_setting("announcement") != original["announcement"]:
                return False, "oversized announcement changed the stored setting"
            for field, oversized, at_cap in (
                ("library_name", "L" * 121, "L" * 120),
                ("academic_year", "Y" * 33, "Y" * 32),
                ("semester", "S" * 81, "S" * 80),
            ):
                page = post_settings(**{field: oversized})
                if "Settings not saved" not in page.get_data(as_text=True):
                    return False, f"oversized {field} not refused"
                if pr9_setting(field) != original[field]:
                    return False, f"oversized {field} changed the stored setting"
                page = post_settings(**{field: at_cap})
                if pr9_setting(field) != at_cap:
                    return False, f"at-cap {field} not accepted"
                post_settings(**{field: original[field]})
            for good, stored in (("0", "0.00"), ("1000", "1000.00"), ("7.5", "7.50")):
                page = post_settings(fine_per_day=good)
                if "saved" not in page.get_data(as_text=True).lower():
                    return False, f"valid fine {good!r} not saved"
                if pr9_setting("fine_per_day") != stored:
                    return False, f"valid fine {good!r} stored as {pr9_setting('fine_per_day')!r}"
            post_settings(fine_per_day=original["fine_per_day"])
            return True, "nan/inf/-inf/negative/over-cap refused unchanged; 0, cap 1000 and 7.5 saved"

        # ------------------------------------------------------------------
        # PR-10 hardening: LIKE wildcards in search terms are literal,
        # CSV formula-leading text cells are quoted, and safe_next
        # rejects backslashes. PR-10 fixtures are inserted only by the
        # PR-10 records below (which run last), so the seed-count and
        # report records above still see the untouched deterministic seed.
        # MERGE NOTE (campaign order #1..#6 -> #8 -> #9 -> PR-10): keep
        # both this block and the predecessors'. The safe_next record
        # calls the helper directly because on this base the TESTING
        # auto-librarian short-circuits POST /login; once PR #3
        # (real_login), PR #4 (dev seeding), PR #5 (throttle-safe
        # pr6_login) and PR #6 (csrf_post) have merged, repoint the
        # login probe at a real_login(...) client posting to
        # /login?next=... as well. The CSV export record already goes
        # through HTTP and needs a librarian session (csrf_post) after
        # PR #6 merges.
        # ------------------------------------------------------------------
        pr10_state: dict = {}

        def pr10_seed() -> None:
            if pr10_state:
                return
            books = [
                ("percent", "PR10 100% Certain", "9780000000101", "on_loan"),
                ("under", "PR10 Under_score Title", "9780000000102", "available"),
                ("underx", "PR10 UnderXscore Title", "9780000000103", "available"),
                ("backslash", "PR10 Back\\Slash Title", "9780000000104", "available"),
                ("formula", "=PR10 Formula Title", "9780000000105", "on_loan"),
                ("space_formula", "  +PR10 Space Formula", "9780000000106", "on_loan"),
                ("dash", "-PR10 Dash Title", "9780000000107", "on_loan"),
                ("at", "@PR10 At Title", "9780000000108", "on_loan"),
            ]
            book_ids_by_key = {}
            for index, (key, title, isbn, copy_status) in enumerate(books, start=1):
                cursor = conn.execute(
                    "INSERT INTO books (title, author, isbn, category)"
                    " VALUES (?, 'Pr10 Author', ?, 'Fiction')",
                    (title, isbn),
                )
                book_ids_by_key[key] = cursor.lastrowid
                conn.execute(
                    "INSERT INTO copies (book_id, accession_no, status)"
                    " VALUES (?, ?, ?)",
                    (cursor.lastrowid, f"PR10ACC{index:02d}", copy_status),
                )
            member_cursor = conn.execute(
                "INSERT INTO members (name, course, year_level)"
                " VALUES ('PR10 %_ Member', 'BS Computer Science', 2)"
            )
            pr10_member_id = member_cursor.lastrowid
            conn.execute(
                "INSERT INTO members (name, course, year_level)"
                " VALUES ('PR10 Ordinary Member', 'BS Computer Science', 3)"
            )
            percent_copy = conn.execute(
                "SELECT id FROM copies WHERE book_id = ?", (book_ids_by_key["percent"],)
            ).fetchone()[0]
            loan_cursor = conn.execute(
                "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on)"
                " VALUES (?, ?, '2026-01-01', '2026-01-15', NULL)",
                (percent_copy, pr10_member_id),
            )
            pr10_state["books"] = {key: title for key, title, _isbn, _s in books}
            pr10_state["loan_id"] = loan_cursor.lastrowid

        def test_pr10_like_wildcards_are_literal():
            pr10_seed()
            books = pr10_state["books"]

            def titles(query):
                return sorted(
                    row["title"] for row in app_module.catalog_rows(conn, query=query)
                )

            def member_names(query):
                return sorted(
                    row["name"] for row in app_module.member_rows(conn, query=query)
                )

            def loan_ids(query):
                return sorted(
                    row["id"] for row in app_module.loan_rows(conn, query=query)
                )

            checks = [
                titles("%") == [books["percent"]],
                titles("_") == [books["under"]],
                titles("Under_score") == [books["under"]],
                titles("100%") == [books["percent"]],
                titles("Back\\Slash") == [books["backslash"]],
                # Ordinary terms without wildcards behave exactly as before.
                titles("PR10") == sorted(books.values()),
                member_names("%") == ["PR10 %_ Member"],
                member_names("_") == ["PR10 %_ Member"],
                member_names("PR10 Ordinary") == ["PR10 Ordinary Member"],
                loan_ids("%") == [pr10_state["loan_id"]],
                loan_ids("_") == [pr10_state["loan_id"]],
                loan_ids("PR10") == [pr10_state["loan_id"]],
            ]
            return all(checks), (
                "catalog/members/circulation: '%' and '_' match only literal"
                " records, 'Under_score' excludes 'UnderXscore', ordinary"
                " 'PR10' searches unchanged; checks="
                f"{sum(checks)}/{len(checks)}"
            )

        def test_pr10_csv_formula_cells_prefixed():
            pr10_seed()
            response = client.get("/reports/01/export")
            rows = list(
                csv.reader(io.StringIO(response.get_data(as_text=True).lstrip("\ufeff")))
            )
            by_title = {row[1]: row for row in rows[1:]}
            books = pr10_state["books"]
            ok = (
                response.status_code == 200
                # Formula-leading text cells (incl. after leading spaces)
                # are single-quote prefixed.
                and by_title.get("'=PR10 Formula Title") is not None
                # The exported title cell for the space-prefixed record:
                # _csv_safe_cell prefixes the original text, spaces kept.
                and any(
                    row[1] == "'  +PR10 Space Formula" for row in rows[1:]
                )
                and by_title.get("'-PR10 Dash Title") is not None
                and by_title.get("'@PR10 At Title") is not None
                # Ordinary text cell unchanged byte-for-byte.
                and by_title.get(books["percent"]) is not None
            )
            if ok:
                # Numeric report cells arrive as int and stay numeric
                # text: the percent book has owned=1, available=0.
                percent_row = by_title[books["percent"]]
                ok = percent_row[2] == "1" and percent_row[3] == "0"
            # Cell-typing seam directly: a genuine negative int stays
            # numeric, while the text '-5' is prefixed per the literal
            # leading-character rule.
            ok = ok and (
                app_module._csv_safe_cell(-5) == -5
                and app_module._csv_safe_cell("-5") == "'-5"
            )
            return ok, (
                "report 01 export: '=PR10', '  +PR10', '-PR10', '@PR10' titles"
                " prefixed with \"'\", ordinary 'PR10 100% Certain' unchanged,"
                " owned/available numeric cells '1'/'0' untouched"
            )

        def test_pr10_safe_next_rejects_backslash():
            cases = [
                ("/catalog", "/catalog"),
                ("/catalog?q=PR10", "/catalog?q=PR10"),
                ("/\\evil.example", "/"),
                ("/\\/evil.example", "/"),
                ("/catalog\\evil", "/"),
                ("//evil.example", "/"),
                ("https://evil.example", "/"),
                ("catalog", "/"),
                ("", "/"),
                (None, "/"),
            ]
            ok = all(app_module.safe_next(target, "/") == expected
                     for target, expected in cases)
            return ok, (
                "safe_next: '/catalog' kept; '/\\evil', '/\\/evil',"
                " '/catalog\\evil', '//evil', absolute and relative URLs"
                " fall back to '/'"
            )

        # ------------------------------------------------------------------
        # SQLite hardening: pragmas, settings transactions, locked writes
        # ------------------------------------------------------------------
        def pr11_setting(key):
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return row[0] if row is not None else None

        def test_pragmas_file_db():
            with app_module.app.app_context():
                db = app_module.get_db()
                journal = db.execute("PRAGMA journal_mode").fetchone()[0]
                busy = db.execute("PRAGMA busy_timeout").fetchone()[0]
                fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
            ok = str(journal).lower() == "wal" and busy == 5000 and fk == 1
            return ok, f"journal_mode={journal}, busy_timeout={busy}, foreign_keys={fk}"

        def test_pragmas_memory_db():
            # Pre-mark the support schema ready for this throwaway probe:
            # an empty in-memory database has no seeded ``members`` table
            # for ensure_support_schema's users FK to reference (true on
            # origin/main too), so bootstrapping it here would fail for
            # reasons unrelated to pragmas. This isolates get_db()'s
            # pragma choices: busy_timeout set, WAL skipped for :memory:.
            original = app_module.app.config["DB_PATH"]
            try:
                app_module.app.config["DB_PATH"] = ":memory:"
                app_module._support_ready.add(":memory:")
                with app_module.app.app_context():
                    db = app_module.get_db()
                    journal = db.execute("PRAGMA journal_mode").fetchone()[0]
                    busy = db.execute("PRAGMA busy_timeout").fetchone()[0]
                    fk = db.execute("PRAGMA foreign_keys").fetchone()[0]
            finally:
                app_module.app.config["DB_PATH"] = original
                app_module._support_ready.discard(":memory:")
            ok = str(journal).lower() == "memory" and busy == 5000 and fk == 1
            return ok, (
                f"journal_mode={journal} (no WAL for :memory:), "
                f"busy_timeout={busy}, foreign_keys={fk}"
            )

        def test_settings_transaction():
            # Caller-owned transaction: set_settings must nest (SAVEPOINT),
            # neither committing early nor surviving the caller's rollback.
            with app_module.app.app_context():
                db = app_module.get_db()
                db.execute("BEGIN IMMEDIATE")
                app_module.set_settings(db, {"pr11_caller_key": "committed-value"})
                inside = pr11_setting("pr11_caller_key")
                db.execute("COMMIT")
            committed = pr11_setting("pr11_caller_key")
            caller_commit_ok = inside is None and committed == "committed-value"

            with app_module.app.app_context():
                db = app_module.get_db()
                db.execute("BEGIN IMMEDIATE")
                app_module.set_settings(db, {"pr11_rollback_key": "never-sticks"})
                db.execute("ROLLBACK")
            caller_rollback_ok = pr11_setting("pr11_rollback_key") is None

            # Own transaction: a failing multi-key write rolls back whole.
            original_name = pr11_setting("library_name")
            raised = False
            still_in_txn = None
            with app_module.app.app_context():
                db = app_module.get_db()
                try:
                    app_module.set_settings(
                        db,
                        {"library_name": "SHOULD NOT STICK", "pr11_bad": object()},
                    )
                except sqlite3.Error:
                    raised = True
                    still_in_txn = db.in_transaction
            atomic_ok = (
                raised
                and still_in_txn is False
                and pr11_setting("library_name") == original_name
                and pr11_setting("pr11_bad") is None
            )
            ok = caller_commit_ok and caller_rollback_ok and atomic_ok
            return ok, (
                f"caller txn: invisible before commit={inside is None}, "
                f"visible after={committed!r}, gone after caller rollback="
                f"{caller_rollback_ok}; own txn error rolled back atomically="
                f"{atomic_ok} (raised={raised}, in_transaction={still_in_txn})"
            )

        def test_settings_concurrent():
            started = threading.Event()
            errors = []

            def writer():
                try:
                    with app_module.app.app_context():
                        db = app_module.get_db()
                        # Signal immediately before the contended write so
                        # is_alive() below evidences blocking on it, not
                        # merely a late-scheduled thread.
                        started.set()
                        app_module.set_settings(
                            db, {"pr11_thread_key": "thread-value"}
                        )
                except Exception as exc:  # surfaced via the record detail
                    errors.append(f"{type(exc).__name__}: {exc}")

            holder = sqlite3.connect(db_path, isolation_level=None)
            holder.execute("PRAGMA busy_timeout = 5000")
            holder.execute("BEGIN IMMEDIATE")
            holder.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                ("pr11_holder_key", "holder-value"),
            )
            thread = threading.Thread(target=writer, daemon=True)
            thread.start()
            started.wait(timeout=10)
            thread.join(timeout=0.5)
            blocked_while_locked = thread.is_alive()
            holder.execute("COMMIT")
            holder.close()
            thread.join(timeout=10)
            ok = (
                blocked_while_locked
                and not thread.is_alive()
                and not errors
                and pr11_setting("pr11_holder_key") == "holder-value"
                and pr11_setting("pr11_thread_key") == "thread-value"
            )
            return ok, (
                f"writer blocked while holder held BEGIN IMMEDIATE="
                f"{blocked_while_locked}, finished after release="
                f"{not thread.is_alive()}, errors={errors}, "
                f"holder key={pr11_setting('pr11_holder_key')!r}, "
                f"thread key={pr11_setting('pr11_thread_key')!r}"
            )

        def pr11_hold_write_lock():
            holder = sqlite3.connect(db_path, isolation_level=None)
            holder.execute("PRAGMA busy_timeout = 5000")
            holder.execute("BEGIN IMMEDIATE")
            holder.execute(
                "UPDATE settings SET value = value WHERE key = 'library_name'"
            )
            return holder

        def test_locked_borrow():
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, c.book_id, c.accession_no, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'available'
                  AND m.id <> 2
                  AND NOT EXISTS (
                      SELECT 1
                      FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id
                        AND l.returned_on IS NULL
                        AND c2.book_id = c.book_id
                  )
                  -- Loan-limit eligibility (PR #30 merged ahead): the
                  -- candidate member must be able to borrow at all.
                  AND NOT EXISTS (
                      SELECT 1 FROM loans lo
                      WHERE lo.member_id = m.id AND lo.returned_on IS NULL
                        AND lo.due_on < date('now', 'localtime')
                  )
                  AND (SELECT COUNT(*) FROM loans la
                       WHERE la.member_id = m.id AND la.returned_on IS NULL) < 5
                  AND NOT EXISTS (
                      SELECT 1 FROM fines f
                      WHERE f.member_id = m.id
                        AND f.assessed_cents > COALESCE((
                            SELECT SUM(t.amount_cents) FROM fine_transactions t
                            WHERE t.fine_id = f.id), 0)
                  )
                ORDER BY c.id, m.id
                LIMIT 1
                """
            ).fetchone()
            if candidate is None:
                return False, "no eligible available copy found"
            copy_id = candidate["copy_id"]
            member_id = candidate["member_id"]

            def active_count():
                return conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
                ).fetchone()[0]

            def copy_status():
                return conn.execute(
                    "SELECT status FROM copies WHERE id = ?", (copy_id,)
                ).fetchone()[0]

            before_active = active_count()
            # Token prefetched before the lock so the locked POST below is
            # still the first write attempt (CSRF guard from PR-6).
            borrow_token = fetch_csrf_token(client)
            holder = pr11_hold_write_lock()
            try:
                response = client.post(
                    "/borrow",
                    data={"member_id": member_id, "copy_id": copy_id, "days": 14,
                          "csrf_token": borrow_token},
                    follow_redirects=True,
                )
                text = response.get_data(as_text=True).lower()
                locked_status = response.status_code
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            locked_ok = (
                locked_status == 200
                and "borrow refused" in text
                and "busy" in text
                and copy_status() == "available"
                and active_count() == before_active
            )

            resume = csrf_post(
                client, "/borrow",
                {"member_id": member_id, "copy_id": copy_id, "days": 14},
            )
            resume_text = resume.get_data(as_text=True)
            loan = conn.execute(
                "SELECT id FROM loans WHERE copy_id = ? AND member_id = ? "
                "AND returned_on IS NULL",
                (copy_id, member_id),
            ).fetchone()
            resumed_ok = (
                resume.status_code == 200
                and "Borrowed" in resume_text
                and loan is not None
                and active_count() == before_active + 1
            )
            if loan is not None:
                csrf_post(
                    client, "/return",
                    {"loan_id": loan["id"], "member_id": member_id},
                )
            restored_ok = (
                copy_status() == "available"
                and active_count() == before_active
            )
            ok = locked_ok and resumed_ok and restored_ok
            return ok, (
                f"{candidate['accession_no']}: locked borrow status="
                f"{locked_status}, refusal shown, copy stayed available, "
                f"active loans {before_active} during lock; after release "
                f"borrow+return resumed (active back to {active_count()})"
            )

        def test_locked_return():
            loan_row = conn.execute(
                """
                SELECT l.id AS loan_id, l.copy_id, c.accession_no
                FROM loans l
                JOIN copies c ON c.id = l.copy_id
                WHERE l.returned_on IS NULL
                ORDER BY l.id
                LIMIT 1
                """
            ).fetchone()
            if loan_row is None:
                return False, "no active loan found"
            loan_id = loan_row["loan_id"]
            copy_id = loan_row["copy_id"]

            def active_count():
                return conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
                ).fetchone()[0]

            before_active = active_count()
            return_token = fetch_csrf_token(client)
            holder = pr11_hold_write_lock()
            try:
                response = client.post(
                    "/return",
                    data={"loan_id": loan_id, "csrf_token": return_token},
                    follow_redirects=True,
                )
                text = response.get_data(as_text=True).lower()
                locked_status = response.status_code
            finally:
                holder.execute("ROLLBACK")
                holder.close()
            returned_on = conn.execute(
                "SELECT returned_on FROM loans WHERE id = ?", (loan_id,)
            ).fetchone()[0]
            copy_status = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]
            during_active = active_count()
            locked_ok = (
                locked_status == 200
                and "return refused" in text
                and "busy" in text
                and returned_on is None
                and copy_status == "on_loan"
                and during_active == before_active
            )

            resume = csrf_post(client, "/return", {"loan_id": loan_id})
            resume_text = resume.get_data(as_text=True)
            returned_after = conn.execute(
                "SELECT returned_on FROM loans WHERE id = ?", (loan_id,)
            ).fetchone()[0]
            copy_after = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]
            resumed_ok = (
                resume.status_code == 200
                and "Returned" in resume_text
                and returned_after is not None
                and copy_after == "available"
                and active_count() == before_active - 1
            )
            ok = locked_ok and resumed_ok
            return ok, (
                f"{loan_row['accession_no']}: locked return status="
                f"{locked_status}, refusal shown, loan still active "
                f"(active {before_active} before, {during_active} during "
                f"lock), copy stayed on_loan; after release return "
                f"resumed (active={active_count()} after)"
            )

        def test_borrow_success_survives_count_read_failure():
            # Post-commit reread failure (sol-loop S1): the loan commits,
            # so the response must report the borrow, never a refusal.
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, c.book_id, c.accession_no, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'available'
                  AND m.id <> 2
                  AND NOT EXISTS (
                      SELECT 1
                      FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id
                        AND l.returned_on IS NULL
                        AND c2.book_id = c.book_id
                  )
                  -- Loan-limit eligibility (PR #30 merged ahead): the
                  -- candidate member must be able to borrow at all.
                  AND NOT EXISTS (
                      SELECT 1 FROM loans lo
                      WHERE lo.member_id = m.id AND lo.returned_on IS NULL
                        AND lo.due_on < date('now', 'localtime')
                  )
                  AND (SELECT COUNT(*) FROM loans la
                       WHERE la.member_id = m.id AND la.returned_on IS NULL) < 5
                  AND NOT EXISTS (
                      SELECT 1 FROM fines f
                      WHERE f.member_id = m.id
                        AND f.assessed_cents > COALESCE((
                            SELECT SUM(t.amount_cents) FROM fine_transactions t
                            WHERE t.fine_id = f.id), 0)
                  )
                ORDER BY c.id, m.id
                LIMIT 1
                """
            ).fetchone()
            if candidate is None:
                return False, "no eligible available copy found"
            copy_id = candidate["copy_id"]
            member_id = candidate["member_id"]

            original_fn = app_module.dm.available_copies

            def boom(*_args, **_kwargs):
                raise sqlite3.OperationalError("simulated post-commit read failure")

            app_module.dm.available_copies = boom
            try:
                response = csrf_post(
                    client, "/borrow",
                    {"member_id": member_id, "copy_id": copy_id, "days": 14},
                )
                text = response.get_data(as_text=True)
            finally:
                app_module.dm.available_copies = original_fn
            loan = conn.execute(
                "SELECT id FROM loans WHERE copy_id = ? AND member_id = ? "
                "AND returned_on IS NULL",
                (copy_id, member_id),
            ).fetchone()
            copy_status = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]
            ok = (
                response.status_code == 200
                and "Borrowed" in text
                and "Borrow refused" not in text
                and loan is not None
                and copy_status == "on_loan"
            )
            if loan is not None:
                csrf_post(
                    client, "/return",
                    {"loan_id": loan["id"], "member_id": member_id},
                )
            restored = conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]
            return ok and restored == "available", (
                f"{candidate['accession_no']}: post-commit count read failed, "
                f"status={response.status_code}, success shown without "
                f"refusal, loan committed (copy on_loan), cleanup return "
                f"restored copy to {restored}"
            )

        # ------------------------------------------------------------------
        # Real serving pack: WSGI entrypoint and backup/restore
        # ------------------------------------------------------------------
        def test_wsgi_entrypoint():
            import wsgi

            saved = {
                name: os.environ.get(name)
                for name in ("LIBDESK_HOST", "LIBDESK_PORT", "PORT")
            }
            try:
                for name in saved:
                    os.environ.pop(name, None)
                default_ok = (
                    wsgi.application is app_module.app
                    and wsgi._host() == "127.0.0.1"
                    and wsgi._port() == 5050
                )
                os.environ["LIBDESK_HOST"] = "127.0.0.1"
                os.environ["LIBDESK_PORT"] = "5099"
                env_ok = wsgi._host() == "127.0.0.1" and wsgi._port() == 5099
            finally:
                for name, value in saved.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value
            return (
                default_ok and env_ok,
                "application is the Flask app; loopback:5050 by default, "
                "LIBDESK_HOST/LIBDESK_PORT override",
            )

        def test_backup_roundtrip():
            import backup as backup_module

            conn.execute(
                "INSERT OR REPLACE INTO settings (key, value) "
                "VALUES ('pr13_sentinel', 'survives-restore')"
            )
            # Earlier borrow/return checks added one returned loan, so
            # compare the restored copy against the source as it is now.
            source_counts = {
                name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
                for name in ("books", "copies", "members", "loans")
            }
            fixed_now = datetime(2026, 1, 2, 3, 4, 5)
            backup_dir = Path(temp_dir) / "backups"
            produced = backup_module.backup_database(
                db_path, backup_dir, now=fixed_now
            )
            restored = sqlite3.connect(f"file:{produced}?mode=ro", uri=True)
            try:
                integrity = restored.execute(
                    "PRAGMA integrity_check"
                ).fetchone()[0]
                counts = {
                    name: restored.execute(
                        f"SELECT COUNT(*) FROM {name}"
                    ).fetchone()[0]
                    for name in ("books", "copies", "members", "loans")
                }
                sentinel = restored.execute(
                    "SELECT value FROM settings WHERE key = 'pr13_sentinel'"
                ).fetchone()
            finally:
                restored.close()
            try:
                backup_module.backup_database(db_path, backup_dir, now=fixed_now)
                overwrite_refused = False
            except ValueError:
                overwrite_refused = True
            try:
                backup_module.backup_database(
                    db_path, Path(__file__).resolve().parent / "backups"
                )
                in_repo_refused = False
            except ValueError:
                in_repo_refused = True
            # A "%" in the source name must not break the integrity-check
            # URI of the produced backup (regression coverage).
            odd_source = Path(temp_dir) / "my%db.db"
            odd = sqlite3.connect(odd_source)
            odd.execute("CREATE TABLE t (x)")
            odd.execute("INSERT INTO t VALUES (1)")
            odd.commit()
            odd.close()
            odd_backup = backup_module.backup_database(
                odd_source, Path(temp_dir) / "odd-backups", now=fixed_now
            )
            odd_ok = odd_backup.is_file()
            # No hardcoded seed count here: earlier merged records legitimately
            # add rows to this shared DB, so equality with the live source
            # (asserted above) is the round-trip claim.
            ok = (
                integrity == "ok"
                and counts == source_counts
                and sentinel == ("survives-restore",)
                and overwrite_refused
                and in_repo_refused
                and odd_ok
                and produced.name == "check.backup-20260102-030405.db"
            )
            return (
                ok,
                f"backup={produced.name}, integrity={integrity}, "
                f"restored={counts}, sentinel={'ok' if sentinel else 'MISSING'}, "
                f"overwrite_refused={overwrite_refused}, "
                f"in_repo_refused={in_repo_refused}",
            )

        def test_seed_honors_libdesk_db():
            target = Path(temp_dir) / "seedprobe" / "seeded.db"
            # CLI default profile is FULL (Decision 2); pin it by
            # removing any inherited override so the expectation does
            # not depend on the caller's environment.
            env = dict(os.environ, LIBDESK_DB=str(target))
            env.pop(seed_data.PROFILE_ENV, None)
            result = subprocess.run(
                [sys.executable, "seed.py"],
                cwd=Path(__file__).resolve().parent,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode != 0 or not target.is_file():
                return False, f"seed.py exit={result.returncode}: {result.stderr.strip()}"
            probe = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
            try:
                books = probe.execute("SELECT COUNT(*) FROM books").fetchone()[0]
                copies = probe.execute("SELECT COUNT(*) FROM copies").fetchone()[0]
            finally:
                probe.close()
            file_books = sum(
                1 for line in (
                    Path(__file__).resolve().parent / "seed_books.jsonl"
                ).read_text(encoding="utf-8").splitlines() if line.strip()
            )
            return (
                books == file_books == seed_data.FULL.books_target
                and 2.2 <= copies / books <= 2.4,
                f"LIBDESK_DB target rebuilt in temp dir (CLI default "
                f"FULL): books={books}, copies={copies}",
            )

        # ------------------------------------------------------------------
        # Mobile login layout: the served stylesheet must restack the
        # two-column .auth-shell into a single column at phone widths.
        # ------------------------------------------------------------------
        def test_mobile_login_css():
            css = client.get("/static/style.css").get_data(as_text=True)
            pattern = (
                r"@media\s*\(\s*max-width\s*:\s*760px\s*\)\s*\{"
                r".*?\.auth-shell\s*\{[^}]*"
                r"grid-template-columns\s*:\s*minmax\(\s*0\s*,\s*1fr\s*\)"
            )
            match = re.search(pattern, css, flags=re.DOTALL)
            return (
                match is not None,
                "760px media query restacks .auth-shell to one column"
                if match else "no single-column .auth-shell rule in the 760px media query",
            )

        # ------------------------------------------------------------------
        # Skip link and sidebar disclosure on the rendered layout page
        # (authenticated via the TESTING harness user above).
        # ------------------------------------------------------------------
        def test_skip_link_disclosure():
            page = client.get("/").get_data(as_text=True)

            skip = re.search(r'<a\s+class="skip-link"\s+href="#content"', page)
            main_tag = re.search(r"<main\b[^>]*>", page)
            main_attrs_ok = bool(
                main_tag
                and 'id="content"' in main_tag.group(0)
                and 'tabindex="-1"' in main_tag.group(0)
            )
            main_close = page.find("</main>")
            footer_at = page.find('class="app-footer"')
            footer_outside = 0 <= main_close < footer_at

            aside_tag = re.search(r"<aside\b[^>]*>", page)
            sidebar_id = ""
            if aside_tag and 'class="sidebar"' in aside_tag.group(0):
                id_match = re.search(r'id="([^"]+)"', aside_tag.group(0))
                sidebar_id = id_match.group(1) if id_match else ""
            toggle_tag = re.search(r"<button\b[^>]*data-sidebar-toggle[^>]*>", page)
            toggle_attrs = toggle_tag.group(0) if toggle_tag else ""
            toggle_ok = (
                'aria-expanded="false"' in toggle_attrs
                and bool(sidebar_id)
                and f'aria-controls="{sidebar_id}"' in toggle_attrs
            )

            body_open_end = page.find(">", page.find("<body")) + 1
            focusable_before_skip = re.search(
                r"<(a|button|input|select|textarea)\b",
                page[body_open_end : skip.start()] if skip else "",
            )
            skip_first = bool(
                skip
                and not focusable_before_skip
                and main_tag
                and skip.start() < main_tag.start()
                and aside_tag
                and skip.start() < aside_tag.start()
            )
            ok = skip_first and main_attrs_ok and footer_outside and toggle_ok
            return (
                ok,
                f"skip_before_main={skip_first}, main_id_tabindex={main_attrs_ok}, "
                f"footer_after_main_close={footer_outside}, "
                f"toggle_disclosure={toggle_ok} (sidebar id={sidebar_id!r})",
            )

        # ------------------------------------------------------------------
        # Accessible names (PR-16): icon-only row actions and toolbar searches
        # ------------------------------------------------------------------
        class PageProbe(HTMLParser):
            """Collect elements, labels, and toolbar search inputs per page."""

            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.elements = []  # (tag, attrs dict)
                self.labels = {}  # for -> text
                self.toolbar_searches = []  # attrs dicts of search inputs
                self._form_classes = []
                self._label_for = None
                self._label_text = []

            def handle_starttag(self, tag, attrs):
                attr = dict(attrs)
                self.elements.append((tag, attr))
                if tag == "form":
                    self._form_classes.append(attr.get("class", ""))
                elif tag == "label" and attr.get("for"):
                    self._label_for = attr["for"]
                    self._label_text = []
                elif tag == "input" and attr.get("type") == "search":
                    form = self._form_classes[-1] if self._form_classes else ""
                    if any("toolbar" in cls for cls in form.split()):
                        self.toolbar_searches.append(attr)

            def handle_data(self, data):
                if self._label_for is not None:
                    self._label_text.append(data)

            def handle_endtag(self, tag):
                if tag == "form" and self._form_classes:
                    self._form_classes.pop()
                elif tag == "label" and self._label_for is not None:
                    self.labels[self._label_for] = "".join(self._label_text).strip()
                    self._label_for = None
                    self._label_text = []

        def probe_page(path):
            response = client.get(path)
            probe = PageProbe()
            probe.feed(response.get_data(as_text=True))
            return response, probe

        def test_accessible_names():
            pages = {
                "catalog": "/catalog",
                "members": "/members",
                "dashboard": "/",
            }
            row_prefixes = ("View ", "Edit ", "Remove ", "Return ")
            static_titles = {"Sign out", "Account settings"}
            unnamed = []
            total = 0
            grouped = {}
            spot_checks = []
            for page_name, path in pages.items():
                response, probe = probe_page(path)
                if response.status_code != 200:
                    unnamed.append(f"{page_name}: HTTP {response.status_code}")
                    continue
                for tag, attr in probe.elements:
                    if tag not in ("a", "button"):
                        continue
                    if "icon-btn" not in attr.get("class", "").split():
                        continue
                    title = attr.get("title", "")
                    inventoried = title in static_titles or title.startswith(
                        row_prefixes
                    )
                    if not inventoried:
                        continue
                    total += 1
                    label = attr.get("aria-label", "").strip()
                    if not label:
                        unnamed.append(f"{page_name}: {title!r} has no aria-label")
                        continue
                    key = (
                        page_name,
                        title.split(" ")[0],
                    )
                    grouped.setdefault(key, []).append(label)
                    spot_checks.append((page_name, label))
            # Row-scoped labels must not repeat within a page/action group:
            # two rows must never announce identically.
            duplicates = [
                f"{page}/{action}: {len(labels)} labels, "
                f"{len(set(labels))} distinct"
                for (page, action), labels in sorted(grouped.items())
                if len(set(labels)) != len(labels)
            ]
            # Dynamic spot-checks against the seed's first book and member.
            first_title = conn.execute(
                "SELECT title FROM books ORDER BY id LIMIT 1"
            ).fetchone()[0]
            first_member = conn.execute(
                "SELECT name FROM members ORDER BY id LIMIT 1"
            ).fetchone()[0]
            expected = [
                f"View {first_title}",
                f"Edit {first_title}",
                f"Remove {first_title}",
                f"View {first_member}",
                f"Edit {first_member}",
                f"Remove {first_member}",
                "Sign out",
                "Account settings",
            ]
            present = {label for _, label in spot_checks}
            missing = [item for item in expected if item not in present]
            # Dashboard Return labels must keep the "loaned to <member>"
            # suffix (the only label that differs from its title), so two
            # loans of one title to different members announce differently.
            active_loans = conn.execute(
                """
                SELECT b.title AS title, m.name AS member_name
                FROM loans l
                JOIN copies c ON c.id = l.copy_id
                JOIN books b ON b.id = c.book_id
                JOIN members m ON m.id = l.member_id
                WHERE l.returned_on IS NULL
                """
            ).fetchall()
            loan_pairs = {
                (row["title"], row["member_name"]) for row in active_loans
            }
            return_labels = grouped.get(("dashboard", "Return"), [])
            bad_returns = []
            for label in return_labels:
                body = label.removeprefix("Return ")
                title_part, sep, member_part = body.partition(" loaned to ")
                if not sep or (title_part, member_part.strip()) not in loan_pairs:
                    bad_returns.append(label)
            if not return_labels:
                bad_returns.append("(no dashboard Return labels found)")
            problems = (
                unnamed
                + duplicates
                + [f"missing: {m!r}" for m in missing]
                + [f"dashboard Return label malformed: {b!r}" for b in bad_returns]
            )
            ok = not problems and total > 0
            detail = (
                f"{total} inventoried icon actions, all aria-labelled; "
                f"spot-checks include {expected[0]!r} and {expected[3]!r}"
                if ok else "; ".join(problems[:6])
            )
            return ok, detail

        def test_search_labels():
            pages = {
                "catalog": "/catalog",
                "members": "/members",
                "circulation": "/circulation",
            }
            expected = {
                "catalog": (
                    "catalog-search",
                    "Search title, author, or ISBN",
                    "Search title, author, or ISBN…",
                ),
                "members": (
                    "members-search",
                    "Search name or course",
                    "Search name or course…",
                ),
                "circulation": (
                    "circulation-search",
                    "Search member, book, or accession",
                    "Member, book, or accession…",
                ),
            }
            problems = []
            for page_name, path in pages.items():
                response, probe = probe_page(path)
                if response.status_code != 200:
                    problems.append(f"{page_name}: HTTP {response.status_code}")
                    continue
                want_id, want_label, want_placeholder = expected[page_name]
                matches = [
                    attr for attr in probe.toolbar_searches
                    if attr.get("id") == want_id
                ]
                if len(matches) != 1:
                    problems.append(
                        f"{page_name}: {len(matches)} toolbar searches "
                        f"with id={want_id!r}"
                    )
                    continue
                if probe.labels.get(want_id) != want_label:
                    problems.append(
                        f"{page_name}: label[for={want_id!r}]="
                        f"{probe.labels.get(want_id)!r}"
                    )
                if matches[0].get("placeholder") != want_placeholder:
                    problems.append(
                        f"{page_name}: placeholder changed to "
                        f"{matches[0].get('placeholder')!r}"
                    )
                id_count = sum(
                    1 for _tag, attr in probe.elements
                    if attr.get("id") == want_id
                )
                if id_count != 1:
                    problems.append(f"{page_name}: id {want_id!r} x{id_count}")
                # Every toolbar search on the page must be label-paired.
                for attr in probe.toolbar_searches:
                    if not probe.labels.get(attr.get("id", "")):
                        problems.append(
                            f"{page_name}: toolbar search "
                            f"{attr.get('id')!r} has no label"
                        )
            ok = not problems
            return ok, (
                "catalog/members/circulation toolbar searches each have a "
                "label[for] pairing; placeholders unchanged"
                if ok else "; ".join(problems[:6])
            )

        # ------------------------------------------------------------------
        # Toast semantics and submit-pending wiring (PR-18). Fast records
        # only: rendered markup + served JS. Timer/pending behaviour is
        # proven separately in a real browser (see the PR body).
        # ------------------------------------------------------------------
        def test_toast_markup_semantics():
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'on_loan'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id
                        AND l.returned_on IS NULL
                        AND c2.book_id = c.book_id
                  )
                ORDER BY c.id, m.id
                LIMIT 1
                """
            ).fetchone()
            if candidate is None:
                return False, "no on-loan copy and eligible member found"

            error_page = csrf_post(
                client, "/borrow",
                {
                    "member_id": candidate["member_id"],
                    "copy_id": candidate["copy_id"],
                    "days": 14,
                },
            )
            error_html = error_page.get_data(as_text=True)
            error_ok = bool(
                re.search(r'class="toast error"[^>]*role="alert"', error_html)
                and "refused" in error_html.lower()
            )

            settings_values = app_module.get_settings(conn)
            success_page = csrf_post(
                client, "/settings",
                {
                    "library_name": settings_values["library_name"],
                    "default_loan_days": settings_values["default_loan_days"],
                    "fine_per_day": settings_values["fine_per_day"],
                    "academic_year": settings_values["academic_year"],
                    "semester": settings_values["semester"],
                    "announcement": settings_values.get("announcement", ""),
                },
            )
            success_html = success_page.get_data(as_text=True)
            success_ok = bool(
                re.search(r'class="toast success"[^>]*role="status"', success_html)
                and "Library settings saved." in success_html
            )
            return (
                error_ok and success_ok,
                f"error toast role=alert render: {error_ok}; "
                f"success toast role=status render: {success_ok}",
            )

        def test_served_js_toast_and_submit_pending():
            response = client.get("/static/app.js")
            js = response.get_data(as_text=True)
            checks = {
                "error toasts excluded from auto-dismiss": (
                    'classList.contains("error")' in js
                    and '"alert"' in js
                ),
                "auto-dismiss pauses on hover": 'addEventListener("mouseenter"' in js,
                "auto-dismiss pauses on focus": 'addEventListener("focusin"' in js,
                "delegated POST submit handler": (
                    'addEventListener("submit"' in js and '"post"' in js
                ),
                "pending label": '"Working..."' in js,
                "pageshow restore": 'addEventListener("pageshow"' in js,
            }
            missing = [name for name, ok in checks.items() if not ok]
            detail = (
                f"missing served-JS hooks: {missing}"
                if missing else "all served-JS hooks present"
            )
            return response.status_code == 200 and not missing, detail

        # ------------------------------------------------------------------
        # Dialog hygiene in the served JS
        # ------------------------------------------------------------------
        def test_dialog_hygiene():
            response = client.get("/static/app.js")
            js = response.get_data(as_text=True)
            mechanisms = {
                "focus restore": "target.focus({ preventScroll: true })" in js,
                "deep-link strip": (
                    "history.replaceState" in js
                    and 'searchParams.delete("edit")' in js
                ),
                "dirty confirm": (
                    "Discard your changes" in js
                    and "window.confirm(DISCARD_MESSAGE)" in js
                ),
            }
            missing = [name for name, ok in mechanisms.items() if not ok]
            return (
                response.status_code == 200 and not missing,
                "served app.js carries focus restore (preventScroll), "
                "replaceState deep-link strip, and the dirty-check confirm"
                if not missing
                else f"missing mechanisms: {missing}; status={response.status_code}",
            )

        # ------------------------------------------------------------------
        # Empty-state and print presentation (template/CSS source records)
        # ------------------------------------------------------------------
        root = Path(__file__).resolve().parent

        def _read(rel: str) -> str:
            return (root / rel).read_text(encoding="utf-8")

        def test_dashboard_empty_branches():
            src = _read("templates/dashboard.html")
            ok = (
                "No copies catalogued yet." in src
                and "No titles have been borrowed yet." in src
                and "No loan activity yet." in src
                and src.count("{% else %}") >= 5
            )
            return ok, "dashboard category/popular/recent mini-empty branches present"

        def test_insights_empty_branches():
            src = _read("templates/insights.html")
            ok = (
                "No readers are connected yet." in src
                and "No titles have been borrowed yet." in src
                and "No borrowing data yet." in src
            )
            return ok, "insights top-readers/popular/matrix empty branches present"

        def test_book_detail_empty_and_issue_disabled():
            src = _read("templates/book_detail.html")
            ok = (
                "No copies catalogued yet for this title." in src
                and "{% if available_copy_id %}" in src
                and '<button class="btn primary" type="button" disabled' in src
                and "Issue a copy" in src
            )
            return ok, "copies empty branch + server-side disabled Issue control"

        def test_print_css_rules():
            src = _read("static/style.css")
            print_block = src[src.index("@media print"):]
            ok = (
                "@page" in src
                and ".page-actions" in print_block
                and "display: none" in print_block
            )
            return ok, "@page margins + .page-actions hidden in print media"

        # ------------------------------------------------------------------
        # Validation preservation: refused POSTs keep typed input + culprit
        # ------------------------------------------------------------------
        def _tag(html, element_id):
            match = re.search(
                rf'<(?:input|select|textarea)\b[^>]*\bid="{element_id}"[^>]*>',
                html,
            )
            return match.group(0) if match else ""

        def _field_value(html, element_id):
            match = re.search(r'value="([^"]*)"', _tag(html, element_id))
            return match.group(1) if match else None

        def _marked(html, element_id, error_ref=None):
            tag = _tag(html, element_id)
            described = re.search(r'aria-describedby="([^"]+)"', tag)
            if 'aria-invalid="true"' not in tag or not described:
                return False
            refs = described.group(1).split()
            if error_ref is not None:
                refs = [ref for ref in refs if ref == error_ref]
            for ref in refs:
                found = re.search(rf'id="{ref}"[^>]*>([^<]+)', html)
                if found and found.group(1).strip():
                    return True
            return False

        def _refusal(post_url, data, get_url):
            # CSRF seam adopted: token-carrying POST, still unfollowed so
            # the redirect target itself is asserted below.
            token = fetch_csrf_token(client)
            refused = client.post(
                post_url, data=dict(data, csrf_token=token),
                follow_redirects=False,
            )
            location = refused.headers.get("Location", "")
            followed = client.get(get_url)
            return location, followed.get_data(as_text=True)

        def test_book_add_preserved():
            location, html = _refusal(
                "/catalog/add",
                {
                    "title": "",
                    "author": "Preserved Author",
                    "isbn": "9780000000999",
                    "category": "Databases",
                    "copies": "3",
                },
                "/catalog#add-book",
            )
            clean = client.get("/catalog").get_data(as_text=True)
            ok = (
                location.endswith("/catalog#add-book")
                and _field_value(html, "add-author") == "Preserved Author"
                and _field_value(html, "add-isbn") == "9780000000999"
                and _marked(html, "add-title")
                and _field_value(clean, "add-author") == ""
            )
            return ok, f"location={location}"

        def test_book_add_duplicate_isbn():
            existing = conn.execute(
                "SELECT isbn FROM books ORDER BY id LIMIT 1"
            ).fetchone()[0]
            location, html = _refusal(
                "/catalog/add",
                {
                    "title": "Duplicate ISBN Title",
                    "author": "Someone",
                    "isbn": existing,
                    "category": "Databases",
                    "copies": "1",
                },
                "/catalog#add-book",
            )
            ok = (
                location.endswith("/catalog#add-book")
                and _field_value(html, "add-title") == "Duplicate ISBN Title"
                and _marked(html, "add-isbn")
            )
            return ok, f"location={location}"

        def test_book_edit_preserved():
            book = conn.execute(
                "SELECT id FROM books ORDER BY id LIMIT 1"
            ).fetchone()
            location, html = _refusal(
                f"/catalog/{book[0]}/edit",
                {
                    "title": "Typed Edit Title",
                    "author": "",
                    "isbn": "9780000000123",
                    "category": "History",
                },
                f"/catalog?edit={book[0]}",
            )
            clean = client.get("/catalog").get_data(as_text=True)
            ok = (
                location.endswith(f"/catalog?edit={book[0]}")
                and _field_value(html, "edit-title") == "Typed Edit Title"
                and _field_value(html, "edit-isbn") == "9780000000123"
                and _marked(html, "edit-author")
                and f'data-preserved-id="{book[0]}"' in html
                and _field_value(clean, "edit-title") == ""
                and "data-preserved-id" not in clean
            )
            return ok, f"location={location}"

        def test_member_add_preserved():
            location, html = _refusal(
                "/members/add",
                {"name": "", "course": "BS Computer Science", "year_level": "2"},
                "/members#add-member",
            )
            clean = client.get("/members").get_data(as_text=True)
            ok = (
                location.endswith("/members#add-member")
                and _field_value(html, "add-course") == "BS Computer Science"
                and _marked(html, "add-name")
                and _field_value(clean, "add-course") == ""
            )
            return ok, f"location={location}"

        def test_member_edit_preserved():
            member = conn.execute(
                "SELECT id FROM members ORDER BY id LIMIT 1"
            ).fetchone()
            location, html = _refusal(
                f"/members/{member[0]}/edit",
                {"name": "Typed Member Name", "course": "", "year_level": "3"},
                f"/members?edit={member[0]}",
            )
            clean = client.get("/members").get_data(as_text=True)
            ok = (
                location.endswith(f"/members?edit={member[0]}")
                and _field_value(html, "edit-name") == "Typed Member Name"
                and _marked(html, "edit-course")
                and f'data-preserved-id="{member[0]}"' in html
                and _field_value(clean, "edit-name") == ""
                and "data-preserved-id" not in clean
            )
            return ok, f"location={location}"

        def test_add_copies_preserved():
            book = conn.execute(
                "SELECT id FROM books ORDER BY id LIMIT 1"
            ).fetchone()
            location, html = _refusal(
                f"/catalog/{book[0]}/copies",
                {"copies": "99"},
                f"/catalog/{book[0]}",
            )
            clean = client.get(f"/catalog/{book[0]}").get_data(as_text=True)
            ok = (
                location.endswith(f"/catalog/{book[0]}")
                and _field_value(html, "add-copies-count") == "99"
                and _marked(html, "add-copies-count")
                and _field_value(clean, "add-copies-count") == "1"
            )
            return ok, f"location={location}"

        def test_settings_preserved():
            location, html = _refusal(
                "/settings",
                {
                    "library_name": "",
                    "default_loan_days": "14",
                    "fine_per_day": "2.50",
                    "academic_year": "2026-2027",
                    "semester": "First Semester",
                    "announcement": "Typed notice",
                },
                "/settings",
            )
            clean = client.get("/settings").get_data(as_text=True)
            ok = (
                location.endswith("/settings")
                and _field_value(html, "fine_per_day") == "2.50"
                and _marked(html, "library_name")
                and _field_value(clean, "fine_per_day") != "2.50"
            )
            return ok, f"location={location}"

        def test_password_mismatch_no_repopulation():
            typed_new = "N3wPassphrase!"
            typed_confirm = "DifferentPass!"
            location, html = _refusal(
                "/settings/password",
                {
                    "current_password": "library123",
                    "new_password": typed_new,
                    "confirm_password": typed_confirm,
                },
                "/settings",
            )
            ok = (
                location.endswith("/settings")
                and typed_new not in html
                and typed_confirm not in html
                and _marked(html, "confirm_password", "password-error")
            )
            return ok, f"location={location}"

        def test_password_short_and_hint_link():
            location, html = _refusal(
                "/settings/password",
                {
                    "current_password": "library123",
                    "new_password": "Short1!",
                    "confirm_password": "Short1!",
                },
                "/settings",
            )
            clean = client.get("/settings").get_data(as_text=True)
            new_tag = _tag(clean, "new_password")
            ok = (
                location.endswith("/settings")
                and "Short1!" not in html
                and _marked(html, "new_password", "password-error")
                and 'aria-describedby="password-hint' in new_tag
                and "Use at least twelve characters." in clean
            )
            return ok, f"location={location}"

        def test_borrow_bad_accession_preserved():
            member = conn.execute(
                "SELECT id FROM members ORDER BY id LIMIT 1"
            ).fetchone()
            location, html = _refusal(
                "/borrow",
                {
                    "member_id": str(member[0]),
                    "accession_no": "A9999",
                    "days": "14",
                },
                f"/circulation?member={member[0]}",
            )
            clean = client.get("/circulation").get_data(as_text=True)
            ok = (
                "A9999" in html
                and _field_value(html, "accession_no") == "A9999"
                and _marked(html, "accession_no")
                and _field_value(clean, "accession_no") == ""
            )
            return ok, f"location={location}"

        def test_settings_fine_culprit():
            location, html = _refusal(
                "/settings",
                {
                    "library_name": "Typed Library",
                    "default_loan_days": "14",
                    "fine_per_day": "-1",
                    "academic_year": "2026-2027",
                    "semester": "First Semester",
                    "announcement": "Notice",
                },
                "/settings",
            )
            ok = (
                _field_value(html, "library_name") == "Typed Library"
                and _marked(html, "fine_per_day")
            )
            return ok, f"location={location}"

        def test_settings_days_culprit():
            location, html = _refusal(
                "/settings",
                {
                    "library_name": "Typed Library",
                    "default_loan_days": "5",
                    "fine_per_day": "1.00",
                    "academic_year": "2026-2027",
                    "semester": "First Semester",
                    "announcement": "Notice",
                },
                "/settings",
            )
            ok = (
                _field_value(html, "library_name") == "Typed Library"
                and _marked(html, "default_loan_days")
            )
            return ok, f"location={location}"

        def test_member_add_bad_year_culprit():
            location, html = _refusal(
                "/members/add",
                {"name": "Typed Name", "course": "BS IT", "year_level": "9"},
                "/members#add-member",
            )
            ok = (
                _field_value(html, "add-name") == "Typed Name"
                and _marked(html, "add-year")
            )
            return ok, f"location={location}"

        def test_password_wrong_current_culprit():
            location, html = _refusal(
                "/settings/password",
                {
                    "current_password": "WrongPass1!",
                    "new_password": "N3wPassphrase!",
                    "confirm_password": "N3wPassphrase!",
                },
                "/settings",
            )
            ok = (
                "WrongPass1!" not in html
                and "N3wPassphrase!" not in html
                and _marked(html, "current_password", "password-error")
            )
            return ok, f"location={location}"

        def test_borrow_missing_member_culprit():
            location, html = _refusal(
                "/borrow",
                {"accession_no": "A0001", "days": "14"},
                "/circulation",
            )
            ok = _field_value(html, "accession_no") == "A0001" and _marked(
                html, "member_id"
            )
            return ok, f"location={location}"

        def test_borrow_missing_copy_culprit():
            member = conn.execute(
                "SELECT id FROM members ORDER BY id LIMIT 1"
            ).fetchone()
            location, html = _refusal(
                "/borrow",
                {"member_id": str(member[0]), "days": "14"},
                f"/circulation?member={member[0]}",
            )
            ok = _marked(html, "copy_id")
            return ok, f"location={location}"

        # ------------------------------------------------------------------
        # Populated snapshot and empty-books Insights guard
        # ------------------------------------------------------------------
        def test_populated_relation_snapshot():
            ok = (
                co_relation["member_ids"] == member_ids
                and len(co_relation["matrix"]) == 25
                and all(len(row) == 25 for row in co_relation["matrix"])
                and co_relation["ones"] == 45
                and co_relation["off_diagonal_ones"] == 20
                and len(co_relation["pairs"]) == 45
                and (1, 2) in co_relation["pairs"]
                and (2, 3) in co_relation["pairs"]
                and (1, 3) not in co_relation["pairs"]
            )
            return (
                ok,
                f"seeded members={len(co_relation['member_ids'])}, "
                f"ones={co_relation['ones']}, "
                f"off-diagonal={co_relation['off_diagonal_ones']}, "
                f"pairs (1,2)/(2,3) present and (1,3) absent",
            )

        def test_empty_books_insights():
            empty_path = Path(temp_dir) / "empty-books.db"
            empty_conn = sqlite3.connect(empty_path)
            try:
                empty_conn.executescript(seed.SCHEMA_SQL)
                empty_conn.executemany(
                    "INSERT INTO members (id, name, course, year_level) "
                    "VALUES (?, ?, ?, ?)",
                    [(1, "Alicia Ramos", "BS Computer Science", 1),
                     (2, "Benjie Cruz", "BS Computer Science", 2)],
                )
                empty_conn.commit()
                empty_relation = dm.borrow_relation(empty_conn)
                empty_co = dm.co_borrow_relation(empty_conn, empty_relation)
            finally:
                empty_conn.close()

            original_db_path = app_module.app.config["DB_PATH"]
            app_module.app.config["DB_PATH"] = str(empty_path)
            try:
                response = client.get("/insights")
            finally:
                app_module.app.config["DB_PATH"] = original_db_path
            text = response.get_data(as_text=True)
            ok = (
                response.status_code == 200
                and empty_relation["books"] == []
                and empty_co["member_ids"] == [1, 2]
                and empty_co["matrix"] == [[0, 0], [0, 0]]
                and empty_co["pairs"] == []
                and empty_co["ones"] == 0
                and empty_co["off_diagonal_ones"] == 0
                and "Insights" in text
            )
            return (
                ok,
                f"members=2, books=0: HTTP {response.status_code}, "
                f"co-borrow matrix={empty_co['matrix']}, "
                f"ones={empty_co['ones']}, pairs={empty_co['pairs']}",
            )

        # ------------------------------------------------------------------
        # Pagination
        # ------------------------------------------------------------------
        page_size = getattr(app_module, "PAGE_SIZE", 0)

        def page_ids(text: str, pattern: str) -> list[int]:
            seen: list[int] = []
            for match in re.finditer(pattern, text):
                value = int(match.group(1))
                if value not in seen:
                    seen.append(value)
            return seen

        def pager_info(text: str):
            match = re.search(r"Page (\d+) of (\d+) · (\d+) total", text)
            if match is None:
                return None
            return tuple(int(match.group(i)) for i in (1, 2, 3))

        def collect_pages(url_template: str, pattern: str, expected_total: int):
            got: list[int] = []
            sizes: list[int] = []
            for page in range(1, 12):
                response = client.get(url_template.format(page=page))
                if response.status_code != 200:
                    return None, f"page {page} status {response.status_code}"
                text = response.get_data(as_text=True)
                info = pager_info(text)
                if info is None:
                    return None, f"page {page}: no pager info"
                if info[0] != page or info[2] != expected_total:
                    return None, f"page {page}: info={info}, expected total={expected_total}"
                ids = page_ids(text, pattern)
                sizes.append(len(ids))
                got.extend(ids)
                if page == info[1]:
                    break
            return (got, sizes), ""

        def test_catalog_pagination():
            if not page_size:
                return False, "PAGE_SIZE missing (pagination not implemented)"
            expected = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM books ORDER BY title COLLATE NOCASE, id"
                )
            ]
            result, error = collect_pages(
                "/catalog?page={page}", r'href="/catalog/(\d+)"', len(expected)
            )
            if result is None:
                return False, error
            got, sizes = result
            ok = (
                got == expected
                and all(size == page_size for size in sizes[:-1])
                and 0 < sizes[-1] <= page_size
            )
            return ok, f"page sizes={sizes}, union equals catalog in order: {got == expected}"

        def test_members_pagination():
            if not page_size:
                return False, "PAGE_SIZE missing (pagination not implemented)"
            expected = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM members ORDER BY name COLLATE NOCASE, id"
                )
            ]
            result, error = collect_pages(
                "/members?page={page}", r'href="/members/(\d+)"', len(expected)
            )
            if result is None:
                return False, error
            got, sizes = result
            ok = got == expected and all(size == page_size for size in sizes[:-1])
            return ok, f"page sizes={sizes}, union equals directory in order: {got == expected}"

        def test_circulation_pagination():
            if not page_size:
                return False, "PAGE_SIZE missing (pagination not implemented)"
            expected = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM loans WHERE returned_on IS NULL "
                    "ORDER BY due_on, id"
                )
            ]
            result, error = collect_pages(
                "/circulation?page={page}", r'name="loan_id" value="(\d+)"', len(expected)
            )
            if result is None:
                return False, error
            got, sizes = result
            ok = got == expected and all(size == page_size for size in sizes[:-1])
            return ok, f"page sizes={sizes}, union equals open loans in order: {got == expected}"

        def test_catalog_search_pagination():
            if not page_size:
                return False, "PAGE_SIZE missing (pagination not implemented)"
            term = "a"
            expected = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM books WHERE title LIKE ? OR author LIKE ? "
                    "OR isbn LIKE ? ORDER BY title COLLATE NOCASE, id",
                    (f"%{term}%",) * 3,
                )
            ]
            got: list[int] = []
            hrefs_keep_query = True
            for page in range(1, 12):
                text = client.get(f"/catalog?q={term}&page={page}").get_data(as_text=True)
                info = pager_info(text)
                if info is None or info[2] != len(expected):
                    return False, f"page {page}: info={info}, expected total={len(expected)}"
                nav = text.split('class="pager"', 1)[-1]
                for href in re.findall(r'href="(/catalog\?[^"]*)"', nav):
                    if f"q={term}" not in href:
                        hrefs_keep_query = False
                got.extend(page_ids(text, r'href="/catalog/(\d+)"'))
                if page == info[1]:
                    break
            ok = got == expected and hrefs_keep_query and len(expected) > page_size
            return (
                ok,
                f"filtered total={len(expected)}, union in order: {got == expected}, "
                f"pager hrefs keep q={term}: {hrefs_keep_query}",
            )

        def test_pagination_edges():
            if not page_size:
                return False, "PAGE_SIZE missing (pagination not implemented)"
            book_total = conn.execute("SELECT COUNT(*) FROM books").fetchone()[0]
            last_page = -(-book_total // page_size)

            def fetch(url: str):
                response = client.get(url)
                return response.status_code, response.get_data(as_text=True)

            status1, text1 = fetch("/catalog?page=1")
            first_ids = page_ids(text1, r'href="/catalog/(\d+)"')
            checks = [status1 == 200 and len(first_ids) == page_size]
            for bad in ("0", "-1", "abc"):
                status, text = fetch(f"/catalog?page={bad}")
                checks.append(
                    status == 200 and page_ids(text, r'href="/catalog/(\d+)"') == first_ids
                )
            status_last, text_last = fetch("/catalog?page=9999")
            checks.append(
                status_last == 200
                and pager_info(text_last) == (last_page, last_page, book_total)
                and "page=0" not in text_last.split('class="pager"', 1)[-1]
            )
            status_empty, text_empty = fetch("/catalog?q=zzz-no-such-title-zzz")
            checks.append(
                status_empty == 200
                and page_ids(text_empty, r'href="/catalog/(\d+)"') == []
                and pager_info(text_empty) == (1, 1, 0)
            )
            nav_first = text1.split('class="pager"', 1)[-1]
            checks.append(
                'aria-disabled="true"' in nav_first and "page=0" not in nav_first
            )
            member_total = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
            member_last = -(-member_total // page_size)
            status_m, text_m = fetch("/members?page=abc")
            checks.append(
                status_m == 200 and pager_info(text_m) == (1, member_last, member_total)
            )
            status_m2, text_m2 = fetch("/members?q=zzz-no-such-member-zzz")
            checks.append(
                status_m2 == 200 and pager_info(text_m2) == (1, 1, 0)
                and page_ids(text_m2, r'href="/members/(\d+)"') == []
            )
            loan_total = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]
            loan_last = -(-loan_total // page_size)
            status_c, text_c = fetch("/circulation?page=9999")
            checks.append(
                status_c == 200 and pager_info(text_c) == (loan_last, loan_last, loan_total)
            )
            status_c2, text_c2 = fetch("/circulation?page=0&status=overdue")
            overdue_total = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL "
                "AND due_on < date('now', 'localtime')"
            ).fetchone()[0]
            overdue_last = max(1, -(-overdue_total // page_size))
            checks.append(
                status_c2 == 200
                and pager_info(text_c2) == (1, overdue_last, overdue_total)
            )
            _status_c3, text_c3 = fetch("/circulation?page=1&status=current")
            checks.append(
                "status=current" in text_c3.split('class="pager"', 1)[-1]
            )
            labels = (
                "page1, page=0->1, page=-1->1, page=abc->1, page=9999->last, "
                "empty set, first-page disabled Previous, members abc/empty, "
                "circulation 9999/filtered page=0"
            )
            return all(checks), f"{labels}: {checks}"

        def test_members_tile_counts():
            if not page_size:
                return False, "PAGE_SIZE missing (pagination not implemented)"
            conn.execute(
                "INSERT INTO members (name, course, year_level) "
                "VALUES ('Zzz Loanless', 'BS Test', 1)"
            )

            def tiles(url: str):
                text = client.get(url).get_data(as_text=True)
                open_match = re.search(
                    r"<strong>(\d+)</strong>\s*<span>With open loans", text
                )
                overdue_match = re.search(
                    r"<strong>(\d+)</strong>\s*<span>With overdue items", text
                )
                if open_match is None or overdue_match is None:
                    return None
                return int(open_match.group(1)), int(overdue_match.group(1))

            expected = conn.execute(
                """
                SELECT
                  (SELECT COUNT(*) FROM (
                      SELECT m.id FROM members m WHERE EXISTS (
                          SELECT 1 FROM loans l
                          WHERE l.member_id = m.id AND l.returned_on IS NULL))
                  ) AS open_count,
                  (SELECT COUNT(*) FROM (
                      SELECT m.id FROM members m WHERE EXISTS (
                          SELECT 1 FROM loans l
                          WHERE l.member_id = m.id AND l.returned_on IS NULL
                            AND l.due_on < date('now', 'localtime')))
                  ) AS overdue_count
                """
            ).fetchone()
            page1 = tiles("/members?page=1")
            page2 = tiles("/members?page=2")
            none_text = client.get("/members?status=none").get_data(as_text=True)
            ok = (
                page1 is not None
                and page1 == page2
                and page1 == (expected[0], expected[1])
                and "Zzz Loanless" in none_text
            )
            return (
                ok,
                f"tiles page1={page1}, page2={page2}, filtered-set counts="
                f"{(expected[0], expected[1])}, loanless member in status=none: "
                f"{'Zzz Loanless' in none_text}",
            )

        def test_edit_deep_link_page():
            if not page_size:
                return False, "PAGE_SIZE missing (pagination not implemented)"
            book_order = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM books ORDER BY title COLLATE NOCASE, id"
                )
            ]
            target_book = book_order[-1]
            text = client.get(f"/catalog?edit={target_book}").get_data(as_text=True)
            book_ids = page_ids(text, r'href="/catalog/(\d+)"')
            member_order = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM members ORDER BY name COLLATE NOCASE, id"
                )
            ]
            target_member = member_order[-1]
            member_text = client.get(f"/members?edit={target_member}").get_data(as_text=True)
            member_ids = page_ids(member_text, r'href="/members/(\d+)"')
            ok = target_book in book_ids and target_member in member_ids
            return (
                ok,
                f"?edit={target_book} on its page: {target_book in book_ids}; "
                f"?edit={target_member} on its page: {target_member in member_ids}",
            )

        # ------------------------------------------------------------------
        # Portal account admin (librarian creates/resets/removes the
        # student login linked to a member). These records log in for
        # real, so TESTING is off inside each one (the auto-librarian
        # bypass would otherwise mask anon/student refusals) and restored
        # in finally. Passwords are fake fixtures for this throwaway DB.
        # Run order matters: create -> refusals -> reset -> remove.
        # ------------------------------------------------------------------
        PORTAL_MEMBER = 2  # Benjie Cruz: seeded member with no account
        PORTAL_USERNAME = "benjie.cruz"
        PORTAL_PW1 = "temporary-pass-12"
        PORTAL_PW2 = "replacement-pass-9"
        PORTAL_SHORT_PW = "x9!un1que"

        def _portal_token(c, path):
            page = c.get(path)
            match = re.search(
                r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)
            )
            return match.group(1) if match else ""

        def _portal_login(c, username, password):
            # CSRF seam adopted: fetch the session token before posting.
            token = _portal_token(c, "/login")
            return c.post(
                "/login",
                data={
                    "username": username,
                    "password": password,
                    "csrf_token": token,
                },
                follow_redirects=True,
            )

        def _portal_lib_client():
            c = app_module.app.test_client()
            _portal_login(c, "librarian", "library123")
            return c

        def _portal_row(member_id):
            return conn.execute(
                "SELECT id, username, password_hash, role, display_name "
                "FROM users WHERE member_id = ? ORDER BY id LIMIT 1",
                (member_id,),
            ).fetchone()

        def test_portal_admin_refuses_anon_and_student():
            app_module.app.config["TESTING"] = False
            try:
                before = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                anon = app_module.app.test_client()
                anon_get = anon.get(f"/members/{PORTAL_MEMBER}")
                anon_post = anon.post(
                    f"/members/{PORTAL_MEMBER}/portal/create",
                    data={
                        "username": "anontry1",
                        "password": "anon-fixture-12",
                        "confirm_password": "anon-fixture-12",
                        "csrf_token": _portal_token(anon, "/login"),
                    },
                )
                student = app_module.app.test_client()
                _portal_login(student, "student", "student123")
                student_get = student.get("/members")
                with student.session_transaction() as sess:
                    sess["_csrf_token"] = "student-fixture-token"
                student_posts = [
                    student.post(
                        f"/members/{PORTAL_MEMBER}/portal/{action}",
                        data={"csrf_token": "student-fixture-token"},
                    )
                    for action in ("create", "reset", "remove")
                ]
                after = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
                ok = (
                    anon_get.status_code == 302
                    and "/login" in anon_get.headers.get("Location", "")
                    and anon_post.status_code == 302
                    and "/login" in anon_post.headers.get("Location", "")
                    and student_get.status_code == 302
                    and all(r.status_code == 302 for r in student_posts)
                    and after == before
                )
                return ok, (
                    f"anon GET={anon_get.status_code} POST={anon_post.status_code} "
                    f"-> login; student GET={student_get.status_code}, "
                    f"POSTs={[r.status_code for r in student_posts]} -> refused, "
                    f"users {before}->{after}"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_create_happy_path_and_scoped_login():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                page = lib.get(f"/members/{PORTAL_MEMBER}")
                page_text = page.get_data(as_text=True)
                token = _portal_token(lib, f"/members/{PORTAL_MEMBER}")
                created = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/create",
                    data={
                        "username": PORTAL_USERNAME,
                        "password": PORTAL_PW1,
                        "confirm_password": PORTAL_PW1,
                        "csrf_token": token,
                    },
                    follow_redirects=True,
                )
                created_text = created.get_data(as_text=True)
                row = _portal_row(PORTAL_MEMBER)
                row_ok = (
                    row is not None
                    and row["username"] == PORTAL_USERNAME
                    and row["role"] == "student"
                    and row["display_name"] == "Benjie Cruz"
                    and row["password_hash"].startswith("pbkdf2:")
                    and PORTAL_PW1 not in row["password_hash"]
                )
                student = app_module.app.test_client()
                _portal_login(student, PORTAL_USERNAME, PORTAL_PW1)
                loans_text = student.get("/my-loans").get_data(as_text=True)
                own_ok = (
                    "Discrete Mathematics and Its Applications" in loans_text
                    and "Database System Concepts" in loans_text
                )
                other_absent = "Mathematics for Computer Science" not in loans_text
                list_text = lib.get("/members").get_data(as_text=True)
                ok = (
                    "No portal account" in page_text
                    and "Portal account created" in created_text
                    and row_ok
                    and own_ok
                    and other_absent
                    and PORTAL_USERNAME in list_text
                )
                return ok, (
                    f"member {PORTAL_MEMBER} had no account, created "
                    f"{PORTAL_USERNAME} (role/display from member row, hashed); "
                    f"new student sees own loans only on /my-loans; "
                    f"members list shows the username"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_create_refusals_preserve_without_password():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                token = _portal_token(lib, "/members/3")
                dup_pw = "do-not-show-123"
                dup = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "BENJIE.CRUZ",
                        "password": dup_pw,
                        "confirm_password": dup_pw,
                        "csrf_token": token,
                    },
                )
                dup_text = dup.get_data(as_text=True)
                linked = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/create",
                    data={
                        "username": "someoneelse",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                short = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "carla.d",
                        "password": PORTAL_SHORT_PW,
                        "confirm_password": PORTAL_SHORT_PW,
                        "csrf_token": token,
                    },
                )
                short_text = short.get_data(as_text=True)
                mismatch = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "carla.d",
                        "password": "valid-pass-12345",
                        "confirm_password": "valid-pass-99999",
                        "csrf_token": token,
                    },
                )
                linked_text = linked.get_data(as_text=True)
                bad_name = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                spaced = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "bad name",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                long_name = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "x" * 65,
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token,
                    },
                )
                # Locked DB: BEGIN IMMEDIATE fails after the busy timeout;
                # the refusal must stay graceful (200), never a 500 from an
                # unguarded ROLLBACK with no transaction active.
                lock_conn = sqlite3.connect(db_path, isolation_level=None)
                try:
                    lock_conn.execute("BEGIN IMMEDIATE")
                    locked = lib.post(
                        "/members/3/portal/create",
                        data={
                            "username": "carla.d",
                            "password": "valid-fixture-12",
                            "confirm_password": "valid-fixture-12",
                            "csrf_token": token,
                        },
                    )
                finally:
                    if lock_conn.in_transaction:
                        lock_conn.execute("ROLLBACK")
                    lock_conn.close()
                locked_ok = (
                    locked.status_code == 200
                    and "database rejected" in locked.get_data(as_text=True)
                )
                ok = (
                    "already taken" in dup_text
                    and 'value="BENJIE.CRUZ"' in dup_text
                    and dup_pw not in dup_text
                    and "already has a portal account" in linked_text
                    and "someoneelse" in linked_text
                    and "at least 12" in short_text
                    and 'value="carla.d"' in short_text
                    and PORTAL_SHORT_PW not in short_text
                    and "do not match" in mismatch.get_data(as_text=True)
                    and "username is required" in bad_name.get_data(as_text=True)
                    and "cannot contain spaces" in spaced.get_data(as_text=True)
                    and "at most 64" in long_name.get_data(as_text=True)
                    and locked_ok
                    and _portal_row(3) is None
                )
                return ok, (
                    "duplicate (case-insensitive), already-linked (attempted "
                    "username named in refusal), empty/spaced/over-64 username, "
                    "short, mismatched and locked-DB creates refused gracefully; "
                    "username preserved, typed passwords absent, none created"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_reset_old_fails_new_works():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                token = _portal_token(lib, f"/members/{PORTAL_MEMBER}")
                before_hash = _portal_row(PORTAL_MEMBER)["password_hash"]
                short = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/reset",
                    data={
                        "password": PORTAL_SHORT_PW,
                        "confirm_password": PORTAL_SHORT_PW,
                        "csrf_token": token,
                    },
                )
                short_ok = (
                    "at least 12" in short.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER)["password_hash"] == before_hash
                )
                reuse = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/reset",
                    data={
                        "password": PORTAL_PW1,
                        "confirm_password": PORTAL_PW1,
                        "csrf_token": token,
                    },
                )
                reuse_ok = (
                    "must differ" in reuse.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER)["password_hash"] == before_hash
                )
                reset = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/reset",
                    data={
                        "password": PORTAL_PW2,
                        "confirm_password": PORTAL_PW2,
                        "csrf_token": token,
                    },
                    follow_redirects=True,
                )
                reset_ok = (
                    "Temporary password reset" in reset.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER)["password_hash"] != before_hash
                )
                old_client = app_module.app.test_client()
                old_login = _portal_login(old_client, PORTAL_USERNAME, PORTAL_PW1)
                old_fails = "Invalid username or password" in old_login.get_data(
                    as_text=True
                )
                new_client = app_module.app.test_client()
                _portal_login(new_client, PORTAL_USERNAME, PORTAL_PW2)
                new_text = new_client.get("/my-loans").get_data(as_text=True)
                new_works = "Database System Concepts" in new_text
                ok = short_ok and reuse_ok and reset_ok and old_fails and new_works
                return ok, (
                    "short and reused resets refused (hash unchanged); valid "
                    "reset: old password rejected at login, new one reaches "
                    "the member's own loans"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_remove_keeps_member_and_loans():
            app_module.app.config["TESTING"] = False
            try:
                loans_before = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE member_id = ?",
                    (PORTAL_MEMBER,),
                ).fetchone()[0]
                lib = _portal_lib_client()
                token = _portal_token(lib, f"/members/{PORTAL_MEMBER}")
                removed = lib.post(
                    f"/members/{PORTAL_MEMBER}/portal/remove",
                    data={"csrf_token": token},
                    follow_redirects=True,
                )
                member_row = conn.execute(
                    "SELECT id, name FROM members WHERE id = ?",
                    (PORTAL_MEMBER,),
                ).fetchone()
                loans_after = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE member_id = ?",
                    (PORTAL_MEMBER,),
                ).fetchone()[0]
                gone_client = app_module.app.test_client()
                gone_login = _portal_login(gone_client, PORTAL_USERNAME, PORTAL_PW2)
                ok = (
                    "Removed the portal account" in removed.get_data(as_text=True)
                    and _portal_row(PORTAL_MEMBER) is None
                    and member_row is not None
                    and member_row["name"] == "Benjie Cruz"
                    and loans_after == loans_before
                    and "Invalid username or password" in gone_login.get_data(
                        as_text=True
                    )
                )
                return ok, (
                    f"account deleted and its login fails; member row intact, "
                    f"loans for member {PORTAL_MEMBER} stayed {loans_before}"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_remove_guards_and_link_evidence():
            from werkzeug.security import generate_password_hash

            app_module.app.config["TESTING"] = False
            try:
                # Seeded accounts only: earlier merged records legitimately
                # add unlinked fixture students to this shared DB.
                unlinked_roles = [
                    row[0]
                    for row in conn.execute(
                        "SELECT role FROM users WHERE member_id IS NULL "
                        "AND username IN ('librarian', 'student') ORDER BY id"
                    )
                ]
                # Evidence for skipping link UI: the only unlinked seeded
                # user is the librarian; no unlinked student account exists
                # to link (remove deletes the row, it never unlinks).
                # Precondition: seeded entry points create member 1 before
                # the support schema, so the seeded student starts linked;
                # a database seeded without member 1 would leave it
                # unlinked with no UI remedy — accepted on this branch.
                evidence_ok = unlinked_roles == ["librarian"]
                conn.execute(
                    "INSERT INTO users (username, password_hash, role, "
                    "member_id, display_name) VALUES (?, ?, 'librarian', 3, "
                    "'Second Librarian')",
                    (
                        "librarian2",
                        generate_password_hash(
                            "second-fixture-12", method="pbkdf2:sha256"
                        ),
                    ),
                )
                lib = _portal_lib_client()
                # Token from a student-account page: the librarian-linked
                # member 3 card renders no forms (asserted below).
                token3 = _portal_token(lib, "/members/1")
                page3_text = lib.get("/members/3").get_data(as_text=True)
                ui_ok = (
                    "Reset temporary password" not in page3_text
                    and "Remove portal account" not in page3_text
                    and "not changed from a member record" in page3_text
                )
                librarian_try = lib.post(
                    "/members/3/portal/remove", data={"csrf_token": token3}
                )
                librarian_reset = lib.post(
                    "/members/3/portal/reset",
                    data={
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                        "csrf_token": token3,
                    },
                )
                librarian_ok = (
                    "staff accounts are not removed"
                    in librarian_try.get_data(as_text=True)
                    and "student portal accounts only"
                    in librarian_reset.get_data(as_text=True)
                    and _portal_row(3)["username"] == "librarian2"
                )
                conn.execute("DELETE FROM users WHERE username = 'librarian2'")
                conn.execute(
                    "UPDATE users SET member_id = 4 WHERE username = 'librarian'"
                )
                librarian_count = conn.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'librarian'"
                ).fetchone()[0]
                token4 = _portal_token(lib, "/members/1")
                self_try = lib.post(
                    "/members/4/portal/remove", data={"csrf_token": token4}
                )
                self_ok = (
                    "your own account" in self_try.get_data(as_text=True)
                    and conn.execute(
                        "SELECT COUNT(*) FROM users WHERE username = 'librarian'"
                    ).fetchone()[0]
                    == 1
                )
                conn.execute(
                    "UPDATE users SET member_id = NULL WHERE username = 'librarian'"
                )
                ok = (
                    evidence_ok
                    and ui_ok
                    and librarian_ok
                    and self_ok
                    and librarian_count == 1
                )
                return ok, (
                    f"unlinked seeded roles={unlinked_roles} (no unlinked "
                    f"student to link); librarian card shows no reset/remove "
                    f"forms and direct POSTs are refused; sole librarian "
                    f"(count={librarian_count}) self-removal refused, remains"
                )
            finally:
                app_module.app.config["TESTING"] = True

        def test_portal_tokenless_posts_are_400():
            app_module.app.config["TESTING"] = False
            try:
                lib = _portal_lib_client()
                _portal_token(lib, "/members/3")  # session holds a token;
                # the POSTs below simply omit the field.
                create = lib.post(
                    "/members/3/portal/create",
                    data={
                        "username": "carla.d",
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                    },
                )
                reset = lib.post(
                    "/members/1/portal/reset",
                    data={
                        "password": "valid-fixture-12",
                        "confirm_password": "valid-fixture-12",
                    },
                )
                remove = lib.post("/members/1/portal/remove", data={})
                ok = (
                    create.status_code == 400
                    and reset.status_code == 400
                    and remove.status_code == 400
                    and _portal_row(3) is None
                    and _portal_row(1) is not None
                )
                return ok, (
                    f"tokenless create={create.status_code}, "
                    f"reset={reset.status_code}, remove={remove.status_code}; "
                    f"no account created, reset, or removed"
                )
            finally:
                app_module.app.config["TESTING"] = True

        # ------------------------------------------------------------------
        # Holds (Decision D3: FIFO queue per title, 7-day pickup, max 3)
        # ------------------------------------------------------------------
        today_iso = date.today().isoformat()
        in_seven_days = (date.today() + timedelta(days=7)).isoformat()

        # Members 2 and 3 intentionally skipped here: this setup runs
        # before the portal-admin records, which need member 2 (hero)
        # and member 3 (refusals/guards cards) account-free. Those
        # actors are created lazily by actor_client below.
        for member_id in range(4, 10):
            exists = conn.execute(
                "SELECT 1 FROM users WHERE member_id = ?", (member_id,)
            ).fetchone()
            if exists is None:
                conn.execute(
                    """
                    INSERT INTO users
                        (username, password_hash, role, member_id, display_name)
                    VALUES (?, ?, 'student', ?, ?)
                    """,
                    (
                        f"member{member_id:02d}",
                        generate_password_hash(
                            "student123", method="pbkdf2:sha256"
                        ),
                        member_id,
                        f"Member {member_id}",
                    ),
                )

        def actor_client(member_id=None, librarian=False):
            actor = app_module.app.test_client()
            if librarian:
                row = conn.execute(
                    "SELECT id FROM users WHERE role = 'librarian' ORDER BY id"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM users WHERE member_id = ?", (member_id,)
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO users
                            (username, password_hash, role, member_id, display_name)
                        VALUES (?, ?, 'student', ?, ?)
                        """,
                        (
                            f"member{member_id:02d}",
                            generate_password_hash(
                                "student123", method="pbkdf2:sha256"
                            ),
                            member_id,
                            f"Member {member_id}",
                        ),
                    )
                    row = conn.execute(
                        "SELECT id FROM users WHERE member_id = ?", (member_id,)
                    ).fetchone()
            with actor.session_transaction() as sess:
                sess.clear()
                sess["user_id"] = row[0]
                sess["permanent"] = True
            return actor

        def prime_csrf(actor, url):
            actor.get(url)
            with actor.session_transaction() as sess:
                return sess.get("_csrf_token", "")

        def active_hold(member_id, book_id):
            return conn.execute(
                """
                SELECT * FROM holds
                WHERE member_id = ? AND book_id = ?
                  AND status IN ('queued', 'ready')
                ORDER BY id DESC LIMIT 1
                """,
                (member_id, book_id),
            ).fetchone()

        def hold_status(member_id, book_id):
            row = active_hold(member_id, book_id)
            return row["status"] if row is not None else None

        def copy_status(copy_id):
            return conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]

        def place_hold(actor, book_id, member_id=None, prime_url=None):
            token = prime_csrf(actor, prime_url or f"/catalog/{book_id}")
            data = {
                "book_id": book_id,
                "csrf_token": token,
                "next": f"/catalog/{book_id}",
            }
            if member_id is not None:
                data["member_id"] = member_id
            return actor.post("/holds", data=data, follow_redirects=True)

        def test_seeded_zero_holds():
            seeded = conn.execute("SELECT COUNT(*) FROM holds").fetchone()[0]
            fresh_path = Path(temp_dir) / "fresh-holds.db"
            seed.seed_database(fresh_path, verbose=False, scale=seed_data.SMALL)
            fresh = sqlite3.connect(fresh_path)
            try:
                fresh_count = fresh.execute(
                    "SELECT COUNT(*) FROM holds"
                ).fetchone()[0]
                copies_sql = fresh.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'copies'"
                ).fetchone()[0]
            finally:
                fresh.close()
            ok = seeded == 0 and fresh_count == 0 and "'held'" in copies_sql
            return ok, (
                f"seeded holds={seeded}, fresh holds={fresh_count}, "
                f"copies CHECK accepts held={chr(39) + 'held' + chr(39) in copies_sql}"
            )

        def test_place_hold_happy():
            actor = actor_client(member_id=1)
            response = place_hold(actor, 2)
            text = response.get_data(as_text=True)
            hold = active_hold(1, 2)
            queue = app_module.hold_queue(conn, 2)
            ok = (
                "Hold placed" in text
                and hold is not None
                and hold["status"] == "queued"
                and hold["copy_id"] is None
                and hold["placed_on"] == today_iso
                and len(queue) == 1
                and queue[0]["position"] == 1
            )
            return ok, (
                f"M01 hold on B02: status={hold['status'] if hold else None}, "
                f"copy_id={hold['copy_id'] if hold else None}, queue={len(queue)}"
            )

        def test_duplicate_hold_refused():
            actor = actor_client(member_id=1)
            response = place_hold(actor, 2)
            text = response.get_data(as_text=True)
            count = conn.execute(
                """
                SELECT COUNT(*) FROM holds
                WHERE member_id = 1 AND book_id = 2
                  AND status IN ('queued', 'ready')
                """
            ).fetchone()[0]
            ok = "already has an active hold" in text and count == 1
            return ok, f"duplicate refused, active M01/B02 holds={count}"

        def test_student_place_for_other_refused():
            actor = actor_client(member_id=3)
            response = place_hold(actor, 2, member_id=1)
            text = response.get_data(as_text=True)
            ok = (
                "only place holds for themselves" in text
                and active_hold(3, 2) is None
            )
            return ok, "M03 placing for M01 refused, no M03/B02 hold created"

        def test_return_makes_first_ready():
            second = actor_client(member_id=2)
            place_hold(second, 2)
            loan = conn.execute(
                "SELECT id FROM loans WHERE copy_id = 4 AND returned_on IS NULL"
            ).fetchone()
            response = csrf_post(client, "/return", {"loan_id": loan[0]})
            text = response.get_data(as_text=True)
            first = conn.execute(
                "SELECT * FROM holds WHERE member_id = 1 AND book_id = 2"
            ).fetchone()
            ok = (
                "on hold at the desk for Alicia Ramos" in text
                and first["status"] == "ready"
                and first["copy_id"] == 4
                and first["ready_on"] == today_iso
                and first["expires_on"] == in_seven_days
                and hold_status(2, 2) == "queued"
                and conn.execute(
                    "SELECT copy_id FROM holds WHERE member_id = 2 AND book_id = 2"
                ).fetchone()[0] is None
                and copy_status(4) == "held"
            )
            return ok, (
                f"return A0004: M01 ready copy={first['copy_id']} "
                f"expires={first['expires_on']} (today+7={in_seven_days}), "
                f"M02={hold_status(2, 2)}, copy status={copy_status(4)}"
            )

        def test_nonholder_borrow_refused():
            desk = actor_client(librarian=True)
            response = csrf_post(
                desk, "/borrow",
                {"member_id": 3, "copy_id": 4, "days": 14},
            )
            text = response.get_data(as_text=True)
            loan = conn.execute(
                """
                SELECT 1 FROM loans
                WHERE copy_id = 4 AND member_id = 3 AND returned_on IS NULL
                """
            ).fetchone()
            ok = (
                "on hold for another member" in text
                and loan is None
                and copy_status(4) == "held"
                and hold_status(1, 2) == "ready"
            )
            return ok, (
                f"M03 borrow of held A0004 refused, no loan, "
                f"copy={copy_status(4)}, M01 hold={hold_status(1, 2)}"
            )

        def test_holder_borrows_fulfilled():
            # Loan limits merged ahead may block member 1 (seeded overdue
            # loans / fines assessed by earlier records): clear blockers
            # directly so this record isolates pickup fulfillment.
            conn.execute(
                "UPDATE copies SET status = 'available' WHERE id IN "
                "(SELECT copy_id FROM loans WHERE member_id = 1 "
                "AND returned_on IS NULL AND due_on < date('now', 'localtime'))"
            )
            conn.execute(
                "UPDATE loans SET returned_on = date('now', 'localtime') "
                "WHERE member_id = 1 AND returned_on IS NULL "
                "AND due_on < date('now', 'localtime')"
            )
            conn.execute(
                "DELETE FROM fine_transactions WHERE fine_id IN "
                "(SELECT id FROM fines WHERE member_id = 1)"
            )
            conn.execute("DELETE FROM fines WHERE member_id = 1")
            desk = actor_client(librarian=True)
            response = csrf_post(
                desk, "/borrow",
                {"member_id": 1, "copy_id": 4, "days": 14},
            )
            text = response.get_data(as_text=True)
            hold = conn.execute(
                "SELECT status FROM holds WHERE member_id = 1 AND book_id = 2"
            ).fetchone()
            loan = conn.execute(
                """
                SELECT 1 FROM loans
                WHERE copy_id = 4 AND member_id = 1 AND returned_on IS NULL
                """
            ).fetchone()
            ok = (
                "Borrowed" in text
                and hold[0] == "fulfilled"
                and loan is not None
                and copy_status(4) == "on_loan"
            )
            return ok, (
                f"M01 borrows held A0004: hold={hold[0]}, "
                f"copy={copy_status(4)}, loan created={loan is not None}"
            )

        def test_expiry_passes_to_next():
            place_hold(actor_client(member_id=4), 11)
            place_hold(actor_client(member_id=5), 11)
            loan = conn.execute(
                "SELECT id FROM loans WHERE copy_id = 31 AND returned_on IS NULL"
            ).fetchone()
            desk = actor_client(librarian=True)
            csrf_post(desk, "/return", {"loan_id": loan[0]})
            ready_first = conn.execute(
                "SELECT * FROM holds WHERE member_id = 4 AND book_id = 11"
            ).fetchone()
            if ready_first["status"] != "ready" or ready_first["copy_id"] != 31:
                return False, f"setup failed: M04 hold={dict(ready_first)}"
            yesterday = (date.today() - timedelta(days=1)).isoformat()
            conn.execute(
                "UPDATE holds SET expires_on = ? WHERE member_id = 4 "
                "AND book_id = 11",
                (yesterday,),
            )
            desk.get("/catalog/11")  # lazy expiry runs on this read
            first = conn.execute(
                "SELECT status FROM holds WHERE member_id = 4 AND book_id = 11"
            ).fetchone()
            second = conn.execute(
                "SELECT * FROM holds WHERE member_id = 5 AND book_id = 11"
            ).fetchone()
            ok = (
                first[0] == "expired"
                and second["status"] == "ready"
                and second["copy_id"] == 31
                and second["ready_on"] == today_iso
                and second["expires_on"] == in_seven_days
                and copy_status(31) == "held"
            )
            return ok, (
                f"expiry: M04={first[0]}, M05={second['status']} "
                f"copy={second['copy_id']} new window {second['ready_on']}.."
                f"{second['expires_on']}, copy31={copy_status(31)}"
            )

        def test_cancel_own_frees_copy():
            actor = actor_client(member_id=5)
            hold = conn.execute(
                "SELECT id FROM holds WHERE member_id = 5 AND book_id = 11"
            ).fetchone()
            token = prime_csrf(actor, "/my-loans")
            response = actor.post(
                f"/holds/{hold[0]}/cancel",
                data={"csrf_token": token, "next": "/my-loans"},
                follow_redirects=True,
            )
            text = response.get_data(as_text=True)
            status = conn.execute(
                "SELECT status FROM holds WHERE id = ?", (hold[0],)
            ).fetchone()[0]
            ok = (
                "Cancelled the hold" in text
                and status == "cancelled"
                and copy_status(31) == "available"
            )
            return ok, (
                f"M05 cancels ready hold: status={status}, "
                f"copy31 back to {copy_status(31)}"
            )

        def test_cancel_other_refused_librarian_any():
            desk = actor_client(librarian=True)
            place_hold(desk, 12, member_id=6)
            placed = active_hold(6, 12)
            if placed is None or placed["status"] != "queued":
                return False, "setup failed: librarian desk place for M06"
            hold_id = placed["id"]
            other = actor_client(member_id=7)
            token = prime_csrf(other, "/my-loans")
            refused = other.post(
                f"/holds/{hold_id}/cancel",
                data={"csrf_token": token, "next": "/my-loans"},
                follow_redirects=True,
            )
            refused_text = refused.get_data(as_text=True)
            mid_status = conn.execute(
                "SELECT status FROM holds WHERE id = ?", (hold_id,)
            ).fetchone()[0]
            token = prime_csrf(desk, "/catalog/12")
            desk.post(
                f"/holds/{hold_id}/cancel",
                data={
                    "csrf_token": token,
                    "next": "/catalog/12",
                },
                follow_redirects=True,
            )
            final_status = conn.execute(
                "SELECT status FROM holds WHERE id = ?", (hold_id,)
            ).fetchone()[0]
            ok = (
                "belongs to another member" in refused_text
                and mid_status == "queued"
                and final_status == "cancelled"
            )
            return ok, (
                f"desk place for M06 queued; M07 cancel refused "
                f"(still {mid_status}); librarian cancel -> {final_status}"
            )

        def test_fourth_active_hold_refused():
            actor = actor_client(member_id=7)
            for book_id in (1, 12, 13):
                place_hold(actor, book_id)
            before = conn.execute(
                """
                SELECT COUNT(*) FROM holds
                WHERE member_id = 7 AND status IN ('queued', 'ready')
                """
            ).fetchone()[0]
            response = place_hold(actor, 11)
            text = response.get_data(as_text=True)
            ok = (
                before == 3
                and "3 active holds (the maximum)" in text
                and active_hold(7, 11) is None
            )
            return ok, (
                f"M07 has {before} active; 4th on B11 refused, "
                f"B11 hold={active_hold(7, 11)}"
            )

        def test_hold_on_current_loan_refused():
            actor = actor_client(member_id=8)
            response = place_hold(actor, 3)
            text = response.get_data(as_text=True)
            ok = (
                "already has" in text
                and "on loan" in text
                and active_hold(8, 3) is None
            )
            return ok, "M08 holds B03 copy A0007; hold on B03 refused, no row"

        def test_hold_anonymous_redirects():
            was_testing = app_module.app.config.get("TESTING")
            app_module.app.config["TESTING"] = False
            try:
                anon = app_module.app.test_client()
                # Real token first: the global CSRF guard now runs before
                # auth, so a bogus-token anon POST would die 400 instead
                # of reaching the login redirect this record asserts.
                anon_token = prime_csrf(anon, "/login")
                response = anon.post(
                    "/holds",
                    data={"book_id": 2, "csrf_token": anon_token},
                    follow_redirects=False,
                )
            finally:
                app_module.app.config["TESTING"] = was_testing
            location = response.headers.get("Location", "")
            ok = (
                response.status_code == 302
                and "/login" in location
                and "next=/holds" in location
            )
            return ok, f"anonymous POST /holds -> {response.status_code} {location}"

        def test_hold_tokenless_400():
            actor = actor_client(member_id=1)
            prime_csrf(actor, "/catalog/14")
            before = conn.execute(
                "SELECT COUNT(*) FROM holds WHERE member_id = 1 AND book_id = 14"
            ).fetchone()[0]
            response = actor.post(
                "/holds",
                data={"book_id": 14, "next": "/catalog/14"},
                follow_redirects=False,
            )
            after = conn.execute(
                "SELECT COUNT(*) FROM holds WHERE member_id = 1 AND book_id = 14"
            ).fetchone()[0]
            ok = response.status_code == 400 and before == after == 0
            return ok, (
                f"tokenless POST /holds -> {response.status_code}, "
                f"M01/B14 holds {before}->{after}"
            )

        def test_active_hold_predicate_truth_table():
            cases = []
            inserted = []

            def fixture(member_id, book_id, copy_id, status):
                cursor = conn.execute(
                    """
                    INSERT INTO holds
                        (member_id, book_id, copy_id, status, placed_on,
                         ready_on, expires_on)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        member_id,
                        book_id,
                        copy_id,
                        status,
                        today_iso,
                        today_iso if status == "ready" else None,
                        in_seven_days if status == "ready" else None,
                    ),
                )
                inserted.append(cursor.lastrowid)

            def predicate():
                return app_module.active_hold_by_another_member(
                    conn, 10, 20, 49
                )

            try:
                fixture(13, 20, None, "queued")
                cases.append(("other queued on title blocks", predicate() is True))
                conn.execute(
                    "DELETE FROM holds WHERE id = ?", (inserted.pop(),)
                )
                fixture(13, 20, 49, "ready")
                cases.append(("other ready on copy blocks", predicate() is True))
                conn.execute(
                    "DELETE FROM holds WHERE id = ?", (inserted.pop(),)
                )
                fixture(10, 20, None, "queued")
                cases.append(("own queued does not block", predicate() is False))
                conn.execute(
                    "DELETE FROM holds WHERE id = ?", (inserted.pop(),)
                )
                for status in ("cancelled", "fulfilled", "expired"):
                    fixture(13, 20, 49, status)
                    cases.append(
                        (f"other {status} does not block", predicate() is False)
                    )
                    conn.execute(
                        "DELETE FROM holds WHERE id = ?", (inserted.pop(),)
                    )
                fixture(13, 21, None, "queued")
                cases.append(("other title does not block", predicate() is False))
            finally:
                for hold_id in inserted:
                    conn.execute("DELETE FROM holds WHERE id = ?", (hold_id,))
            ok = all(passed_case for _name, passed_case in cases)
            detail = "; ".join(
                f"{name}: {'ok' if passed_case else 'WRONG'}"
                for name, passed_case in cases
            )
            return ok, detail

        def test_legacy_db_migrates_holds():
            legacy_path = Path(temp_dir) / "legacy-holds.db"
            legacy = sqlite3.connect(legacy_path, isolation_level=None)
            try:
                legacy.executescript(
                    """
                    CREATE TABLE books (
                        id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                        author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE,
                        category TEXT NOT NULL);
                    CREATE TABLE copies (
                        id INTEGER PRIMARY KEY,
                        book_id INTEGER NOT NULL REFERENCES books(id),
                        accession_no TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL
                            CHECK (status IN ('available', 'on_loan')));
                    CREATE TABLE members (
                        id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                        course TEXT NOT NULL, year_level INTEGER NOT NULL);
                    CREATE TABLE loans (
                        id INTEGER PRIMARY KEY, copy_id INTEGER NOT NULL,
                        member_id INTEGER NOT NULL, borrowed_on TEXT NOT NULL,
                        due_on TEXT NOT NULL, returned_on TEXT);
                    INSERT INTO books VALUES (1, 'Old Title', 'An Author',
                        '9780000000001', 'Legacy');
                    INSERT INTO copies VALUES (1, 1, 'A0001', 'available');
                    INSERT INTO members VALUES (1, 'Legacy Member',
                        'BS Computer Science', 1);
                    """
                )
                seed.ensure_support_schema(legacy)
                seed.ensure_support_schema(legacy)  # idempotent second run
                holds_table = legacy.execute(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'holds'"
                ).fetchone()
                copies_sql = legacy.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'copies'"
                ).fetchone()[0]
                legacy.execute(
                    "UPDATE copies SET status = 'held' WHERE id = 1"
                )
                held_ok = legacy.execute(
                    "SELECT status, accession_no FROM copies WHERE id = 1"
                ).fetchone() == ("held", "A0001")
                holds_count = legacy.execute(
                    "SELECT COUNT(*) FROM holds"
                ).fetchone()[0]
            finally:
                legacy.close()
            ok = (
                holds_table is not None
                and "'held'" in copies_sql
                and held_ok
                and holds_count == 0
            )
            return ok, (
                f"legacy DB: holds table={holds_table is not None}, "
                f"held accepted={held_ok}, rows preserved, holds={holds_count}"
            )

        def test_ready_elsewhere_borrow_refused():
            place_hold(actor_client(member_id=9), 14)
            ready = active_hold(9, 14)
            if ready is None or ready["status"] != "ready":
                return False, f"setup failed: M09 B14 hold={dict(ready) if ready else None}"
            desk = actor_client(librarian=True)
            csrf_post(desk, "/catalog/14/copies", {"copies": 1})
            other_copy = conn.execute(
                "SELECT id FROM copies WHERE book_id = 14 ORDER BY id DESC "
                "LIMIT 1"
            ).fetchone()[0]
            response = csrf_post(
                desk, "/borrow",
                {"member_id": 9, "copy_id": other_copy, "days": 14},
            )
            text = response.get_data(as_text=True)
            loan = conn.execute(
                """
                SELECT 1 FROM loans
                WHERE copy_id = ? AND member_id = 9 AND returned_on IS NULL
                """,
                (other_copy,),
            ).fetchone()
            ok = (
                "ready for pickup" in text
                and loan is None
                and active_hold(9, 14)["status"] == "ready"
                and active_hold(9, 14)["copy_id"] == ready["copy_id"]
            )
            return ok, (
                f"M09 has copy {ready['copy_id']} ready; borrowing other "
                f"copy {other_copy} refused, no loan, hold intact"
            )

        def test_delete_book_removes_holds():
            desk = actor_client(librarian=True)
            csrf_post(
                desk, "/catalog/add",
                {
                    "title": "Holds Delete Probe",
                    "author": "Probe Author",
                    "isbn": "9789999999999",
                    "category": "Proofs",
                    "copies": 1,
                },
            )
            book_id = conn.execute(
                "SELECT id FROM books WHERE isbn = '9789999999999'"
            ).fetchone()[0]
            place_hold(actor_client(member_id=4), book_id)
            if active_hold(4, book_id) is None:
                return False, "setup failed: no hold on probe book"
            response = csrf_post(desk, f"/catalog/{book_id}/delete", {})
            text = response.get_data(as_text=True)
            gone = (
                conn.execute(
                    "SELECT COUNT(*) FROM books WHERE id = ?", (book_id,)
                ).fetchone()[0]
                == 0
                and conn.execute(
                    "SELECT COUNT(*) FROM copies WHERE book_id = ?", (book_id,)
                ).fetchone()[0]
                == 0
                and conn.execute(
                    "SELECT COUNT(*) FROM holds WHERE book_id = ?", (book_id,)
                ).fetchone()[0]
                == 0
            )
            ok = "Removed" in text and gone
            return ok, f"book delete with holds: removed flash={'Removed' in text}, rows gone={gone}"

        def test_delete_member_holds_lifecycle():
            desk = actor_client(librarian=True)
            csrf_post(
                desk, "/members/add",
                {
                    "name": "Delete Probe",
                    "course": "BS Computer Science",
                    "year_level": 2,
                },
            )
            probe_id = conn.execute(
                "SELECT id FROM members WHERE name = 'Delete Probe'"
            ).fetchone()[0]
            place_hold(desk, 15, member_id=probe_id)
            hold = active_hold(probe_id, 15)
            if hold is None:
                return False, "setup failed: no desk hold for probe member"
            refused = csrf_post(desk, f"/members/{probe_id}/delete", {})
            refused_text = refused.get_data(as_text=True)
            still_there = conn.execute(
                "SELECT COUNT(*) FROM members WHERE id = ?", (probe_id,)
            ).fetchone()[0]
            token = prime_csrf(desk, "/catalog/15")
            desk.post(
                f"/holds/{hold['id']}/cancel",
                data={"csrf_token": token, "next": "/catalog/15"},
                follow_redirects=True,
            )
            removed = csrf_post(desk, f"/members/{probe_id}/delete", {})
            removed_text = removed.get_data(as_text=True)
            ok = (
                "active hold" in refused_text
                and still_there == 1
                and "Removed member Delete Probe" in removed_text
                and conn.execute(
                    "SELECT COUNT(*) FROM members WHERE id = ?", (probe_id,)
                ).fetchone()[0]
                == 0
                and conn.execute(
                    "SELECT COUNT(*) FROM holds WHERE member_id = ?",
                    (probe_id,),
                ).fetchone()[0]
                == 0
                and copy_status(40) == "available"
            )
            return ok, (
                f"member delete: active hold refused={still_there == 1}, "
                f"after cancel removed={'Removed member' in removed_text}, "
                f"copy40={copy_status(40)}"
            )

        # ------------------------------------------------------------------
        # Fines ledger: 3 grace days free, then fine_per_day, cap 10 days.
        # Rate snapshot: seeded fine_per_day is 5.00 (500 cents).
        # ------------------------------------------------------------------
        fine_state: dict = {}
        today = date.today()

        def _return_case(days_late: int, member_id: int | None = None, exclude_member: int | None = None):
            clause = "WHERE returned_on IS NULL"
            params: list = []
            if member_id is not None:
                clause += " AND member_id = ?"
                params.append(member_id)
            if exclude_member is not None:
                clause += " AND member_id <> ?"
                params.append(exclude_member)
            loan = conn.execute(
                f"SELECT id, member_id FROM loans {clause} ORDER BY id LIMIT 1",
                params,
            ).fetchone()
            if loan is None:
                return None, ""
            due_on = today - timedelta(days=days_late)
            conn.execute(
                "UPDATE loans SET due_on = ?, borrowed_on = ? WHERE id = ?",
                (
                    due_on.isoformat(),
                    (due_on - timedelta(days=14)).isoformat(),
                    loan["id"],
                ),
            )
            page = csrf_post(
                client, "/return",
                {"loan_id": loan["id"], "member_id": loan["member_id"]},
            )
            return loan["id"], page.get_data(as_text=True)

        def _fine(loan_id):
            return conn.execute(
                "SELECT * FROM fines WHERE loan_id = ?", (loan_id,)
            ).fetchone()

        def _tx_count(fine_id):
            return conn.execute(
                "SELECT COUNT(*) FROM fine_transactions WHERE fine_id = ?",
                (fine_id,),
            ).fetchone()[0]

        def _fine_balance(fine_id):
            row = conn.execute(
                """
                SELECT f.assessed_cents - COALESCE(SUM(t.amount_cents), 0) AS bal
                FROM fines f
                LEFT JOIN fine_transactions t ON t.fine_id = f.id
                WHERE f.id = ? GROUP BY f.id
                """,
                (fine_id,),
            ).fetchone()
            return None if row is None else row["bal"]

        def _csrf_for(member_id):
            page = client.get(f"/members/{member_id}")
            match = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))
            return match.group(1) if match else ""

        def test_fines_seeded_zero():
            # Fresh seeded DB only: earlier merged records legitimately
            # assess fines on this shared DB by returning overdue loans.
            fresh_path = Path(temp_dir) / "fresh-fines.db"
            seed.seed_database(fresh_path, verbose=False, scale=seed_data.SMALL)
            fresh = sqlite3.connect(fresh_path)
            try:
                count = fresh.execute(
                    "SELECT COUNT(*) FROM fines"
                ).fetchone()[0]
            finally:
                fresh.close()
            return count == 0, f"fresh seeded fines={count} (no retroactive fines)"

        def test_fine_grace_no_fine():
            loan_id, text = _return_case(3, exclude_member=1)
            ok = loan_id is not None and _fine(loan_id) is None and "Returned" in text
            return ok, "due+3d -> no fine row"

        def test_fine_plus4_one_day():
            loan_id, text = _return_case(4, member_id=1)
            fine = _fine(loan_id) if loan_id else None
            fine_state["plus4"] = fine
            ok = (
                fine is not None
                and fine["assessed_cents"] == 500
                and fine["billable_days"] == 1
                and fine["rate_cents"] == 500
                and "Fine assessed: 5.00" in text
            )
            return ok, "due+4d -> 1 billable day x 5.00 = 500 cents"

        def test_fine_rate_snapshot():
            fine = fine_state.get("plus4")
            conn.execute(
                "UPDATE settings SET value = '99.00' WHERE key = 'fine_per_day'"
            )
            after = _fine(fine["loan_id"])
            conn.execute(
                "UPDATE settings SET value = '5.00' WHERE key = 'fine_per_day'"
            )
            ok = after is not None and after["assessed_cents"] == 500 and after["rate_cents"] == 500
            # Corrupt stored rate must degrade to 0, never crash the return.
            conn.execute(
                "UPDATE settings SET value = 'nan' WHERE key = 'fine_per_day'"
            )
            nan_loan, nan_text = _return_case(0)
            conn.execute(
                "UPDATE settings SET value = '5.00' WHERE key = 'fine_per_day'"
            )
            ok = ok and nan_loan is not None and "Returned" in nan_text
            conn.execute(
                "UPDATE settings SET value = '1e1000000' WHERE key = 'fine_per_day'"
            )
            huge_loan, huge_text = _return_case(0)
            conn.execute(
                "UPDATE settings SET value = '5.00' WHERE key = 'fine_per_day'"
            )
            ok = ok and huge_loan is not None and "Returned" in huge_text
            return ok, "rate 99.00/nan/1e1000000 after assessment; assessed stays 500c, returns survive"

        def test_fine_cap40():
            loan_id, _text = _return_case(40)
            fine = _fine(loan_id) if loan_id else None
            fine_state["cap"] = fine
            ok = (
                fine is not None
                and fine["assessed_cents"] == 5000
                and fine["billable_days"] == 37
            )
            return ok, "due+40d -> 37 billable days, capped at 10 x 500c = 5000c"

        def test_fine_ontime_none():
            loan_id, _text = _return_case(0)
            ok = loan_id is not None and _fine(loan_id) is None
            return ok, "on-time return -> no fine row"

        def test_fine_renewed_then_late():
            # Simulate a renewal already applied: stored due_on is extended,
            # loan returned 5 days after that extended date.
            loan_id, _text = _return_case(5)
            fine = _fine(loan_id) if loan_id else None
            ok = (
                fine is not None
                and fine["assessed_cents"] == 1000
                and fine["billable_days"] == 2
            )
            return ok, "renewed due_on, returned due+5d -> 2 billable x 500c = 1000c"

        def test_fine_partial_payment():
            fine = fine_state["plus4"]
            # Member SQL total before paying (earlier records may have
            # assessed this member other fines in campaign order).
            sql_before = conn.execute(
                """
                SELECT COALESCE(SUM(balance), 0) FROM (
                    SELECT f.assessed_cents - COALESCE(SUM(t.amount_cents), 0) AS balance
                    FROM fines f LEFT JOIN fine_transactions t ON t.fine_id = f.id
                    WHERE f.member_id = ? GROUP BY f.id)
                """,
                (fine["member_id"],),
            ).fetchone()[0]
            token = _csrf_for(fine["member_id"])
            page = client.post(
                f"/fines/{fine['id']}/pay",
                data={"amount": "2.00", "csrf_token": token},
                follow_redirects=True,
            )
            ok = (
                page.status_code == 200
                and _fine_balance(fine["id"]) == 300
                and "Payment recorded: 2.00" in page.get_data(as_text=True)
            )
            # Second payment on the same fine: member total must not
            # double-count the assessed amount across ledger rows.
            page2 = client.post(
                f"/fines/{fine['id']}/pay",
                data={"amount": "1.00", "csrf_token": token},
                follow_redirects=True,
            )
            ok = ok and _fine_balance(fine["id"]) == 200 and "Balance now 2.00" in page2.get_data(as_text=True)
            sql_balance = conn.execute(
                """
                SELECT COALESCE(SUM(balance), 0) FROM (
                    SELECT f.assessed_cents - COALESCE(SUM(t.amount_cents), 0) AS balance
                    FROM fines f LEFT JOIN fine_transactions t ON t.fine_id = f.id
                    WHERE f.member_id = ? GROUP BY f.id)
                """,
                (fine["member_id"],),
            ).fetchone()[0]
            ok = ok and sql_balance == sql_before - 300
            return ok, "paid 2.00 then 1.00 of 5.00 -> balance 200c (member SQL total agrees)"

        def test_fine_overpay_refused():
            fine = fine_state["plus4"]
            before = _tx_count(fine["id"])
            token = _csrf_for(fine["member_id"])
            page = client.post(
                f"/fines/{fine['id']}/pay",
                data={"amount": "99.00", "csrf_token": token},
                follow_redirects=True,
            )
            ok = (
                "refused" in page.get_data(as_text=True).lower()
                and _tx_count(fine["id"]) == before
                and _fine_balance(fine["id"]) == 200
            )
            for bad_amount in ("inf", "1e1000000"):
                bad_page = client.post(
                    f"/fines/{fine['id']}/pay",
                    data={"amount": bad_amount, "csrf_token": token},
                    follow_redirects=True,
                )
                ok = ok and (
                    "refused" in bad_page.get_data(as_text=True).lower()
                    and _tx_count(fine["id"]) == before
                )
            return ok, "overpay 99.00 and amounts inf/1e1000000 refused, no mutation, balance 200c"

        def test_fine_waive_to_zero():
            fine = fine_state["cap"]
            token = _csrf_for(fine["member_id"])
            page = client.post(
                f"/fines/{fine['id']}/waive",
                data={"amount": "50.00", "csrf_token": token},
                follow_redirects=True,
            )
            ok = (
                "Waiver recorded: 50.00" in page.get_data(as_text=True)
                and _fine_balance(fine["id"]) == 0
            )
            return ok, "waived full 50.00 -> balance 0c"

        def test_fine_pay_after_waive_refused():
            fine = fine_state["cap"]
            before = _tx_count(fine["id"])
            # Settled fines render no form/token; the token is session-wide,
            # so read it from the still-open plus4 fine's member page.
            token = _csrf_for(fine_state["plus4"]["member_id"])
            page = client.post(
                f"/fines/{fine['id']}/pay",
                data={"amount": "1.00", "csrf_token": token},
                follow_redirects=True,
            )
            ok = (
                "refused" in page.get_data(as_text=True).lower()
                and _tx_count(fine["id"]) == before
                and _fine_balance(fine["id"]) == 0
            )
            return ok, "payment after full waiver refused, no mutation"

        def test_fine_student_own_view():
            # TESTING force-logs-in a librarian; real student auth needs it off.
            app_module.app.config["TESTING"] = False
            csrf_post(client, "/logout", {})
            client.post(
                "/login",
                data={
                    "username": "student",
                    "password": "student123",
                    "csrf_token": fetch_csrf_token(client, "/login"),
                },
                follow_redirects=True,
            )
            page = client.get("/my-loans")
            text = page.get_data(as_text=True)
            other = client.get("/members/2", follow_redirects=False)
            ok = (
                page.status_code == 200
                and "My fines" in text
                and "5.00" in text
                and "2.00" in text
                and other.status_code == 302
            )
            return ok, "student (member 1) sees own fine 5.00/balance 2.00; /members/2 refused"

        def test_fine_student_mutation_refused():
            fine = fine_state["plus4"]
            before = _tx_count(fine["id"])
            # Valid token: the global CSRF guard runs before auth, so a
            # tokenless student POST would die 400 instead of reaching
            # the librarian-only redirect asserted here.
            page = client.post(
                f"/fines/{fine['id']}/pay",
                data={
                    "amount": "1.00",
                    "csrf_token": fetch_csrf_token(client, "/my-loans"),
                },
                follow_redirects=False,
            )
            ok = page.status_code == 302 and _tx_count(fine["id"]) == before
            return ok, "student payment refused (redirect), no mutation"

        def test_fine_anon_redirect():
            csrf_post(client, "/logout", {})
            page = client.get("/my-loans", follow_redirects=False)
            pay = client.post(
                f"/fines/{fine_state['plus4']['id']}/pay",
                data={
                    "amount": "1.00",
                    "csrf_token": fetch_csrf_token(client, "/login"),
                },
                follow_redirects=False,
            )
            ok = page.status_code == 302 and pay.status_code == 302
            return ok, "anonymous redirected to login for view and payment"

        def test_fine_tokenless_400():
            fine = fine_state["plus4"]
            client.post(
                "/login",
                data={
                    "username": "librarian",
                    "password": "library123",
                    "csrf_token": fetch_csrf_token(client, "/login"),
                },
                follow_redirects=True,
            )
            _csrf_for(fine["member_id"])  # establish session token as real librarian
            before = _tx_count(fine["id"])
            page = client.post(
                f"/fines/{fine['id']}/pay",
                data={"amount": "1.00"},
                follow_redirects=False,
            )
            weird = client.post(
                f"/fines/{fine['id']}/pay",
                data={"amount": "1.00", "csrf_token": "éé-not-ascii"},
                follow_redirects=False,
            )
            ok = (
                page.status_code == 400
                and weird.status_code == 400
                and _tx_count(fine["id"]) == before
            )
            app_module.app.config["TESTING"] = True
            return ok, "missing/non-ASCII CSRF token -> 400, no mutation"

        # ------------------------------------------------------------------
        # Fine receipts. Ledger schema is owned by PR #28; on a clean
        # origin/main DB the test fixture creates the same tables and
        # seeds ledger rows directly (throwaway DB only). Amounts are
        # integer cents: capped assessment 5000, then payment 2000,
        # waiver 1000, payment 500 -> balances 3000 / 2000 / 1500.
        # ------------------------------------------------------------------
        def test_receipt_assessment_capped():
            page = client.get(f"/fines/{_fine_id}/receipt")
            text = page.get_data(as_text=True)
            ok = (
                page.status_code == 200
                and "Fine assessment" in text
                and f"FINE-{_fine_id:06d}" in text
                and "LibDesk Library" in text
                and _member_name in text
                and _book_title in text
                and "50.00" in text
                and "37 billable" in text
                and "capped — charged 10 day(s)" in text
                and "Balance after assessment</strong></td><td><strong>50.00</strong>" in text
                and f"FTX-{_tx_ids[0]:06d}" not in text
            )
            return ok, "assessment receipt capped 50.00 (37d x 5.00, cap 10d), member/book shown"

        def test_receipt_payment_sequential():
            first = client.get(f"/fines/{_fine_id}/transactions/{_tx_ids[0]}/receipt")
            last = client.get(f"/fines/{_fine_id}/transactions/{_tx_ids[2]}/receipt")
            t1, t3 = first.get_data(as_text=True), last.get_data(as_text=True)
            ok = (
                first.status_code == 200 and last.status_code == 200
                and "Payment receipt" in t1 and "20.00" in t1
                and "Balance after this payment" in t1 and "30.00" in t1
                and "25.00" in t3 and "15.00" in t3
            )
            return ok, "payment receipts sequential: 50.00-20.00=30.00, later paid 25.00/balance 15.00"

        def test_receipt_waiver_labeled():
            page = client.get(f"/fines/{_fine_id}/transactions/{_tx_ids[1]}/receipt")
            text = page.get_data(as_text=True)
            ok = (
                page.status_code == 200
                and "Waiver receipt" in text
                and "Waiver recorded" in text
                and "10.00" in text
                and "Balance after this waiver</strong></td><td><strong>20.00</strong>" in text
            )
            return ok, "waiver receipt labeled waiver, 10.00, balance-after 20.00"

        def test_receipt_entry_points_librarian():
            page = client.get("/members/1")
            text = page.get_data(as_text=True)
            ok = (
                page.status_code == 200
                and f'href="/fines/{_fine_id}/receipt"' in text
                and f'href="/fines/{_fine_id}/transactions/{_tx_ids[0]}/receipt"' in text
            )
            return ok, "desk member view links assessment + transaction receipts"

        def test_receipt_student_own():
            # TESTING force-logs-in a librarian; real student auth needs it off.
            app_module.app.config["TESTING"] = False
            csrf_post(client, "/logout", {})
            client.post(
                "/login",
                data={
                    "username": "student",
                    "password": "student123",
                    "csrf_token": fetch_csrf_token(client, "/login"),
                },
                follow_redirects=True,
            )
            page = client.get(f"/fines/{_fine_id}/transactions/{_tx_ids[2]}/receipt")
            mine = client.get("/my-loans")
            ok = (
                page.status_code == 200
                and "15.00" in page.get_data(as_text=True)
                and mine.status_code == 200
                and f'href="/fines/{_fine_id}/receipt"' in mine.get_data(as_text=True)
            )
            return ok, "student (member 1) own receipt 200 + My loans receipt links"

        def test_receipt_other_student_refused():
            csrf_post(client, "/logout", {})
            client.post(
                "/login",
                data={
                    "username": "student2",
                    "password": "student123",
                    "csrf_token": fetch_csrf_token(client, "/login"),
                },
                follow_redirects=True,
            )
            page = client.get(f"/fines/{_fine_id}/receipt", follow_redirects=False)
            ok = page.status_code == 404
            return ok, f"other student (member 2) refused member-1 receipt as 404 ({page.status_code})"

        def test_receipt_anon_redirect():
            csrf_post(client, "/logout", {})
            page = client.get(f"/fines/{_fine_id}/receipt", follow_redirects=False)
            ok = page.status_code == 302 and "/login" in (page.headers.get("Location") or "")
            return ok, "anonymous redirected to login"

        def test_receipt_nonexistent_404():
            # Real librarian login (the TESTING bypass no longer exists):
            # authenticated requests to missing receipts must 404, not
            # redirect to login.
            client.post(
                "/login",
                data={
                    "username": "librarian",
                    "password": "library123",
                    "csrf_token": fetch_csrf_token(client, "/login"),
                },
                follow_redirects=True,
            )
            app_module.app.config["TESTING"] = True
            missing_fine = client.get("/fines/999999/receipt")
            missing_tx = client.get(f"/fines/{_fine_id}/transactions/999999/receipt")
            wrong_fine = client.get(f"/fines/{_fine_id}/transactions/{_tx2_id}/receipt")
            ok = (
                missing_fine.status_code == 404
                and missing_tx.status_code == 404
                and wrong_fine.status_code == 404
            )
            return ok, "nonexistent fine/transaction and cross-fine transaction all 404"

        def test_receipt_print_source():
            root = Path(app_module.__file__).resolve().parent
            tpl = (root / "templates" / "receipt.html").read_text(encoding="utf-8")
            css = (root / "static" / "style.css").read_text(encoding="utf-8")
            print_css = css[css.index("@media print"):]
            ok = (
                "page-actions" in tpl and "window.print()" in tpl
                and "@page" in css and ".page-actions" in print_css
            )
            return ok, "receipt actions in .page-actions + window.print; @page margins and print-hide present"

        # ------------------------------------------------------------------
        # Loan limits (Decision D5): max 5 active loans; no borrowing while
        # overdue or a fine balance is unpaid. Fixtures use fresh members,
        # books, and copies on this throwaway DB so seeded rows cannot leak
        # into a scenario. The fines/holds tables are created here with the
        # exact PR #28 / PR #27 DDL — this branch itself creates neither.
        # ------------------------------------------------------------------
        _limit_seq = [0]

        def _limit_member(tag):
            cursor = conn.execute(
                "INSERT INTO members (name, course, year_level) VALUES (?, 'BSIT', 1)",
                (f"Limit {tag}",),
            )
            return cursor.lastrowid

        def _limit_book_copy():
            _limit_seq[0] += 1
            n = _limit_seq[0]
            cursor = conn.execute(
                "INSERT INTO books (title, author, isbn, category) "
                "VALUES (?, 'Limit Author', ?, 'Test')",
                (f"Limit Book {n}", f"978-limit-{n:04d}"),
            )
            book_id = cursor.lastrowid
            cursor = conn.execute(
                "INSERT INTO copies (book_id, accession_no, status) "
                "VALUES (?, ?, 'available')",
                (book_id, f"L{n:04d}"),
            )
            return book_id, cursor.lastrowid

        def _limit_loan(member_id, due_on, returned_on=None):
            _book_id, copy_id = _limit_book_copy()
            cursor = conn.execute(
                "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on) "
                "VALUES (?, ?, ?, ?, ?)",
                (copy_id, member_id, due_on.isoformat(), due_on.isoformat(),
                 returned_on.isoformat() if returned_on else None),
            )
            if returned_on is None:
                conn.execute(
                    "UPDATE copies SET status = 'on_loan' WHERE id = ?", (copy_id,)
                )
            return cursor.lastrowid, copy_id

        def _limit_borrow(member_id, copy_id, who=None):
            return csrf_post(
                who or client, "/borrow",
                {"member_id": member_id, "copy_id": copy_id, "days": 14},
            )

        def _limit_active(member_id):
            return conn.execute(
                "SELECT COUNT(*) FROM loans WHERE member_id = ? AND returned_on IS NULL",
                (member_id,),
            ).fetchone()[0]

        def _limit_loan_for(copy_id, member_id):
            return conn.execute(
                "SELECT id FROM loans WHERE copy_id = ? AND member_id = ? "
                "AND returned_on IS NULL",
                (copy_id, member_id),
            ).fetchone()

        def _limit_copy_status(copy_id):
            return conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]

        _today = date.today()

        def test_limit_fifth_borrow_ok_returned_not_counted():
            member_id = _limit_member("Fifth")
            for _ in range(3):
                _limit_loan(member_id, _today - timedelta(days=30),
                            returned_on=_today - timedelta(days=1))
            for _ in range(4):
                _limit_loan(member_id, _today + timedelta(days=14))
            _book_id, copy_id = _limit_book_copy()
            response = _limit_borrow(member_id, copy_id)
            text = response.get_data(as_text=True).lower()
            fifth_ok = (
                response.status_code == 200
                and "borrowed" in text
                and _limit_loan_for(copy_id, member_id) is not None
                and _limit_active(member_id) == 5
                and _limit_copy_status(copy_id) == "on_loan"
            )
            _book_id2, copy2_id = _limit_book_copy()
            sixth = _limit_borrow(member_id, copy2_id)
            sixth_text = sixth.get_data(as_text=True).lower()
            sixth_refused = (
                "limit of 5 active loans" in sixth_text
                and _limit_loan_for(copy2_id, member_id) is None
                and _limit_active(member_id) == 5
            )
            return fifth_ok and sixth_refused, (
                f"4 active + 3 returned + borrow=5th ok={fifth_ok}; "
                f"next borrow refused at cap={sixth_refused}, "
                f"active={_limit_active(member_id)}"
            )

        def test_limit_sixth_refused_at_cap():
            member_id = _limit_member("Capped")
            for _ in range(5):
                _limit_loan(member_id, _today + timedelta(days=14))
            _book_id, copy_id = _limit_book_copy()
            response = _limit_borrow(member_id, copy_id)
            text = response.get_data(as_text=True).lower()
            ok = (
                response.status_code == 200
                and "limit of 5 active loans" in text
                and "refused" in text
                and _limit_loan_for(copy_id, member_id) is None
                and _limit_active(member_id) == 5
                and _limit_copy_status(copy_id) == "available"
            )
            return ok, (
                f"6th borrow at cap: active stayed {_limit_active(member_id)}, "
                f"copy status={_limit_copy_status(copy_id)}"
            )

        def test_limit_overdue_by_one_day_blocks():
            member_id = _limit_member("Overdue")
            _limit_loan(member_id, _today - timedelta(days=1))
            _book_id, copy_id = _limit_book_copy()
            response = _limit_borrow(member_id, copy_id)
            text = response.get_data(as_text=True).lower()
            ok = (
                "overdue" in text
                and "refused" in text
                and _limit_loan_for(copy_id, member_id) is None
                and _limit_active(member_id) == 1
                and _limit_copy_status(copy_id) == "available"
            )
            return ok, f"due yesterday, 1 active: refused={ok}, copy={_limit_copy_status(copy_id)}"

        def test_limit_due_today_does_not_block():
            member_id = _limit_member("DueToday")
            _limit_loan(member_id, _today)
            _book_id, copy_id = _limit_book_copy()
            response = _limit_borrow(member_id, copy_id)
            text = response.get_data(as_text=True).lower()
            due_today_ok = (
                "borrowed" in text
                and _limit_loan_for(copy_id, member_id) is not None
                and _limit_active(member_id) == 2
            )
            _limit_loan(member_id, _today - timedelta(days=1))
            _book_id2, copy2_id = _limit_book_copy()
            overdue = _limit_borrow(member_id, copy2_id)
            overdue_text = overdue.get_data(as_text=True).lower()
            overdue_blocked = (
                "overdue" in overdue_text
                and _limit_loan_for(copy2_id, member_id) is None
            )
            return due_today_ok and overdue_blocked, (
                f"due today allows borrow={due_today_ok}; "
                f"same member blocked once a loan is overdue={overdue_blocked}, "
                f"active={_limit_active(member_id)}"
            )

        def test_limit_precedence_copy_on_loan_first():
            member_id = _limit_member("Prec")
            for _ in range(5):
                _limit_loan(member_id, _today + timedelta(days=14))
            other_id = _limit_member("PrecOther")
            _loan_id, on_loan_copy = _limit_loan(
                other_id, _today + timedelta(days=14)
            )
            response = _limit_borrow(member_id, on_loan_copy)
            text = response.get_data(as_text=True).lower()
            copy_first_ok = (
                "already on loan" in text
                and "limit of 5 active loans" not in text
                and _limit_loan_for(on_loan_copy, member_id) is None
                and _limit_active(member_id) == 5
            )
            _book_id, free_copy = _limit_book_copy()
            capped = _limit_borrow(member_id, free_copy)
            capped_text = capped.get_data(as_text=True).lower()
            cap_ok = (
                "limit of 5 active loans" in capped_text
                and _limit_loan_for(free_copy, member_id) is None
            )
            return copy_first_ok and cap_ok, (
                "at-cap member + on-loan copy: copy refusal wins; "
                f"same member + free copy hits the cap={cap_ok}"
            )

        def test_limit_other_member_unaffected():
            capped_id = _limit_member("CapOther")
            for _ in range(5):
                _limit_loan(capped_id, _today + timedelta(days=14))
            other_id = _limit_member("Free")
            _book_id, copy_id = _limit_book_copy()
            refused = _limit_borrow(capped_id, copy_id)
            refused_text = refused.get_data(as_text=True).lower()
            allowed = _limit_borrow(other_id, copy_id)
            allowed_text = allowed.get_data(as_text=True).lower()
            ok = (
                "limit of 5 active loans" in refused_text
                and _limit_loan_for(copy_id, capped_id) is None
                and "borrowed" in allowed_text
                and _limit_loan_for(copy_id, other_id) is not None
            )
            return ok, "same copy: capped member refused, other member borrowed"

        def _ensure_fines_fixture():
            conn.executescript(
                """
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
            )

        def _limit_fine(member_id, assessed_cents=500):
            loan_id, _copy_id = _limit_loan(
                member_id, _today - timedelta(days=10), returned_on=_today
            )
            cursor = conn.execute(
                "INSERT INTO fines (loan_id, member_id, assessed_cents, rate_cents, "
                "billable_days, assessed_on) VALUES (?, ?, ?, 500, 1, ?)",
                (loan_id, member_id, assessed_cents, _today.isoformat()),
            )
            return cursor.lastrowid

        def test_limit_unpaid_fine_blocks_then_paid_unblocks():
            _ensure_fines_fixture()
            member_id = _limit_member("FinePaid")
            fine_id = _limit_fine(member_id, 500)
            _book_id, copy_id = _limit_book_copy()
            blocked = _limit_borrow(member_id, copy_id)
            blocked_text = blocked.get_data(as_text=True).lower()
            blocked_ok = (
                "unpaid fines" in blocked_text
                and "5.00" in blocked_text
                and _limit_loan_for(copy_id, member_id) is None
                and _limit_copy_status(copy_id) == "available"
            )
            conn.execute(
                "INSERT INTO fine_transactions (fine_id, kind, amount_cents, created_on) "
                "VALUES (?, 'payment', 500, ?)",
                (fine_id, _today.isoformat()),
            )
            allowed = _limit_borrow(member_id, copy_id)
            allowed_text = allowed.get_data(as_text=True).lower()
            unblocked_ok = (
                "borrowed" in allowed_text
                and _limit_loan_for(copy_id, member_id) is not None
            )
            return blocked_ok and unblocked_ok, (
                f"500c unpaid blocks={blocked_ok}; paid to zero unblocks={unblocked_ok}"
            )

        def test_limit_fine_waived_to_zero_unblocks():
            _ensure_fines_fixture()
            member_id = _limit_member("FineWaived")
            fine_id = _limit_fine(member_id, 500)
            _book_id, copy_id = _limit_book_copy()
            blocked = _limit_borrow(member_id, copy_id)
            blocked_text = blocked.get_data(as_text=True).lower()
            blocked_ok = (
                "unpaid fines" in blocked_text
                and _limit_loan_for(copy_id, member_id) is None
            )
            conn.execute(
                "INSERT INTO fine_transactions (fine_id, kind, amount_cents, created_on) "
                "VALUES (?, 'waiver', 500, ?)",
                (fine_id, _today.isoformat()),
            )
            allowed = _limit_borrow(member_id, copy_id)
            allowed_text = allowed.get_data(as_text=True).lower()
            unblocked_ok = (
                "borrowed" in allowed_text
                and _limit_loan_for(copy_id, member_id) is not None
            )
            return blocked_ok and unblocked_ok, (
                f"500c unpaid blocks={blocked_ok}; waived to zero unblocks={unblocked_ok}"
            )

        def test_limit_overpaid_fine_does_not_cancel_other_fine():
            _ensure_fines_fixture()
            member_id = _limit_member("FineClamp")
            overpaid_id = _limit_fine(member_id, 500)
            conn.execute(
                "INSERT INTO fine_transactions (fine_id, kind, amount_cents, created_on) "
                "VALUES (?, 'payment', 800, ?)",
                (overpaid_id, _today.isoformat()),
            )
            _limit_fine(member_id, 500)
            _book_id, copy_id = _limit_book_copy()
            response = _limit_borrow(member_id, copy_id)
            text = response.get_data(as_text=True).lower()
            ok = (
                "unpaid fines" in text
                and "owes 5.00" in text
                and _limit_loan_for(copy_id, member_id) is None
                and _limit_copy_status(copy_id) == "available"
            )
            return ok, (
                f"overpaid fine must not cancel the unpaid 500c fine: "
                f"refusal names full 5.00={ok}"
            )

        def test_limit_holder_pickup_also_checked():
            # PR #27 fixture: ready hold bound to the copy. On this base the
            # copies CHECK has no 'held' status, so the copy stays
            # 'available'; PR #27 supplies 'held' + pickup fulfillment at
            # merge, in this same /borrow transaction the limit check runs
            # before any fulfillment — a refused pickup leaves the hold ready.
            conn.executescript(
                """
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
                """
            )
            member_id = _limit_member("Holder")
            for _ in range(5):
                _limit_loan(member_id, _today + timedelta(days=14))
            book_id, copy_id = _limit_book_copy()
            conn.execute(
                "INSERT INTO holds (member_id, book_id, copy_id, status, placed_on, "
                "ready_on, expires_on) VALUES (?, ?, ?, 'ready', ?, ?, ?)",
                (member_id, book_id, copy_id,
                 _today.isoformat(), _today.isoformat(),
                 (_today + timedelta(days=7)).isoformat()),
            )
            response = _limit_borrow(member_id, copy_id)
            text = response.get_data(as_text=True).lower()
            hold_status = conn.execute(
                "SELECT status FROM holds WHERE copy_id = ?", (copy_id,)
            ).fetchone()[0]
            ok = (
                "limit of 5 active loans" in text
                and _limit_loan_for(copy_id, member_id) is None
                and _limit_copy_status(copy_id) == "available"
                and hold_status == "ready"
            )
            return ok, (
                f"ready-holder at cap: refused={ok}, hold status={hold_status}, "
                f"copy={_limit_copy_status(copy_id)}"
            )

        def test_limit_anon_and_role_unchanged():
            member_id = _limit_member("AnonRole")
            _book_id, copy_id = _limit_book_copy()
            app_module.app.config["TESTING"] = False
            try:
                anon_client = app_module.app.test_client()
                anon_response = anon_client.post(
                    "/borrow",
                    data={
                        "member_id": member_id,
                        "copy_id": copy_id,
                        "days": 14,
                        "csrf_token": fetch_csrf_token(anon_client, "/login"),
                    },
                )
            finally:
                app_module.app.config["TESTING"] = True
            anon_ok = (
                anon_response.status_code in (301, 302)
                and "/login" in (anon_response.headers.get("Location") or "")
                and _limit_loan_for(copy_id, member_id) is None
            )
            student_user = conn.execute(
                "SELECT id FROM users WHERE role = 'student' ORDER BY id LIMIT 1"
            ).fetchone()
            student_client = app_module.app.test_client()
            with student_client.session_transaction() as sess:
                sess["user_id"] = student_user[0]
            student_response = _limit_borrow(member_id, copy_id, who=student_client)
            student_text = student_response.get_data(as_text=True).lower()
            student_ok = (
                "only library staff" in student_text
                and _limit_loan_for(copy_id, member_id) is None
                and _limit_copy_status(copy_id) == "available"
            )
            return anon_ok and student_ok, (
                f"anon->{anon_response.status_code} login, no loan={anon_ok}; "
                f"student staff-only refusal, no loan={student_ok}"
            )

        # ------------------------------------------------------------------
        # Notifications (lazy, per-member, in-app only)
        # ------------------------------------------------------------------
        # No cron/worker exists in this offline app: rows are generated when
        # the member loads portal pages. due_soon boundary is inclusive:
        # today <= due_on <= today+3 fires, due-in-4 does not. The
        # due_soon/overdue dedupe key embeds due_on, so a renewal that moves
        # due_on re-arms a fresh notice (simulated below by updating due_on,
        # since this base has no renew endpoint yet; the renewals chain PR
        # changes due_on the same way). holds/fines generators are guarded
        # on those tables existing and are proven at the end with fixture
        # rows matching the predecessor schemas; end-to-end proof lands at
        # chain merge.
        notif = {}

        def actor_for(username):
            actor = app_module.app.test_client()
            row = conn.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()
            with actor.session_transaction() as sess:
                sess.clear()
                sess["user_id"] = row[0]
                sess["permanent"] = True
            return actor

        def csrf_from(html):
            match = re.search(r'name="csrf_token" value="([^"]+)"', html)
            return match.group(1) if match else ""

        def notif_rows(member_id, loan_id=None, kind=None):
            sql = "SELECT * FROM notifications WHERE member_id = ?"
            params = [member_id]
            if loan_id is not None:
                sql += " AND loan_id = ?"
                params.append(loan_id)
            if kind is not None:
                sql += " AND kind = ?"
                params.append(kind)
            return conn.execute(sql, params).fetchall()

        def test_notif_seeded_zero():
            # Fresh seeded DB only: earlier merged records legitimately
            # generate notification rows on this shared DB via student
            # portal loads. A fresh seed starts with zero rows.
            fresh_path = Path(temp_dir) / "fresh-notif.db"
            seed.seed_database(fresh_path, verbose=False, scale=seed_data.SMALL)
            fresh = sqlite3.connect(fresh_path)
            try:
                count = fresh.execute(
                    "SELECT COUNT(*) FROM notifications"
                ).fetchone()[0]
            finally:
                fresh.close()
            return count == 0, f"fresh seeded notifications: {count}"

        def test_notif_boundary_and_once():
            today = date.today()
            conn.execute(
                """
                INSERT INTO users
                    (username, password_hash, role, member_id, display_name)
                SELECT 'student2', ?, 'student', 2, 'Benjie Cruz'
                WHERE NOT EXISTS
                    (SELECT 1 FROM users WHERE username = 'student2')
                """,
                (app_module.generate_password_hash("student123"),),
            )
            _m2_loans = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM loans WHERE member_id = 2 "
                    "AND returned_on IS NULL ORDER BY id LIMIT 2"
                )
            ]
            # Earlier merged records may have returned member 2's seeded
            # loans; top up with fixture loans on free copies.
            while len(_m2_loans) < 2:
                _free = conn.execute(
                    "SELECT id FROM copies WHERE status = 'available' "
                    "ORDER BY id LIMIT 1"
                ).fetchone()[0]
                conn.execute(
                    "UPDATE copies SET status = 'on_loan' WHERE id = ?", (_free,)
                )
                _cur = conn.execute(
                    "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on,"
                    " returned_on, renewal_count) VALUES (?, 2, ?, ?, NULL, 0)",
                    (
                        _free,
                        (today - timedelta(days=10)).isoformat(),
                        (today + timedelta(days=14)).isoformat(),
                    ),
                )
                _m2_loans.append(_cur.lastrowid)
            loan_a, loan_b = _m2_loans[0], _m2_loans[1]
            notif.update(loan_a=loan_a, loan_b=loan_b)
            conn.execute(
                "UPDATE loans SET due_on = ? WHERE id = ?",
                ((today + timedelta(days=3)).isoformat(), loan_a),
            )
            conn.execute(
                "UPDATE loans SET due_on = ? WHERE id = ?",
                ((today + timedelta(days=4)).isoformat(), loan_b),
            )
            actor = actor_for("student2")
            notif["student2"] = actor
            for _ in range(2):
                page = actor.get("/my-loans")
                if page.status_code != 200:
                    return False, f"my-loans status {page.status_code}"
            due3 = notif_rows(2, loan_a, "due_soon")
            # Kind-scoped: earlier loads may have generated an overdue row
            # for loan_b under its seeded due date; the boundary claim is
            # about due_soon only.
            due4 = notif_rows(2, loan_b, "due_soon")
            ok = len(due3) == 1 and len(due4) == 0
            return ok, (
                f"due-in-3 rows={len(due3)} (loaded twice, still once), "
                f"due-in-4 rows={len(due4)}"
            )

        def test_notif_overdue_once_returned_none():
            today = date.today()
            loan_m1 = conn.execute(
                "SELECT id FROM loans WHERE member_id = 1 "
                "AND returned_on IS NULL ORDER BY id LIMIT 1"
            ).fetchone()[0]
            returned_m1 = conn.execute(
                "SELECT id FROM loans WHERE member_id = 1 "
                "AND returned_on IS NOT NULL ORDER BY id LIMIT 1"
            ).fetchone()[0]
            notif.update(loan_m1=loan_m1, returned_m1=returned_m1)
            # Snapshot: earlier merged records may already have generated
            # an overdue row for this loan under its previous due_on (the
            # dedupe key embeds due_on, so the moved date adds exactly one).
            overdue_before = len(notif_rows(1, loan_m1, "overdue"))
            returned_rows_before = len(notif_rows(1, returned_m1))
            _new_due = today - timedelta(days=1)
            conn.execute(
                "UPDATE loans SET due_on = ?, borrowed_on = ? WHERE id = ?",
                (
                    _new_due.isoformat(),
                    (_new_due - timedelta(days=14)).isoformat(),
                    loan_m1,
                ),
            )
            conn.execute(
                "UPDATE loans SET due_on = ? WHERE id = ?",
                ((today + timedelta(days=1)).isoformat(), returned_m1),
            )
            actor = actor_for("student")
            notif["student"] = actor
            for _ in range(2):
                actor.get("/")
            overdue = notif_rows(1, loan_m1, "overdue")
            returned_rows = notif_rows(1, returned_m1)
            overdue = overdue[overdue_before:] if overdue_before else overdue
            returned_before = returned_rows_before
            ok = len(overdue) == 1 and len(returned_rows) == returned_before
            return ok, (
                f"overdue rows={len(overdue)} (loaded twice), "
                f"returned-loan rows={len(returned_rows)} (before={returned_before})"
            )

        def test_notif_renewal_rearm():
            today = date.today()
            # Simulated renewal: the renewals chain PR extends due_on and
            # bumps renewal_count; our key embeds due_on, so the moved date
            # re-arms. Same-due-date loads above stayed at one row.
            conn.execute(
                "UPDATE loans SET due_on = ? WHERE id = ?",
                ((today + timedelta(days=2)).isoformat(), notif["loan_a"]),
            )
            notif["student2"].get("/my-loans")
            rows = notif_rows(2, notif["loan_a"], "due_soon")
            keys = {row["dedupe_key"] for row in rows}
            ok = len(rows) == 2 and len(keys) == 2
            return ok, (
                f"due_soon rows for renewed loan={len(rows)}, "
                f"distinct keys={len(keys)}"
            )

        def test_notif_returned_generates_nothing():
            today = date.today()
            # Snapshot first: earlier loads may have generated rows for
            # this loan under its previous due_on; returning it must add
            # no NEW rows.
            rows_before = len(notif_rows(2, notif["loan_b"]))
            conn.execute(
                "UPDATE loans SET due_on = ?, returned_on = ? WHERE id = ?",
                (
                    (today + timedelta(days=1)).isoformat(),
                    today.isoformat(),
                    notif["loan_b"],
                ),
            )
            notif["student2"].get("/my-loans")
            rows = notif_rows(2, notif["loan_b"])
            return len(rows) == rows_before, (
                f"rows for loan returned inside the window: {len(rows)} "
                f"(before={rows_before})"
            )

        def test_notif_mark_read_own_idempotent_badge():
            actor = notif["student2"]
            page = actor.get("/notifications")
            html = page.get_data(as_text=True)
            token = csrf_from(html)
            target = notif_rows(2, notif["loan_a"], "due_soon")[-1]
            post = actor.post(
                f"/notifications/{target['id']}/read",
                data={"csrf_token": token},
            )
            first = conn.execute(
                "SELECT read_on FROM notifications WHERE id = ?",
                (target["id"],),
            ).fetchone()[0]
            actor.post(
                f"/notifications/{target['id']}/read",
                data={"csrf_token": token},
            )
            again = conn.execute(
                "SELECT read_on FROM notifications WHERE id = ?",
                (target["id"],),
            ).fetchone()[0]
            unread = conn.execute(
                "SELECT COUNT(*) FROM notifications "
                "WHERE member_id = 2 AND read_on IS NULL"
            ).fetchone()[0]
            dash = actor.get("/").get_data(as_text=True)
            match = re.search(r'nav-badge"[^>]*>(\d+)<', dash)
            badge = int(match.group(1)) if match else 0
            ok = (
                post.status_code in (301, 302)
                and first is not None
                and again == first
                and badge == unread
            )
            return ok, (
                f"read_on set={first is not None}, repeat-mark kept "
                f"{first}=={again}, badge={badge} unread={unread}"
            )

        def test_notif_mark_all_read_clears_badge():
            today = date.today()
            conn.execute(
                "UPDATE loans SET due_on = ? WHERE id = ?",
                ((today + timedelta(days=1)).isoformat(), notif["loan_a"]),
            )
            actor = notif["student2"]
            actor.get("/my-loans")
            before = conn.execute(
                "SELECT COUNT(*) FROM notifications "
                "WHERE member_id = 2 AND read_on IS NULL"
            ).fetchone()[0]
            html = actor.get("/notifications").get_data(as_text=True)
            actor.post(
                "/notifications/read-all",
                data={"csrf_token": csrf_from(html)},
                follow_redirects=True,
            )
            after = conn.execute(
                "SELECT COUNT(*) FROM notifications "
                "WHERE member_id = 2 AND read_on IS NULL"
            ).fetchone()[0]
            dash = actor.get("/").get_data(as_text=True)
            ok = before >= 1 and after == 0 and 'nav-badge"' not in dash
            return ok, f"unread {before} -> {after}, badge cleared"

        def test_notif_other_student_refused():
            today = date.today()
            conn.execute(
                "UPDATE loans SET due_on = ? WHERE id = ?",
                (today.isoformat(), notif["loan_a"]),
            )
            notif["student2"].get("/my-loans")
            other = conn.execute(
                "SELECT * FROM notifications WHERE member_id = 2 "
                "AND read_on IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            notif["other_id"] = other["id"]
            title = conn.execute(
                """
                SELECT b.title FROM loans l
                JOIN copies c ON c.id = l.copy_id
                JOIN books b ON b.id = c.book_id WHERE l.id = ?
                """,
                (notif["loan_a"],),
            ).fetchone()[0]
            notif["loan_a_title"] = title
            actor = notif["student"]
            html = actor.get("/notifications").get_data(as_text=True)
            # Both members can hold the same title, so leak-check the other
            # student's exact notification text, not the bare book title.
            # Identical body text on member 1's OWN row is not a leak.
            own_bodies = {
                row[0]
                for row in conn.execute(
                    "SELECT body FROM notifications WHERE member_id = 1"
                )
            }
            leaked_title = other["body"] in html and other["body"] not in own_bodies
            leaked_form = f"/notifications/{other['id']}/read" in html
            actor.post(
                f"/notifications/{other['id']}/read",
                data={"csrf_token": csrf_from(html)},
                follow_redirects=True,
            )
            still_unread = conn.execute(
                "SELECT read_on FROM notifications WHERE id = ?",
                (other["id"],),
            ).fetchone()[0] is None
            ok = still_unread and not leaked_title and not leaked_form
            return ok, (
                f"other row still unread={still_unread}, "
                f"title leaked={leaked_title}, form leaked={leaked_form}"
            )

        def test_notif_tokenless_400():
            actor = notif["student2"]
            before = conn.execute(
                "SELECT read_on FROM notifications WHERE id = ?",
                (notif["other_id"],),
            ).fetchone()[0]
            missing = actor.post(
                f"/notifications/{notif['other_id']}/read", data={}
            )
            wrong = actor.post(
                f"/notifications/{notif['other_id']}/read",
                data={"csrf_token": "not-the-token"},
            )
            after = conn.execute(
                "SELECT read_on FROM notifications WHERE id = ?",
                (notif["other_id"],),
            ).fetchone()[0]
            ok = (
                missing.status_code == 400
                and wrong.status_code == 400
                and before is None
                and after is None
            )
            return ok, (
                f"missing token={missing.status_code}, "
                f"wrong token={wrong.status_code}, row unchanged={after is None}"
            )

        def test_notif_anon_redirect_librarian_no_feed():
            anon = app_module.app.test_client()
            app_module.app.config["TESTING"] = False
            try:
                page = anon.get("/notifications")
                location = page.headers.get("Location", "")
                anon_ok = (
                    page.status_code == 302 and "/login" in location
                )
            finally:
                app_module.app.config["TESTING"] = True
            librarian = actor_for("librarian")
            feed = librarian.get("/notifications")
            dash = librarian.get("/").get_data(as_text=True)
            lib_ok = (
                feed.status_code == 302
                and 'href="/notifications"' not in dash
            )
            ok = anon_ok and lib_ok
            return ok, (
                f"anon status={page.status_code} -> login={anon_ok}, "
                f"librarian feed status={feed.status_code}, "
                f"librarian nav link absent={'/notifications' not in dash}"
            )

        def test_notif_merged_holds_fines_generators():
            today = date.today()
            # Fixture tables copied from the holds/fines predecessor schemas.
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS holds (
                    id INTEGER PRIMARY KEY,
                    member_id INTEGER NOT NULL REFERENCES members(id),
                    book_id INTEGER NOT NULL REFERENCES books(id),
                    copy_id INTEGER REFERENCES copies(id),
                    status TEXT NOT NULL CHECK (status IN
                        ('queued', 'ready', 'fulfilled', 'expired', 'cancelled')),
                    placed_on TEXT NOT NULL, ready_on TEXT, expires_on TEXT
                );
                CREATE TABLE IF NOT EXISTS fines (
                    id INTEGER PRIMARY KEY,
                    loan_id INTEGER NOT NULL UNIQUE REFERENCES loans(id),
                    member_id INTEGER NOT NULL REFERENCES members(id),
                    assessed_cents INTEGER NOT NULL,
                    rate_cents INTEGER NOT NULL,
                    billable_days INTEGER NOT NULL,
                    assessed_on TEXT NOT NULL
                );
                """
            )
            book_a = conn.execute(
                "SELECT c.book_id FROM loans l JOIN copies c "
                "ON c.id = l.copy_id WHERE l.id = ?",
                (notif["loan_a"],),
            ).fetchone()[0]
            book_b = conn.execute(
                "SELECT c.book_id FROM loans l JOIN copies c "
                "ON c.id = l.copy_id WHERE l.id = ?",
                (notif["loan_b"],),
            ).fetchone()[0]
            # loan_b was returned above, matching fines-at-return timing.
            ready_id = conn.execute(
                "INSERT INTO holds (member_id, book_id, copy_id, status, "
                "placed_on, ready_on, expires_on) VALUES "
                "(2, ?, NULL, 'ready', ?, ?, ?)",
                (
                    book_a,
                    (today - timedelta(days=2)).isoformat(),
                    (today - timedelta(days=1)).isoformat(),
                    (today + timedelta(days=6)).isoformat(),
                ),
            ).lastrowid
            expired_id = conn.execute(
                "INSERT INTO holds (member_id, book_id, copy_id, status, "
                "placed_on, ready_on, expires_on) VALUES "
                "(2, ?, NULL, 'expired', ?, ?, ?)",
                (
                    book_b,
                    (today - timedelta(days=12)).isoformat(),
                    (today - timedelta(days=10)).isoformat(),
                    (today - timedelta(days=3)).isoformat(),
                ),
            ).lastrowid
            fine_id = conn.execute(
                "INSERT INTO fines (loan_id, member_id, assessed_cents, "
                "rate_cents, billable_days, assessed_on) "
                "VALUES (?, 2, 1500, 500, 3, ?)",
                (notif["loan_b"], (today - timedelta(days=1)).isoformat()),
            ).lastrowid
            # Snapshot kind counts first: earlier merged records may have
            # generated rows of these kinds for member 2 already.
            counts_before = {
                kind: conn.execute(
                    "SELECT COUNT(*) FROM notifications "
                    "WHERE member_id = 2 AND kind = ?",
                    (kind,),
                ).fetchone()[0]
                for kind in ("hold_ready", "hold_expired", "fine_assessed")
            }
            for _ in range(2):
                notif["student2"].get("/notifications")
            counts = {
                kind: conn.execute(
                    "SELECT COUNT(*) FROM notifications "
                    "WHERE member_id = 2 AND kind = ?",
                    (kind,),
                ).fetchone()[0]
                - counts_before[kind]
                for kind in ("hold_ready", "hold_expired", "fine_assessed")
            }
            refs = conn.execute(
                "SELECT COUNT(*) FROM notifications WHERE member_id = 2 "
                "AND ((kind = 'hold_ready' AND hold_id = ?) "
                "OR (kind = 'hold_expired' AND hold_id = ?) "
                "OR (kind = 'fine_assessed' AND fine_id = ?))",
                (ready_id, expired_id, fine_id),
            ).fetchone()[0]
            ok = counts == {
                "hold_ready": 1, "hold_expired": 1, "fine_assessed": 1,
            } and refs == 3
            return ok, f"fixture kinds={counts}, linked rows={refs} (loaded twice)"

        # ------------------------------------------------------------------
        # CSV exports (Wave 4): catalog, members, circulation
        # ------------------------------------------------------------------
        CATALOG_HEADERS = [
            "book_id", "title", "author", "isbn", "category",
            "total_copies", "available_copies", "on_loan_copies",
        ]
        MEMBERS_HEADERS = [
            "member_id", "name", "course", "year_level",
            "total_loans", "active_loans", "overdue_loans",
        ]
        CIRCULATION_HEADERS = [
            "loan_id", "borrowed_on", "due_on", "returned_on", "status",
            "member_id", "member_name", "member_course",
            "book_id", "title", "author", "category",
            "copy_id", "accession_no",
        ]
        EXPORT_PATHS = {
            "/catalog/export": ("libdesk-catalog.csv", CATALOG_HEADERS),
            "/members/export": ("libdesk-members.csv", MEMBERS_HEADERS),
            "/circulation/export": (
                "libdesk-circulation.csv", CIRCULATION_HEADERS,
            ),
        }

        def _csv_rows(response):
            text = response.get_data(as_text=True).removeprefix("\ufeff")
            return list(csv.reader(io.StringIO(text, newline="")))

        def test_csv_exports_seeded():
            # Live counts: the borrow/return checks above add one returned
            # loan before this test runs, so circulation grows by one.
            expected_counts = {
                "/catalog/export": conn.execute(
                    "SELECT COUNT(*) FROM books"
                ).fetchone()[0],
                "/members/export": conn.execute(
                    "SELECT COUNT(*) FROM members"
                ).fetchone()[0],
                "/circulation/export": conn.execute(
                    "SELECT COUNT(*) FROM loans"
                ).fetchone()[0],
            }
            problems = []
            downloads = {}
            for path, (filename, headers) in EXPORT_PATHS.items():
                first = client.get(path)
                second = client.get(path)
                if first.status_code != 200:
                    problems.append(f"{path} status={first.status_code}")
                    continue
                if not first.data.startswith(b"\xef\xbb\xbf"):
                    problems.append(f"{path} missing UTF-8 BOM")
                content_type = first.headers.get("Content-Type", "")
                if not content_type.startswith("text/csv"):
                    problems.append(f"{path} content-type={content_type}")
                disposition = first.headers.get("Content-Disposition")
                if disposition != f'attachment; filename="{filename}"':
                    problems.append(f"{path} disposition={disposition}")
                if first.data != second.data:
                    problems.append(f"{path} downloads not byte-identical")
                rows = _csv_rows(first)
                downloads[path] = rows
                if not rows or rows[0] != headers:
                    problems.append(
                        f"{path} headers={rows[0] if rows else rows}"
                    )
                if len(rows) - 1 != expected_counts[path]:
                    problems.append(
                        f"{path} data rows={len(rows) - 1} "
                        f"expected={expected_counts[path]}"
                    )
            members_text = client.get("/members/export").get_data(
                as_text=True
            ).lower()
            if "password" in members_text or re.search(
                r"pbkdf2|scrypt", members_text
            ):
                problems.append("members export contains credential material")

            def _ids(rows, index):
                return [row[index] for row in rows[1:]]

            catalog = downloads.get("/catalog/export")
            if catalog:
                expected_ids = [
                    str(row[0])
                    for row in sorted(
                        conn.execute("SELECT id, title FROM books"),
                        key=lambda row: (row[1].lower(), row[0]),
                    )
                ]
                if _ids(catalog, 0) != expected_ids:
                    problems.append("catalog order is not title + book_id")
            members = downloads.get("/members/export")
            if members:
                expected_ids = [
                    str(row[0])
                    for row in sorted(
                        conn.execute("SELECT id, name FROM members"),
                        key=lambda row: (row[1].lower(), row[0]),
                    )
                ]
                if _ids(members, 0) != expected_ids:
                    problems.append("members order is not name + member_id")
            circulation = downloads.get("/circulation/export")
            if circulation:
                expected_ids = [
                    str(row[0])
                    for row in sorted(
                        conn.execute("SELECT id, borrowed_on FROM loans"),
                        key=lambda row: (row[1], row[0]),
                    )
                ]
                if _ids(circulation, 0) != expected_ids:
                    problems.append(
                        "circulation order is not borrowed_on + loan_id"
                    )
                status_index = CIRCULATION_HEADERS.index("status")
                returned = sum(
                    1 for row in circulation[1:]
                    if row[status_index] == "returned"
                )
                expected_returned = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE returned_on IS NOT NULL"
                ).fetchone()[0]
                if returned != expected_returned:
                    problems.append(f"returned loans={returned}")
            return (
                not problems,
                "; ".join(problems[:5])
                or f"catalog={expected_counts['/catalog/export']} rows, "
                f"members={expected_counts['/members/export']} rows, "
                f"circulation={expected_counts['/circulation/export']} rows; "
                "byte-identical repeats; order verified",
            )

        def test_csv_nasty_fixtures():
            nasty_title = 'Comma, "Quote" and\nNewline — Ünïcodé'
            nasty_author = 'Authör, "A"\nB'
            formula_titles = [
                '=HYPERLINK("http://evil.example","click")',
                "+SUM(A1:A9)",
                "-2+3+cmd",
                "@SUM(1+1)",
                "\t=tabbed formula",
                "\r@cr formula",
                "  =spaced formula",
            ]
            problems = []
            try:
                conn.execute(
                    "INSERT INTO books VALUES (9001, ?, ?, ?, ?)",
                    (nasty_title, nasty_author, "978NASTY1", 'Cat, "x"'),
                )
                for offset, title in enumerate(formula_titles):
                    conn.execute(
                        "INSERT INTO books VALUES (?, ?, ?, ?, ?)",
                        (9002 + offset, title, "Nasty Author",
                         f"978NASTY{offset + 2}", "Nasty"),
                    )
                conn.execute(
                    "INSERT INTO copies (id, book_id, accession_no, status) "
                    "VALUES (9001, 9001, 'A9001', 'available')"
                )
                conn.execute(
                    "INSERT INTO members VALUES (9001, ?, ?, ?)",
                    ('=Evil, "M"\nLine', "\t@course", 2),
                )
                conn.execute(
                    "INSERT INTO loans (id, copy_id, member_id, borrowed_on,"
                    " due_on, returned_on) VALUES "
                    "(9001, 9001, 9001, '2026-01-01', '2026-01-15', '2026-01-10')"
                )
                # Report 01 (titles with no free copy) must also neutralize
                # the formula-led title of book 9002.
                conn.execute(
                    "INSERT INTO copies (id, book_id, accession_no, status) "
                    "VALUES (9002, 9002, 'A9002', 'on_loan')"
                )
                conn.execute(
                    "INSERT INTO loans (id, copy_id, member_id, borrowed_on,"
                    " due_on, returned_on) VALUES "
                    "(9002, 9002, 9001, '2026-01-01', '2027-01-15', NULL)"
                )

                catalog = _csv_rows(client.get("/catalog/export"))
                by_isbn = {row[3]: row for row in catalog[1:]}
                round_trip = by_isbn.get("978NASTY1")
                if (
                    round_trip is None
                    or round_trip[1] != nasty_title
                    or round_trip[2] != nasty_author
                    or round_trip[4] != 'Cat, "x"'
                ):
                    problems.append(f"round-trip mismatch: {round_trip!r}")
                for offset in range(len(formula_titles)):
                    row = by_isbn.get(f"978NASTY{offset + 2}")
                    if row is None or not row[1].startswith("'"):
                        problems.append(
                            "formula title not neutralized: "
                            f"{row[1] if row else None!r}"
                        )
                for path in EXPORT_PATHS:
                    for row in _csv_rows(client.get(path)):
                        for cell in row:
                            if cell.lstrip(" \t\r\n")[:1] in (
                                "=", "+", "-", "@",
                            ):
                                problems.append(
                                    f"unsafe cell in {path}: {cell!r}"
                                )
                report_rows = _csv_rows(client.get("/reports/01/export"))
                report_titles = [
                    row[1] for row in report_rows[1:] if len(row) > 1
                ]
                if not any(
                    title.startswith("'=") for title in report_titles
                ):
                    problems.append(
                        "report export title not neutralized: "
                        f"{report_titles!r}"
                    )
                for row in report_rows:
                    for cell in row:
                        if cell.lstrip(" \t\r\n")[:1] in ("=", "+", "-", "@"):
                            problems.append(
                                f"unsafe cell in /reports/01/export: {cell!r}"
                            )
                members = _csv_rows(client.get("/members/export"))
                evil = [row for row in members[1:] if row[0] == "9001"]
                if (
                    not evil
                    or not evil[0][1].startswith("'")
                    or not evil[0][2].startswith("'")
                ):
                    problems.append(
                        f"member formula cells not neutralized: {evil!r}"
                    )
            finally:
                conn.execute("DELETE FROM loans WHERE id IN (9001, 9002)")
                conn.execute("DELETE FROM copies WHERE id IN (9001, 9002)")
                conn.execute(
                    "DELETE FROM books WHERE id BETWEEN 9001 AND 9008"
                )
                conn.execute("DELETE FROM members WHERE id = 9001")
            return (
                not problems,
                "; ".join(problems[:5])
                or "comma/quote/newline/unicode round-trips exactly; "
                "=,+,-,@,tab,CR-led cells prefixed with '",
            )

        def test_csv_auth():
            problems = []
            # Real sessions: turn the TESTING auto-librarian bypass off.
            app_module.app.config["TESTING"] = False
            try:
                anon = app_module.app.test_client()
                for path in EXPORT_PATHS:
                    response = anon.get(path)
                    location = response.headers.get("Location", "")
                    if response.status_code != 302 or "/login" not in location:
                        problems.append(
                            f"anon {path} status={response.status_code} "
                            f"location={location}"
                        )
                student = app_module.app.test_client()
                login = student.post(
                    "/login",
                    data={
                        "username": "student",
                        "password": "student123",
                        "csrf_token": fetch_csrf_token(student, "/login"),
                    },
                )
                if login.status_code != 302:
                    problems.append(f"student login status={login.status_code}")
                for path in EXPORT_PATHS:
                    response = student.get(path)
                    content_type = response.headers.get("Content-Type", "")
                    if response.status_code == 200 or "text/csv" in content_type:
                        problems.append(
                            f"student {path} status={response.status_code}"
                        )
                librarian = app_module.app.test_client()
                librarian.post(
                    "/login",
                    data={
                        "username": "librarian",
                        "password": "library123",
                        "csrf_token": fetch_csrf_token(librarian, "/login"),
                    },
                )
                for path in EXPORT_PATHS:
                    response = librarian.get(path)
                    if response.status_code != 200:
                        problems.append(
                            f"librarian {path} status={response.status_code}"
                        )
            finally:
                app_module.app.config["TESTING"] = True
            return (
                not problems,
                "; ".join(problems[:5])
                or "anon -> login on all three; student refused; "
                "librarian 200 on all three",
            )

        def test_csv_empty_db():
            empty_path = Path(temp_dir) / "empty.db"
            empty_conn = sqlite3.connect(empty_path)
            try:
                empty_conn.executescript(seed.SCHEMA_SQL)
                ensure_support_schema(empty_conn)
                empty_conn.commit()
            finally:
                empty_conn.close()
            original_db = app_module.app.config["DB_PATH"]
            app_module.app.config["DB_PATH"] = str(empty_path)
            problems = []
            try:
                for path, (_filename, headers) in EXPORT_PATHS.items():
                    response = client.get(path)
                    rows = _csv_rows(response)
                    if response.status_code != 200 or rows != [headers]:
                        problems.append(
                            f"{path} status={response.status_code} rows={rows!r}"
                        )
            finally:
                app_module.app.config["DB_PATH"] = original_db
            return (
                not problems,
                "; ".join(problems[:5])
                or "header-only 200 on all three exports with an empty DB",
            )

        # ------------------------------------------------------------------
        # CSV import: books and members (librarian-only, all-or-nothing)
        # ------------------------------------------------------------------
        def _import_counts():
            return {
                table: conn.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
                for table in ("books", "copies", "members", "users")
            }

        def _import_token(http_client, page):
            html = http_client.get(page).get_data(as_text=True)
            match = re.search(r'name="csrf_token" value="([^"]+)"', html)
            return match.group(1) if match else ""

        def _upload(http_client, path, payload, token="TOKEN", filename="import.csv"):
            data = {"csv_file": (io.BytesIO(payload), filename)}
            if token == "TOKEN":
                page = "/catalog" if path.startswith("/catalog") else "/members"
                data["csrf_token"] = _import_token(http_client, page)
            elif token is not None:
                data["csrf_token"] = token
            return http_client.post(
                path,
                data=data,
                content_type="multipart/form-data",
                follow_redirects=True,
            )

        def test_import_books_happy():
            before = _import_counts()
            payload = (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Alpha,Author One,9789990000011,Testing,2\n"
                "=CSVIMPORT Formula Title,Author Two,9789990000012,Testing,1\n"
                "CSVIMPORT Gamma,Author Three,9789990000013,Testing,3\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            rows = conn.execute(
                "SELECT title, author, isbn, category FROM books "
                "WHERE isbn LIKE '978999000001%' ORDER BY isbn"
            ).fetchall()
            copies = conn.execute(
                "SELECT COUNT(*) FROM copies c JOIN books b ON b.id = c.book_id "
                "WHERE b.isbn LIKE '978999000001%' AND c.status = 'available'"
            ).fetchone()[0]
            ok = (
                response.status_code == 200
                and "Imported 3 book(s) with 6 copies" in text
                and after["books"] == before["books"] + 3
                and after["copies"] == before["copies"] + 6
                and [tuple(row) for row in rows] == [
                    ("CSVIMPORT Alpha", "Author One", "9789990000011", "Testing"),
                    ("=CSVIMPORT Formula Title", "Author Two", "9789990000012", "Testing"),
                    ("CSVIMPORT Gamma", "Author Three", "9789990000013", "Testing"),
                ]
                and copies == 6
            )
            return (
                ok,
                f"books {before['books']}->{after['books']}, "
                f"copies {before['copies']}->{after['copies']}; "
                "formula-led title stored literally",
            )

        def test_import_members_happy():
            before = _import_counts()
            payload = (
                "name,course,year_level\n"
                "CSVIMPORT Person One,BS Computer Science,2\n"
                "CSVIMPORT Person Two,BS Mathematics,4\n"
            ).encode()
            response = _upload(client, "/members/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            rows = conn.execute(
                "SELECT name, course, year_level FROM members "
                "WHERE name LIKE 'CSVIMPORT%' ORDER BY name"
            ).fetchall()
            ok = (
                response.status_code == 200
                and "Imported 2 member(s)" in text
                and after["members"] == before["members"] + 2
                and after["users"] == before["users"]
                and [tuple(row) for row in rows] == [
                    ("CSVIMPORT Person One", "BS Computer Science", 2),
                    ("CSVIMPORT Person Two", "BS Mathematics", 4),
                ]
            )
            return (
                ok,
                f"members {before['members']}->{after['members']}, "
                f"users unchanged at {after['users']} (no portal accounts)",
            )

        def test_import_bad_header():
            problems = []
            cases = [
                ("/catalog/import", b"wrong,header\nA,B\n",
                 "title,author,isbn,category,copies"),
                ("/members/import", b"name,course\nA,B\n",
                 "name,course,year_level"),
                ("/catalog/import", b"title,author,isbn,category,copies\n",
                 "no data rows"),
            ]
            for path, payload, needle in cases:
                before = _import_counts()
                response = _upload(client, path, payload)
                text = response.get_data(as_text=True)
                after = _import_counts()
                if not (
                    response.status_code == 200
                    and "Import refused" in text
                    and "nothing was imported" in text
                    and needle in text
                    and after == before
                ):
                    problems.append(f"{path} payload={payload[:24]!r} after={after} before={before}")
            return (
                not problems,
                "; ".join(problems[:3]) or "bad/missing headers and header-only file refused, zero delta",
            )

        def test_import_one_bad_row_all_or_nothing():
            before = _import_counts()
            payload = (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Atomic One,Author,9789990000021,Testing,1\n"
                "CSVIMPORT Atomic Two,Author,9789990000022,Testing,99\n"
                "CSVIMPORT Atomic Three,Author,9789990000023,Testing,1\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            leaked = conn.execute(
                "SELECT COUNT(*) FROM books WHERE isbn = '9789990000021'"
            ).fetchone()[0]
            ok = (
                response.status_code == 200
                and "Import refused" in text
                and "line 3" in text
                and "copies must be a whole number between 1 and 20" in text
                and after == before
                and leaked == 0
            )
            return (
                ok,
                f"line 3 copies=99 refused; books/copies delta "
                f"{after['books'] - before['books']}/{after['copies'] - before['copies']}, clean row absent",
            )

        def test_import_duplicate_isbn():
            problems = []
            cases = [
                (
                    "title,author,isbn,category,copies\n"
                    "CSVIMPORT Dup DB,Author,9780000000001,Testing,1\n",
                    "line 2",
                ),
                (
                    "title,author,isbn,category,copies\n"
                    "CSVIMPORT Dup File A,Author,9789990000031,Testing,1\n"
                    "CSVIMPORT Dup File B,Author,9789990000031,Testing,1\n",
                    "line 3",
                ),
            ]
            for body, needle in cases:
                before = _import_counts()
                response = _upload(client, "/catalog/import", body.encode())
                text = response.get_data(as_text=True)
                after = _import_counts()
                if not (
                    "Import refused" in text
                    and "already exists" in text
                    and needle in text
                    and after == before
                ):
                    problems.append(f"needle={needle} text_ok={'already exists' in text}")
            return (
                not problems,
                "; ".join(problems[:2]) or "DB duplicate (line 2) and within-file duplicate (line 3) refused, zero delta",
            )

        def test_import_missing_and_malformed_rows():
            problems = []
            cases = [
                ("/catalog/import",
                 "title,author,isbn,category,copies\n"
                 ",Author,9789990000071,Testing,1\n", "title is required"),
                ("/catalog/import",
                 "title,author,isbn,category,copies\n"
                 "CSVIMPORT Short Row,Author,9789990000072\n",
                 "expected 5 columns, found 3"),
                ("/members/import",
                 "name,course,year_level\nCSVIMPORT No Course,,2\n",
                 "course is required"),
                ("/members/import",
                 "name,course,year_level\nCSVIMPORT Bad Year,BS CS,9\n",
                 "year_level must be 1, 2, 3, or 4"),
                ("/catalog/import",
                 "title,author,isbn,category,copies\n"
                 "CSVIMPORT Bad ISBN,Author,12345,Testing,1\n",
                 "ISBN must be a valid ISBN-10 or ISBN-13"),
            ]
            for path, body, needle in cases:
                before = _import_counts()
                response = _upload(client, path, body.encode())
                text = response.get_data(as_text=True)
                after = _import_counts()
                if not (
                    "Import refused" in text and needle in text and after == before
                ):
                    problems.append(f"{path} needle={needle!r} found={needle in text}")
            return (
                not problems,
                "; ".join(problems[:3]) or "missing fields, short row, bad year, malformed ISBN refused with reasons, zero delta",
            )

        def test_import_caps():
            problems = []
            before = _import_counts()
            many_rows = ["name,course,year_level"] + [
                f"CSVIMPORT Cap {i},BS CS,1" for i in range(1001)
            ]
            response = _upload(
                client, "/members/import", ("\n".join(many_rows) + "\n").encode()
            )
            text = response.get_data(as_text=True)
            after = _import_counts()
            if not (
                "Import refused" in text and "more than 1000 data rows" in text
                and after == before
            ):
                problems.append("row cap (1001 rows) not refused cleanly")
            before = _import_counts()
            huge = (
                "title,author,isbn,category,copies\n"
                + ("x" * (1024 * 1024 + 16))
                + ",Author,9789990000081,Testing,1\n"
            ).encode()
            response = _upload(client, "/catalog/import", huge)
            text = response.get_data(as_text=True)
            after = _import_counts()
            # Merged MAX_CONTENT_LENGTH (1 MiB) may refuse at the framework
            # layer with 413 before the view's own byte cap runs; either is
            # a clean refusal with zero delta.
            refused_cleanly = (
                (
                    response.status_code == 200
                    and "Import refused" in text and "KiB limit" in text
                )
                or response.status_code == 413
            ) and after == before
            if not refused_cleanly:
                problems.append(f"byte cap status={response.status_code}")
            return (
                not problems,
                "; ".join(problems[:2]) or "1001 rows and >1 MiB file refused cleanly (no 500), zero delta",
            )

        def test_import_bom_tolerated():
            before = _import_counts()
            payload = b"\xef\xbb\xbf" + (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Bom Book,Author,9789990000041,Testing,1\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            ok = (
                "Imported 1 book(s)" in text
                and after["books"] == before["books"] + 1
                and after["copies"] == before["copies"] + 1
            )
            return ok, f"UTF-8 BOM file imported; books {before['books']}->{after['books']}"

        def test_import_blank_lines_skipped():
            before = _import_counts()
            payload = (
                "title,author,isbn,category,copies\n"
                "\n"
                "CSVIMPORT Blank One,Author,9789990000051,Testing,1\n"
                "   \n"
                "CSVIMPORT Blank Two,Author,9789990000052,Testing,2\n"
                ",,,,\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            ok = (
                "Imported 2 book(s) with 3 copies" in text
                and after["books"] == before["books"] + 2
                and after["copies"] == before["copies"] + 3
            )
            return ok, "blank lines skipped; 2 books / 3 copies imported"

        def test_import_export_format_round_trip():
            problems = []
            before = _import_counts()
            payload = (
                "book_id,title,author,isbn,category,total_copies,"
                "available_copies,on_loan_copies\n"
                "777,CSVIMPORT Export Book,Author,9789990000061,Testing,2,2,0\n"
            ).encode()
            response = _upload(client, "/catalog/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            if not (
                "Imported 1 book(s) with 2 copies" in text
                and after["books"] == before["books"] + 1
            ):
                problems.append("books export-format file did not import")
            before = _import_counts()
            payload = (
                "member_id,name,course,year_level,total_loans,"
                "active_loans,overdue_loans\n"
                "888,CSVIMPORT Export Person,BS IT,3,0,0,0\n"
            ).encode()
            response = _upload(client, "/members/import", payload)
            text = response.get_data(as_text=True)
            after = _import_counts()
            if not (
                "Imported 1 member(s)" in text
                and after["members"] == before["members"] + 1
            ):
                problems.append("members export-format file did not import")
            return (
                not problems,
                "; ".join(problems[:2]) or "PR-32 export-format files re-import unchanged (ids/derived columns ignored)",
            )

        def test_import_authz():
            problems = []
            payload = (
                "title,author,isbn,category,copies\n"
                "CSVIMPORT Authz,Author,9789990000091,Testing,1\n"
            ).encode()
            app_module.app.config["TESTING"] = False
            try:
                before = _import_counts()
                anon = app_module.app.test_client()
                for path in ("/catalog/import", "/members/import"):
                    # Valid token: the global CSRF guard runs before auth,
                    # so the anon redirect asserted here needs a real token.
                    response = anon.post(
                        path,
                        data={
                            "csv_file": (io.BytesIO(payload), "x.csv"),
                            "csrf_token": fetch_csrf_token(anon, "/login"),
                        },
                        content_type="multipart/form-data",
                    )
                    location = response.headers.get("Location", "")
                    if response.status_code != 302 or "/login" not in location:
                        problems.append(
                            f"anon {path} status={response.status_code} location={location}"
                        )
                student = app_module.app.test_client()
                student.post(
                    "/login",
                    data={
                        "username": "student",
                        "password": "student123",
                        "csrf_token": fetch_csrf_token(student, "/login"),
                    },
                    follow_redirects=True,
                )
                for path in ("/catalog/import", "/members/import"):
                    response = student.post(
                        path,
                        data={
                            "csv_file": (io.BytesIO(payload), "x.csv"),
                            "csrf_token": fetch_csrf_token(student, "/catalog"),
                        },
                        content_type="multipart/form-data",
                    )
                    if response.status_code != 302:
                        problems.append(f"student {path} status={response.status_code}")
                librarian = app_module.app.test_client()
                librarian.post(
                    "/login",
                    data={"username": "librarian", "password": "library123"},
                )
                for path in ("/catalog/import", "/members/import"):
                    response = _upload(librarian, path, payload, token=None)
                    if response.status_code != 400:
                        problems.append(f"librarian tokenless {path} status={response.status_code}")
                response = _upload(librarian, "/catalog/import", payload, token="wrong-token")
                if response.status_code != 400:
                    problems.append(f"librarian wrong-token status={response.status_code}")
                after = _import_counts()
                if after != before:
                    problems.append(f"authz attempts changed counts {before}->{after}")
            finally:
                app_module.app.config["TESTING"] = True
            return (
                not problems,
                "; ".join(problems[:3]) or "anon->login, student refused, librarian tokenless/wrong-token 400 on both kinds, zero delta",
            )

        # ------------------------------------------------------------------
        # Copy lifecycle: damage / repair / lose / withdraw
        #
        # Semantics under test: lost and withdrawn are terminal (no restore
        # action exists); double-marking the same state is refused, not a
        # no-op; an on-loan copy refuses every lifecycle action (return it
        # first). Fixture book FX is built once, lazily, on this seeded DB.
        # ------------------------------------------------------------------
        fx = {}

        def _lifecycle_fixture():
            if "error" in fx:
                raise fx["error"]
            if fx:
                return fx
            try:
                return _build_lifecycle_fixture()
            except Exception as exc:  # every lifecycle record fails the same way
                fx["error"] = exc
                raise

        def _build_lifecycle_fixture():
            book_id = conn.execute(
                "SELECT COALESCE(MAX(id), 0) + 1 FROM books"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO books (id, title, author, isbn, category) "
                "VALUES (?, 'Lifecycle Fixture', 'Check Fixture', "
                "'9780000099999', 'Fixtures')",
                (book_id,),
            )
            copies = {}
            for n in range(1, 9):
                status = {6: "on_loan", 7: "held", 8: "damaged"}.get(n, "available")
                conn.execute(
                    "INSERT INTO copies (id, book_id, accession_no, status) "
                    "VALUES (?, ?, ?, ?)",
                    (9000 + n, book_id, f"A900{n}", status),
                )
                copies[n] = 9000 + n
            # Member 25 holds copy 6; members 23/24 returned copies 2/3 in
            # the past, so shortage demand for this title is exactly 3.
            conn.execute(
                "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on) "
                "VALUES (?, 25, date('now', '-14 days'), date('now'), NULL)",
                (copies[6],),
            )
            for n, member_id in ((2, 23), (3, 24)):
                conn.execute(
                    "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on, returned_on) "
                    "VALUES (?, ?, date('now', '-90 days'), date('now', '-76 days'), "
                    "date('now', '-80 days'))",
                    (copies[n], member_id),
                )
            fx.update(book_id=book_id, copies=copies)
            return fx

        def _copy_status(copy_id):
            return conn.execute(
                "SELECT status FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()[0]

        def _lifecycle_token(book_id):
            text = client.get(f"/catalog/{book_id}").get_data(as_text=True)
            marker = 'name="csrf_token" value="'
            start = text.find(marker)
            if start < 0:
                return ""
            return text[start + len(marker):].split('"', 1)[0]

        def _lifecycle(book_id, copy_id, action, token="__get__", follow=True):
            if token == "__get__":
                token = _lifecycle_token(book_id)
            data = {"action": action}
            if token is not None:
                data["csrf_token"] = token
            return client.post(
                f"/catalog/{book_id}/copies/{copy_id}/lifecycle",
                data=data,
                follow_redirects=follow,
            )

        def test_lifecycle_damage_repair():
            f = _lifecycle_fixture()
            copy_id = f["copies"][1]
            page = _lifecycle(f["book_id"], copy_id, "damage")
            text = page.get_data(as_text=True)
            stamps = conn.execute(
                "SELECT status_changed_on = date('now', 'localtime'), "
                "status_changed_by FROM copies WHERE id = ?", (copy_id,)
            ).fetchone()
            ok = (
                page.status_code == 200
                and _copy_status(copy_id) == "damaged"
                and "marked damaged" in text
                and stamps[0] == 1 and stamps[1] == "librarian"
            )
            # Double-marking is refused, not a silent no-op.
            page2 = _lifecycle(f["book_id"], copy_id, "damage")
            ok = ok and _copy_status(copy_id) == "damaged" \
                and "refused" in page2.get_data(as_text=True).lower()
            page3 = _lifecycle(f["book_id"], copy_id, "repair")
            ok = ok and _copy_status(copy_id) == "available" \
                and "repaired" in page3.get_data(as_text=True)
            page4 = _lifecycle(f["book_id"], copy_id, "repair")
            ok = ok and _copy_status(copy_id) == "available" \
                and "refused" in page4.get_data(as_text=True).lower()
            return ok, "available->damaged (stamped by librarian) ->repair->available; repeats refused"

        def test_lifecycle_lose_withdraw():
            f = _lifecycle_fixture()
            c = f["copies"]
            _lifecycle(f["book_id"], c[2], "damage")
            page = _lifecycle(f["book_id"], c[2], "lose")
            ok = _copy_status(c[2]) == "lost" and "marked lost" in page.get_data(as_text=True)
            page = _lifecycle(f["book_id"], c[3], "lose")
            ok = ok and _copy_status(c[3]) == "lost" \
                and "marked lost" in page.get_data(as_text=True)
            page = _lifecycle(f["book_id"], c[4], "withdraw")
            ok = ok and _copy_status(c[4]) == "withdrawn" \
                and "withdrawn from the collection" in page.get_data(as_text=True)
            _lifecycle(f["book_id"], c[5], "damage")
            page = _lifecycle(f["book_id"], c[5], "withdraw")
            ok = ok and _copy_status(c[5]) == "withdrawn" \
                and "withdrawn from the collection" in page.get_data(as_text=True)
            return ok, "lose from available/damaged, withdraw from available/damaged"

        def test_lifecycle_on_loan_refusals():
            f = _lifecycle_fixture()
            copy_id = f["copies"][6]
            ok = True
            for action in ("damage", "repair", "lose", "withdraw"):
                page = _lifecycle(f["book_id"], copy_id, action)
                text = page.get_data(as_text=True).lower()
                ok = ok and _copy_status(copy_id) == "on_loan" \
                    and "refused" in text and "on loan" in text \
                    and "return it first" in text
            return ok, "every lifecycle action on an on-loan copy refused, no mutation"

        def test_lifecycle_terminal_and_held():
            f = _lifecycle_fixture()
            c = f["copies"]
            ok = True
            for copy_id, action in (
                (c[3], "damage"), (c[3], "repair"), (c[3], "restore"),
                (c[4], "lose"), (c[4], "repair"),
            ):
                page = _lifecycle(f["book_id"], copy_id, action)
                ok = ok and "refused" in page.get_data(as_text=True).lower()
            ok = ok and _copy_status(c[3]) == "lost" \
                and _copy_status(c[4]) == "withdrawn"
            page = _lifecycle(f["book_id"], c[7], "damage")
            text = page.get_data(as_text=True).lower()
            ok = ok and _copy_status(c[7]) == "held" and "refused" in text \
                and "held" in text
            return ok, "lost/withdrawn terminal (incl. bogus restore), held refused"

        def test_lifecycle_borrow_refused():
            f = _lifecycle_fixture()
            c = f["copies"]
            member_id = conn.execute(
                "SELECT id FROM members WHERE id NOT IN "
                "(SELECT member_id FROM loans WHERE copy_id IN "
                f"({c[2]}, {c[4]}, {c[8]})) "
                # Loan-limit eligible only, else a limit refusal (merged
                # ahead) would mask the copy-status refusal asserted here.
                "AND NOT EXISTS (SELECT 1 FROM loans lo WHERE lo.member_id = members.id "
                "AND lo.returned_on IS NULL AND lo.due_on < date('now', 'localtime')) "
                "AND (SELECT COUNT(*) FROM loans la WHERE la.member_id = members.id "
                "AND la.returned_on IS NULL) < 5 "
                "AND NOT EXISTS (SELECT 1 FROM fines f WHERE f.member_id = members.id "
                "AND f.assessed_cents > COALESCE((SELECT SUM(t.amount_cents) "
                "FROM fine_transactions t WHERE t.fine_id = f.id), 0)) "
                "ORDER BY id LIMIT 1"
            ).fetchone()[0]
            ok = True
            for copy_id, word in ((c[8], "damaged"), (c[2], "lost"), (c[4], "withdrawn")):
                before = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE copy_id = ? "
                    "AND returned_on IS NULL", (copy_id,),
                ).fetchone()[0]
                page = csrf_post(
                    client, "/borrow",
                    {"member_id": member_id, "copy_id": copy_id, "days": 14},
                )
                text = page.get_data(as_text=True).lower()
                after = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE copy_id = ? "
                    "AND returned_on IS NULL", (copy_id,),
                ).fetchone()[0]
                ok = ok and "refused" in text and word in text and after == before
            return ok, "borrowing damaged/lost/withdrawn fixture copies refused"

        def test_lifecycle_counts_honest():
            f = _lifecycle_fixture()
            c = f["copies"]
            sql_available = conn.execute(
                "SELECT COUNT(*) FROM copies WHERE book_id = ? AND status = 'available'",
                (f["book_id"],),
            ).fetchone()[0]
            _, _, dm_available = dm.available_copies(conn, f["book_id"])
            catalog_row = [
                r for r in app_module.catalog_rows(conn, "9780000099999")
                if r["id"] == f["book_id"]
            ][0]
            detail = client.get(f"/catalog/{f['book_id']}").get_data(as_text=True)
            shortage = [
                case for case in dm.shortage_cases(conn)["cases"]
                if case["book_id"] == f["book_id"]
            ]
            ok = (
                sql_available == 1
                and len(dm_available) == 1 and dm_available == {c[1]}
                and catalog_row["available"] == 1 and catalog_row["owned"] == 8
                and "1 available" in detail
                and ">Damaged<" in detail and ">Lost<" in detail
                and ">Withdrawn<" in detail
                and len(shortage) == 1
                and shortage[0]["demand"] == 3
                and shortage[0]["available"] == 1
                and shortage[0]["shortfall"] == 2
            )
            # Dashboard spot-check: damaging the last free copy drops the
            # global available count by one; copies total is unchanged.
            before = app_module.dashboard_stats(conn)
            _lifecycle(f["book_id"], c[1], "damage")
            mid = app_module.dashboard_stats(conn)
            _lifecycle(f["book_id"], c[1], "repair")
            after = app_module.dashboard_stats(conn)
            ok = ok and mid["available"] == before["available"] - 1 \
                and mid["copies"] == before["copies"] \
                and after["available"] == before["available"]
            return ok, "book detail/catalog/dashboard/shortage counts exclude lifecycle copies"

        def test_lifecycle_authz():
            f = _lifecycle_fixture()
            copy_id = f["copies"][1]
            ok = True
            try:
                app_module.app.config["TESTING"] = False
                csrf_post(client, "/logout", {})
                client.post(
                    "/login",
                    data={
                        "username": "student",
                        "password": "student123",
                        "csrf_token": fetch_csrf_token(client, "/login"),
                    },
                    follow_redirects=True,
                )
                client.get(f"/catalog/{f['book_id']}")
                with client.session_transaction() as sess:
                    token = sess.get("_csrf_token", "")
                page = _lifecycle(f["book_id"], copy_id, "damage", token=token, follow=False)
                # librarian_required bounces students to the dashboard ("/").
                ok = ok and page.status_code == 302 \
                    and (page.headers.get("Location") or "").split("?")[0] in ("", "/") \
                    and _copy_status(copy_id) == "available"
                csrf_post(client, "/logout", {})
                page = _lifecycle(
                    f["book_id"], copy_id, "damage",
                    token=fetch_csrf_token(client, "/login"), follow=False,
                )
                ok = ok and page.status_code == 302 \
                    and "login" in (page.headers.get("Location") or "") \
                    and _copy_status(copy_id) == "available"
            finally:
                app_module.app.config["TESTING"] = True
            # Tokenless librarian POST: 400, no mutation.
            _lifecycle_token(f["book_id"])
            page = _lifecycle(f["book_id"], copy_id, "damage", token=None, follow=False)
            ok = page.status_code == 400 and _copy_status(copy_id) == "available"
            return ok, "student refused, anon redirected, tokenless POST is 400"

        def test_lifecycle_migration():
            # Distinct filename: PR-12's legacy-DB record owns "legacy.db".
            legacy_path = Path(temp_dir) / "legacy-lifecycle.db"
            lconn = sqlite3.connect(legacy_path)
            lconn.executescript(
                """
                CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                    author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE, category TEXT NOT NULL);
                CREATE TABLE copies (id INTEGER PRIMARY KEY,
                    book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                    accession_no TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK (status IN ('available', 'on_loan')));
                CREATE TABLE members (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                    course TEXT NOT NULL,
                    year_level INTEGER NOT NULL CHECK (year_level BETWEEN 1 AND 4));
                CREATE TABLE loans (id INTEGER PRIMARY KEY,
                    copy_id INTEGER NOT NULL REFERENCES copies(id),
                    member_id INTEGER NOT NULL REFERENCES members(id),
                    borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL, returned_on TEXT,
                    CHECK (due_on >= borrowed_on),
                    CHECK (returned_on IS NULL OR returned_on >= borrowed_on));
                INSERT INTO books VALUES (1, 'Legacy Title', 'Legacy Author', '9780000000001', 'Legacy');
                INSERT INTO copies VALUES (1, 1, 'L0001', 'available');
                INSERT INTO copies VALUES (2, 1, 'L0002', 'on_loan');
                INSERT INTO copies VALUES (3, 1, 'L0003', 'available');
                INSERT INTO members VALUES (1, 'Legacy Member', 'BS CS', 2);
                INSERT INTO loans VALUES (1, 2, 1, '2026-01-01', '2026-01-15', NULL);
                INSERT INTO loans VALUES (2, 1, 1, '2025-01-01', '2025-01-15', '2025-01-10');
                """
            )
            lconn.commit()
            lconn.close()
            mconn = sqlite3.connect(legacy_path, isolation_level=None)
            try:
                mconn.row_factory = sqlite3.Row
                mconn.execute("PRAGMA foreign_keys = ON")
                support.ensure_support_schema(mconn)
                sql_text = mconn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='copies'"
                ).fetchone()[0].lower()
                preserved = (
                    mconn.execute("SELECT COUNT(*) FROM copies").fetchone()[0] == 3
                    and mconn.execute("SELECT COUNT(*) FROM loans").fetchone()[0] == 2
                    and mconn.execute("SELECT status FROM copies WHERE id = 2").fetchone()[0] == "on_loan"
                    and mconn.execute("PRAGMA foreign_key_check").fetchone() is None
                )
                mconn.execute("UPDATE copies SET status = 'damaged' WHERE id = 1")
                widened = all(
                    f"'{s}'" in sql_text
                    for s in ("available", "on_loan", "held", "damaged", "lost", "withdrawn")
                )
                support.ensure_support_schema(mconn)  # idempotent second pass
                still = mconn.execute("SELECT COUNT(*) FROM copies").fetchone()[0] == 3
            finally:
                mconn.close()
            fresh_path = Path(temp_dir) / "fresh.db"
            seed.seed_database(fresh_path, verbose=False, scale=seed_data.SMALL)
            fconn = sqlite3.connect(fresh_path, isolation_level=None)
            try:
                status_counts = dict(fconn.execute(
                    "SELECT status, COUNT(*) FROM copies GROUP BY status"
                ).fetchall())
            finally:
                fconn.close()
            # Nested-transaction contract (sol-loop S1): the rebuild must
            # never commit a caller's open transaction out from under them.
            nested_path = Path(temp_dir) / "legacy-nested.db"
            nconn = sqlite3.connect(nested_path)
            try:
                nconn.executescript(
                    """
                    CREATE TABLE books (id INTEGER PRIMARY KEY, title TEXT NOT NULL,
                        author TEXT NOT NULL, isbn TEXT NOT NULL UNIQUE, category TEXT NOT NULL);
                    CREATE TABLE copies (id INTEGER PRIMARY KEY,
                        book_id INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
                        accession_no TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL CHECK (status IN ('available', 'on_loan')));
                    INSERT INTO books VALUES (1, 'Nested', 'N', '9780000000002', 'N');
                    INSERT INTO copies VALUES (1, 1, 'N0001', 'available');
                    """
                )
                nconn.commit()
                nconn.execute(
                    "INSERT INTO books VALUES (2, 'Caller Row', 'C', '9780000000003', 'C')"
                )
                nested_ok = nconn.in_transaction
                support._ensure_copy_lifecycle_statuses(nconn)
                nested_ok = nested_ok and nconn.in_transaction
                nconn.rollback()
                nested_sql = nconn.execute(
                    "SELECT sql FROM sqlite_master WHERE type='table' AND name='copies'"
                ).fetchone()[0].lower()
                nested_ok = nested_ok and "'damaged'" not in nested_sql \
                    and nconn.execute("SELECT COUNT(*) FROM books").fetchone()[0] == 1
            finally:
                nconn.close()
            ok = preserved and widened and still and nested_ok \
                and status_counts == {"available": 62, "on_loan": 28}
            return ok, "legacy CHECK rebuilt preserving copies/loans; seeded status counts unchanged; caller txn intact"

        # ------------------------------------------------------------------
        # Announcements: librarian-authored broadcast, student read-only.
        # Caps: title 120 / body 2000 chars. Expiry: empty = none, active
        # through expires_on day, a past date at creation is refused.
        # ------------------------------------------------------------------
        ann_today = date.today()
        ann_future = (ann_today + timedelta(days=7)).isoformat()
        ann_past = (ann_today - timedelta(days=1)).isoformat()

        def _ann_count():
            return conn.execute(
                "SELECT COUNT(*) FROM announcements"
            ).fetchone()[0]

        def _ann_id(title):
            row = conn.execute(
                "SELECT id FROM announcements WHERE title = ?", (title,)
            ).fetchone()
            return row[0] if row else None

        def _ann_client(username, password):
            c = app_module.app.test_client()
            c.post(
                "/login",
                data={
                    "username": username,
                    "password": password,
                    "csrf_token": fetch_csrf_token(c, "/login"),
                },
                follow_redirects=True,
            )
            return c

        def _ann_token(c):
            page = c.get("/announcements")
            match = re.search(
                r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True)
            )
            return match.group(1) if match else ""

        def _ann_create(c, token, title, body, expires=""):
            return c.post(
                "/announcements",
                data={"title": title, "body": body,
                      "expires_on": expires, "csrf_token": token},
                follow_redirects=False,
            )

        def _student_html():
            student = _ann_client("student", "student123")
            return student.get("/").get_data(as_text=True)

        def test_ann_schema():
            cols = {r[1] for r in conn.execute("PRAGMA table_info(announcements)")}
            before = _ann_count()
            ensure_support_schema(conn)
            ensure_support_schema(conn)
            ok = (
                {"id", "title", "body", "created_by", "created_on",
                 "expires_on"} <= cols
                and before == 0
                and _ann_count() == 0
            )
            return ok, f"columns={sorted(cols)}, seeded rows={before}, idempotent re-ensure"

        def test_ann_create_visible_escaped():
            lib = _ann_client("librarian", "library123")
            token = _ann_token(lib)
            pages = [
                _ann_create(lib, token, "ANN-FUTURE Reading week",
                            "Evening hours this week.", ann_future),
                _ann_create(lib, token, "ANN-OPEN Welcome back",
                            "Return overdue items at the desk."),
                _ann_create(lib, token, "ANN-SCRIPT <script>alert(1)</script>",
                            "ANN-BODY <script>alert(2)</script> <b>bold</b>"),
            ]
            html = _student_html()
            pos = [html.find(m) for m in ("ANN-SCRIPT", "ANN-OPEN", "ANN-FUTURE")]
            lib_html = lib.get("/").get_data(as_text=True)
            byline = conn.execute(
                "SELECT created_by, expires_on FROM announcements WHERE title = ?",
                ("ANN-OPEN Welcome back",),
            ).fetchone()
            ok = (
                all(p.status_code == 302 for p in pages)
                and _ann_count() == 3
                and -1 < pos[0] < pos[1] < pos[2]
                and "<script>alert(1)</script>" not in html
                and "<script>alert(2)</script>" not in html
                and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
                and "ANN-FUTURE Reading week" in lib_html
                and byline["created_by"] == "librarian"
                and byline["expires_on"] is None
            )
            return ok, "newest-first on student dashboard, markup escaped, librarian dashboard shows notice"

        def test_ann_refusals_preserved():
            lib = _ann_client("librarian", "library123")
            token = _ann_token(lib)
            before = _ann_count()
            cases = [
                ({"title": "", "body": "PRESERVE-BODY-1", "expires_on": ann_future},
                 "title is required", "PRESERVE-BODY-1"),
                ({"title": "PRESERVE-TITLE-2", "body": "", "expires_on": ""},
                 "body is required", "PRESERVE-TITLE-2"),
                ({"title": "T" * 121, "body": "over cap title body", "expires_on": ""},
                 "120 characters", "over cap title body"),
                ({"title": "over cap body title", "body": "B" * 2001, "expires_on": ""},
                 "2000 characters", "over cap body title"),
                ({"title": "PRESERVE-PAST", "body": "past expiry body",
                  "expires_on": ann_past},
                 "expiry date is in the past", "PRESERVE-PAST"),
                ({"title": "PRESERVE-BADDATE", "body": "bad date body",
                  "expires_on": "not-a-date"},
                 "expiry must be a date", "PRESERVE-BADDATE"),
            ]
            ok = True
            for data, message, preserved in cases:
                page = lib.post(
                    "/announcements",
                    data={**data, "csrf_token": token},
                    follow_redirects=False,
                )
                text = page.get_data(as_text=True)
                ok = ok and page.status_code == 200 and message in text and preserved in text
            ok = ok and _ann_count() == before
            return ok, "empty/over-cap/past/bad-expiry refused, form preserved, no rows"

        def test_ann_expiry_lifecycle():
            lib = _ann_client("librarian", "library123")
            token = _ann_token(lib)
            page = _ann_create(lib, token, "ANN-EXPIRING Soon gone",
                               "Visible today only.", ann_today.isoformat())
            seen_today = "ANN-EXPIRING Soon gone" in _student_html()
            # Date-shift fixture: simulate the expiry day passing.
            conn.execute(
                "UPDATE announcements SET expires_on = ? WHERE title = ?",
                (ann_past, "ANN-EXPIRING Soon gone"),
            )
            html = _student_html()
            manage = lib.get("/announcements").get_data(as_text=True)
            ok = (
                page.status_code == 302
                and seen_today
                and "ANN-EXPIRING Soon gone" not in html
                and "ANN-EXPIRING Soon gone" in manage
                and "Expired" in manage
                and _ann_id("ANN-EXPIRING Soon gone") is not None
                and "ANN-FUTURE Reading week" in html
            )
            return ok, "expiring-today visible, date-shifted expired hidden from student, kept for librarian"

        def test_ann_dashboard_cap():
            lib = _ann_client("librarian", "library123")
            token = _ann_token(lib)
            for i in (1, 2, 3):
                _ann_create(lib, token, f"ANN-CAP-{i} Extra notice", f"Cap body {i}.")
            html = _student_html()
            manage = lib.get("/announcements").get_data(as_text=True)
            ok = (
                "ANN-CAP-3" in html
                and "ANN-CAP-1" in html
                and "ANN-FUTURE Reading week" not in html
                and "Showing latest 5 of 6" in html
                and "ANN-FUTURE Reading week" in manage
                and "ANN-EXPIRING Soon gone" in manage
            )
            return ok, "student shows latest 5 of 6 active; manage page lists all incl expired"

        def test_ann_delete():
            lib = _ann_client("librarian", "library123")
            token = _ann_token(lib)
            target = _ann_id("ANN-OPEN Welcome back")
            before = _ann_count()
            page = lib.post(
                f"/announcements/{target}/delete",
                data={"csrf_token": token}, follow_redirects=False,
            )
            missing = lib.post(
                "/announcements/999999/delete",
                data={"csrf_token": token}, follow_redirects=False,
            )
            ok = (
                target is not None
                and page.status_code == 302
                and _ann_count() == before - 1
                and "ANN-OPEN Welcome back" not in _student_html()
                and "ANN-OPEN Welcome back" not in lib.get("/announcements").get_data(as_text=True)
                and missing.status_code == 404
            )
            return ok, "hard delete removes for everyone; unknown id 404"

        def test_ann_authz():
            lib = _ann_client("librarian", "library123")
            keep_id = _ann_id("ANN-FUTURE Reading week")
            before = _ann_count()
            ok = True
            try:
                app_module.app.config["TESTING"] = False
                student = _ann_client("student", "student123")
                got = student.get("/announcements")
                # Real session token: the global guard now runs before
                # auth, so a bogus token would 400 instead of reaching
                # the librarian-only redirect asserted here.
                student_token = fetch_csrf_token(student, "/my-loans")
                created = student.post(
                    "/announcements",
                    data={"title": "STUDENT-SHOULD-FAIL", "body": "x",
                          "csrf_token": student_token},
                    follow_redirects=False,
                )
                deleted = student.post(
                    f"/announcements/{keep_id}/delete",
                    data={"csrf_token": student_token}, follow_redirects=False,
                )
                student_html = student.get("/").get_data(as_text=True)
                anon = app_module.app.test_client()
                anon_get = anon.get("/announcements")
                anon_post = anon.post(
                    "/announcements",
                    data={"title": "ANON-SHOULD-FAIL", "body": "x",
                          "csrf_token": fetch_csrf_token(anon, "/login")},
                    follow_redirects=False,
                )
                ok = (
                    got.status_code == 302
                    and "login" not in (got.headers.get("Location") or "")
                    and created.status_code == 302
                    and deleted.status_code == 302
                    and 'href="/announcements"' not in student_html
                    and 'action="/announcements' not in student_html
                    and anon_get.status_code == 302
                    and "login" in (anon_get.headers.get("Location") or "")
                    and anon_post.status_code == 302
                    and _ann_count() == before
                    and _ann_id("ANN-FUTURE Reading week") == keep_id
                )
            finally:
                app_module.app.config["TESTING"] = True
            _ann_token(lib)  # prime the session token so "wrong" is truly wrong
            tokenless = lib.post(
                "/announcements",
                data={"title": "TOKENLESS-FAIL", "body": "x"},
                follow_redirects=False,
            )
            wrong = lib.post(
                "/announcements",
                data={"title": "TOKENLESS-FAIL", "body": "x",
                      "csrf_token": "not-the-token"},
                follow_redirects=False,
            )
            tokenless_delete = lib.post(
                f"/announcements/{keep_id}/delete", data={},
                follow_redirects=False,
            )
            ok = (
                ok
                and tokenless.status_code == 400
                and wrong.status_code == 400
                and tokenless_delete.status_code == 400
                and _ann_count() == before
                and _ann_id("ANN-FUTURE Reading week") == keep_id
            )
            return ok, "student refused, anon to login, tokenless/wrong-token 400, no mutation"

        # ------------------------------------------------------------------
        # Audit log: login, mutations, refusals, secrets, authorization
        # ------------------------------------------------------------------
        def audit_count(action=None):
            if action is None:
                return conn.execute(
                    "SELECT COUNT(*) FROM audit_events"
                ).fetchone()[0]
            return conn.execute(
                "SELECT COUNT(*) FROM audit_events WHERE action = ?", (action,)
            ).fetchone()[0]

        def latest_audit(action):
            return conn.execute(
                """
                SELECT * FROM audit_events WHERE action = ?
                ORDER BY id DESC LIMIT 1
                """,
                (action,),
            ).fetchone()

        def test_audit_log():
            problems = []

            def expect(ok, label):
                if not ok:
                    problems.append(label)

            expect(seeded_audit_count == 0,
                   f"seeded audit rows={seeded_audit_count}, expected 0")

            wrong_password = "WRONGPASSZZ-typed-secret"
            app_module.app.config["TESTING"] = False
            try:
                auth_client = app_module.app.test_client()
                before = audit_count()
                auth_client.post(
                    "/login",
                    data={
                        "username": "librarian",
                        "password": wrong_password,
                        "csrf_token": fetch_csrf_token(auth_client, "/login"),
                    },
                    follow_redirects=True,
                )
                expect(audit_count() == before + 1,
                       "failed login did not append exactly one row")
                row = latest_audit("auth.login_failed")
                expect(row is not None and row["actor_username"] == "librarian"
                       and row["actor_id"] is None,
                       "login_failed row actor snapshot wrong")
                joined = " ".join(
                    str(row[key]) for key in row.keys()
                ) if row is not None else ""
                expect(wrong_password not in joined,
                       "typed password leaked into login_failed row")

                auth_client.post(
                    "/login",
                    data={
                        "username": "librarian",
                        "password": "library123",
                        "csrf_token": fetch_csrf_token(auth_client, "/login"),
                    },
                    follow_redirects=True,
                )
                row = latest_audit("auth.login")
                expect(row is not None and row["actor_username"] == "librarian"
                       and row["actor_id"] is not None
                       and row["actor_role"] == "librarian",
                       "successful login row wrong")

                anon = app_module.app.test_client()
                anon_resp = anon.get("/audit-log")
                expect(anon_resp.status_code == 302
                       and "/login" in anon_resp.headers.get("Location", ""),
                       "anon was not redirected to login from audit page")

                student_client = app_module.app.test_client()
                student_client.post(
                    "/login",
                    data={
                        "username": "student",
                        "password": "student123",
                        "csrf_token": fetch_csrf_token(student_client, "/login"),
                    },
                    follow_redirects=True,
                )
                student_resp = student_client.get("/audit-log")
                expect(student_resp.status_code == 302,
                       "student was not refused the audit page")
            finally:
                app_module.app.config["TESTING"] = True

            # Main client may have been logged out by earlier authz
            # records in campaign order; re-login as librarian.
            client.post(
                "/login",
                data={
                    "username": "librarian",
                    "password": "library123",
                    "csrf_token": fetch_csrf_token(client, "/login"),
                },
                follow_redirects=True,
            )

            # Book create appends exactly one book.created row.
            before = audit_count("book.created")
            csrf_post(
                client, "/catalog/add",
                {
                    "title": "Audit Probe Book", "author": "Probe Author",
                    "isbn": "9789990000071", "category": "Fiction",
                    "copies": 2,
                },
            )
            row = latest_audit("book.created")
            expect(audit_count("book.created") == before + 1
                   and row is not None and row["target_type"] == "book"
                   and row["actor_username"] == "librarian"
                   and "Audit Probe Book" in row["details"],
                   "book.created row wrong")

            # Member create appends exactly one member.created row.
            before = audit_count("member.created")
            csrf_post(
                client, "/members/add",
                {"name": "Audit Probe Member", "course": "BSIT",
                 "year_level": 2},
            )
            row = latest_audit("member.created")
            expect(audit_count("member.created") == before + 1
                   and row is not None and row["target_type"] == "member"
                   and "Audit Probe Member" in row["details"],
                   "member.created row wrong")

            # Settings save appends exactly one settings.updated row.
            before = audit_count("settings.updated")
            csrf_post(
                client, "/settings",
                {
                    "library_name": "LibDesk Library",
                    "default_loan_days": "14", "fine_per_day": "5.00",
                    "academic_year": "2025-2026",
                    "semester": "Second Semester",
                    "announcement": "Welcome back!",
                },
            )
            row = latest_audit("settings.updated")
            expect(audit_count("settings.updated") == before + 1
                   and row is not None
                   and row["actor_username"] == "librarian",
                   "settings.updated row wrong")

            # Borrow appends one loan.borrowed; a refused borrow none;
            # returning that loan appends one loan.returned.
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, m.id AS member_id
                FROM copies c CROSS JOIN members m
                WHERE c.status = 'available'
                  AND NOT EXISTS (
                      SELECT 1 FROM loans l
                      JOIN copies c2 ON c2.id = l.copy_id
                      WHERE l.member_id = m.id AND c2.book_id = c.book_id
                        AND l.returned_on IS NULL
                  )
                  -- Loan-limit eligibility (merged ahead of this PR).
                  AND NOT EXISTS (
                      SELECT 1 FROM loans lo
                      WHERE lo.member_id = m.id AND lo.returned_on IS NULL
                        AND lo.due_on < date('now', 'localtime')
                  )
                  AND (SELECT COUNT(*) FROM loans la
                       WHERE la.member_id = m.id AND la.returned_on IS NULL) < 5
                  AND NOT EXISTS (
                      SELECT 1 FROM fines f
                      WHERE f.member_id = m.id
                        AND f.assessed_cents > COALESCE((
                            SELECT SUM(t.amount_cents) FROM fine_transactions t
                            WHERE t.fine_id = f.id), 0)
                  )
                ORDER BY c.id, m.id LIMIT 1
                """
            ).fetchone()
            expect(candidate is not None, "no borrow candidate for audit test")
            loan_id = None
            if candidate is not None:
                before = audit_count("loan.borrowed")
                csrf_post(
                    client, "/borrow",
                    {"member_id": candidate["member_id"],
                     "copy_id": candidate["copy_id"], "days": 14},
                )
                loan_row = conn.execute(
                    "SELECT id FROM loans WHERE copy_id = ? AND member_id = ? "
                    "AND returned_on IS NULL",
                    (candidate["copy_id"], candidate["member_id"]),
                ).fetchone()
                loan_id = loan_row["id"] if loan_row else None
                row = latest_audit("loan.borrowed")
                expect(audit_count("loan.borrowed") == before + 1
                       and row is not None and row["target_id"] == loan_id,
                       "loan.borrowed row wrong")

                before = audit_count()
                busy = conn.execute(
                    "SELECT copy_id, member_id FROM loans "
                    "WHERE returned_on IS NULL LIMIT 1"
                ).fetchone()
                csrf_post(
                    client, "/borrow",
                    {"member_id": busy["member_id"],
                     "copy_id": busy["copy_id"], "days": 14},
                )
                expect(audit_count() == before,
                       "refused borrow appended an audit row")

                before = audit_count("loan.returned")
                csrf_post(client, "/return", {"loan_id": loan_id})
                row = latest_audit("loan.returned")
                expect(audit_count("loan.returned") == before + 1
                       and row is not None and row["target_id"] == loan_id,
                       "loan.returned row wrong")

            # No secret material anywhere in the log.
            leaked = [
                r["id"] for r in conn.execute("SELECT * FROM audit_events")
                if wrong_password in " ".join(
                    str(r[k]) for k in r.keys()
                )
                or "library123" in " ".join(str(r[k]) for k in r.keys())
                or "password" in (r["details"] or "").lower()
            ]
            expect(not leaked, f"secret material in audit rows {leaked}")

            # Page renders newest first (same order as id DESC).
            page = client.get("/audit-log")
            text = page.get_data(as_text=True)
            expect(page.status_code == 200, "librarian audit page not 200")
            db_order = [
                r[0] for r in conn.execute(
                    "SELECT action FROM audit_events "
                    "ORDER BY created_at DESC, id DESC LIMIT 50"
                )
            ]
            import re

            page_order = re.findall(r"<td>([a-z_]+\.[a-z_]+)</td>", text)
            expect(page_order == db_order,
                   "audit page order is not newest first")

            if problems:
                return False, "; ".join(problems)
            return True, (
                f"login/login_failed/book/member/settings/borrow/return rows, "
                f"refusal silent, no secrets, student+anon refused, "
                f"newest-first verified ({audit_count()} rows total)"
            )

        # ------------------------------------------------------------------
        # PR-S1: seed generator core + scale profiles (no visible change)
        # ------------------------------------------------------------------
        def test_s1_small_profile_exact():
            fresh = Path(temp_dir) / "s1-small.db"
            seed.seed_database(
                fresh, today=date(2026, 1, 15), verbose=False,
                scale=seed_data.SMALL,
            )
            probe = sqlite3.connect(fresh)
            try:
                counts = {
                    t: probe.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("books", "copies", "members", "loans", "users")
                }
                member1 = probe.execute(
                    "SELECT name FROM members WHERE id = 1"
                ).fetchone()
                book1 = probe.execute(
                    "SELECT title, author, isbn FROM books WHERE id = 1"
                ).fetchone()
                hashes = dict(
                    probe.execute("SELECT username, password_hash FROM users").fetchall()
                )
                copy_status = dict(
                    probe.execute(
                        "SELECT status, COUNT(*) FROM copies GROUP BY status"
                    ).fetchall()
                )
                loan1 = probe.execute(
                    "SELECT copy_id, member_id, returned_on FROM loans WHERE id = 1"
                ).fetchone()
            finally:
                probe.close()
            expected = dict(seed_data.SMALL.expected_counts)
            ok = (
                counts["books"] == expected["books"]
                and counts["copies"] == expected["copies"]
                and counts["members"] == expected["members"]
                and counts["loans"] == expected["loans"]
                and counts["users"] == seed_data.SMALL.total_users == 2
                and member1 == ("Alicia Ramos",)
                and book1 == (
                    "Discrete Mathematics and Its Applications",
                    "Kenneth H. Rosen", "9780000000001",
                )
                and copy_status.get("on_loan") == expected["active"]
                and copy_status.get("available") == expected["copies"] - expected["active"]
                and loan1 == (1, 1, None)
                and check_password_hash(hashes.get("librarian", ""), "library123")
                and check_password_hash(hashes.get("student", ""), "student123")
                and not check_password_hash(hashes.get("librarian", ""), "wrong-password")
                and not check_password_hash(hashes.get("student", ""), "library123")
            )
            return ok, (
                f"counts={counts} member1={member1} book1={book1} "
                f"copy_status={copy_status} loan1={loan1}; flagship logins verified"
            )

        def test_s1_seed_determinism():
            dumps = []
            sampled_hashes = []
            for label in ("a", "b"):
                path = Path(temp_dir) / f"s1-det-{label}.db"
                seed.seed_database(
                    path, today=date(2026, 1, 15), verbose=False,
                    scale=seed_data.SMALL,
                )
                probe = sqlite3.connect(path)
                try:
                    tables = [
                        r[0] for r in probe.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' "
                            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                        )
                    ]
                    dump = {}
                    for table in tables:
                        cols = [
                            r[1] for r in probe.execute(f"PRAGMA table_info({table})")
                        ]
                        rows = probe.execute(
                            f"SELECT * FROM {table} ORDER BY rowid"
                        ).fetchall()
                        if "password_hash" in cols:
                            hi = cols.index("password_hash")
                            rows = [
                                tuple("" if i == hi else v for i, v in enumerate(row))
                                for row in rows
                            ]
                        dump[table] = rows
                    dumps.append(dump)
                    sampled_hashes.append(dict(
                        probe.execute(
                            "SELECT username, password_hash FROM users ORDER BY username"
                        ).fetchall()
                    ))
                finally:
                    probe.close()
            ok = dumps[0] == dumps[1] and check_password_hash(
                sampled_hashes[1]["librarian"], "library123"
            ) and check_password_hash(sampled_hashes[1]["student"], "student123")
            differing = [
                t for t in dumps[0] if dumps[0].get(t) != dumps[1].get(t)
            ]
            return ok, (
                f"tables compared={sorted(dumps[0])} differing={differing}; "
                f"hashes verify against dev passwords (salts excluded)"
            )

        def test_s1_seed_books_validator():
            fixtures = Path(__file__).resolve().parent / "tests" / "fixtures"
            bounds = dict(min_per_category=2, max_share=0.6, min_categories=2)

            def fixture_errors(name):
                try:
                    records = seed_data.load_seed_books(fixtures / name)
                except seed_data.SeedBookError as exc:
                    return [str(exc)]
                return seed_data.validate_seed_books(
                    records, canonical=seed.BOOKS, **bounds
                )

            valid = fixture_errors("seed_books_valid.jsonl")
            records = seed_data.load_seed_books(fixtures / "seed_books_valid.jsonl")
            isbn10_ok = (
                seed_data.normalize_isbn13("0-306-40615-2") == "9780306406157"
            )
            canonical_dup = seed_data.validate_seed_books(
                [{
                    "title": seed.BOOKS[0][0], "author": seed.BOOKS[0][1],
                    "category": "Computer Science", "isbn13": None,
                    "source": "open_library", "source_id": "OL1W",
                }],
                canonical=seed.BOOKS,
                min_per_category=1, max_share=1.0, min_categories=1,
            )
            # Comma-form multi-word surname keys like the plain form
            # (sol-loop S1-1): "Van Dalen, Dirk" == "Dirk van Dalen".
            comma_dup = seed_data.validate_seed_books(
                [{
                    "title": seed.BOOKS[5][0], "author": "Van Dalen, Dirk",
                    "category": "Logic", "isbn13": None,
                    "source": "open_library", "source_id": "OL2W",
                }],
                canonical=seed.BOOKS,
                min_per_category=1, max_share=1.0, min_categories=1,
            )
            empty_errors = seed_data.validate_seed_books([])
            dup_source = seed_data.validate_seed_books(
                [
                    {"title": "Fixture One", "author": "Doe, Jane",
                     "category": "Logic", "isbn13": None,
                     "source": "open_library", "source_id": "OL3W"},
                    {"title": "Fixture Two", "author": "Roe, Richard",
                     "category": "Logic", "isbn13": None,
                     "source": "open_library", "source_id": "OL3W"},
                    {"title": "Fixture Three", "author": "Smith, John",
                     "category": "Logic", "isbn13": None,
                     "source": "open_library", "source_id": "/works/OL3W"},
                ],
                min_per_category=1, max_share=1.0, min_categories=1,
            )
            cases = {
                "bad_checksum": ("seed_books_bad_checksum.jsonl", "checksum"),
                "duplicate": ("seed_books_duplicate.jsonl", "duplicate (title, surname)"),
                "unknown_category": ("seed_books_unknown_category.jsonl", "unknown category"),
                "missing_source_id": ("seed_books_missing_source_id.jsonl", "missing source_id"),
            }
            rejected = {
                label: any(needle in err for err in fixture_errors(fname))
                for label, (fname, needle) in cases.items()
            }
            ok = (
                valid == []
                and len(records) == 6
                and isbn10_ok
                and all(rejected.values())
                and any("canonical" in e for e in canonical_dup)
                and any("canonical" in e for e in comma_dup)
                and any("empty" in e for e in empty_errors)
                and any("duplicate source_id" in e for e in dup_source)
                and any("record 3: duplicate source_id" in e for e in dup_source)
            )
            return ok, (
                f"valid_errors={valid} isbn10_normalizes={isbn10_ok} "
                f"rejected={rejected} canonical_dup={canonical_dup} "
                f"comma_dup={comma_dup} empty={empty_errors} dup_source={dup_source}"
            )

        def test_s4a_seed_books_dataset():
            # PR-S4a offline dataset gate: reads ONLY the committed
            # seed_books.jsonl + provenance manifest (no network).
            # The S1 validator rejects records duplicating a canonical
            # book, so the whole file is validated with canonical=()
            # and canonical exclusion is asserted separately on the
            # non-canonical tail (the first 40 records ARE canonical).
            import json as _json
            from collections import Counter as _Counter

            repo = Path(__file__).resolve().parent
            dataset_path = repo / "seed_books.jsonl"
            provenance_path = repo / "seed_books.provenance.json"
            if not dataset_path.exists() or not provenance_path.exists():
                return False, "seed_books.jsonl / seed_books.provenance.json missing"
            records = seed_data.load_seed_books(dataset_path)
            manifest = _json.loads(provenance_path.read_text(encoding="utf-8"))
            bounds = dict(min_per_category=25, max_share=0.08,
                          min_categories=90, min_isbn_share=0.60)
            errors = seed_data.validate_seed_books(records, **bounds)
            counts = _Counter(r["category"] for r in records)
            categories_present = len(counts)
            merges_logged = bool(manifest.get("merges"))
            category_gate = categories_present >= 100 or (
                categories_present >= 90 and merges_logged
            )
            isbn_count = sum(1 for r in records if r["isbn13"])
            anon_count = sum(
                1 for r in records if r["author"].strip().lower() == "anonymous"
            )
            outcomes = manifest.get("canonical_isbn_outcomes") or []
            canonical_zip_ok = len(outcomes) == 40 and all(
                rec["title"] == out.get("title")
                and rec["author"] == out.get("author")
                and rec["category"] == out.get("category")
                and rec["isbn13"] == out.get("isbn13")
                and rec["source_id"] == out.get("source_id")
                for rec, out in zip(records[:40], outcomes)
            )
            manifest_counts_ok = (
                manifest.get("actual_total") == len(records)
                and manifest.get("final_category_count") == categories_present
                and manifest.get("final_category_counts") == dict(sorted(counts.items()))
                and manifest.get("final_source_counts")
                == dict(_Counter(r["source"] for r in records))
                and manifest.get("real_isbn13_count") == isbn_count
                and manifest.get("anonymous_count") == anon_count
                and canonical_zip_ok
            )
            canonical_expected = [(t, a) for t, a, _c in seed.BOOKS]
            canonical_first40 = (
                [(r["title"], r["author"]) for r in records[:40]]
                == canonical_expected
                and all(r["source"] == "canonical" for r in records[:40])
            )
            canonical_keys = {
                seed_data.work_key(t, a) for t, a, _c in seed.BOOKS
            }
            tail_ok = all(
                r["source"] in ("open_library", "project_gutenberg")
                for r in records[40:]
            ) and not {
                seed_data.work_key(r["title"], r["author"]) for r in records[40:]
            } & canonical_keys
            anon_ok = bool(records) and anon_count / len(records) <= 0.02
            # Dataset-level assertions must bite on corrupted copies:
            dup_errors = seed_data.validate_seed_books(
                records + [records[-1]], **bounds
            ) if records else []
            trunc_errors = seed_data.validate_seed_books(
                records[:1000], **bounds
            ) if records else []
            source_split = dict(_Counter(r["source"] for r in records))
            ok = (
                not errors
                and len(records) >= 6000
                and category_gate
                and manifest_counts_ok
                and canonical_first40
                and tail_ok
                and anon_ok
                and bool(dup_errors)
                and bool(trunc_errors)
            )
            return ok, (
                f"records={len(records)} categories={categories_present} "
                f"min_per_category={min(counts.values()) if counts else 0} "
                f"max_share={max(counts.values()) / len(records):.1%} "
                f"isbn={isbn_count}/{len(records)} "
                f"({isbn_count / len(records):.1%}) anonymous={anon_count} "
                f"sources={source_split} merges_logged={merges_logged} "
                f"errors={errors[:3]} dup_of_last_errors={len(dup_errors)} "
                f"truncated_errors={len(trunc_errors)}"
            )

        def test_s1_profile_selection():
            repo = Path(__file__).resolve().parent
            unset = seed_data.resolve_seed_scale(environ={})
            small_env = seed_data.resolve_seed_scale(
                environ={seed_data.PROFILE_ENV: "small"}
            )
            explicit_wins = seed_data.resolve_seed_scale(
                "full", environ={seed_data.PROFILE_ENV: "small"}
            )
            try:
                seed_data.resolve_seed_scale(environ={seed_data.PROFILE_ENV: "bogus"})
                bogus_rejected = False
            except ValueError:
                bogus_rejected = True
            entrypoints_small = all(
                "scale=seed_data.SMALL" in (repo / rel).read_text(encoding="utf-8")
                for rel in ("api/index.py", "app.py", "wsgi.py")
            )
            saved_env = {
                k: os.environ.get(k) for k in ("LIBDESK_DEV", "LIBDESK_BOOTSTRAP_PASSWORD")
            }
            try:
                os.environ.pop("LIBDESK_DEV", None)
                os.environ.pop("LIBDESK_BOOTSTRAP_PASSWORD", None)
                fresh = Path(temp_dir) / "s1-nondev.db"
                seed.seed_database(
                    fresh, today=date(2026, 1, 15), verbose=False,
                    scale=seed_data.SMALL,
                )
                probe = sqlite3.connect(fresh)
                try:
                    nondev_users = probe.execute(
                        "SELECT COUNT(*) FROM users"
                    ).fetchone()[0]
                    nondev_books = probe.execute(
                        "SELECT COUNT(*) FROM books"
                    ).fetchone()[0]
                finally:
                    probe.close()
            finally:
                for key, value in saved_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            # FULL: catalog + generated copies/members, dev-mode users and
            # generated circulation wired (PR-S5/S6), Insights scoped
            # (PR-S7a) and member-detail suggestions SQL-filtered and paged
            # (PR-S7b); the warning prints even with verbose=False
            # (sol-loop S1-3) -- never silent.
            import contextlib as _contextlib

            full_err = io.StringIO()
            full_path = Path(temp_dir) / "s1-full-unwired.db"
            with _contextlib.redirect_stderr(full_err):
                seed.seed_database(
                    full_path, today=date(2026, 1, 15), verbose=False,
                    scale=seed_data.FULL,
                )
            full_probe = sqlite3.connect(full_path)
            try:
                full_books = full_probe.execute(
                    "SELECT COUNT(*) FROM books"
                ).fetchone()[0]
            finally:
                full_probe.close()
            full_warn_text = full_err.getvalue()
            full_warned = (
                "dev-mode users are wired (PR-S5)" in full_warn_text
                and "generated loans (16000), holds (900) and fines "
                "are wired (PR-S6)" in full_warn_text
                and "Insights renders a labelled scoped slice (PR-S7a)"
                in full_warn_text
                and "member-detail ready-to-borrow and recommendations are "
                "SQL-filtered and paged 15 rows at a time (PR-S7b)"
                in full_warn_text
                and "remain canonical-only" not in full_warn_text
            )
            full_file_books = len(seed_data.load_seed_books(
                Path(__file__).resolve().parent / "seed_books.jsonl"
            ))
            ok = (
                unset is seed_data.FULL
                and small_env is seed_data.SMALL
                and full_warned
                and full_books == full_file_books == seed_data.FULL.books_target
                and explicit_wins is seed_data.FULL
                and bogus_rejected
                and entrypoints_small
                and nondev_users == 0
                and nondev_books == seed_data.SMALL.books_target
            )
            return ok, (
                f"unset->{unset.name} env_small->{small_env.name} "
                f"explicit={explicit_wins.name} bogus_rejected={bogus_rejected} "
                f"entrypoints_small={entrypoints_small} "
                f"nondev_users={nondev_users} nondev_books={nondev_books} "
                f"full_books={full_books} full_warned={full_warned}"
            )

        def test_s1_pools_generators_constants():
            import random as _random

            members1 = seed_data.generate_member_names(
                50, _random.Random(7), exclude=seed.MEMBER_NAMES
            )
            members2 = seed_data.generate_member_names(
                50, _random.Random(7), exclude=seed.MEMBER_NAMES
            )
            staff = seed_data.generate_staff_names(25, _random.Random(9))
            # Rendered-form exclusion also blocks the pair (sol-loop S1-5).
            rendered_excluded = seed_data.generate_member_names(
                50, _random.Random(7), exclude={"Thomas M. Wells"}
            )
            cache: dict = {}
            hash1 = seed_data.dev_password_hash("student123", cache)
            hash2 = seed_data.dev_password_hash("student123", cache)
            minimum_taxonomy = (
                "Computer Science", "Mind & Cognition",
                "Business, Management & Marketing", "Translation Studies",
                "Statistics & Probability", "Nursing & Public Health",
                "Gardening, Crafts & Hobbies",
                "Literature — Philippine & Southeast Asian",
                "Philippine History & Culture", "Mystery & Detective",
                "Children's Literature", "Study Skills & Learning",
                "Language Arts & Readers",
            )
            full = seed_data.FULL
            ok = (
                len(seed_data.GIVEN_NAMES) >= 120
                and len(set(seed_data.GIVEN_NAMES)) == len(seed_data.GIVEN_NAMES)
                and len(seed_data.FAMILY_NAMES) >= 180
                and len(set(seed_data.FAMILY_NAMES)) == len(seed_data.FAMILY_NAMES)
                and len(seed_data.CATEGORIES) >= 100
                and len(set(seed_data.CATEGORIES)) == len(seed_data.CATEGORIES)
                and all(c in seed_data.CATEGORIES for c in minimum_taxonomy)
                and members1 == members2
                and len(members1) == 50
                and len(set(members1)) == 50
                and not (set(members1) & set(seed.MEMBER_NAMES))
                and not any(
                    n.startswith("Thomas") and n.endswith("Wells")
                    for n in rendered_excluded
                )
                and len(staff) == 25
                and len(set(staff)) == 25
                and hash1 == hash2
                and check_password_hash(hash1, "student123")
                and seed_data.dev_password_hash("library123", cache) != hash1
                and full.members == 1500
                and full.student_users == 1500
                and full.librarian_users == 25
                and full.admin_users == 3
                and full.total_users == 1528
                and full.generated_active_loans == 4000
                and full.generated_returned_loans == 12000
                and full.canonical_loans == 40
                and full.total_loans_target == 16040  # 40 canonical + 16,000 generated
                and full.holds_target == 900
                and full.books_target == 10000
                and sum(seed_data.COPY_COUNT_WEIGHTS.values()) == 100
                and seed_data.COPY_COUNT_WEIGHTS == {1: 30, 2: 30, 3: 25, 4: 10, 5: 5}
                and seed_data.LOAN_LENGTH_DAYS == (7, 14, 21)
                and seed_data.RENEWAL_COUNTS == (0, 1, 2)
                and seed_data.ACTIVE_DUE_OFFSET_DAYS == (-40, 21)
                and set(seed_data.COURSES) <= set(seed_data.FULL_COURSES)
                and len(seed_data.FULL_COURSES) == 12
                and seed_data.SMALL.expected_counts == {
                    "books": 40, "copies": 90, "members": 25,
                    "loans": 40, "active": 28, "overdue": 12,
                }
            )
            return ok, (
                f"given={len(seed_data.GIVEN_NAMES)} family={len(seed_data.FAMILY_NAMES)} "
                f"categories={len(seed_data.CATEGORIES)} members_sample={members1[:2]} "
                f"staff_sample={staff[:2]} full_users={full.total_users} "
                f"full_loans_target={full.total_loans_target}"
            )

        # ------------------------------------------------------------------
        # Run the checks
        # ------------------------------------------------------------------
        # First request happens here, after PR #1's /__check_boom registration
        # near the top (Flask rejects route registration after a request).
        real_login(auth_client=client)
        run_test("available copies = owned - on loan = SQL count", test_sets)
        run_test("Cartesian product counts and policy filter", test_cartesian)
        run_test(
            "borrow matrix equals independent nested-loop recomputation",
            test_matrix,
        )
        run_test("copy_to_book is many-to-one", test_copy_function)
        run_test("member_to_active_loans is one-to-one", test_member_function)
        run_test("product rule count equals brute-force enumeration", test_product_rule)
        run_test("shortage arithmetic is consistent", test_shortage)
        run_test("reflexive matches hand-computed expectation", test_reflexive)
        run_test("symmetric matches hand-computed expectation", test_symmetric)
        run_test("transitive matches hand-computed expectation", test_transitive)
        run_test("optional author closure contains R and is transitive", test_author_closure)
        run_test("report queries execute and agree with the data", test_reports)
        run_test(
            "startup refuses without LIBDESK_SECRET unless dev/test bypass",
            test_secret_gate,
        )
        run_test(
            "session cookie is HttpOnly SameSite=Lax, Secure off by default",
            test_cookie_policy,
        )
        run_test("oversized request body is refused (413)", test_request_size_bound)
        run_test(
            "legacy DB migrates: tables, columns, indexes, version, data intact",
            test_migration_legacy,
        )
        run_test("migrations are idempotent on re-run", test_migration_idempotent)
        run_test(
            "duplicate active loans fail loudly and leave rows untouched",
            test_migration_duplicate_active_loans,
        )
        run_test(
            "migrations nest in a caller transaction via SAVEPOINT",
            test_migration_caller_transaction,
        )
        run_test(
            "ensure_support_schema works on empty :memory: and WAL file DBs",
            test_migration_memory_and_wal,
        )
        run_test(
            "seed backs up existing DB before replacing it",
            test_seed_backup,
        )
        run_test(
            "inventoried icon actions expose distinct accessible names",
            test_accessible_names,
        )
        run_test(
            "toolbar searches have label[for] pairing",
            test_search_labels,
        )
        run_test(
            "WCAG AA contrast for nav-section, footer, grey badge, placeholder",
            test_contrast,
        )
        run_test(
            "focus indicator contrast >= 3:1 on light and dark surfaces, "
            "outline not suppressed",
            test_focus_contrast,
        )
        run_test(
            "tap targets: row actions >=40px with >=6px gaps, toast close "
            ">=32px and password toggle >=40px",
            test_tap_targets,
        )
        run_test(
            "borrowing decrements by 1 and returning restores availability",
            test_borrow_return,
        )
        run_test("borrowing an already-loaned copy is refused", test_refused_borrow)
        run_test(
            "healthz answers probe and security headers are set",
            test_hardening,
        )
        run_test(
            "unhandled errors render the 500 page without leaking",
            test_error_page,
        )
        run_test(
            "TESTING config alone never authenticates a fresh client",
            test_testing_never_authenticates,
        )
        run_test(
            "real /login establishes the session, fresh client is logged out",
            test_real_login_session,
        )
        run_test(
            "unknown user pays a dummy hash check, failures share one message",
            test_login_failure_paths,
        )
        run_test(
            "non-dev fresh DB seeds no demo accounts (LIBDESK_DEV=1 only)",
            test_demo_seeding_gate,
        )
        run_test(
            "login demo box appears only in dev mode",
            test_login_demo_box_dev_only,
        )
        run_test(
            "demo credentials cannot log in on a non-dev DB",
            test_demo_credentials_rejected_nondeven,
        )
        run_test(
            "bootstrap env creates first admin iff zero admins (Decision 7)",
            test_bootstrap_first_admin,
        )
        run_test(
            "local startup refuses non-dev demo seeding; Vercel entrypoint seeds no accounts",
            test_local_startup_refuses_nondeven_seeding,
        )
        run_test(
            "login throttles an unknown user after the failure limit",
            test_login_throttle_unknown_user,
        )
        run_test(
            "login throttle blocks even the correct password",
            test_login_throttle_blocks_correct_password,
        )
        run_test(
            "throttle response does not enumerate users",
            test_login_throttle_does_not_enumerate_users,
        )
        run_test(
            "successful login clears login failures",
            test_login_success_clears_failures,
        )
        run_test(
            "password change rejects a new password under 12 characters",
            test_password_change_rejects_short,
        )
        run_test(
            "password change rejects reusing the current password",
            test_password_change_rejects_reuse,
        )
        run_test(
            "password change still refuses wrong current and mismatch",
            test_password_change_absent_current_and_mismatch_still_refused,
        )
        run_test(
            "valid password change rotates the session",
            test_password_change_valid_rotates_session,
        )
        run_test(
            "login throttle triggers on the IP key and the username key",
            test_login_throttle_ip_and_username_keys,
        )
        run_test(
            "concurrent login burst cannot bypass the throttle",
            test_login_throttle_concurrent_burst_capped,
        )
        run_test(
            "CSRF: tokenless/wrong-token POSTs refused with 400, no state change (11 routes)",
            test_csrf_rejected_everywhere,
        )
        run_test(
            "CSRF: valid tokens keep catalog/member/settings behavior",
            test_csrf_valid_flows,
        )
        run_test(
            "CSRF: login protected and rotated, logout is POST-only",
            test_csrf_login_and_logout,
        )
        run_test(
            "CSRF: password change works with token, old token dead, restored",
            test_csrf_password_change_valid,
        )
        run_test(
            "student book detail hides other borrowers and due dates",
            test_student_book_detail,
        )
        run_test(
            "student cannot mark a loan returned (desk-only returns)",
            test_student_return_refused,
        )
        run_test(
            "student settings hide system counts and database filename",
            test_student_settings,
        )
        run_test("PR-9 oversized book add refused, no DB change", test_oversized_book_add_refused)
        run_test("PR-9 malformed ISBN refused, seeded ISBN edit ok", test_malformed_isbn_refused_and_seeded_isbn_edit_ok)
        run_test("PR-9 boundary book adds accepted", test_boundary_book_adds_accepted)
        run_test("PR-9 book edit refusal then valid edit", test_book_edit_refusal_then_valid_edit)
        run_test("PR-9 member oversized refused, boundary accepted", test_member_validation)
        run_test("PR-9 settings fine nan/inf/over-cap refused", test_settings_fine_validation)
        run_test(
            "PR-10 search terms treat % and _ literally on all search routes",
            test_pr10_like_wildcards_are_literal,
        )
        run_test(
            "PR-10 CSV export prefixes formula-leading text cells only",
            test_pr10_csv_formula_cells_prefixed,
        )
        run_test(
            "PR-10 safe_next rejects backslash URLs",
            test_pr10_safe_next_rejects_backslash,
        )
        run_test("get_db sets WAL + busy_timeout on file databases", test_pragmas_file_db)
        run_test("get_db leaves :memory: databases without WAL", test_pragmas_memory_db)
        run_test("set_settings is transactional and respects caller transactions", test_settings_transaction)
        run_test("concurrent set_settings writes do not lose updates", test_settings_concurrent)
        run_test("locked borrow is refused without state change, then resumes", test_locked_borrow)
        run_test("committed borrow still reports success if count reread fails", test_borrow_success_survives_count_read_failure)
        run_test("locked return is refused without state change, then resumes", test_locked_return)
        run_test("wsgi.application is the app; host/port from env, loopback default", test_wsgi_entrypoint)
        run_test("backup round-trip preserves seed counts and a sentinel row", test_backup_roundtrip)
        run_test("seed.py honors LIBDESK_DB target path", test_seed_honors_libdesk_db)
        run_test("mobile login layout restacks to one column", test_mobile_login_css)
        run_test(
            "skip link precedes main; footer outside main; toggle disclosure",
            test_skip_link_disclosure,
        )
        run_test(
            "error flash renders role=alert, success renders role=status",
            test_toast_markup_semantics,
        )
        run_test(
            "served JS: error toasts persist, success pauses, POST pending",
            test_served_js_toast_and_submit_pending,
        )
        run_test("served app.js dialog hygiene mechanisms", test_dialog_hygiene)
        run_test("dashboard lists carry mini-empty branches", test_dashboard_empty_branches)
        run_test("insights lists carry mini-empty branches", test_insights_empty_branches)
        run_test(
            "book copies empty branch and disabled Issue control",
            test_book_detail_empty_and_issue_disabled,
        )
        run_test("print rules hide page actions with @page margins", test_print_css_rules)
        run_test("book add refusal preserves input and marks title", test_book_add_preserved)
        run_test("book add duplicate ISBN marks ISBN", test_book_add_duplicate_isbn)
        run_test("book edit refusal preserves input and marks author", test_book_edit_preserved)
        run_test("member add refusal preserves input and marks name", test_member_add_preserved)
        run_test("member edit refusal preserves input and marks course", test_member_edit_preserved)
        run_test("add copies refusal preserves count and marks copies", test_add_copies_preserved)
        run_test("settings refusal preserves input and marks library name", test_settings_preserved)
        run_test("password mismatch never repopulates typed passwords", test_password_mismatch_no_repopulation)
        run_test("short password marks new password, hint linked", test_password_short_and_hint_link)
        run_test("borrow bad accession preserves typed accession", test_borrow_bad_accession_preserved)
        run_test("settings bad fine marks fine_per_day", test_settings_fine_culprit)
        run_test("settings bad loan days marks default_loan_days", test_settings_days_culprit)
        run_test("member add bad year marks year_level", test_member_add_bad_year_culprit)
        run_test("wrong current password marks current_password only", test_password_wrong_current_culprit)
        run_test("borrow missing member marks member_id", test_borrow_missing_member_culprit)
        run_test("borrow missing copy marks copy_id", test_borrow_missing_copy_culprit)
        run_test("populated seeded co-borrow snapshot is unchanged", test_populated_relation_snapshot)
        def test_s7a_small_insights_parity():
            # At SMALL (25 members / 40 books) the default slice covers the
            # whole dataset, so the scoped payload must equal the math core
            # called directly on the full SMALL inputs -- no record moves.
            small_conn = sqlite3.connect(db_path)
            small_conn.row_factory = sqlite3.Row
            try:
                direct_relation = dm.borrow_relation(small_conn)
                direct_co = dm.co_borrow_relation(small_conn, direct_relation)
                direct_shortage = dm.shortage_cases(small_conn)
                direct_closure = dm.author_transitive_closure(small_conn)
                direct_product = dm.product_rule(small_conn)
                direct_properties = dm.relation_properties(
                    direct_co["matrix"], direct_co["member_ids"])
                try:
                    scoped = app_module.insights_data(small_conn)
                finally:
                    app_module._insights_drop_temp(small_conn)
                leftover = small_conn.execute(
                    "SELECT COUNT(*) FROM sqlite_temp_master").fetchone()[0]
                members_total = small_conn.execute(
                    "SELECT COUNT(*) FROM members").fetchone()[0]
                books_total = small_conn.execute(
                    "SELECT COUNT(*) FROM books").fetchone()[0]
            finally:
                small_conn.close()
            scope = scoped["scope"]
            problems = [
                name for name, equal in (
                    ("grid", scoped["relation"]["matrix"]
                     == direct_relation["matrix"]),
                    ("pairs", scoped["relation"]["pairs"]
                     == direct_relation["pairs"]),
                    ("ones", scoped["relation"]["ones"]
                     == direct_relation["ones"]),
                    ("connections", scoped["co_relation"]["matrix"]
                     == direct_co["matrix"]),
                    ("properties", scoped["properties"] == direct_properties),
                    ("shortage", scoped["shortage"] == direct_shortage),
                    ("closure", scoped["closure"]["matrix"]
                     == direct_closure["matrix"]),
                    ("closure_pairs", scoped["closure"]["new_pairs"]
                     == direct_closure["new_pairs"]),
                    ("product", scoped["product"]["count"]
                     == direct_product["count"]),
                ) if not equal
            ]
            ok = (
                not problems
                and members_total <= app_module.INSIGHTS_MEMBER_SLICE
                and books_total <= app_module.INSIGHTS_BOOK_SLICE
                and scope["members_shown"] == scope["members_total"]
                == members_total
                and scope["books_shown"] == scope["books_total"] == books_total
                and len(scoped["closure"]["authors"])
                == len(direct_closure["authors"])
                and leftover == 0
            )
            return ok, (
                f"SMALL slice {scope['members_shown']}x{scope['books_shown']} "
                f"covers all {scope['members_total']}x{scope['books_total']} "
                f"| grid ones={scoped['relation']['ones']} connections="
                f"{scoped['co_relation']['off_diagonal_ones']} closure nodes="
                f"{len(scoped['closure']['authors'])} | mismatches={problems} "
                f"temp_tables_left={leftover}"
            )
        run_test(
            "PR-S7a SMALL insights equal direct math on full inputs",
            test_s7a_small_insights_parity,
        )
        run_test("insights renders with members but no books", test_empty_books_insights)

        # ------------------------------------------------------------------
        # Loan renewals (PR-23): server policy, boundaries, authz, migration
        # ------------------------------------------------------------------
        today = date.today()
        loan_days = int(
            conn.execute(
                "SELECT value FROM settings WHERE key = 'default_loan_days'"
            ).fetchone()[0]
        )
        _target_row = conn.execute(
            "SELECT id FROM loans WHERE member_id = 1 "
            "AND returned_on IS NULL ORDER BY id LIMIT 1"
        ).fetchone()
        if _target_row is None:
            # Earlier merged records may have returned every member-1 loan
            # by the time this block runs in campaign order; create the
            # fixture loan directly (per-test _set_fixture overrides dates).
            _free_copy = conn.execute(
                "SELECT id FROM copies WHERE status = 'available' ORDER BY id LIMIT 1"
            ).fetchone()[0]
            conn.execute(
                "UPDATE copies SET status = 'on_loan' WHERE id = ?", (_free_copy,)
            )
            _cur = conn.execute(
                "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on,"
                " returned_on, renewal_count) VALUES (?, 1, ?, ?, NULL, 0)",
                (
                    _free_copy,
                    (today - timedelta(days=9)).isoformat(),
                    (today + timedelta(days=5)).isoformat(),
                ),
            )
            _target_row = (_cur.lastrowid,)
        target_loan_id = _target_row[0]
        spare_loan_id = conn.execute(
            "SELECT id FROM loans WHERE returned_on IS NULL "
            "AND copy_id <> (SELECT copy_id FROM loans WHERE id = ?) "
            # Member 2 excluded: the later portal-admin records assert
            # member 2's seeded loans by title on /my-loans.
            "AND member_id <> 1 AND member_id <> 2 ORDER BY id LIMIT 1",
            (target_loan_id,),
        ).fetchone()[0]
        # A second, always-eligible member-1 loan keeps a Renew form (and
        # thus a CSRF token) on /my-loans while refusal fixtures run.
        conn.execute(
            "UPDATE loans SET member_id = 1, due_on = ?, borrowed_on = ? "
            "WHERE id = ?",
            (
                (today + timedelta(days=3)).isoformat(),
                (today - timedelta(days=11)).isoformat(),
                spare_loan_id,
            ),
        )

        def _snapshot(loan_id):
            return dict(
                conn.execute(
                    "SELECT copy_id, member_id, borrowed_on, due_on, "
                    "returned_on, renewal_count FROM loans WHERE id = ?",
                    (loan_id,),
                ).fetchone()
            )

        def _set_fixture(due_offset, count=0, returned=None):
            conn.execute(
                "UPDATE loans SET due_on = ?, borrowed_on = ?, "
                "renewal_count = ?, returned_on = ? WHERE id = ?",
                (
                    (today + timedelta(days=due_offset)).isoformat(),
                    (today - timedelta(days=14) + timedelta(days=min(due_offset, 0))).isoformat(),
                    count,
                    returned.isoformat() if returned else None,
                    target_loan_id,
                ),
            )
            return _snapshot(target_loan_id)

        def _login_client(username, password):
            c = app_module.app.test_client()
            was_testing = app_module.app.config.get("TESTING")
            app_module.app.config["TESTING"] = False
            try:
                page = c.get("/login")
                match = re.search(
                    r'name="csrf_token" value="([^"]+)"',
                    page.get_data(as_text=True),
                )
                data = {"username": username, "password": password}
                if match:
                    data["csrf_token"] = match.group(1)
                response = c.post("/login", data=data)
            finally:
                app_module.app.config["TESTING"] = was_testing
            if response.status_code != 302:
                raise AssertionError(
                    f"login as {username} returned {response.status_code}"
                )
            return c

        def _token_from(c, path):
            text = c.get(path).get_data(as_text=True)
            match = re.search(r'name="csrf_token" value="([^"]+)"', text)
            return match.group(1) if match else ""

        def _renew(c, token, follow=True):
            data = {"loan_id": target_loan_id}
            if token is not None:
                data["csrf_token"] = token
            return c.post("/renew", data=data, follow_redirects=follow)

        def test_migration_seeded_backfill():
            cols = [r[1] for r in conn.execute("PRAGMA table_info(loans)")]
            bad = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE renewal_count IS NULL "
                "OR renewal_count <> 0"
            ).fetchone()[0]
            return (
                "renewal_count" in cols and bad == 0,
                f"fresh seeded DB: column present, nonzero/null rows={bad}",
            )

        def test_migration_idempotent_on_seeded():
            before = [tuple(r) for r in conn.execute(
                "SELECT id, due_on, renewal_count FROM loans ORDER BY id"
            )]
            ensure_support_schema(conn)
            ensure_support_schema(conn)
            after = [tuple(r) for r in conn.execute(
                "SELECT id, due_on, renewal_count FROM loans ORDER BY id"
            )]
            return before == after, "ensure_support_schema twice changed nothing"

        def test_migration_legacy_db():
            # Distinct filename: PR-12's legacy-DB record owns "legacy.db"
            # in this shared temp dir earlier in campaign order.
            legacy_path = Path(temp_dir) / "legacy-renewals.db"
            legacy = sqlite3.connect(legacy_path)
            try:
                legacy.executescript(
                    """
                    CREATE TABLE books (id INTEGER PRIMARY KEY,
                        title TEXT NOT NULL, author TEXT NOT NULL,
                        isbn TEXT NOT NULL UNIQUE, category TEXT NOT NULL);
                    CREATE TABLE copies (id INTEGER PRIMARY KEY,
                        book_id INTEGER NOT NULL REFERENCES books(id),
                        accession_no TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL);
                    CREATE TABLE members (id INTEGER PRIMARY KEY,
                        name TEXT NOT NULL, course TEXT NOT NULL,
                        year_level INTEGER NOT NULL);
                    CREATE TABLE loans (id INTEGER PRIMARY KEY,
                        copy_id INTEGER NOT NULL REFERENCES copies(id),
                        member_id INTEGER NOT NULL REFERENCES members(id),
                        borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL,
                        returned_on TEXT);
                    INSERT INTO books VALUES (1, 'Legacy', 'A', 'X1', 'C');
                    INSERT INTO copies VALUES (1, 1, 'A0001', 'on_loan');
                    INSERT INTO members VALUES (1, 'Legacy Member', 'CS', 1);
                    INSERT INTO loans VALUES (1, 1, 1, '2026-01-01',
                        '2026-01-15', NULL);
                    """
                )
                legacy.commit()
                ensure_support_schema(legacy)
                row = legacy.execute(
                    "SELECT due_on, renewal_count FROM loans WHERE id = 1"
                ).fetchone()
                ensure_support_schema(legacy)
                row2 = legacy.execute(
                    "SELECT due_on, renewal_count FROM loans WHERE id = 1"
                ).fetchone()
            finally:
                legacy.close()
            ok = row == ("2026-01-15", 0) and row2 == row
            return ok, f"legacy DB gained renewal_count=0, row kept: {row} -> {row2}"

        def test_renew_extends_from_old_due():
            before = _set_fixture(5, 0)
            c = _login_client("student", "student123")
            response = _renew(c, _token_from(c, "/my-loans"))
            after = _snapshot(target_loan_id)
            expected_due = (today + timedelta(days=5 + loan_days)).isoformat()
            same_others = all(
                after[k] == before[k]
                for k in ("copy_id", "member_id", "borrowed_on", "returned_on")
            )
            ok = (
                response.status_code == 200
                and "Renewed" in response.get_data(as_text=True)
                and after["due_on"] == expected_due
                and after["due_on"] != (today + timedelta(days=loan_days)).isoformat()
                and after["renewal_count"] == 1
                and same_others
            )
            return ok, f"due {before['due_on']} -> {after['due_on']} " \
                f"(+{loan_days}d from old due), count 0->1, others same={same_others}"

        def test_renew_second_ok_third_refused():
            # Continues the loan renewed above: count 1 -> 2, then refused.
            before_second = _snapshot(target_loan_id)
            c = _login_client("student", "student123")
            token = _token_from(c, "/my-loans")
            _renew(c, token)
            after_second = _snapshot(target_loan_id)
            third = _renew(c, _token_from(c, "/my-loans"))
            after_third = _snapshot(target_loan_id)
            expected_due = (
                date.fromisoformat(before_second["due_on"])
                + timedelta(days=loan_days)
            ).isoformat()
            ok = (
                after_second["renewal_count"] == 2
                and after_second["due_on"] == expected_due
                and "renewal limit" in third.get_data(as_text=True).lower()
                and after_third == after_second
            )
            return ok, f"count 1->2 due {after_second['due_on']}, " \
                f"third refused unchanged={after_third == after_second}"

        def test_renew_due_today_allowed():
            _set_fixture(0, 0)
            c = _login_client("student", "student123")
            _renew(c, _token_from(c, "/my-loans"))
            after = _snapshot(target_loan_id)
            expected = (today + timedelta(days=loan_days)).isoformat()
            return (
                after["due_on"] == expected and after["renewal_count"] == 1,
                f"due-today boundary allowed: due -> {after['due_on']}, count 1",
            )

        def test_renew_overdue_yesterday_refused():
            before = _set_fixture(-1, 0)
            c = _login_client("student", "student123")
            response = _renew(c, _token_from(c, "/my-loans"))
            after = _snapshot(target_loan_id)
            ok = (
                "overdue" in response.get_data(as_text=True).lower()
                and after == before
            )
            return ok, f"due-yesterday refused, unchanged={after == before}"

        def test_renew_returned_refused():
            before = _set_fixture(5, 0, returned=today)
            c = _login_client("student", "student123")
            response = _renew(c, _token_from(c, "/my-loans"))
            after = _snapshot(target_loan_id)
            ok = (
                "already returned" in response.get_data(as_text=True).lower()
                and after == before
            )
            return ok, f"returned loan refused, unchanged={after == before}"

        def test_renew_other_student_refused():
            before = _set_fixture(5, 0)
            exists = conn.execute(
                "SELECT 1 FROM users WHERE username = 'otherstudent'"
            ).fetchone()
            if not exists:
                # Linked to member 25, not 2: in campaign order the later
                # portal-admin records need member 2 account-free.
                conn.execute(
                    "INSERT INTO users (username, password_hash, role, "
                    "member_id, display_name) VALUES (?, ?, 'student', 25, ?)",
                    (
                        "otherstudent",
                        app_module.generate_password_hash(
                            "student123", method="pbkdf2:sha256"
                        ),
                        "Other Student",
                    ),
                )
            c = _login_client("otherstudent", "student123")
            response = _renew(c, _token_from(c, "/my-loans"))
            after = _snapshot(target_loan_id)
            ok = (
                "belongs to another member"
                in response.get_data(as_text=True).lower()
                and after == before
            )
            return ok, f"other student refused, unchanged={after == before}"

        def test_renew_librarian_at_desk_ok():
            before = _set_fixture(5, 0)
            c = _login_client("librarian", "library123")
            response = _renew(c, _token_from(c, "/circulation"))
            after = _snapshot(target_loan_id)
            expected = (
                date.fromisoformat(before["due_on"]) + timedelta(days=loan_days)
            ).isoformat()
            ok = (
                "Renewed" in response.get_data(as_text=True)
                and after["due_on"] == expected
                and after["renewal_count"] == 1
            )
            return ok, f"librarian renew: due -> {after['due_on']}, count 1"

        def test_renew_anonymous_redirects_to_login():
            before = _set_fixture(5, 0)
            anon = app_module.app.test_client()
            was_testing = app_module.app.config.get("TESTING")
            app_module.app.config["TESTING"] = False
            try:
                page = anon.get("/login")
                match = re.search(
                    r'name="csrf_token" value="([^"]+)"',
                    page.get_data(as_text=True),
                )
                token = match.group(1) if match else ""
                response = anon.post(
                    "/renew",
                    data={"loan_id": target_loan_id, "csrf_token": token},
                )
            finally:
                app_module.app.config["TESTING"] = was_testing
            after = _snapshot(target_loan_id)
            ok = (
                response.status_code == 302
                and "/login" in (response.headers.get("Location") or "")
                and after == before
            )
            return ok, f"anonymous -> {response.status_code} " \
                f"{response.headers.get('Location')}, unchanged={after == before}"

        def test_renew_tokenless_post_400():
            before = _set_fixture(5, 0)
            c = _login_client("student", "student123")
            _token_from(c, "/my-loans")  # establish a session token first
            response = _renew(c, None, follow=False)
            after = _snapshot(target_loan_id)
            ok = response.status_code == 400 and after == before
            return ok, f"tokenless POST -> {response.status_code}, " \
                f"unchanged={after == before}"

        run_test("seeded loans backfilled renewal_count 0 (fresh DB)", test_migration_seeded_backfill)
        run_test("renewal migration idempotent on migrated DB", test_migration_idempotent_on_seeded)
        run_test("legacy DB without renewal_count migrates in place", test_migration_legacy_db)
        run_test("eligible renew extends from old due date, count 0->1", test_renew_extends_from_old_due)
        run_test("second renew OK, third refused at limit", test_renew_second_ok_third_refused)
        run_test("loan due today is still renewable", test_renew_due_today_allowed)
        run_test("loan overdue by one day is refused", test_renew_overdue_yesterday_refused)
        run_test("returned loan renewal refused", test_renew_returned_refused)
        run_test("another student's renew refused, no mutation", test_renew_other_student_refused)
        run_test("librarian renews at the desk", test_renew_librarian_at_desk_ok)
        run_test("anonymous renew redirects to login", test_renew_anonymous_redirects_to_login)
        run_test("tokenless renew POST refused 400", test_renew_tokenless_post_400)
        run_test("catalog pages partition the catalog", test_catalog_pagination)
        run_test("member pages partition the directory", test_members_pagination)
        run_test("circulation pages partition open loans", test_circulation_pagination)
        run_test("catalog search filters and pages together", test_catalog_search_pagination)
        run_test("out-of-range pages clamp and empty sets render", test_pagination_edges)
        run_test("edit deep link lands on the row's page", test_edit_deep_link_page)
        run_test("member stat tiles count the filtered set, not the page", test_members_tile_counts)
        run_test(
            "portal admin refuses anon and student GET and POSTs",
            test_portal_admin_refuses_anon_and_student,
        )
        run_test(
            "portal create happy path and scoped student login",
            test_portal_create_happy_path_and_scoped_login,
        )
        run_test(
            "portal create refusals preserve username, never password",
            test_portal_create_refusals_preserve_without_password,
        )
        run_test(
            "portal reset: old password fails, new one works",
            test_portal_reset_old_fails_new_works,
        )
        run_test(
            "portal remove keeps member record and loans",
            test_portal_remove_keeps_member_and_loans,
        )
        run_test(
            "portal remove guards librarian and self; no unlinked student",
            test_portal_remove_guards_and_link_evidence,
        )
        run_test("portal tokenless POSTs are 400", test_portal_tokenless_posts_are_400)
        run_test("seeded and fresh databases start with zero holds", test_seeded_zero_holds)
        run_test("placing a hold queues the member (happy path)", test_place_hold_happy)
        run_test("duplicate active hold on a title is refused", test_duplicate_hold_refused)
        run_test("student placing a hold for someone else is refused", test_student_place_for_other_refused)
        run_test("return makes first queued hold ready for 7 days (FIFO)", test_return_makes_first_ready)
        run_test("non-holder borrowing a ready copy is refused, no mutation", test_nonholder_borrow_refused)
        run_test("ready holder borrows at desk and hold is fulfilled", test_holder_borrows_fulfilled)
        run_test("expired ready hold passes copy to next in queue (+7d)", test_expiry_passes_to_next)
        run_test("cancelling own ready hold frees the copy", test_cancel_own_frees_copy)
        run_test("cancelling another member's hold refused; librarian may cancel any", test_cancel_other_refused_librarian_any)
        run_test("fourth active hold is refused (max 3)", test_fourth_active_hold_refused)
        run_test("holding a title already on loan is refused", test_hold_on_current_loan_refused)
        run_test("anonymous hold placement redirects to login", test_hold_anonymous_redirects)
        run_test("tokenless hold POST is 400 with no mutation", test_hold_tokenless_400)
        run_test("active-hold predicate truth table for renewals seam", test_active_hold_predicate_truth_table)
        run_test("legacy database gains holds table and held copy status", test_legacy_db_migrates_holds)
        run_test("ready holder borrowing a different copy is refused", test_ready_elsewhere_borrow_refused)
        run_test("deleting a book removes its holds in the same transaction", test_delete_book_removes_holds)
        run_test("member delete refuses active holds, then clears hold history", test_delete_member_holds_lifecycle)
        run_test("seeded database starts with zero fines", test_fines_seeded_zero)
        run_test("fine: due+3d grace has no fine", test_fine_grace_no_fine)
        run_test("fine: due+4d assesses exactly 1 day x rate", test_fine_plus4_one_day)
        run_test("fine: rate snapshot survives settings change", test_fine_rate_snapshot)
        run_test("fine: due+40d caps at 10 x rate", test_fine_cap40)
        run_test("fine: on-time return has no fine", test_fine_ontime_none)
        run_test("fine: renewed-then-late uses extended due_on", test_fine_renewed_then_late)
        run_test("fine: partial payment reduces balance", test_fine_partial_payment)
        run_test("fine: overpayment refused with no mutation", test_fine_overpay_refused)
        run_test("fine: waiver to zero balance", test_fine_waive_to_zero)
        run_test("fine: pay after full waiver refused", test_fine_pay_after_waive_refused)
        run_test("fine: student sees only own fines", test_fine_student_own_view)
        run_test("fine: student mutation refused", test_fine_student_mutation_refused)
        run_test("fine: anonymous redirected to login", test_fine_anon_redirect)
        run_test("fine: tokenless payment is 400", test_fine_tokenless_400)
        # Receipt fixture is created only now, after the pre-existing
        # records above have run, so its loan mutation cannot skew them.
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS fines (
                id INTEGER PRIMARY KEY,
                loan_id INTEGER NOT NULL UNIQUE REFERENCES loans(id) ON DELETE CASCADE,
                member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
                assessed_cents INTEGER NOT NULL CHECK (assessed_cents > 0),
                rate_cents INTEGER NOT NULL CHECK (rate_cents > 0),
                billable_days INTEGER NOT NULL CHECK (billable_days > 0),
                assessed_on TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS fine_transactions (
                id INTEGER PRIMARY KEY,
                fine_id INTEGER NOT NULL REFERENCES fines(id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK (kind IN ('payment', 'waiver')),
                amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                created_on TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_fines_member ON fines(member_id);
            CREATE INDEX IF NOT EXISTS idx_fine_tx_fine ON fine_transactions(fine_id, kind);
            """
        )
        _today = date.today()
        _assessed_on = _today - timedelta(days=3)
        _loan = conn.execute(
            "SELECT id, copy_id FROM loans WHERE member_id = 1 "
            "AND returned_on IS NULL ORDER BY id LIMIT 1"
        ).fetchone()
        _due_on = _assessed_on - timedelta(days=40)
        conn.execute(
            "UPDATE loans SET due_on = ?, borrowed_on = ?, returned_on = ? WHERE id = ?",
            (_due_on.isoformat(), (_due_on - timedelta(days=14)).isoformat(),
             _assessed_on.isoformat(), _loan["id"]),
        )
        _fine_id = conn.execute(
            "INSERT INTO fines (loan_id, member_id, assessed_cents, rate_cents, "
            "billable_days, assessed_on) VALUES (?, 1, 5000, 500, 37, ?)",
            (_loan["id"], _assessed_on.isoformat()),
        ).lastrowid
        _tx_ids = []
        for _kind, _amt, _off in (("payment", 2000, 1), ("waiver", 1000, 2), ("payment", 500, 3)):
            _tx_ids.append(conn.execute(
                "INSERT INTO fine_transactions (fine_id, kind, amount_cents, created_on) "
                "VALUES (?, ?, ?, ?)",
                (_fine_id, _kind, _amt, (_assessed_on + timedelta(days=_off)).isoformat()),
            ).lastrowid)
        _loan2 = conn.execute(
            "SELECT id FROM loans WHERE member_id = 2 AND returned_on IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM fines WHERE loan_id = loans.id) "
            "ORDER BY id LIMIT 1"
        ).fetchone()
        if _loan2 is None:
            # Earlier merged records may have returned (and fined) every
            # member-2 loan; create the fixture loan directly.
            _free_copy2 = conn.execute(
                "SELECT id FROM copies WHERE status = 'available' ORDER BY id LIMIT 1"
            ).fetchone()[0]
            conn.execute(
                "UPDATE copies SET status = 'on_loan' WHERE id = ?", (_free_copy2,)
            )
            _cur2 = conn.execute(
                "INSERT INTO loans (copy_id, member_id, borrowed_on, due_on,"
                " returned_on, renewal_count) VALUES (?, 2, ?, ?, NULL, 0)",
                (
                    _free_copy2,
                    (_assessed_on - timedelta(days=20)).isoformat(),
                    (_assessed_on - timedelta(days=6)).isoformat(),
                ),
            )
            _loan2 = {"id": _cur2.lastrowid}
        _fine2_id = conn.execute(
            "INSERT INTO fines (loan_id, member_id, assessed_cents, rate_cents, "
            "billable_days, assessed_on) VALUES (?, 2, 500, 500, 1, ?)",
            (_loan2["id"], _assessed_on.isoformat()),
        ).lastrowid
        _tx2_id = conn.execute(
            "INSERT INTO fine_transactions (fine_id, kind, amount_cents, created_on) "
            "VALUES (?, 'payment', 500, ?)",
            (_fine2_id, _assessed_on.isoformat()),
        ).lastrowid
        _book_title = conn.execute(
            "SELECT b.title FROM fines f JOIN loans l ON l.id = f.loan_id "
            "JOIN copies c ON c.id = l.copy_id JOIN books b ON b.id = c.book_id "
            "WHERE f.id = ?",
            (_fine_id,),
        ).fetchone()[0]
        _member_name = conn.execute(
            "SELECT name FROM members WHERE id = 1"
        ).fetchone()[0]
        conn.execute(
            "INSERT OR IGNORE INTO users (username, password_hash, role, member_id, display_name) "
            "VALUES ('student2', ?, 'student', 2, 'Second Student')",
            (generate_password_hash("student123", method="pbkdf2:sha256"),),
        )

        run_test("receipt: capped assessment receipt", test_receipt_assessment_capped)
        run_test("receipt: payment balances sequential", test_receipt_payment_sequential)
        run_test("receipt: waiver labeled with balance-after", test_receipt_waiver_labeled)
        run_test("receipt: desk member entry links", test_receipt_entry_points_librarian)
        run_test("receipt: student own receipt + links", test_receipt_student_own)
        run_test("receipt: other student refused", test_receipt_other_student_refused)
        run_test("receipt: anonymous to login", test_receipt_anon_redirect)
        run_test("receipt: nonexistent 404", test_receipt_nonexistent_404)
        run_test("receipt: print actions/margins source", test_receipt_print_source)
        run_test(
            "4 active loans + borrow is the 5th; returned loans do not count",
            test_limit_fifth_borrow_ok_returned_not_counted,
        )
        run_test(
            "6th borrow at 5 active loans is refused with no loan row",
            test_limit_sixth_refused_at_cap,
        )
        run_test(
            "overdue by one day blocks borrowing at a low count",
            test_limit_overdue_by_one_day_blocks,
        )
        run_test(
            "a loan due today does not block borrowing",
            test_limit_due_today_does_not_block,
        )
        run_test(
            "copy-on-loan refusal precedes the loan cap",
            test_limit_precedence_copy_on_loan_first,
        )
        run_test(
            "another member is unaffected by a capped member",
            test_limit_other_member_unaffected,
        )
        run_test(
            "unpaid fine blocks; paying to zero unblocks",
            test_limit_unpaid_fine_blocks_then_paid_unblocks,
        )
        run_test(
            "unpaid fine blocks; waiving to zero unblocks",
            test_limit_fine_waived_to_zero_unblocks,
        )
        run_test(
            "an overpaid fine does not cancel another unpaid fine",
            test_limit_overpaid_fine_does_not_cancel_other_fine,
        )
        run_test(
            "ready-holder pickup borrow is also limit-checked; hold stays ready",
            test_limit_holder_pickup_also_checked,
        )
        run_test(
            "anonymous and non-staff borrow conventions unchanged",
            test_limit_anon_and_role_unchanged,
        )
        run_test("seeded DB starts with zero notifications", test_notif_seeded_zero)
        run_test(
            "due-in-3 fires once, due-in-4 does not (boundary, loaded twice)",
            test_notif_boundary_and_once,
        )
        run_test(
            "overdue fires once; seeded returned loan generates nothing",
            test_notif_overdue_once_returned_none,
        )
        run_test(
            "renewal (due_on move) re-arms due_soon with a new key",
            test_notif_renewal_rearm,
        )
        run_test(
            "loan returned inside the window generates nothing",
            test_notif_returned_generates_nothing,
        )
        run_test(
            "mark-read own works, repeat is idempotent, badge equals unread",
            test_notif_mark_read_own_idempotent_badge,
        )
        run_test(
            "mark-all-read clears unread and the nav badge",
            test_notif_mark_all_read_clears_badge,
        )
        run_test(
            "other student's notification: no leak, no mutation",
            test_notif_other_student_refused,
        )
        run_test(
            "tokenless and wrong-token mark-read refused with 400",
            test_notif_tokenless_400,
        )
        run_test(
            "anon redirected to login; librarian has no student feed",
            test_notif_anon_redirect_librarian_no_feed,
        )
        run_test(
            "guarded holds/fines generators fire once on fixture rows",
            test_notif_merged_holds_fines_generators,
        )
        run_test(
            "CSV exports: headers, counts, ordering, credential-free",
            test_csv_exports_seeded,
        )
        run_test(
            "CSV exports: quoting round-trip and formula neutralization",
            test_csv_nasty_fixtures,
        )
        run_test(
            "CSV exports: anon redirects, student refused, librarian ok",
            test_csv_auth,
        )
        run_test(
            "CSV exports: empty DB emits header-only 200",
            test_csv_empty_db,
        )
        run_test("CSV import: books happy path (books+copies, fields exact)", test_import_books_happy)
        run_test("CSV import: members happy path (no portal accounts)", test_import_members_happy)
        run_test("CSV import: bad header refused, zero delta", test_import_bad_header)
        run_test("CSV import: one bad row in many imports nothing", test_import_one_bad_row_all_or_nothing)
        run_test("CSV import: duplicate ISBN vs DB and within file refused", test_import_duplicate_isbn)
        run_test("CSV import: missing/malformed rows refused with reasons", test_import_missing_and_malformed_rows)
        run_test("CSV import: row and byte caps refused cleanly", test_import_caps)
        run_test("CSV import: UTF-8 BOM file imports", test_import_bom_tolerated)
        run_test("CSV import: blank lines skipped", test_import_blank_lines_skipped)
        run_test("CSV import: export-format files re-import (round-trip)", test_import_export_format_round_trip)
        run_test("CSV import: anon/student/tokenless authz on both kinds", test_import_authz)
        run_test("lifecycle: damage and repair round-trip", test_lifecycle_damage_repair)
        run_test("lifecycle: lose and withdraw from allowed states", test_lifecycle_lose_withdraw)
        run_test("lifecycle: on-loan refusals", test_lifecycle_on_loan_refusals)
        run_test("lifecycle: lost/withdrawn terminal, held refused", test_lifecycle_terminal_and_held)
        run_test("lifecycle: borrowing damaged/lost/withdrawn refused", test_lifecycle_borrow_refused)
        run_test("lifecycle: availability counts honest", test_lifecycle_counts_honest)
        run_test("lifecycle: student/anon/tokenless refused", test_lifecycle_authz)
        run_test("lifecycle: legacy migration preserves rows", test_lifecycle_migration)
        run_test("announcements schema idempotent, zero seeded rows", test_ann_schema)
        run_test(
            "librarian create shows newest-first, markup escaped",
            test_ann_create_visible_escaped,
        )
        run_test(
            "announcement refusals preserve form, no rows",
            test_ann_refusals_preserved,
        )
        run_test(
            "expiry today visible, date-shifted expired hidden",
            test_ann_expiry_lifecycle,
        )
        run_test(
            "dashboard shows latest 5 of 6 active honestly",
            test_ann_dashboard_cap,
        )
        run_test("announcement delete removes for everyone", test_ann_delete)
        run_test(
            "announcement authz: student/anon/tokenless refused",
            test_ann_authz,
        )
        run_test("audit log records actions without secrets", test_audit_log)
        run_test("PR-S1 SMALL profile reproduces today's DB exactly", test_s1_small_profile_exact)
        run_test("PR-S1 determinism: two seeds identical modulo password salts", test_s1_seed_determinism)
        run_test("PR-S1 seed_books loader/validator fixtures", test_s1_seed_books_validator)
        run_test(
            "PR-S4a seed_books dataset (offline bounds, canonical, ISBN share)",
            test_s4a_seed_books_dataset,
        )
        run_test("PR-S1 profile selection + non-dev zero demo users", test_s1_profile_selection)
        run_test("PR-S1 name pools, generators, taxonomy, FULL constants", test_s1_pools_generators_constants)

        # ------------------------------------------------------------------
        # PR-S2: migration v4 round-trip + rollback, route x role matrix
        # ------------------------------------------------------------------
        _V3_TABLES = (
            "books", "copies", "members", "loans", "users", "settings",
            "holds", "fines", "fine_transactions", "notifications",
            "announcements", "audit_events",
        )

        def _make_v3_fixture(filename, *, malformed_users=False):
            """Hand-built v3 DB (two-role CHECK), all support tables full."""
            from support import MigrationError as _MigErr  # noqa: F401

            path = Path(temp_dir) / filename
            conn_v = sqlite3.connect(path, isolation_level=None)
            conn_v.execute("PRAGMA foreign_keys = ON")
            if malformed_users:
                users_ddl = (
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, "
                    "username TEXT NOT NULL, "
                    "role TEXT NOT NULL CHECK (role IN "
                    "('librarian', 'student')), "
                    "member_id INTEGER REFERENCES members(id) "
                    "ON DELETE SET NULL, display_name TEXT NOT NULL);"
                )
            else:
                users_ddl = (
                    "CREATE TABLE users (id INTEGER PRIMARY KEY, "
                    "username TEXT NOT NULL UNIQUE, "
                    "password_hash TEXT NOT NULL, "
                    "role TEXT NOT NULL CHECK (role IN "
                    "('librarian', 'student')), "
                    "member_id INTEGER REFERENCES members(id) "
                    "ON DELETE SET NULL, display_name TEXT NOT NULL);"
                )
            conn_v.executescript(
                """
                CREATE TABLE books (id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL, author TEXT NOT NULL,
                    isbn TEXT NOT NULL UNIQUE, category TEXT NOT NULL);
                CREATE TABLE copies (id INTEGER PRIMARY KEY,
                    book_id INTEGER NOT NULL REFERENCES books(id)
                        ON DELETE CASCADE,
                    accession_no TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL CHECK (status IN ('available',
                        'on_loan', 'held', 'damaged', 'lost', 'withdrawn')),
                    status_changed_on TEXT, status_changed_by TEXT);
                CREATE TABLE members (id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL, course TEXT NOT NULL,
                    year_level INTEGER NOT NULL
                        CHECK (year_level BETWEEN 1 AND 4));
                CREATE TABLE loans (id INTEGER PRIMARY KEY,
                    copy_id INTEGER NOT NULL REFERENCES copies(id),
                    member_id INTEGER NOT NULL REFERENCES members(id),
                    borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL,
                    returned_on TEXT,
                    renewal_count INTEGER NOT NULL DEFAULT 0,
                    CHECK (due_on >= borrowed_on),
                    CHECK (returned_on IS NULL
                        OR returned_on >= borrowed_on));
                CREATE TABLE settings (key TEXT PRIMARY KEY,
                    value TEXT NOT NULL);
                CREATE TABLE holds (id INTEGER PRIMARY KEY,
                    member_id INTEGER NOT NULL REFERENCES members(id),
                    book_id INTEGER NOT NULL REFERENCES books(id),
                    copy_id INTEGER REFERENCES copies(id),
                    status TEXT NOT NULL CHECK (status IN ('queued',
                        'ready', 'fulfilled', 'expired', 'cancelled')),
                    placed_on TEXT NOT NULL, ready_on TEXT,
                    expires_on TEXT);
                CREATE TABLE fines (id INTEGER PRIMARY KEY,
                    loan_id INTEGER NOT NULL UNIQUE REFERENCES loans(id)
                        ON DELETE CASCADE,
                    member_id INTEGER NOT NULL REFERENCES members(id)
                        ON DELETE CASCADE,
                    assessed_cents INTEGER NOT NULL
                        CHECK (assessed_cents > 0),
                    rate_cents INTEGER NOT NULL CHECK (rate_cents > 0),
                    billable_days INTEGER NOT NULL
                        CHECK (billable_days > 0),
                    assessed_on TEXT NOT NULL);
                CREATE TABLE fine_transactions (id INTEGER PRIMARY KEY,
                    fine_id INTEGER NOT NULL REFERENCES fines(id)
                        ON DELETE CASCADE,
                    kind TEXT NOT NULL CHECK (kind IN ('payment', 'waiver')),
                    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
                    created_on TEXT NOT NULL);
                CREATE TABLE notifications (id INTEGER PRIMARY KEY,
                    member_id INTEGER NOT NULL REFERENCES members(id)
                        ON DELETE CASCADE,
                    kind TEXT NOT NULL CHECK (kind IN ('due_soon',
                        'overdue', 'hold_ready', 'hold_expired',
                        'fine_assessed')),
                    title TEXT NOT NULL, body TEXT NOT NULL,
                    loan_id INTEGER, hold_id INTEGER, fine_id INTEGER,
                    due_on TEXT, dedupe_key TEXT NOT NULL UNIQUE,
                    created_on TEXT NOT NULL, read_on TEXT);
                CREATE TABLE announcements (id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL, body TEXT NOT NULL,
                    created_by TEXT NOT NULL, created_on TEXT NOT NULL,
                    expires_on TEXT);
                CREATE TABLE audit_events (id INTEGER PRIMARY KEY,
                    actor_id INTEGER, actor_username TEXT NOT NULL DEFAULT '',
                    actor_role TEXT NOT NULL DEFAULT '', action TEXT NOT NULL,
                    target_type TEXT NOT NULL DEFAULT '', target_id INTEGER,
                    details TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                        DEFAULT (datetime('now', 'localtime')));
                """
                + users_ddl
            )
            conn_v.execute("PRAGMA user_version = 3")
            conn_v.execute(
                "INSERT INTO books VALUES (1, 'Sentinel Title', "
                "'Sentinel Author', '978-sentinel', 'SentinelCat')"
            )
            conn_v.execute(
                "INSERT INTO copies VALUES (1, 1, 'A0001', 'available', "
                "NULL, NULL)"
            )
            conn_v.execute(
                "INSERT INTO members VALUES (1, 'Sentinel Member', "
                "'BS Sentinel', 2), (2, 'Second Member', 'BS Sentinel', 3)"
            )
            conn_v.execute(
                "INSERT INTO loans VALUES (1, 1, 1, '2026-01-01', "
                "'2026-01-15', '2026-01-20', 1)"
            )
            conn_v.execute(
                "INSERT INTO settings VALUES "
                "('library_name', 'Sentinel Library'), "
                "('fine_per_day', '7.50'), ('default_loan_days', '21'), "
                "('academic_year', 'Sentinel Year'), "
                "('semester', 'Sentinel Semester'), "
                "('announcement', 'Sentinel announcement')"
            )
            conn_v.execute(
                "INSERT INTO holds VALUES (1, 1, 1, NULL, 'queued', "
                "'2026-01-01', NULL, NULL)"
            )
            conn_v.execute(
                "INSERT INTO fines VALUES (1, 1, 1, 250, 50, 5, "
                "'2026-01-20')"
            )
            conn_v.execute(
                "INSERT INTO fine_transactions VALUES "
                "(1, 1, 'payment', 100, '2026-01-21')"
            )
            conn_v.execute(
                "INSERT INTO notifications VALUES (1, 1, 'overdue', "
                "'Sentinel overdue', 'Body', 1, NULL, NULL, '2026-01-15', "
                "'overdue:1:1', '2026-01-16', NULL)"
            )
            conn_v.execute(
                "INSERT INTO announcements VALUES (1, 'Sentinel notice', "
                "'Body', 'librarian', '2026-01-01', NULL)"
            )
            conn_v.execute(
                "INSERT INTO audit_events "
                "(id, actor_id, actor_username, actor_role, action) VALUES "
                "(1, 1, 'librarian', 'librarian', 'settings.updated')"
            )
            if malformed_users:
                conn_v.execute(
                    "INSERT INTO users "
                    "(id, username, role, member_id, display_name) VALUES "
                    "(1, 'librarian', 'librarian', NULL, 'Elena Vargas')"
                )
            else:
                for uid, uname, pw, role, mid, disp in (
                    (1, "librarian", "library123", "librarian", None,
                     "Elena Vargas"),
                    (2, "student", "student123", "student", 1,
                     "Alicia Ramos"),
                ):
                    conn_v.execute(
                        "INSERT INTO users VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            uid, uname,
                            generate_password_hash(
                                pw, method="pbkdf2:sha256"
                            ),
                            role, mid, disp,
                        ),
                    )
            return conn_v

        def _v3_snapshot(conn_v):
            return {
                table: conn_v.execute(
                    f"SELECT * FROM {table} ORDER BY 1, 2"
                ).fetchall()
                for table in _V3_TABLES
            }

        def test_migration_v4_roundtrip():
            from support import MigrationError, SCHEMA_VERSION

            conn_v = _make_v3_fixture("v3-roundtrip.db")
            try:
                before = _v3_snapshot(conn_v)
                assert conn_v.execute(
                    "PRAGMA user_version"
                ).fetchone()[0] == 3
                ensure_support_schema(conn_v)
                after = _v3_snapshot(conn_v)
                version = conn_v.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                users_sql = conn_v.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'users'"
                ).fetchone()[0]
                roles = [
                    row[0] for row in conn_v.execute(
                        "SELECT role FROM users ORDER BY id"
                    )
                ]
                old_hashes_ok = all(
                    check_password_hash(row[2], pw)
                    for row, pw in zip(
                        after["users"], ("library123", "student123")
                    )
                )
                conn_v.execute(
                    "INSERT INTO users (username, password_hash, role, "
                    "member_id, display_name) VALUES ('newadmin', "
                    "'sentinel-hash', 'admin', NULL, 'New Admin')"
                )
                admin_roles = conn_v.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin'"
                ).fetchone()[0]
                bogus_error = None
                try:
                    conn_v.execute(
                        "INSERT INTO users (username, password_hash, "
                        "role, display_name) VALUES ('bogus', 'h', "
                        "'bogus', 'Bogus')"
                    )
                except sqlite3.IntegrityError as exc:
                    bogus_error = exc
                conn_v.execute(
                    "DELETE FROM users WHERE username = 'newadmin'"
                )
                ok = (
                    SCHEMA_VERSION == 6  # v5 in S4b, v6 appended in S6
                    and version == SCHEMA_VERSION
                    and after == before
                    and "'admin'" in users_sql
                    and roles == ["librarian", "student"]
                    and old_hashes_ok
                    and admin_roles == 1
                    and bogus_error is not None
                    and _v3_snapshot(conn_v) == before
                )
                roundtrip_detail = (
                    f"version 3->6={version}; all {len(_V3_TABLES)} "
                    f"tables byte-identical={after == before}; roles="
                    f"{roles}; hashes_verify={old_hashes_ok}; "
                    f"admin_insert_ok={admin_roles == 1}; "
                    f"bogus_role_rejected={bogus_error is not None}"
                )
            finally:
                conn_v.close()

            # Failed step mid-rebuild (users has no password_hash):
            # CREATE users_new succeeds, INSERT SELECT fails, rollback
            # must leave v3 intact with no users_new behind.
            conn_bad = _make_v3_fixture(
                "v3-malformed.db", malformed_users=True
            )
            try:
                bad_before = _v3_snapshot(conn_bad)
                bad_error = None
                try:
                    ensure_support_schema(conn_bad)
                except MigrationError as exc:
                    bad_error = exc
                bad_version = conn_bad.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                leaked = conn_bad.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'users_new'"
                ).fetchone()
                intact = _v3_snapshot(conn_bad) == bad_before
                failed_ok = (
                    bad_error is not None
                    and "version 4" in str(bad_error)
                    and bad_version == 3
                    and intact
                    and leaked is None
                )
                # Hand fix (the documented remedy) then re-open finishes.
                conn_bad.execute(
                    "ALTER TABLE users ADD COLUMN password_hash "
                    "TEXT NOT NULL DEFAULT 'sentinel-hash'"
                )
                ensure_support_schema(conn_bad)
                recovered = (
                    conn_bad.execute("PRAGMA user_version").fetchone()[0]
                    == SCHEMA_VERSION
                    and conn_bad.execute(
                        "SELECT username, role, password_hash FROM users"
                    ).fetchall()
                    == [("librarian", "librarian", "sentinel-hash")]
                )
                return failed_ok and recovered and ok, (
                    roundtrip_detail
                    + f"; failed_step={failed_ok} (users_new_leaked="
                    f"{leaked is not None}, Intact={intact}); "
                    f"hand_fix_recovers={recovered}"
                )
            finally:
                conn_bad.close()

        def test_role_route_matrix():
            from types import SimpleNamespace
            from urllib.parse import urlsplit

            # Decorator probe: staff/librarian accept librarian+admin,
            # admin_required accepts admin only, anon always to login.
            decorator_detail = ""
            decorator_ok = False
            with app_module.app.test_request_context("/"):
                app_module.g.user = None
                anon_out = {}
                for name, dec in (
                    ("staff", app_module.staff_required),
                    ("lib", app_module.librarian_required),
                    ("admindec", app_module.admin_required),
                ):
                    out = dec(lambda: "OK")()
                    anon_out[name] = (
                        out if isinstance(out, str) else out.status_code
                    )
                role_out = {}
                for role in ("student", "librarian", "admin"):
                    app_module.g.user = SimpleNamespace(role=role)
                    for name, dec in (
                        ("staff", app_module.staff_required),
                        ("lib", app_module.librarian_required),
                        ("admindec", app_module.admin_required),
                    ):
                        out = dec(lambda: "OK")()
                        role_out[(name, role)] = (
                            out if isinstance(out, str)
                            else out.status_code
                        )
                # Explicit None must mean "no user" even while signed in
                # as admin (regression-proves the _CURRENT_USER sentinel).
                app_module.g.user = SimpleNamespace(role="admin")
                none_out = (
                    app_module.is_staff(None),
                    app_module.is_admin(None),
                )
                app_module.g.user = None
            decorator_ok = (
                none_out == (False, False)
                and all(v == 302 for v in anon_out.values())
                and role_out[("staff", "student")] == 302
                and role_out[("lib", "student")] == 302
                and role_out[("admindec", "student")] == 302
                and role_out[("staff", "librarian")] == "OK"
                and role_out[("lib", "librarian")] == "OK"
                and role_out[("admindec", "librarian")] == 302
                and role_out[("staff", "admin")] == "OK"
                and role_out[("lib", "admin")] == "OK"
                and role_out[("admindec", "admin")] == "OK"
            )
            decorator_detail = (
                f"anon={anon_out}; role_out={role_out}"
            )

            matrix_db = Path(temp_dir) / "matrix.db"
            os.environ["LIBDESK_DEV"] = "1"
            seed.seed_database(
                matrix_db, verbose=False, scale=seed_data.SMALL
            )
            conn_m = sqlite3.connect(matrix_db, isolation_level=None)
            try:
                conn_m.execute(
                    "INSERT INTO users (username, password_hash, role, "
                    "member_id, display_name) VALUES ('matrixadmin', ?, "
                    "'admin', NULL, 'Matrix Admin')",
                    (
                        generate_password_hash(
                            "matrix-admin-pass-1", method="pbkdf2:sha256"
                        ),
                    ),
                )
                # One fine (+ payment) on member 1's returned loan so the
                # receipt GETs exercise _authorize_receipt for real
                # (SMALL seeds no fines; parity there was vacuous at 404).
                own_loan = conn_m.execute(
                    "SELECT id, returned_on FROM loans "
                    "WHERE member_id = 1 AND returned_on IS NOT NULL "
                    "ORDER BY id LIMIT 1"
                ).fetchone()
                assert own_loan is not None
                conn_m.execute(
                    "INSERT INTO fines (loan_id, member_id, "
                    "assessed_cents, rate_cents, billable_days, "
                    "assessed_on) VALUES (?, 1, 250, 50, 5, ?)",
                    (own_loan[0], own_loan[1]),
                )
                conn_m.execute(
                    "INSERT INTO fine_transactions (fine_id, kind, "
                    "amount_cents, created_on) VALUES (1, 'payment', "
                    "100, ?)",
                    (own_loan[1],),
                )
                saved_db_path = app_module.app.config.get("DB_PATH")
                clients = {}
                tokens = {}
                creds = {
                    "student": ("student", "student123"),
                    "librarian": ("librarian", "library123"),
                    "admin": ("matrixadmin", "matrix-admin-pass-1"),
                }
                try:
                    app_module.app.config["DB_PATH"] = str(matrix_db)
                    clients["anon"] = app_module.app.test_client()
                    tokens["anon"] = fetch_csrf_token(
                        clients["anon"], "/login"
                    )
                    for role, (uname, pw) in creds.items():
                        c = app_module.app.test_client()
                        resp = login_with_csrf(c, uname, pw)
                        assert resp.status_code in (301, 302), (
                            role, resp.status_code
                        )
                        clients[role] = c
                        tokens[role] = fetch_csrf_token(c, "/settings")

                    adapter = app_module.app.url_map.bind("localhost")
                    full_rules = list(
                        app_module.app.url_map.iter_rules()
                    )
                    excluded = {
                        r.endpoint for r in full_rules
                        if r.endpoint in ("static", "_check_boom")
                    }
                    rules = [
                        r for r in full_rules
                        if r.endpoint not in excluded
                    ]
                    samples = {
                        "book_id": 1, "member_id": 1, "copy_id": 1,
                        "announcement_id": 1, "fine_id": 1, "tx_id": 1,
                        "notification_id": 1, "user_id": 999999,
                        "number": min(app_module.REPORT_BY_NUMBER),
                    }
                    post_overrides = {
                        "delete_book": {"book_id": 999999},
                        "delete_member": {"member_id": 999999},
                        "delete_announcement": {"announcement_id": 999999},
                        "remove_portal_account": {"member_id": 999999},
                        "reset_portal_password": {"member_id": 999999},
                        "create_portal_account": {"member_id": 999999},
                        "reset_staff_password": {"user_id": 999999},
                        "remove_staff": {"user_id": 999999},
                        "pay_fine": {"fine_id": 999999},
                        "waive_fine": {"fine_id": 999999},
                        "cancel_hold": {"hold_id": 999999},
                        "copy_lifecycle": {
                            "book_id": 999999, "copy_id": 999999,
                        },
                    }

                    def _url(rule, method):
                        vals = dict(samples)
                        if method == "POST":
                            vals.update(
                                post_overrides.get(rule.endpoint, {})
                            )
                        return adapter.build(rule.endpoint, vals)

                    jobs = []
                    for rule in rules:
                        for method in sorted(
                            rule.methods - {"HEAD", "OPTIONS"}
                        ):
                            jobs.append((rule, method))
                    jobs.sort(
                        key=lambda job: (
                            job[1] != "GET", job[0].endpoint, job[1],
                        )
                    )
                    outcomes = {}
                    for rule, method in jobs:
                        url = _url(rule, method)
                        for role, c in clients.items():
                            if method == "GET":
                                resp = c.get(
                                    url, follow_redirects=False
                                )
                            else:
                                resp = c.post(
                                    url,
                                    data={"csrf_token": tokens[role]},
                                    follow_redirects=False,
                                )
                            loc = resp.headers.get("Location", "")
                            outcomes[(rule.endpoint, method, role)] = (
                                resp.status_code,
                                urlsplit(loc).path if loc else "",
                            )
                            if (
                                method == "POST"
                                and rule.endpoint == "logout"
                            ):
                                # Session cleared: sign back in (or take
                                # a fresh anon token) before the next job.
                                if role == "anon":
                                    tokens[role] = fetch_csrf_token(
                                        c, "/login"
                                    )
                                else:
                                    uname, pw = creds[role]
                                    login_with_csrf(c, uname, pw)
                                    tokens[role] = fetch_csrf_token(
                                        c, "/settings"
                                    )

                    no_500 = all(
                        status != 500
                        for status, _loc in outcomes.values()
                    )
                    admin_only_eps = {
                        "staff", "create_staff",
                        "reset_staff_password", "remove_staff",
                    }
                    parity = all(
                        outcomes[(ep, m, "admin")]
                        == outcomes[(ep, m, "librarian")]
                        for (ep, m, _role) in outcomes
                        if _role == "admin" and ep not in admin_only_eps
                    )
                    def _gone(ep, m, role):
                        return outcomes.get((ep, m, role), (0, ""))
                    admin_only_ok = (
                        _gone("staff", "GET", "admin")[0] == 200
                        and _gone("staff", "GET", "librarian") == (302, "/")
                        and _gone("staff", "GET", "student") == (302, "/")
                        and _gone("staff", "GET", "anon")[0] == 302
                        and _gone("staff", "GET", "anon")[1] == "/login"
                        and all(
                            _gone(ep, "POST", "admin") == (302, "/staff")
                            and _gone(ep, "POST", "librarian") == (302, "/")
                            and _gone(ep, "POST", "student") == (302, "/")
                            and _gone(ep, "POST", "anon") == (302, "/login")
                            for ep in (
                                "create_staff", "reset_staff_password",
                                "remove_staff",
                            )
                        )
                    )
                    staff_only_gets = sorted(
                        ep for (ep, m, role), (status, loc) in
                        outcomes.items()
                        if m == "GET" and role == "librarian"
                        and status == 200
                        and outcomes[(ep, m, "student")][0] == 302
                        and outcomes[(ep, m, "student")][1] == "/"
                    )
                    shared_gets = [
                        ep for (ep, m, role), (status, _l) in
                        outcomes.items()
                        if m == "GET" and role == "librarian"
                        and status == 200
                        and outcomes[(ep, m, "student")][0] == 200
                    ]
                    student_never_worse = all(
                        outcomes[(ep, m, "student")][0] in (200, 302)
                        for (ep, m, role), (status, _l) in
                        outcomes.items()
                        if m == "GET" and role == "librarian"
                        and status == 200
                    )
                    anon_login_redirects = all(
                        outcomes[(ep, m, "anon")][0] == 302
                        and outcomes[(ep, m, "anon")][1] == "/login"
                        for (ep, m, role), (status, _l) in
                        outcomes.items()
                        if m == "GET" and role == "librarian"
                        and status == 200 and ep not in ("healthz", "login")
                    )
                    covered = {
                        (r.endpoint, m) for r, m in jobs
                    }
                    expected_jobs = {
                        (r.endpoint, m) for r in rules
                        for m in (r.methods - {"HEAD", "OPTIONS"})
                    }

                    # Settings POST proof on the throwaway matrix DB:
                    # admin saves, student refused with the staff message.
                    admin_c = clients["admin"]
                    student_c = clients["student"]
                    valid_settings = {
                        "library_name": "Matrix Library",
                        "default_loan_days": "14",
                        "fine_per_day": "5.00",
                        "academic_year": "2025-2026",
                        "semester": "Second Semester",
                        "announcement": "Matrix notice.",
                    }
                    saved_resp = admin_c.post(
                        "/settings",
                        data=dict(
                            valid_settings,
                            csrf_token=fetch_csrf_token(
                                admin_c, "/settings"
                            ),
                        ),
                        follow_redirects=False,
                    )
                    db_name_row = conn_m.execute(
                        "SELECT value FROM settings "
                        "WHERE key = 'library_name'"
                    ).fetchone()
                    hacked = dict(
                        valid_settings, library_name="Hacked Library"
                    )
                    refused_resp = student_c.post(
                        "/settings",
                        data=dict(
                            hacked,
                            csrf_token=fetch_csrf_token(
                                student_c, "/settings"
                            ),
                        ),
                        follow_redirects=True,
                    )
                    refused_text = refused_resp.get_data(as_text=True)
                    db_name_after = conn_m.execute(
                        "SELECT value FROM settings "
                        "WHERE key = 'library_name'"
                    ).fetchone()
                    settings_ok = (
                        saved_resp.status_code in (301, 302)
                        and db_name_row == ("Matrix Library",)
                        and "Only library staff can change library "
                        "settings." in refused_text
                        and db_name_after == ("Matrix Library",)
                    )
                    expected_staff_only = {
                        "announcements", "audit_log", "circulation",
                        "export_catalog", "export_circulation",
                        "export_members", "export_report", "insights",
                        "member_detail", "members", "reports",
                    }
                    ok = (
                        decorator_ok
                        and no_500
                        and parity
                        and admin_only_ok
                        and set(staff_only_gets) == expected_staff_only
                        and student_never_worse
                        and anon_login_redirects
                        and covered == expected_jobs
                        and excluded == {"static", "_check_boom"}
                        and settings_ok
                    )
                    return ok, (
                        f"{len(rules)} rules / {len(jobs)} method jobs "
                        f"x 4 roles from url_map (excluded "
                        f"{sorted(excluded)}); no500={no_500} "
                        f"admin==librarian={parity} "
                        f"admin_only_staff={admin_only_ok}; staff-only GETs "
                        f"({len(staff_only_gets)})={staff_only_gets}; "
                        f"shared GETs={sorted(shared_gets)}; "
                        f"anon_to_login={anon_login_redirects}; "
                        f"settings_post_admin_saved_student_refused="
                        f"{settings_ok}; decorators={decorator_detail}"
                    )
                finally:
                    app_module.app.config["DB_PATH"] = saved_db_path
            finally:
                conn_m.close()

        run_test(
            "PR-S2 migration v4 preserves all rows, failed step rolls back",
            test_migration_v4_roundtrip,
        )
        run_test(
            "PR-S2 route x role matrix from url_map (admin superset)",
            test_role_route_matrix,
        )

        # ------------------------------------------------------------------
        # PR-S3: admin-only staff page (create/reset/remove + guards).
        # Throwaway seeded DB; the admin actor is inserted directly (setup
        # only) and every staff action after that goes through the routes
        # with CSRF. All passwords here are throwaway test values.
        # ------------------------------------------------------------------
        _staff = {}
        _STAFF_ADMIN_PW = "StaffAdmin-Pass-8642"
        _STAFF_CREATED_PW = "Created-Staff-Pass-7319"
        _STAFF_RESET_PW = "Reset-Staff-Pass-5190"
        _STAFF_WRONG_PW = "Wrong-Staff-Pass-0000"

        def _staff_setup():
            if _staff:
                return _staff
            staff_db = Path(temp_dir) / "staff.db"
            os.environ["LIBDESK_DEV"] = "1"
            seed.seed_database(
                staff_db, verbose=False, scale=seed_data.SMALL
            )
            conn_s = sqlite3.connect(staff_db, isolation_level=None)
            conn_s.row_factory = sqlite3.Row
            conn_s.execute(
                "INSERT INTO users (username, password_hash, role, "
                "member_id, display_name) VALUES ('staffadmin', ?, "
                "'admin', NULL, 'Staff Admin')",
                (generate_password_hash(
                    _STAFF_ADMIN_PW, method="pbkdf2:sha256"),),
            )
            saved_path = app_module.app.config.get("DB_PATH")
            app_module.app.config["DB_PATH"] = str(staff_db)
            admin_client = app_module.app.test_client()
            login_resp = login_with_csrf(
                admin_client, "staffadmin", _STAFF_ADMIN_PW
            )
            assert login_resp.status_code in (301, 302), (
                login_resp.status_code,
            )
            admin_row = conn_s.execute(
                "SELECT id FROM users WHERE username = 'staffadmin'"
            ).fetchone()
            _staff.update(
                conn=conn_s, db_path=staff_db, saved_path=saved_path,
                admin=admin_client, admin_id=admin_row[0],
            )
            return _staff

        def _staff_post(c, path, data):
            return csrf_post(c, path, data, token_page="/settings")

        def _staff_row(conn_s, username):
            return conn_s.execute(
                "SELECT id, username, role, member_id, display_name, "
                "password_hash FROM users WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone()

        def _audit_rows(conn_s, action):
            return conn_s.execute(
                "SELECT actor_id, actor_username, actor_role, target_type, "
                "target_id, details FROM audit_events WHERE action = ? "
                "ORDER BY id",
                (action,),
            ).fetchall()

        def test_staff_create():
            import json as _json

            s = _staff_setup()
            conn_s, admin_c = s["conn"], s["admin"]
            r1 = _staff_post(admin_c, "/staff/create", {
                "username": "newlib", "display_name": "New Librarian",
                "role": "librarian", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            r2 = _staff_post(admin_c, "/staff/create", {
                "username": "secondadmin", "display_name": "Second Admin",
                "role": "admin", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            lib = _staff_row(conn_s, "newlib")
            adm2 = _staff_row(conn_s, "secondadmin")
            if lib is not None:
                s["lib_id"] = lib["id"]
            if adm2 is not None:
                s["admin2_id"] = adm2["id"]
            audit = _audit_rows(conn_s, "staff.created")
            audit_ok = len(audit) == 2 and all(
                row["actor_id"] == s["admin_id"]
                and row["actor_username"] == "staffadmin"
                and row["actor_role"] == "admin"
                and row["target_type"] == "user"
                and _STAFF_CREATED_PW not in row["details"]
                and _STAFF_CREATED_PW not in str(tuple(row))
                for row in audit
            )
            details_ok = False
            if len(audit) == 2:
                d0 = _json.loads(audit[0]["details"] or "{}")
                d1 = _json.loads(audit[1]["details"] or "{}")
                details_ok = (
                    d0 == {"username": "newlib", "role": "librarian"}
                    and d1 == {"username": "secondadmin", "role": "admin"}
                    and audit[0]["target_id"] == (lib["id"] if lib else -1)
                    and audit[1]["target_id"] == (adm2["id"] if adm2 else -1)
                    and (lib is None or lib["password_hash"] not in audit[0]["details"])
                    and (adm2 is None or adm2["password_hash"] not in audit[1]["details"])
                )
            probe = app_module.app.test_client()
            wrong_status = login_with_csrf(
                probe, "newlib", _STAFF_WRONG_PW
            ).status_code
            good_status = login_with_csrf(
                probe, "newlib", _STAFF_CREATED_PW
            ).status_code
            probe2 = app_module.app.test_client()
            adm2_status = login_with_csrf(
                probe2, "secondadmin", _STAFF_CREATED_PW
            ).status_code
            ok = (
                "Created librarian account newlib" in r1.get_data(as_text=True)
                and "Created admin account secondadmin" in r2.get_data(as_text=True)
                and lib is not None and adm2 is not None
                and lib["role"] == "librarian" and lib["member_id"] is None
                and lib["display_name"] == "New Librarian"
                and adm2["role"] == "admin" and adm2["member_id"] is None
                and check_password_hash(lib["password_hash"], _STAFF_CREATED_PW)
                and check_password_hash(adm2["password_hash"], _STAFF_CREATED_PW)
                and not check_password_hash(lib["password_hash"], _STAFF_WRONG_PW)
                and lib["password_hash"] != adm2["password_hash"]
                and audit_ok and details_ok
                and wrong_status == 200
                and good_status in (301, 302)
                and adm2_status in (301, 302)
            )
            return ok, (
                f"lib_role={lib['role'] if lib else None} "
                f"adm2_role={adm2['role'] if adm2 else None} "
                f"member_null={lib['member_id'] is None if lib else False}/"
                f"{adm2['member_id'] is None if adm2 else False} "
                f"fresh_hashes_differ="
                f"{lib['password_hash'] != adm2['password_hash'] if lib and adm2 else False} "
                f"audit={audit_ok}/{details_ok} wrong_login={wrong_status}"
            )

        def test_staff_password_reset():
            import json as _json

            s = _staff_setup()
            conn_s, admin_c = s["conn"], s["admin"]
            lib_id = s.get("lib_id")
            before = _staff_row(conn_s, "newlib")
            hash_before = before["password_hash"] if before else ""
            resp = _staff_post(
                admin_c, f"/staff/{lib_id}/password-reset",
                {"password": _STAFF_RESET_PW,
                 "confirm_password": _STAFF_RESET_PW},
            ) if lib_id else None
            after = _staff_row(conn_s, "newlib")
            audit = _audit_rows(conn_s, "staff.password_reset")
            audit_ok = len(audit) == 1 and (
                audit[0]["actor_id"] == s["admin_id"]
                and audit[0]["actor_username"] == "staffadmin"
                and audit[0]["actor_role"] == "admin"
                and audit[0]["target_id"] == lib_id
                and _json.loads(audit[0]["details"] or "{}")
                == {"username": "newlib", "role": "librarian"}
                and _STAFF_RESET_PW not in audit[0]["details"]
                and _STAFF_RESET_PW not in str(tuple(audit[0]))
                and _STAFF_CREATED_PW not in audit[0]["details"]
            )
            probe = app_module.app.test_client()
            old_status = login_with_csrf(
                probe, "newlib", _STAFF_CREATED_PW
            ).status_code
            new_status = login_with_csrf(
                probe, "newlib", _STAFF_RESET_PW
            ).status_code
            ok = (
                resp is not None
                and "Password reset for newlib" in resp.get_data(as_text=True)
                and after is not None
                and after["password_hash"] != hash_before
                and check_password_hash(after["password_hash"], _STAFF_RESET_PW)
                and not check_password_hash(after["password_hash"], _STAFF_CREATED_PW)
                and audit_ok
                and old_status == 200 and new_status in (301, 302)
            )
            return ok, (
                f"audit={audit_ok} old_login={old_status} "
                f"new_login={new_status}"
            )

        def test_staff_remove():
            import json as _json

            s = _staff_setup()
            conn_s, admin_c = s["conn"], s["admin"]
            lib_id = s.get("lib_id")
            resp = _staff_post(
                admin_c, f"/staff/{lib_id}/remove", {}
            ) if lib_id else None
            gone = _staff_row(conn_s, "newlib") is None
            audit = _audit_rows(conn_s, "staff.deleted")
            audit_ok = len(audit) == 1 and (
                audit[0]["actor_id"] == s["admin_id"]
                and audit[0]["actor_username"] == "staffadmin"
                and audit[0]["actor_role"] == "admin"
                and audit[0]["target_id"] == lib_id
                and _json.loads(audit[0]["details"] or "{}")
                == {"username": "newlib", "role": "librarian"}
                and _STAFF_RESET_PW not in audit[0]["details"]
                and _STAFF_CREATED_PW not in audit[0]["details"]
            )
            probe = app_module.app.test_client()
            login_status = login_with_csrf(
                probe, "newlib", _STAFF_RESET_PW
            ).status_code
            listing_ok = "newlib" not in admin_c.get(
                "/staff").get_data(as_text=True)
            ok = (
                resp is not None
                and "Removed staff account newlib" in resp.get_data(as_text=True)
                and gone and audit_ok and listing_ok
                and login_status == 200
            )
            return ok, (
                f"gone={gone} audit={audit_ok} listing_gone={listing_ok} "
                f"login_after_remove={login_status}"
            )

        def test_staff_guards():
            s = _staff_setup()
            conn_s, admin_c = s["conn"], s["admin"]
            admin_id, admin2_id = s["admin_id"], s.get("admin2_id")
            student = _staff_row(conn_s, "student")
            student_id = student["id"] if student else -1

            def _hash(uid):
                row = conn_s.execute(
                    "SELECT password_hash FROM users WHERE id = ?", (uid,)
                ).fetchone()
                return row[0] if row else None

            def _count():
                return conn_s.execute(
                    "SELECT COUNT(*) FROM users").fetchone()[0]

            def _text(resp):
                return resp.get_data(as_text=True) if resp else ""

            checks = {}
            count0 = _count()
            # Self-remove (two admins exist here, so the self guard fires).
            r = _staff_post(admin_c, f"/staff/{admin_id}/remove", {})
            checks["self_remove"] = (
                "cannot remove yourself" in _text(r) and _hash(admin_id) is not None
            )
            # Self-reset via the staff route: hash untouched.
            hash_before = _hash(admin_id)
            r = _staff_post(admin_c, f"/staff/{admin_id}/password-reset", {
                "password": _STAFF_RESET_PW,
                "confirm_password": _STAFF_RESET_PW,
            })
            checks["self_reset"] = (
                "cannot reset your own password" in _text(r)
                and _hash(admin_id) == hash_before
            )
            # Student target (member-linked): reset and remove refused.
            stu_hash = _hash(student_id)
            r = _staff_post(admin_c, f"/staff/{student_id}/password-reset", {
                "password": _STAFF_RESET_PW,
                "confirm_password": _STAFF_RESET_PW,
            })
            checks["student_reset"] = (
                "staff accounts only" in _text(r) and _hash(student_id) == stu_hash
            )
            r = _staff_post(admin_c, f"/staff/{student_id}/remove", {})
            checks["student_remove"] = (
                "staff accounts only" in _text(r) and _hash(student_id) == stu_hash
            )
            # Nonexistent id.
            r = _staff_post(admin_c, "/staff/999999/password-reset", {
                "password": _STAFF_RESET_PW,
                "confirm_password": _STAFF_RESET_PW,
            })
            checks["nonexistent_reset"] = "no such staff account" in _text(r)
            r = _staff_post(admin_c, "/staff/999999/remove", {})
            checks["nonexistent_remove"] = "no such staff account" in _text(r)
            # Duplicate username under a different case.
            r = _staff_post(admin_c, "/staff/create", {
                "username": "SecondAdmin", "display_name": "Dup",
                "role": "librarian", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            checks["duplicate_case"] = (
                "already taken" in _text(r) and _count() == count0
                and conn_s.execute(
                    "SELECT COUNT(*) FROM users WHERE username = "
                    "'secondadmin' COLLATE NOCASE"
                ).fetchone()[0] == 1
            )
            # Whitespace and over-cap usernames.
            r = _staff_post(admin_c, "/staff/create", {
                "username": "bad name", "display_name": "Bad",
                "role": "librarian", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            checks["whitespace"] = (
                "cannot contain spaces" in _text(r) and _count() == count0
            )
            r = _staff_post(admin_c, "/staff/create", {
                "username": "x" * 65, "display_name": "Long",
                "role": "librarian", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            checks["over_cap"] = (
                "at most 64" in _text(r) and _count() == count0
            )
            # Invalid roles (student and free-text alike) never create rows.
            bad_role_ok = True
            for bad_role in ("student", "superuser"):
                r = _staff_post(admin_c, "/staff/create", {
                    "username": "validname1", "display_name": "V",
                    "role": bad_role, "password": _STAFF_CREATED_PW,
                    "confirm_password": _STAFF_CREATED_PW,
                })
                bad_role_ok = bad_role_ok and (
                    "role must be librarian or admin" in _text(r)
                    and _count() == count0
                )
            checks["invalid_role"] = bad_role_ok
            # Over-cap display name.
            r = _staff_post(admin_c, "/staff/create", {
                "username": "longdisplay", "display_name": "y" * 121,
                "role": "librarian", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            checks["display_over_cap"] = (
                "display name must be at most 120" in _text(r)
                and _count() == count0
            )
            # Password rules mirror portal creation.
            r = _staff_post(admin_c, "/staff/create", {
                "username": "shortpwuser", "display_name": "S",
                "role": "librarian", "password": "Short1",
                "confirm_password": "Short1",
            })
            checks["short_password"] = (
                "at least 12" in _text(r) and _count() == count0
            )
            r = _staff_post(admin_c, "/staff/create", {
                "username": "mismatchuser", "display_name": "M",
                "role": "admin", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_RESET_PW,
            })
            checks["confirm_mismatch"] = (
                "do not match" in _text(r) and _count() == count0
            )
            if admin2_id:
                adm2_hash = _hash(admin2_id)
                r = _staff_post(
                    admin_c, f"/staff/{admin2_id}/password-reset",
                    {"password": "Short1", "confirm_password": "Short1"},
                )
                checks["reset_short"] = (
                    "at least 12" in _text(r) and _hash(admin2_id) == adm2_hash
                )
            else:
                checks["reset_short"] = False
            if admin2_id:
                adm2_hash = _hash(admin2_id)
                r = _staff_post(
                    admin_c, f"/staff/{admin2_id}/password-reset",
                    {"password": _STAFF_RESET_PW,
                     "confirm_password": _STAFF_CREATED_PW},
                )
                checks["reset_mismatch"] = (
                    "do not match" in _text(r) and _hash(admin2_id) == adm2_hash
                )
                r = _staff_post(
                    admin_c, f"/staff/{admin2_id}/password-reset",
                    {"password": _STAFF_CREATED_PW,
                     "confirm_password": _STAFF_CREATED_PW},
                )
                checks["reset_same_password"] = (
                    "must differ" in _text(r) and _hash(admin2_id) == adm2_hash
                )
            else:
                checks["reset_mismatch"] = False
                checks["reset_same_password"] = False

            # Last-admin guard on a sole-admin DB: the sole admin is the
            # actor, and the distinct last-admin refusal is what fires.
            sole_ok = False
            sole_db = Path(temp_dir) / "staff-sole.db"
            seed.seed_database(
                sole_db, verbose=False, scale=seed_data.SMALL
            )
            conn_sole = sqlite3.connect(sole_db, isolation_level=None)
            conn_sole.row_factory = sqlite3.Row
            conn_sole.execute(
                "INSERT INTO users (username, password_hash, role, "
                "member_id, display_name) VALUES ('soleadmin', ?, "
                "'admin', NULL, 'Sole Admin')",
                (generate_password_hash(
                    _STAFF_ADMIN_PW, method="pbkdf2:sha256"),),
            )
            sole_id = conn_sole.execute(
                "SELECT id FROM users WHERE username = 'soleadmin'"
            ).fetchone()[0]
            try:
                app_module.app.config["DB_PATH"] = str(sole_db)
                sole_client = app_module.app.test_client()
                sole_login = login_with_csrf(
                    sole_client, "soleadmin", _STAFF_ADMIN_PW
                )
                r = _staff_post(sole_client, f"/staff/{sole_id}/remove", {})
                sole_ok = (
                    sole_login.status_code in (301, 302)
                    and "last admin" in _text(r)
                    and conn_sole.execute(
                        "SELECT COUNT(*) FROM users WHERE role = 'admin'"
                    ).fetchone()[0] == 1
                    and conn_sole.execute(
                        "SELECT COUNT(*) FROM users WHERE id = ?", (sole_id,)
                    ).fetchone()[0] == 1
                )
            finally:
                app_module.app.config["DB_PATH"] = str(s["db_path"])
                conn_sole.close()
            checks["sole_last_admin"] = sole_ok

            # Regression gap: an admin's OWN password still changes in
            # Settings (the staff route refuses it; Settings allows it).
            settings_ok = False
            if admin2_id:
                adm2_client = app_module.app.test_client()
                adm2_login = login_with_csrf(
                    adm2_client, "secondadmin", _STAFF_CREATED_PW
                )
                hash_before = _hash(admin2_id)
                r = _staff_post(adm2_client, "/settings/password", {
                    "current_password": _STAFF_CREATED_PW,
                    "new_password": "Admin2-New-Pass-2468",
                    "confirm_password": "Admin2-New-Pass-2468",
                })
                probe = app_module.app.test_client()
                relogin = login_with_csrf(
                    probe, "secondadmin", "Admin2-New-Pass-2468"
                )
                settings_ok = (
                    adm2_login.status_code in (301, 302)
                    and "Password changed." in _text(r)
                    and _hash(admin2_id) != hash_before
                    and check_password_hash(
                        _hash(admin2_id), "Admin2-New-Pass-2468")
                    and relogin.status_code in (301, 302)
                )
            checks["settings_own_password_admin"] = settings_ok

            # Blank display name defaults to the username; a second
            # admin can be removed successfully (user-count baselines
            # above are done by now, so these may change the count).
            r = _staff_post(admin_c, "/staff/create", {
                "username": "blankdisplay", "display_name": "",
                "role": "librarian", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            blank_row = _staff_row(conn_s, "blankdisplay")
            checks["blank_display_default"] = (
                "Created librarian account blankdisplay" in _text(r)
                and blank_row is not None
                and blank_row["display_name"] == "blankdisplay"
            )
            r = _staff_post(admin_c, "/staff/create", {
                "username": "tempadmin", "display_name": "Temp Admin",
                "role": "admin", "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            })
            temp_row = _staff_row(conn_s, "tempadmin")
            temp_id = temp_row["id"] if temp_row else -1
            r = _staff_post(admin_c, f"/staff/{temp_id}/remove", {}) \
                if temp_row else None
            temp_audit = [
                row for row in _audit_rows(conn_s, "staff.deleted")
                if row["target_id"] == temp_id
            ]
            checks["second_admin_removal"] = (
                "Removed staff account tempadmin" in _text(r)
                and temp_row is not None and temp_row["role"] == "admin"
                and _staff_row(conn_s, "tempadmin") is None
                and len(temp_audit) == 1
                and _STAFF_CREATED_PW not in temp_audit[0]["details"]
            )

            return all(checks.values()), (
                "; ".join(f"{k}={v}" for k, v in checks.items())
            )

        def test_staff_refusals_and_nav():
            s = _staff_setup()
            conn_s, admin_c = s["conn"], s["admin"]
            admin2_id = s.get("admin2_id")

            def _hash(uid):
                row = conn_s.execute(
                    "SELECT password_hash FROM users WHERE id = ?", (uid,)
                ).fetchone()
                return row[0] if row else None

            def _snapshot():
                return (
                    conn_s.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                    _hash(s["admin_id"]),
                    _hash(admin2_id),
                    _staff_row(conn_s, "student")["password_hash"],
                    _staff_row(conn_s, "librarian")["password_hash"],
                )

            lib_c = app_module.app.test_client()
            lib_login = login_with_csrf(lib_c, "librarian", "library123")
            stu_c = app_module.app.test_client()
            stu_login = login_with_csrf(stu_c, "student", "student123")
            anon_c = app_module.app.test_client()
            before = _snapshot()
            checks = {}
            checks["logins_ok"] = (
                lib_login.status_code in (301, 302)
                and stu_login.status_code in (301, 302)
            )
            admin_page = admin_c.get("/staff")
            checks["admin_nav_and_page"] = (
                admin_page.status_code == 200
                and 'href="/staff"' in admin_page.get_data(as_text=True)
            )
            checks["librarian_no_nav"] = 'href="/staff"' not in lib_c.get(
                "/settings").get_data(as_text=True)
            checks["student_no_nav"] = 'href="/staff"' not in stu_c.get(
                "/settings").get_data(as_text=True)
            for label, c in (("librarian", lib_c), ("student", stu_c)):
                r = c.get("/staff", follow_redirects=False)
                checks[f"{label}_get_refused"] = (
                    r.status_code == 302
                    and r.headers.get("Location", "") == "/"
                )
            r = anon_c.get("/staff", follow_redirects=False)
            checks["anon_get_refused"] = (
                r.status_code == 302
                and r.headers.get("Location", "").startswith("/login")
            )
            valid_create = {
                "display_name": "Sneaky", "role": "librarian",
                "password": _STAFF_CREATED_PW,
                "confirm_password": _STAFF_CREATED_PW,
            }
            for label, c, uname in (
                ("librarian", lib_c, "libcreated"),
                ("student", stu_c, "stucreated"),
            ):
                r = _staff_post(c, "/staff/create", dict(
                    valid_create, username=uname))
                checks[f"{label}_create_refused"] = (
                    "administrator" in r.get_data(as_text=True)
                    and _staff_row(conn_s, uname) is None
                )
                if admin2_id:
                    _staff_post(c, f"/staff/{admin2_id}/password-reset", {
                        "password": _STAFF_RESET_PW,
                        "confirm_password": _STAFF_RESET_PW,
                    })
                    checks[f"{label}_reset_refused"] = (
                        _hash(admin2_id) == before[2]
                    )
                    _staff_post(c, f"/staff/{admin2_id}/remove", {})
                    checks[f"{label}_remove_refused"] = (
                        _hash(admin2_id) == before[2]
                        and _staff_row(conn_s, "secondadmin") is not None
                    )
                else:
                    checks[f"{label}_reset_refused"] = False
                    checks[f"{label}_remove_refused"] = False
            token = fetch_csrf_token(anon_c, "/login")
            r = anon_c.post("/staff/create", data=dict(
                valid_create, username="anoncreated", csrf_token=token,
            ), follow_redirects=False)
            checks["anon_post_refused"] = (
                r.status_code == 302
                and r.headers.get("Location", "").startswith("/login")
                and _staff_row(conn_s, "anoncreated") is None
            )
            checks["no_db_change"] = _snapshot() == before
            return all(checks.values()), (
                "; ".join(f"{k}={v}" for k, v in checks.items())
            )

        run_test(
            "PR-S3 admin creates staff accounts with audit + fresh hashes",
            test_staff_create,
        )
        run_test(
            "PR-S3 staff password reset, audit without secrets",
            test_staff_password_reset,
        )
        run_test(
            "PR-S3 staff removal, audit without secrets",
            test_staff_remove,
        )
        run_test(
            "PR-S3 staff guards: self/last-admin/student/nonexistent/username/role",
            test_staff_guards,
        )
        run_test(
            "PR-S3 librarian/student/anon refused, admin-only nav",
            test_staff_refusals_and_nav,
        )
        if _staff:
            app_module.app.config["DB_PATH"] = _staff["saved_path"]
            _staff["conn"].close()

        # ------------------------------------------------------------------
        # PR-S4b: FULL catalog wired from seed_books.jsonl (canonical 40
        # first, generated copies after the canonical 90), Decision 10
        # books/copies indexes at migration v5. One FULL DB is built
        # once (_full_setup) and reused by every record below. Expected
        # counts are recomputed here from the JSONL file (parsed line
        # by line) and the distribution tables -- the seed helpers
        # (generated_copy_count/status) are never called by this section.
        # ------------------------------------------------------------------
        _full = {}

        def _full_setup():
            if _full:
                return _full
            import contextlib as _contextlib
            import time as _time

            full_path = Path(temp_dir) / "s4b-full.db"
            os.environ["LIBDESK_DEV"] = "1"
            # A stray bootstrap env would add a non-cohort admin row
            # via ensure_support_schema; isolate the FULL build (and
            # restore) so cohort counts below are exact.
            _boot_keys = (
                "LIBDESK_BOOTSTRAP_PASSWORD", "LIBDESK_BOOTSTRAP_USERNAME",
                "LIBDESK_BOOTSTRAP_DISPLAY_NAME",
            )
            _saved_boot = {k: os.environ.pop(k, None) for k in _boot_keys}
            warn = io.StringIO()
            started = _time.perf_counter()
            try:
                with _contextlib.redirect_stderr(warn):
                    seed.seed_database(
                        full_path, today=date(2026, 1, 15), verbose=False,
                        scale=seed_data.FULL,
                    )
            finally:
                for _k, _v in _saved_boot.items():
                    if _v is None:
                        os.environ.pop(_k, None)
                    else:
                        os.environ[_k] = _v
            secs = _time.perf_counter() - started
            conn_f = sqlite3.connect(full_path)
            conn_f.row_factory = sqlite3.Row
            import json as _json

            records = [
                _json.loads(line)
                for line in (
                    Path(__file__).resolve().parent / "seed_books.jsonl"
                ).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            _full.update(
                path=full_path, conn=conn_f, secs=secs,
                warn=warn.getvalue(), records=records,
            )
            return _full

        def _s4b_bucket(spec, ident, modulus):
            import hashlib as _hashlib

            payload = (
                f"libdesk-{spec}:{seed_data.SEED_RNG_SEED}:{ident}"
            ).encode("utf-8")
            return int.from_bytes(
                _hashlib.sha256(payload).digest()[:8]
            ) % modulus

        def _s4b_expected_generated():
            """Independent recomputation of generated copy count and
            status mix from COPY_COUNT_WEIGHTS / COPY_LIFECYCLE_SHARES."""
            if "expected_gen" not in _full:
                weights = seed_data.COPY_COUNT_WEIGHTS
                total = 0
                status_counts = {}
                copy_seq = 90  # canonical copies are ids 1..90
                for book_id in range(41, len(_full["records"]) + 1):
                    bucket = _s4b_bucket("s4b-copies", book_id, 100)
                    edge = 0
                    count_for_book = max(weights)
                    for n in sorted(weights):
                        edge += weights[n]
                        if bucket < edge:
                            count_for_book = n
                            break
                    for _ in range(count_for_book):
                        copy_seq += 1
                        total += 1
                        s_bucket = _s4b_bucket("s4b-status", copy_seq, 1000)
                        edge = 0
                        status = "available"
                        for st, share in seed_data.COPY_LIFECYCLE_SHARES.items():
                            edge += round(share * 1000)
                            if s_bucket < edge:
                                status = st
                                break
                        status_counts[status] = status_counts.get(status, 0) + 1
                _full.update(expected_gen=total, expected_status=status_counts)
            return _full["expected_gen"], _full["expected_status"]

        def _full_login_client():
            s = _full_setup()
            saved = app_module.app.config.get("DB_PATH")
            app_module.app.config["DB_PATH"] = str(s["path"])
            c = app_module.app.test_client()
            login_with_csrf(c, "librarian", "library123")
            return c, saved

        def test_s4b_full_counts_and_timing():
            import platform as _platform
            import sys as _sys

            s = _full_setup()
            conn_f, records = s["conn"], s["records"]
            expected_gen, _exp_status = _s4b_expected_generated()
            db_rows = conn_f.execute(
                "SELECT id, title, author, isbn, category FROM books "
                "ORDER BY id"
            ).fetchall()
            file_rows = [
                (
                    i, r["title"], r["author"],
                    r["isbn13"] if r["isbn13"] is not None else r["source_id"],
                    r["category"],
                )
                for i, r in enumerate(records, start=1)
            ]
            db_copies = conn_f.execute(
                "SELECT COUNT(*) FROM copies"
            ).fetchone()[0]
            db_categories = {
                row[0] for row in conn_f.execute(
                    "SELECT DISTINCT category FROM books"
                )
            }
            file_categories = {r["category"] for r in records}
            spots = {
                bid: tuple(db_rows[bid - 1]) for bid in (41, 5000, 10000)
            }
            ok = (
                [tuple(r) for r in db_rows] == file_rows
                and db_categories == file_categories
                and db_copies == 90 + expected_gen
                and 2.2 <= db_copies / len(records) <= 2.4
                and s["secs"] < 120
                and "dev-mode users are wired (PR-S5)" in s["warn"]
                and "fines are wired (PR-S6)" in s["warn"]
                and "remain canonical-only" not in s["warn"]
            )
            return ok, (
                f"books={len(db_rows)} (file={len(records)}) "
                f"categories={len(db_categories)} copies={db_copies} "
                f"(canonical 90 + generated {expected_gen}) "
                f"ratio={db_copies / len(records):.4f} "
                f"seed_secs={s['secs']:.2f} "
                f"machine={_platform.node() or 'unknown'} "
                f"python={_sys.version.split()[0]}; spots={spots}; "
                f"warning_precise=True"
            )

        def test_s4b_generated_statuses_and_stamps():
            s = _full_setup()
            conn_f = s["conn"]
            _exp_gen, expected_status = _s4b_expected_generated()
            gen_status = dict(conn_f.execute(
                "SELECT status, COUNT(*) FROM copies WHERE id > 90 "
                "GROUP BY status"
            ).fetchall())
            total_gen = sum(gen_status.values())
            shares = {
                k: v / total_gen for k, v in gen_status.items()
            }
            # Bands: lifecycle shares unchanged by PR-S6 flips;
            # available now ~74.4% after 4,000 on_loan + 90 held flips
            # out of the S4b available pool (exact counts asserted).
            bands_ok = (
                0.024 <= shares.get("damaged", 0) <= 0.036
                and 0.015 <= shares.get("lost", 0) <= 0.025
                and 0.024 <= shares.get("withdrawn", 0) <= 0.036
                and 0.70 <= shares.get("available", 0) <= 0.80
            )
            staff_set = ["librarian"] + [
                f"librarian{i:02d}" for i in range(2, 26)
            ]
            placeholders = ", ".join("?" for _ in staff_set)
            bad_stamps = conn_f.execute(
                "SELECT COUNT(*) FROM copies WHERE id > 90 AND ("
                " (status IN ('damaged', 'lost', 'withdrawn') AND ("
                "   status_changed_on IS NULL OR status_changed_on <> ?"
                f"  OR status_changed_by NOT IN ({placeholders})))"
                " OR (status IN ('available', 'on_loan') AND ("
                "   status_changed_on IS NOT NULL"
                "   OR status_changed_by IS NOT NULL))"
                " OR (status = 'held' AND ("
                "   status_changed_on IS NULL"
                "   OR status_changed_on < '2026-01-12'"
                "   OR status_changed_on > '2026-01-15'"
                f"  OR status_changed_by NOT IN ({placeholders}))))",
                ("2026-01-15", *staff_set, *staff_set),
            ).fetchone()[0]
            canonical_status = dict(conn_f.execute(
                "SELECT status, COUNT(*) FROM copies WHERE id <= 90 "
                "GROUP BY status"
            ).fetchall())
            canonical_stamps = conn_f.execute(
                "SELECT COUNT(*) FROM copies WHERE id <= 90 AND ("
                "status_changed_on IS NOT NULL "
                "OR status_changed_by IS NOT NULL)"
            ).fetchone()[0]
            # PR-S6 flips generated copies: the S4b available pool
            # loses the generated active loans (on_loan) and the ready
            # holds (held); lifecycle counts are untouched by the flips.
            ready_count = seed_data.HOLD_STATUS_MIX["ready"]
            expected_after_flips = dict(expected_status)
            expected_after_flips["available"] = (
                expected_status["available"]
                - seed_data.FULL.generated_active_loans - ready_count)
            expected_after_flips["on_loan"] = (
                seed_data.FULL.generated_active_loans)
            expected_after_flips["held"] = ready_count
            ok = (
                gen_status == expected_after_flips
                and bands_ok
                and bad_stamps == 0
                and canonical_status == {"available": 62, "on_loan": 28}
                and canonical_stamps == 0
            )
            share_text = ", ".join(
                f"{k}={shares.get(k, 0):.2%}" for k in
                ("available", "on_loan", "held", "damaged", "lost",
                 "withdrawn")
            )
            return ok, (
                f"generated={total_gen} shares[{share_text}] "
                f"(bands damaged 2.4-3.6% lost 1.5-2.5% withdrawn "
                f"2.4-3.6% available 70-80% post-S6-flips); "
                f"exact_status_match="
                f"{gen_status == expected_after_flips} "
                f"gen_status={gen_status}; "
                f"bad_stamps={bad_stamps} staff_set={len(staff_set)} "
                f"canonical={canonical_status} canonical_stamps="
                f"{canonical_stamps}"
            )

        def test_s4b_catalog_probes():
            import time as _time
            from urllib.parse import quote_plus as _quote

            s = _full_setup()
            conn_f, records = s["conn"], s["records"]
            timings = {}
            checks = {}
            c, saved = _full_login_client()
            try:
                def _get(label, path):
                    started = _time.perf_counter()
                    resp = c.get(path)
                    timings[label] = _time.perf_counter() - started
                    return resp

                def _totals(text):
                    m = re.search(r"(\d+) of (\d+) titles", text)
                    return (
                        (int(m.group(1)), int(m.group(2))) if m else (None, None)
                    )

                frag_title = " ".join(records[4999]["title"].split()[2:4])
                sql_title = conn_f.execute(
                    "SELECT COUNT(*) FROM books WHERE title LIKE ?",
                    (f"%{frag_title}%",),
                ).fetchone()[0]
                r = _get("title", f"/catalog?q={_quote(frag_title)}")
                checks["title"] = (
                    r.status_code == 200
                    and _totals(r.get_data(as_text=True)) == (sql_title, len(records))
                    and timings["title"] < 2
                )
                frag_author = " ".join(records[4999]["author"].split()[-2:])
                sql_author = conn_f.execute(
                    "SELECT COUNT(*) FROM books WHERE author LIKE ?",
                    (f"%{frag_author}%",),
                ).fetchone()[0]
                r = _get("author", f"/catalog?q={_quote(frag_author)}")
                checks["author"] = (
                    r.status_code == 200
                    and _totals(r.get_data(as_text=True)) == (sql_author, len(records))
                    and timings["author"] < 2
                )
                category = "Computer Science"
                sql_category = sum(
                    1 for rec in records if rec["category"] == category
                )
                r = _get(
                    "category", f"/catalog?category={_quote(category)}"
                )
                checks["category"] = (
                    r.status_code == 200
                    and _totals(r.get_data(as_text=True))
                    == (sql_category, len(records))
                    and timings["category"] < 2
                )
                expected_ids = [
                    row[0] for row in conn_f.execute(
                        "SELECT id FROM books WHERE category = ? "
                        "ORDER BY title COLLATE NOCASE, id",
                        (category,),
                    )
                ]
                page_total = -(-len(expected_ids) // 15)
                seen, sizes = [], []
                for page in range(1, page_total + 1):
                    r = _get(
                        f"catpage{page}",
                        f"/catalog?category={_quote(category)}&page={page}",
                    )
                    ids = list(dict.fromkeys(
                        int(x) for x in re.findall(
                            r'href="/catalog/(\d+)"',
                            r.get_data(as_text=True),
                        )
                    ))
                    sizes.append(len(ids))
                    seen.extend(ids)
                last_size = len(expected_ids) - 15 * (page_total - 1)
                checks["pagination"] = (
                    sizes == [15] * (page_total - 1) + [last_size]
                    and seen == expected_ids
                    and len(set(seen)) == len(seen)
                )
                deep_page = -(-len(records) // 15)
                r = _get("deep", f"/catalog?page={deep_page}")
                deep_ids = list(dict.fromkeys(
                    int(x) for x in re.findall(
                        r'href="/catalog/(\d+)"', r.get_data(as_text=True)
                    )
                ))
                checks["deep_page"] = (
                    r.status_code == 200
                    and len(deep_ids) == len(records) - 15 * (deep_page - 1)
                    and _totals(r.get_data(as_text=True))
                    == (len(records), len(records))
                    and timings["deep"] < 2
                )
            finally:
                app_module.app.config["DB_PATH"] = saved
            detail_timings = ", ".join(
                f"{k}={v:.2f}s" for k, v in timings.items()
                if not k.startswith("catpage")
            )
            return all(checks.values()), (
                f"checks={checks}; title_frag={frag_title!r} "
                f"sql={sql_title}; author_frag={frag_author!r} "
                f"sql={sql_author}; category={category} sql={sql_category} "
                f"pages={page_total} sizes={sizes}; deep_page={deep_page}; "
                f"timings[{detail_timings}] (each <2s)"
            )

        def test_s4b_book_detail_arithmetic():
            import time as _time

            s = _full_setup()
            conn_f, records = s["conn"], s["records"]
            details = []
            ok_all = True
            c, saved = _full_login_client()
            try:
                for bid in (41, 5000, 10000):
                    counts = dict(conn_f.execute(
                        "SELECT status, COUNT(*) FROM copies "
                        "WHERE book_id = ? GROUP BY status",
                        (bid,),
                    ).fetchall())
                    owned = sum(counts.values())
                    available = counts.get("available", 0)
                    on_loan = counts.get("on_loan", 0)
                    unavailable = sum(
                        counts.get(st, 0) for st in
                        ("damaged", "lost", "withdrawn", "held")
                    )
                    started = _time.perf_counter()
                    resp = c.get(f"/catalog/{bid}")
                    secs = _time.perf_counter() - started
                    page_text = resp.get_data(as_text=True)
                    shown_owned = re.search(
                        r"Total copies</dt><dd>(\d+)</dd>", page_text
                    )
                    shown_available = re.search(
                        r"Available now</dt><dd>(\d+)</dd>", page_text
                    )
                    arith_ok = (
                        owned - on_loan - unavailable == available
                        and shown_owned is not None
                        and int(shown_owned.group(1)) == owned
                        and shown_available is not None
                        and int(shown_available.group(1)) == available
                        and resp.status_code == 200
                        and records[bid - 1]["title"] in page_text
                        and secs < 2
                    )
                    ok_all = ok_all and arith_ok
                    details.append(
                        f"book{bid}: owned={owned} on_loan={on_loan} "
                        f"unavailable={unavailable} available={available} "
                        f"arith={arith_ok} secs={secs:.2f}"
                    )
            finally:
                app_module.app.config["DB_PATH"] = saved
            return ok_all, "; ".join(details)

        def test_s4b_query_plans():
            s = _full_setup()
            conn_f, records = s["conn"], s["records"]
            probes = {
                "category_eq": (
                    "SELECT id FROM books WHERE category = ?",
                    (records[40]["category"],), "idx_books_category",
                ),
                "author_eq": (
                    "SELECT id FROM books WHERE author = ?",
                    (records[4999]["author"],), "idx_books_author",
                ),
                "copies_status": (
                    "SELECT id FROM copies WHERE status = ?",
                    ("damaged",), "idx_copies_status",
                ),
                "copies_book_status": (
                    "SELECT id FROM copies WHERE book_id = ? AND status = ?",
                    (41, "available"), "idx_copies_book_id_status",
                ),
                "catalog_category_join": (
                    "SELECT b.id, COUNT(c.id) FROM books b "
                    "LEFT JOIN copies c ON c.book_id = b.id "
                    "WHERE b.category = ? GROUP BY b.id",
                    (records[40]["category"],), "idx_books_category",
                ),
            }
            plans, ok = {}, True
            for label, (sql, params, index_name) in probes.items():
                text = " | ".join(
                    str(tuple(row)) for row in conn_f.execute(
                        "EXPLAIN QUERY PLAN " + sql, params
                    )
                )
                plans[label] = text
                ok = ok and index_name in text
            # Contains-LIKE cannot use a btree index: recorded honestly
            # as a scan, never claimed as index-backed.
            title_plan = " | ".join(
                str(tuple(row)) for row in conn_f.execute(
                    "EXPLAIN QUERY PLAN SELECT id FROM books "
                    "WHERE title LIKE ?",
                    ("%Computer Design%",),
                )
            )
            ok = ok and "SCAN books" in title_plan
            return ok, (
                f"index-backed: {sorted(probes)}; plans={plans}; "
                f"title_contains_like={title_plan} (SCAN by design)"
            )

        def test_s4b_migration_v5_and_indexes():
            from support import SCHEMA_VERSION

            new_indexes = {
                "idx_books_category", "idx_books_author",
                "idx_copies_status", "idx_copies_book_id_status",
            }
            conn_v = _make_v3_fixture("s4b-v4.db")
            try:
                ensure_support_schema(conn_v)  # real v3 -> v5 state
                for name in sorted(new_indexes):
                    conn_v.execute(f"DROP INDEX {name}")
                conn_v.execute("PRAGMA user_version = 4")
                before = _v3_snapshot(conn_v)
                ensure_support_schema(conn_v)  # only step 5 runs
                after = _v3_snapshot(conn_v)
                version = conn_v.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                migrated_indexes = {
                    row[0] for row in conn_v.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index' "
                        "AND tbl_name IN ('books', 'copies')"
                    )
                }
                migration_ok = (
                    version == SCHEMA_VERSION  # 5 in S4b; v6 appended in S6
                    and before == after
                    and new_indexes <= migrated_indexes
                )
            finally:
                conn_v.close()

            # Legacy leg (sol-loop S4b-1): a pre-lifecycle copies table
            # is rebuilt by _ensure_copy_lifecycle_statuses during the
            # same ensure call that applies v5 -- the rebuild must not
            # silently drop the new copies indexes.
            legacy = sqlite3.connect(":memory:", isolation_level=None)
            try:
                legacy.executescript(
                    """
                    CREATE TABLE books (id INTEGER PRIMARY KEY,
                        title TEXT NOT NULL, author TEXT NOT NULL,
                        isbn TEXT NOT NULL UNIQUE, category TEXT NOT NULL);
                    CREATE TABLE copies (id INTEGER PRIMARY KEY,
                        book_id INTEGER NOT NULL REFERENCES books(id)
                            ON DELETE CASCADE,
                        accession_no TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL CHECK (status IN
                            ('available', 'on_loan')));
                    INSERT INTO books VALUES (1, 'Legacy Title',
                        'Legacy Author', '978-legacy', 'LegacyCat');
                    INSERT INTO copies VALUES (1, 1, 'A0001', 'available');
                    """
                )
                ensure_support_schema(legacy)
                legacy_indexes = {
                    row[0] for row in legacy.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index' AND tbl_name IN "
                        "('books', 'copies')"
                    )
                }
                legacy_version = legacy.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                legacy_row = legacy.execute(
                    "SELECT id, book_id, accession_no, status "
                    "FROM copies"
                ).fetchall()
                legacy_ok = (
                    legacy_version == SCHEMA_VERSION
                    and new_indexes | {"idx_copies_book_id"} <= legacy_indexes
                    and legacy_row == [(1, 1, "A0001", "available")]
                )
            finally:
                legacy.close()

            def _index_set(path):
                probe = sqlite3.connect(path)
                try:
                    return {
                        row[0] for row in probe.execute(
                            "SELECT name FROM sqlite_master "
                            "WHERE type = 'index' AND tbl_name IN "
                            "('books', 'copies')"
                        )
                    }
                finally:
                    probe.close()

            small_path = Path(temp_dir) / "s4b-small.db"
            seed.seed_database(
                small_path, today=date(2026, 1, 15), verbose=False,
                scale=seed_data.SMALL,
            )
            expected_indexes = new_indexes | {
                "idx_copies_book_id",
                "sqlite_autoindex_books_1",
                "sqlite_autoindex_copies_1",
            }
            small_indexes = _index_set(small_path)
            full_indexes = _index_set(_full_setup()["path"])
            # The hand-built v3 fixture never had migration 2's
            # idx_copies_book_id (its DDL is bare), so the migrated set
            # is the expected set minus that one pre-existing index;
            # both fresh seeds carry the full expected set.
            ok = (
                migration_ok
                and legacy_ok
                and small_indexes == expected_indexes
                and full_indexes == expected_indexes
                and migrated_indexes
                == expected_indexes - {"idx_copies_book_id"}
            )
            return ok, (
                f"v4->v{version} rows_identical={before == after} "
                f"legacy_rebuild_ok={legacy_ok} "
                f"migrated_indexes={sorted(migrated_indexes)} "
                f"small_fresh={sorted(small_indexes)} "
                f"full_fresh={sorted(full_indexes)} "
                f"expected={sorted(expected_indexes)}"
            )

        run_test(
            "PR-S4b FULL catalog counts, exact copies, seed timing",
            test_s4b_full_counts_and_timing,
        )
        run_test(
            "PR-S4b generated copy statuses/stamps, canonical unchanged",
            test_s4b_generated_statuses_and_stamps,
        )
        run_test(
            "PR-S4b catalog probes at full size (title/author/category/pagination)",
            test_s4b_catalog_probes,
        )
        run_test(
            "PR-S4b generated-tail book detail arithmetic",
            test_s4b_book_detail_arithmetic,
        )
        run_test(
            "PR-S4b EXPLAIN QUERY PLAN uses v5 indexes (LIKE scans)",
            test_s4b_query_plans,
        )
        run_test(
            "PR-S4b migration v5 + fresh SMALL/FULL index sets",
            test_s4b_migration_v5_and_indexes,
        )

        # ------------------------------------------------------------------
        # PR-S5: FULL members (1,500) + dev-mode user cohorts (1,528 =
        # 1,500 student + 25 librarian + 3 admin), hash-once. Reuses the
        # one shared FULL DB above. Expected usernames/courses are
        # recomputed from the Decision 4/5 patterns in this section;
        # canonical rows are compared against a freshly seeded SMALL.
        # ------------------------------------------------------------------
        _S5_ENV_KEYS = (
            "LIBDESK_DEV", "LIBDESK_BOOTSTRAP_PASSWORD",
            "LIBDESK_BOOTSTRAP_USERNAME", "LIBDESK_BOOTSTRAP_DISPLAY_NAME",
        )

        def _s5_seed(path, scale, dev):
            import contextlib as _ctx
            import time as _time

            saved = {k: os.environ.get(k) for k in _S5_ENV_KEYS}
            try:
                for k in _S5_ENV_KEYS:
                    os.environ.pop(k, None)
                if dev:
                    os.environ["LIBDESK_DEV"] = "1"
                err = io.StringIO()
                started = _time.perf_counter()
                with _ctx.redirect_stderr(err):
                    seed.seed_database(
                        path, today=date(2026, 1, 15), verbose=False,
                        scale=scale,
                    )
                return _time.perf_counter() - started, err.getvalue()
            finally:
                for k, v in saved.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

        def test_s5_counts_and_invariants():
            s = _full_setup()
            conn_f = s["conn"]
            _s5_seed(Path(temp_dir) / "s5-small.db", seed_data.SMALL, True)
            small = sqlite3.connect(
                f"file:{Path(temp_dir) / 's5-small.db'}?mode=ro", uri=True
            )
            try:
                canon_full = conn_f.execute(
                    "SELECT id, name, course, year_level FROM members "
                    "WHERE id <= 25 ORDER BY id"
                ).fetchall()
                canon_small = small.execute(
                    "SELECT id, name, course, year_level FROM members "
                    "ORDER BY id"
                ).fetchall()
                canon_users_full = {
                    r[0]: tuple(r[1:]) for r in conn_f.execute(
                        "SELECT username, role, member_id, display_name "
                        "FROM users WHERE username IN ('librarian', 'student')"
                    )
                }
                canon_users_small = {
                    r[0]: tuple(r[1:]) for r in small.execute(
                        "SELECT username, role, member_id, display_name "
                        "FROM users WHERE username IN ('librarian', 'student')"
                    )
                }
            finally:
                small.close()
            expected_usernames = (
                {"student", "librarian", "admin"}
                | {f"student{i:04d}" for i in range(2, 1501)}
                | {f"librarian{i:02d}" for i in range(2, 26)}
                | {"admin02", "admin03"}
            )
            db_usernames = {
                r[0] for r in conn_f.execute("SELECT username FROM users")
            }
            roles = dict(conn_f.execute(
                "SELECT role, COUNT(*) FROM users GROUP BY role"
            ).fetchall())
            courses = {
                r[0] for r in conn_f.execute(
                    "SELECT DISTINCT course FROM members"
                )
            }
            gen_ids = conn_f.execute(
                "SELECT MIN(id), MAX(id), COUNT(*), COUNT(DISTINCT id) "
                "FROM members WHERE id > 25"
            ).fetchone()
            flagship = tuple(conn_f.execute(
                "SELECT role, member_id, display_name FROM users "
                "WHERE username = 'admin'"
            ).fetchone())
            # FULL dev seed must not let a stray bootstrap env create
            # or collide with cohort admins (D-S5-8): the crash case
            # is LIBDESK_BOOTSTRAP_USERNAME=admin set alongside dev.
            import contextlib as _ctx_boot

            boot_path = Path(temp_dir) / "s5-full-boot.db"
            saved_boot_env = {k: os.environ.get(k) for k in _S5_ENV_KEYS}
            try:
                for k in _S5_ENV_KEYS:
                    os.environ.pop(k, None)
                os.environ["LIBDESK_DEV"] = "1"
                os.environ["LIBDESK_BOOTSTRAP_PASSWORD"] = "throwaway-boot-pw"
                os.environ["LIBDESK_BOOTSTRAP_USERNAME"] = "admin"
                with _ctx_boot.redirect_stderr(io.StringIO()):
                    seed.seed_database(
                        boot_path, today=date(2026, 1, 15), verbose=False,
                        scale=seed_data.FULL,
                    )
            finally:
                for k, v in saved_boot_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            boot = sqlite3.connect(f"file:{boot_path}?mode=ro", uri=True)
            try:
                boot_admin = tuple(boot.execute(
                    "SELECT role, member_id, display_name FROM users "
                    "WHERE username = 'admin'"
                ).fetchone())
                boot_users = boot.execute(
                    "SELECT COUNT(*) FROM users"
                ).fetchone()[0]
                boot_admins = boot.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin'"
                ).fetchone()[0]
            finally:
                boot.close()
            ok = (
                [tuple(r) for r in canon_full] == [tuple(r) for r in canon_small]
                and conn_f.execute(
                    "SELECT COUNT(*) FROM members"
                ).fetchone()[0] == 1500
                and conn_f.execute(
                    "SELECT COUNT(DISTINCT name) FROM members"
                ).fetchone()[0] == 1500
                and tuple(gen_ids) == (26, 1500, 1475, 1475)
                and courses == set(seed_data.FULL_COURSES)
                and len(courses) == 12
                and tuple(conn_f.execute(
                    "SELECT MIN(year_level), MAX(year_level) FROM members"
                ).fetchone()) == (1, 4)
                and roles == {"student": 1500, "librarian": 25, "admin": 3}
                and db_usernames == expected_usernames
                and conn_f.execute(
                    "SELECT COUNT(*) FROM users WHERE username COLLATE "
                    "NOCASE IN (SELECT username COLLATE NOCASE FROM users "
                    "GROUP BY username COLLATE NOCASE HAVING COUNT(*) > 1)"
                ).fetchone()[0] == 0
                and conn_f.execute(
                    "SELECT COUNT(*) FROM members m WHERE "
                    "(SELECT COUNT(*) FROM users u WHERE u.member_id = m.id "
                    "AND u.role = 'student') != 1"
                ).fetchone()[0] == 0
                and conn_f.execute(
                    "SELECT COUNT(*) FROM users u WHERE u.role = 'student' "
                    "AND NOT EXISTS (SELECT 1 FROM members m "
                    "WHERE m.id = u.member_id)"
                ).fetchone()[0] == 0
                and conn_f.execute(
                    "SELECT COUNT(*) FROM users WHERE role IN "
                    "('librarian', 'admin') AND member_id IS NOT NULL"
                ).fetchone()[0] == 0
                and canon_users_full == canon_users_small
                and flagship == ("admin", None, "Adrian Soriano")
                and boot_admin == flagship
                and boot_users == 1528 and boot_admins == 3
                and conn_f.execute(
                    "SELECT name FROM members WHERE id = 1"
                ).fetchone()[0] == "Alicia Ramos"
            )
            return ok, (
                f"members=1500 canonical25==SMALL="
                f"{[tuple(r) for r in canon_full] == [tuple(r) for r in canon_small]} "
                f"gen_ids={tuple(gen_ids)} courses={len(courses)} "
                f"roles={roles} users={len(db_usernames)} "
                f"expected_usernames={len(expected_usernames)} "
                f"admin_flagship={flagship} boot_users={boot_users} "
                f"boot_admins={boot_admins} warn_s5="
                f"{'dev-mode users are wired (PR-S5)' in s['warn']}"
            )

        def test_s5_hash_once_cohorts():
            s = _full_setup()
            conn_f = s["conn"]

            def _hashes(sql):
                return {
                    r[0] for r in conn_f.execute(sql)
                }

            gen_student = _hashes(
                "SELECT password_hash FROM users WHERE role = 'student' "
                "AND username != 'student'"
            )
            gen_librarian = _hashes(
                "SELECT password_hash FROM users WHERE role = 'librarian' "
                "AND username != 'librarian'"
            )
            admins = _hashes(
                "SELECT password_hash FROM users WHERE role = 'admin'"
            )
            cohort_hash = {
                "student": next(iter(gen_student)),
                "librarian": next(iter(gen_librarian)),
                "admin": next(iter(admins)),
            }
            canon = dict(conn_f.execute(
                "SELECT username, password_hash FROM users WHERE username "
                "IN ('student', 'librarian')"
            ).fetchall())
            ok = (
                len(gen_student) == 1 and len(gen_librarian) == 1
                and len(admins) == 1
                and len(set(cohort_hash.values())) == 3
                and check_password_hash(cohort_hash["student"], "student123")
                and not check_password_hash(cohort_hash["student"], "library123")
                and check_password_hash(cohort_hash["librarian"], "library123")
                and not check_password_hash(cohort_hash["librarian"], "admin12345")
                and check_password_hash(cohort_hash["admin"], "admin12345")
                and not check_password_hash(cohort_hash["admin"], "student123")
                and check_password_hash(canon["student"], "student123")
                and check_password_hash(canon["librarian"], "library123")
            )
            return ok, (
                f"gen_student_hashes={len(gen_student)} "
                f"gen_librarian_hashes={len(gen_librarian)} "
                f"admin_hashes={len(admins)} cohort_distinct="
                f"{len(set(cohort_hash.values()))} "
                f"verifies[student123/library123/admin12345]=True "
                f"canonical_verifies=True"
            )

        def test_s5_login_flows_and_demo_box():
            s = _full_setup()
            saved_path = app_module.app.config.get("DB_PATH")
            saved_dev_mode = app_module.app.config.get("DEV_MODE")
            app_module.app.config["DB_PATH"] = str(s["path"])
            results = {}
            try:
                for label, username, password in (
                    ("canonical_student", "student", "student123"),
                    ("student1500", "student1500", "student123"),
                    ("librarian25", "librarian25", "library123"),
                    ("admin02", "admin02", "admin12345"),
                ):
                    c = app_module.app.test_client()
                    resp = login_with_csrf(c, username, password)
                    home_ok = c.get("/").status_code == 200
                    results[label] = (
                        resp.status_code in (301, 302) and home_ok
                    )
                    if username in ("librarian25", "admin02"):
                        results[label + "_members"] = (
                            c.get("/members").status_code == 200
                        )
                    if username == "student1500":
                        results[label + "_members_refused"] = (
                            c.get("/members").status_code in (301, 302)
                        )
                # One wrong-password attempt only (throttling-safe).
                c = app_module.app.test_client()
                resp = login_with_csrf(c, "student1500", "wrong-password")
                results["wrong_password"] = (
                    resp.status_code == 200
                    and "Invalid username or password."
                    in resp.get_data(as_text=True)
                    and c.get("/").status_code in (301, 302)
                )
                # Demo box: dev config shows the admin row; non-dev
                # config leaks no demo credentials at all.
                was_testing = app_module.app.config.get("TESTING")
                app_module.app.config["TESTING"] = False
                try:
                    c = app_module.app.test_client()
                    dev_text = c.get("/login").get_data(as_text=True)
                    app_module.app.config["DEV_MODE"] = False
                    c2 = app_module.app.test_client()
                    nondev_text = c2.get("/login").get_data(as_text=True)
                finally:
                    app_module.app.config["TESTING"] = was_testing
                results["demo_box_admin_in_dev"] = (
                    'data-fill-username="admin"' in dev_text
                    and "admin12345" in dev_text
                    and "admin / admin12345" in dev_text
                )
                results["demo_box_absent_nondev"] = (
                    "admin12345" not in nondev_text
                    and "library123" not in nondev_text
                    and "student123" not in nondev_text
                    and "Demo accounts" not in nondev_text
                )
                # SMALL dev seeds no admin, so its demo box must not
                # advertise the FULL-only admin credential (D-S5-7).
                app_module.app.config["DEV_MODE"] = True
                app_module.app.config["DB_PATH"] = str(
                    Path(temp_dir) / "s5-small.db"
                )
                was_testing = app_module.app.config.get("TESTING")
                app_module.app.config["TESTING"] = False
                try:
                    c3 = app_module.app.test_client()
                    small_text = c3.get("/login").get_data(as_text=True)
                finally:
                    app_module.app.config["TESTING"] = was_testing
                results["demo_box_admin_absent_small"] = (
                    'data-fill-username="admin"' not in small_text
                    and "admin12345" not in small_text
                    and "librarian / library123" in small_text
                )
                app_module.app.config["DB_PATH"] = str(s["path"])
            finally:
                app_module.app.config["DB_PATH"] = saved_path
                app_module.app.config["DEV_MODE"] = saved_dev_mode
            return all(results.values()), f"login_results={results}"

        def test_s5_members_probes():
            import time as _time
            from urllib.parse import quote_plus as _quote

            s = _full_setup()
            conn_f = s["conn"]
            c, saved = _full_login_client()
            timings = {}
            checks = {}
            frag, page_total, sizes = "", 0, []
            try:
                def _get(label, path):
                    started = _time.perf_counter()
                    resp = c.get(path)
                    timings[label] = _time.perf_counter() - started
                    return resp

                def _pager_total(text):
                    m = re.search(r"Page (\d+) of (\d+) . (\d+) total", text)
                    return (
                        (int(m.group(1)), int(m.group(2)), int(m.group(3)))
                        if m else (None, None, None)
                    )

                def _ids(text):
                    return list(dict.fromkeys(
                        int(x) for x in re.findall(
                            r'href="/members/(\d+)"', text
                        )
                    ))

                # Name-fragment search (mirrors _member_query LIKE).
                m1500_name = conn_f.execute(
                    "SELECT name FROM members WHERE id = 1500"
                ).fetchone()[0]
                frag = m1500_name.split()[-1]
                like = f"%{frag}%"
                expected_name_ids = [
                    r[0] for r in conn_f.execute(
                        "SELECT id FROM members WHERE name LIKE ? "
                        "OR course LIKE ? ORDER BY name COLLATE NOCASE, id",
                        (like, like),
                    )
                ]
                r = _get("name_search", f"/members?q={_quote(frag)}")
                text = r.get_data(as_text=True)
                page, pages, total = _pager_total(text)
                checks["name_search"] = (
                    r.status_code == 200
                    and total == len(expected_name_ids)
                    and _ids(text) == expected_name_ids[:15]
                    and timings["name_search"] < 2
                )
                # Course filter: full pagination walk, 15-row pages.
                course = "BS Statistics"
                expected_course_ids = [
                    r[0] for r in conn_f.execute(
                        "SELECT id FROM members WHERE course = ? "
                        "ORDER BY name COLLATE NOCASE, id",
                        (course,),
                    )
                ]
                page_total = -(-len(expected_course_ids) // 15)
                seen, sizes = [], []
                for pg in range(1, page_total + 1):
                    r = _get(
                        f"course{pg}",
                        f"/members?course={_quote(course)}&page={pg}",
                    )
                    ids = _ids(r.get_data(as_text=True))
                    sizes.append(len(ids))
                    seen.extend(ids)
                last_size = len(expected_course_ids) - 15 * (page_total - 1)
                checks["course_pagination"] = (
                    sizes == [15] * (page_total - 1) + [last_size]
                    and seen == expected_course_ids
                    and len(set(seen)) == len(seen)
                    and timings[f"course{page_total}"] < 2
                )
                # Unfiltered totals + deep last page (1500 = 100 pages).
                r = _get("unfiltered", "/members")
                text = r.get_data(as_text=True)
                stat = re.search(
                    r"<strong>(\d+)</strong><span>Total members</span>", text
                )
                checks["unfiltered"] = (
                    r.status_code == 200
                    and stat is not None and int(stat.group(1)) == 1500
                    and _pager_total(text) == (1, 100, 1500)
                    and timings["unfiltered"] < 2
                )
                expected_all = [
                    r[0] for r in conn_f.execute(
                        "SELECT id FROM members "
                        "ORDER BY name COLLATE NOCASE, id"
                    )
                ]
                r = _get("deep_page", "/members?page=100")
                checks["deep_page"] = (
                    r.status_code == 200
                    and _ids(r.get_data(as_text=True))
                    == expected_all[-15:]
                    and timings["deep_page"] < 2
                )
            finally:
                app_module.app.config["DB_PATH"] = saved
            # Query-plan truth: no members index exists (Decision 10
            # adds none), so name/course filters SCAN the 1,500-row
            # table -- acceptable only because measured < 2s above.
            name_plan = " | ".join(
                str(tuple(r)) for r in conn_f.execute(
                    "EXPLAIN QUERY PLAN SELECT id FROM members "
                    "WHERE name LIKE ? OR course LIKE ?",
                    ("%Carter%", "%Carter%"),
                )
            )
            course_plan = " | ".join(
                str(tuple(r)) for r in conn_f.execute(
                    "EXPLAIN QUERY PLAN SELECT id FROM members "
                    "WHERE course = ?",
                    ("BS Statistics",),
                )
            )
            checks["plans_are_scans"] = (
                "SCAN members" in name_plan and "SCAN members" in course_plan
            )
            timing_text = ", ".join(
                f"{k}={v:.2f}s" for k, v in timings.items()
                if k in ("name_search", "unfiltered", "deep_page")
                or k == f"course{page_total}"
            )
            return all(checks.values()), (
                f"checks={checks}; frag={frag!r} sql={len(expected_name_ids)}; "
                f"course={course} sql={len(expected_course_ids)} "
                f"pages={page_total} sizes={sizes}; timings[{timing_text}] "
                f"(each <2s); name_plan={name_plan}; "
                f"course_plan={course_plan}"
            )

        def test_s5_determinism_and_timing():
            # Two PRISTINE builds compared (the shared _full DB has
            # since accumulated audit rows from the login probes).
            path_a = Path(temp_dir) / "s5-full-det-a.db"
            path_b = Path(temp_dir) / "s5-full-det-b.db"
            secs_a, _warn_a = _s5_seed(path_a, seed_data.FULL, True)
            secs_b, _warn_b = _s5_seed(path_b, seed_data.FULL, True)
            conn_a = sqlite3.connect(f"file:{path_a}?mode=ro", uri=True)
            conn_b = sqlite3.connect(f"file:{path_b}?mode=ro", uri=True)
            try:
                tables = [
                    r[0] for r in conn_b.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table' "
                        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    )
                ]
                identical = True
                for table in tables:
                    cols = [
                        r[1] for r in conn_b.execute(
                            f"PRAGMA table_info({table})"
                        ) if r[1] != "password_hash"
                    ]
                    collist = ", ".join(cols)
                    rows1 = conn_a.execute(
                        f"SELECT {collist} FROM {table} ORDER BY rowid"
                    ).fetchall()
                    rows2 = conn_b.execute(
                        f"SELECT {collist} FROM {table} ORDER BY rowid"
                    ).fetchall()
                    identical = identical and rows1 == rows2
                sampled = {}
                for username, password in (
                    ("student", "student123"),
                    ("student1500", "student123"),
                    ("librarian", "library123"),
                    ("librarian25", "library123"),
                    ("admin", "admin12345"),
                    ("admin02", "admin12345"),
                ):
                    h = conn_b.execute(
                        "SELECT password_hash FROM users WHERE username = ?",
                        (username,),
                    ).fetchone()[0]
                    sampled[username] = check_password_hash(h, password)
            finally:
                conn_a.close()
                conn_b.close()
            ok = (
                identical and all(sampled.values())
                and secs_a < 120 and secs_b < 120
            )
            return ok, (
                f"tables={tables} identical_excl_password_hash={identical} "
                f"sampled_hashes={sampled} seed_secs_a={secs_a:.2f} "
                f"seed_secs_b={secs_b:.2f} (each <120s)"
            )

        def test_s5_nondev_full_zero_users():
            s = _full_setup()
            path = Path(temp_dir) / "s5-full-nondev.db"
            secs, warn = _s5_seed(path, seed_data.FULL, False)
            probe = sqlite3.connect(path)
            try:
                books = probe.execute(
                    "SELECT COUNT(*) FROM books"
                ).fetchone()[0]
                members = probe.execute(
                    "SELECT COUNT(*) FROM members"
                ).fetchone()[0]
                users = probe.execute(
                    "SELECT COUNT(*) FROM users"
                ).fetchone()[0]
            finally:
                probe.close()
            # Demo passwords must not log in against the non-dev DB
            # (app boot without a bootstrap password): one attempt,
            # env/config isolated so ensure cannot seed defaults.
            saved_path = app_module.app.config.get("DB_PATH")
            saved_dev_mode = app_module.app.config.get("DEV_MODE")
            saved_env = {k: os.environ.get(k) for k in _S5_ENV_KEYS}
            login_failed = False
            users_after = None
            try:
                for k in _S5_ENV_KEYS:
                    os.environ.pop(k, None)
                app_module.app.config["DB_PATH"] = str(path)
                app_module.app.config["DEV_MODE"] = False
                app_module.app.config["TESTING"] = False
                c = app_module.app.test_client()
                token = fetch_csrf_token(c, "/login")
                resp = c.post(
                    "/login",
                    data={
                        "username": "student1500",
                        "password": "student123",
                        "csrf_token": token,
                    },
                    follow_redirects=False,
                )
                login_failed = (
                    resp.status_code == 200
                    and "Invalid username or password."
                    in resp.get_data(as_text=True)
                )
                probe2 = sqlite3.connect(path)
                try:
                    users_after = probe2.execute(
                        "SELECT COUNT(*) FROM users"
                    ).fetchone()[0]
                finally:
                    probe2.close()
            finally:
                app_module.app.config["DB_PATH"] = saved_path
                app_module.app.config["DEV_MODE"] = saved_dev_mode
                app_module.app.config["TESTING"] = True
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            ok = (
                books == len(s["records"]) == 10000
                and members == 1500
                and users == 0 and users_after == 0
                and login_failed
                and secs < 120
                and "dev-mode users are wired (PR-S5)" in warn
            )
            return ok, (
                f"nondev_full: books={books} members={members} "
                f"users={users} users_after_login_attempt={users_after} "
                f"demo_login_failed={login_failed} seed_secs={secs:.2f}"
            )

        run_test(
            "PR-S5 FULL members/users counts and invariants (1500/1528)",
            test_s5_counts_and_invariants,
        )
        run_test(
            "PR-S5 hash-once cohorts verify (student/librarian/admin)",
            test_s5_hash_once_cohorts,
        )
        run_test(
            "PR-S5 real login flows + dev demo box admin row",
            test_s5_login_flows_and_demo_box,
        )
        run_test(
            "PR-S5 members search/course/pagination probes at 1500",
            test_s5_members_probes,
        )
        run_test(
            "PR-S5 determinism excl. salts + FULL seed timing <120s",
            test_s5_determinism_and_timing,
        )
        run_test(
            "PR-S5 non-dev FULL seed: 1500 members, zero users, no login",
            test_s5_nondev_full_zero_users,
        )

        # ------------------------------------------------------------------
        # PR-S6: generated circulation (Decision 8) + remaining
        # Decision 10 indexes (migration v6). Counts/invariants/fines
        # run on the shared FULL build (seed day 2026-01-15, bound in
        # SQL -- the app clock is intentionally not consulted there);
        # clock-facing probes (reports page, circulation overdue
        # filter, lazy notifications) run on a fresh FULL build seeded
        # with today=date.today() so app date('now') aligns with the
        # seed day. Expectations are recomputed here from the spec
        # (split literals, distribution tables, settings row, app
        # constants) -- seed assertion code is never imported.
        # ------------------------------------------------------------------
        _S6_SEED_DAY = "2026-01-15"
        _s6live = {}
        _s6 = {}

        def _s6_setup():
            # Pristine FULL build for counts/invariants/fines. The
            # shared _full DB cannot serve: S4b/S5 page hits call
            # expire_ready_holds under the real clock, which expires
            # this build's seed-day ready holds (the S5 determinism
            # record uses pristine builds for the same reason).
            if _s6:
                return _s6
            path = Path(temp_dir) / "s6-full.db"
            secs, warn = _s5_seed(path, seed_data.FULL, True)
            conn_s6 = sqlite3.connect(path)
            conn_s6.row_factory = sqlite3.Row
            _s6.update(path=path, conn=conn_s6, secs=secs, warn=warn)
            return _s6

        def _s6_live_setup():
            if _s6live:
                return _s6live
            import contextlib as _ctx
            import time as _time

            path = Path(temp_dir) / "s6-live.db"
            saved_env = {k: os.environ.get(k) for k in _S5_ENV_KEYS}
            try:
                for k in _S5_ENV_KEYS:
                    os.environ.pop(k, None)
                os.environ["LIBDESK_DEV"] = "1"
                err = io.StringIO()
                started = _time.perf_counter()
                with _ctx.redirect_stderr(err):
                    seed.seed_database(
                        path, today=date.today(), verbose=False,
                        scale=seed_data.FULL,
                    )
                secs = _time.perf_counter() - started
            finally:
                for k, v in saved_env.items():
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v
            conn_live = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn_live.row_factory = sqlite3.Row
            _s6live.update(path=path, conn=conn_live, secs=secs,
                           warn=err.getvalue())
            return _s6live

        def _s6_login_client(username="librarian", password="library123"):
            s = _s6_live_setup()
            saved = app_module.app.config.get("DB_PATH")
            app_module.app.config["DB_PATH"] = str(s["path"])
            c = app_module.app.test_client()
            login_with_csrf(c, username, password)
            return c, saved

        def _s6_small_conn():
            _s5_seed(Path(temp_dir) / "s6-small.db", seed_data.SMALL, True)
            return sqlite3.connect(
                f"file:{Path(temp_dir) / 's6-small.db'}?mode=ro", uri=True)

        def test_s6_counts():
            import platform as _platform
            import sys as _sys

            s = _s6_setup()
            conn_f = s["conn"]
            small = _s6_small_conn()
            try:
                split = dict(conn_f.execute(
                    "SELECT (member_id > 25) || ':' || "
                    "(returned_on IS NULL), COUNT(*) FROM loans "
                    "GROUP BY 1").fetchall())
                total_loans = conn_f.execute(
                    "SELECT COUNT(*) FROM loans").fetchone()[0]
                gen_overdue_active = conn_f.execute(
                    "SELECT COUNT(*) FROM loans WHERE member_id > 25 "
                    "AND returned_on IS NULL AND due_on < ?",
                    (_S6_SEED_DAY,)).fetchone()[0]
                total_overdue_active = conn_f.execute(
                    "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL "
                    "AND due_on < ?", (_S6_SEED_DAY,)).fetchone()[0]
                hold_mix = dict(conn_f.execute(
                    "SELECT status, COUNT(*) FROM holds "
                    "GROUP BY status").fetchall())
                holds_total = conn_f.execute(
                    "SELECT COUNT(*) FROM holds").fetchone()[0]
                holds_gen_members = conn_f.execute(
                    "SELECT COUNT(*) FROM holds WHERE member_id > 25"
                ).fetchone()[0]
                expected_fine_count = conn_f.execute(
                    "SELECT COUNT(*) FROM loans WHERE member_id > 25 "
                    "AND returned_on IS NOT NULL AND "
                    "CAST(julianday(returned_on) - julianday(due_on) "
                    "AS INTEGER) > ?",
                    (app_module.FINE_GRACE_DAYS,)).fetchone()[0]
                fine_count = conn_f.execute(
                    "SELECT COUNT(*) FROM fines").fetchone()[0]
                copy_status = dict(conn_f.execute(
                    "SELECT status, COUNT(*) FROM copies "
                    "GROUP BY status").fetchall())
                _exp_gen, exp_preflip = _s4b_expected_generated()
                expected_copies = dict(exp_preflip)
                expected_copies["available"] = (
                    exp_preflip["available"] - 4000 - 90 + 62)
                expected_copies["on_loan"] = 4000 + 28
                expected_copies["held"] = 90
                small_counts = {
                    t: small.execute(
                        f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    for t in ("loans", "holds", "fines",
                              "fine_transactions")
                }
            finally:
                small.close()
            ok = (
                total_loans == 16040
                and split.get("0:1") == 28 and split.get("0:0") == 12
                and split.get("1:0") == 12000 and split.get("1:1") == 4000
                and total_overdue_active == gen_overdue_active + 12
                and gen_overdue_active > 0
                and holds_total == 900
                and hold_mix == {"queued": 270, "ready": 90,
                                 "fulfilled": 270, "expired": 135,
                                 "cancelled": 135}
                and holds_gen_members == 900
                and fine_count == expected_fine_count > 0
                and copy_status == expected_copies
                and small_counts == {"loans": 40, "holds": 0, "fines": 0,
                                     "fine_transactions": 0}
                and s["secs"] < 120
            )
            return ok, (
                f"loans={total_loans} split={split} "
                f"overdue_active_total={total_overdue_active} "
                f"(generated={gen_overdue_active} + canonical 12) "
                f"holds={holds_total} mix={hold_mix} "
                f"fines={fine_count} (independent billable count="
                f"{expected_fine_count}) copies={copy_status} "
                f"small={small_counts} seed_secs={s['secs']:.2f} "
                f"machine={_platform.node() or 'unknown'} "
                f"python={_sys.version.split()[0]}"
            )

        def test_s6_invariants():
            s = _s6_setup()
            conn_f = s["conn"]
            small = _s6_small_conn()
            d = _S6_SEED_DAY
            try:
                canon_identical = all(
                    [tuple(r) for r in conn_f.execute(q).fetchall()]
                    == [tuple(r) for r in small.execute(q).fetchall()]
                    for q in (
                        "SELECT * FROM loans WHERE id <= 40 ORDER BY id",
                        "SELECT * FROM copies WHERE id <= 90 ORDER BY id",
                        "SELECT * FROM members WHERE id <= 25 ORDER BY id",
                    )
                )
                staff_set = ["librarian"] + [
                    f"librarian{i:02d}" for i in range(2, 26)]
                ph = ", ".join("?" for _ in staff_set)
                checks = {
                    "one_active_per_copy": (
                        "SELECT COUNT(*) FROM (SELECT copy_id FROM loans "
                        "WHERE returned_on IS NULL GROUP BY copy_id "
                        "HAVING COUNT(*) > 1)", ()),
                    "max5_active_per_member": (
                        "SELECT COUNT(*) FROM (SELECT member_id FROM "
                        "loans WHERE returned_on IS NULL GROUP BY "
                        "member_id HAVING COUNT(*) > 5)", ()),
                    "no_dup_active_title": (
                        "SELECT COUNT(*) FROM (SELECT l.member_id, "
                        "c.book_id FROM loans l JOIN copies c "
                        "ON c.id = l.copy_id WHERE l.returned_on IS NULL "
                        "GROUP BY l.member_id, c.book_id "
                        "HAVING COUNT(*) > 1)", ()),
                    "gen_onloan_iff_active": (
                        "SELECT COUNT(*) FROM copies c LEFT JOIN loans l "
                        "ON l.copy_id = c.id AND l.returned_on IS NULL "
                        "WHERE c.id > 90 AND ((c.status = 'on_loan' "
                        "AND l.id IS NULL) OR (c.status <> 'on_loan' "
                        "AND l.id IS NOT NULL))", ()),
                    "gen_held_iff_ready": (
                        "SELECT COUNT(*) FROM copies c LEFT JOIN holds h "
                        "ON h.copy_id = c.id AND h.status = 'ready' "
                        "WHERE c.id > 90 AND ((c.status = 'held' "
                        "AND h.id IS NULL) OR (c.status <> 'held' "
                        "AND h.id IS NOT NULL))", ()),
                    "lifecycle_clean": (
                        "SELECT COUNT(*) FROM copies c WHERE c.id > 90 "
                        "AND c.status IN ('damaged', 'lost', 'withdrawn') "
                        "AND (c.status_changed_on IS NULL "
                        "OR c.status_changed_by IS NULL "
                        "OR EXISTS (SELECT 1 FROM loans l WHERE "
                        "l.copy_id = c.id AND l.returned_on IS NULL) "
                        "OR EXISTS (SELECT 1 FROM holds h WHERE "
                        "h.copy_id = c.id AND h.status = 'ready'))", ()),
                    "gen_stamp_rules": (
                        "SELECT COUNT(*) FROM copies WHERE id > 90 AND ("
                        "(status IN ('available', 'on_loan') AND ("
                        "status_changed_on IS NOT NULL "
                        "OR status_changed_by IS NOT NULL)) OR "
                        "(status = 'held' AND ("
                        "status_changed_on IS NULL "
                        "OR status_changed_by IS NULL "
                        f"OR status_changed_by NOT IN ({ph}) OR "
                        "CAST(julianday(?) - julianday(status_changed_on) "
                        "AS INTEGER) NOT BETWEEN 0 AND 3)))",
                        (*staff_set, d)),
                    "pool_discipline": (
                        "SELECT (SELECT COUNT(*) FROM loans WHERE "
                        "member_id > 25 AND copy_id <= 90) + "
                        "(SELECT COUNT(*) FROM loans WHERE id > 40 "
                        "AND member_id <= 25) + "
                        "(SELECT COUNT(*) FROM holds WHERE "
                        "member_id <= 25)", ()),
                    "gen_loan_dates_window": (
                        "SELECT COUNT(*) FROM loans WHERE "
                        "member_id > 25 AND (due_on <= borrowed_on OR "
                        "(returned_on IS NOT NULL AND "
                        "(returned_on <= borrowed_on OR returned_on > ? "
                        "OR borrowed_on < date(?, '-1095 days'))))",
                        (d, d)),
                    "renewal_consistency_all": (
                        "SELECT COUNT(*) FROM loans WHERE "
                        "renewal_count NOT BETWEEN 0 AND 2 OR "
                        "CAST(julianday(due_on) - julianday(borrowed_on) "
                        "AS INTEGER) - 14 * renewal_count "
                        "NOT IN (7, 14, 21)", ()),
                    "per_copy_no_overlap": (
                        "SELECT COUNT(*) FROM (SELECT borrowed_on, "
                        "LAG(COALESCE(returned_on, due_on)) OVER "
                        "(PARTITION BY copy_id ORDER BY borrowed_on, id) "
                        "AS prev_end FROM loans WHERE member_id > 25) "
                        "WHERE prev_end IS NOT NULL "
                        "AND borrowed_on < prev_end", ()),
                    "ready_shape": (
                        "SELECT COUNT(*) FROM holds WHERE "
                        "status = 'ready' AND (copy_id IS NULL "
                        "OR ready_on IS NULL OR expires_on IS NULL "
                        "OR CAST(julianday(expires_on) "
                        "- julianday(ready_on) AS INTEGER) != 7 "
                        "OR placed_on > ready_on OR expires_on < ?)",
                        (d,)),
                    "queued_shape": (
                        "SELECT COUNT(*) FROM holds WHERE "
                        "status = 'queued' AND (copy_id IS NOT NULL "
                        "OR ready_on IS NOT NULL "
                        "OR expires_on IS NOT NULL)", ()),
                    "historical_hold_shape": (
                        "SELECT COUNT(*) FROM holds WHERE status IN "
                        "('fulfilled', 'expired') AND (ready_on IS NULL "
                        "OR expires_on IS NULL OR placed_on > ready_on "
                        "OR CAST(julianday(expires_on) "
                        "- julianday(ready_on) AS INTEGER) != 7 "
                        "OR (status = 'expired' AND expires_on >= ?))",
                        (d,)),
                    "active_holds_caps": (
                        "SELECT (SELECT COUNT(*) FROM (SELECT member_id "
                        "FROM holds WHERE status IN ('queued', 'ready') "
                        "GROUP BY member_id HAVING COUNT(*) > 3)) + "
                        "(SELECT COUNT(*) FROM (SELECT member_id, book_id "
                        "FROM holds WHERE status IN ('queued', 'ready') "
                        "GROUP BY member_id, book_id "
                        "HAVING COUNT(*) > 1))", ()),
                    "active_hold_not_on_loan": (
                        "SELECT COUNT(*) FROM holds h WHERE h.status IN "
                        "('queued', 'ready') AND EXISTS (SELECT 1 FROM "
                        "loans l JOIN copies c ON c.id = l.copy_id "
                        "WHERE l.member_id = h.member_id "
                        "AND c.book_id = h.book_id "
                        "AND l.returned_on IS NULL)", ()),
                    "mirrors_match_app": (
                        "SELECT 0", ()),
                }
                results = {
                    label: conn_f.execute(sql, params).fetchone()[0]
                    for label, (sql, params) in checks.items()
                }
                mirrors_ok = (
                    seed_data.SEED_FINE_GRACE_DAYS
                    == app_module.FINE_GRACE_DAYS
                    and seed_data.SEED_FINE_CAP_DAYS
                    == app_module.FINE_CAP_DAYS
                    and seed_data.MAX_ACTIVE_LOANS_PER_MEMBER
                    == app_module.MAX_ACTIVE_LOANS
                    and seed_data.MAX_ACTIVE_HOLDS_PER_MEMBER
                    == app_module.MAX_ACTIVE_HOLDS
                    and seed_data.HOLD_PICKUP_WINDOW_DAYS
                    == app_module.HOLD_PICKUP_DAYS
                    and seed_data.LOAN_RENEWAL_EXTENSION_DAYS
                    == int(conn_f.execute(
                        "SELECT value FROM settings WHERE "
                        "key = 'default_loan_days'").fetchone()[0])
                )
                results["mirrors_match_app"] = 0 if mirrors_ok else 1
            finally:
                small.close()
            ok = canon_identical and all(v == 0 for v in results.values())
            return ok, (
                f"canonical_byte_identical={canon_identical} "
                f"checks={results} mirrors_ok={mirrors_ok}"
            )

        def test_s6_fines_recomputed():
            from decimal import ROUND_HALF_UP as _RHU
            from decimal import Decimal as _Dec

            s = _s6_setup()
            conn_f = s["conn"]
            grace = app_module.FINE_GRACE_DAYS
            cap = app_module.FINE_CAP_DAYS
            raw_rate = conn_f.execute(
                "SELECT value FROM settings WHERE key = 'fine_per_day'"
            ).fetchone()[0]
            rate = int((_Dec(raw_rate) * 100).quantize(
                _Dec("1"), rounding=_RHU))
            expected_ids = {
                r[0] for r in conn_f.execute(
                    "SELECT id FROM loans WHERE member_id > 25 "
                    "AND returned_on IS NOT NULL AND "
                    "CAST(julianday(returned_on) - julianday(due_on) "
                    "AS INTEGER) > ?", (grace,))
            }
            fine_ids = {
                r[0] for r in conn_f.execute(
                    "SELECT loan_id FROM fines")
            }
            arith_bad = conn_f.execute(
                "SELECT COUNT(*) FROM fines f JOIN loans l "
                "ON l.id = f.loan_id WHERE f.billable_days != "
                "CAST(julianday(l.returned_on) - julianday(l.due_on) "
                "AS INTEGER) - ? OR f.assessed_cents != "
                "f.billable_days * f.rate_cents OR f.rate_cents != ? "
                "OR f.member_id != l.member_id "
                "OR f.assessed_on != l.returned_on "
                "OR f.billable_days > ? OR f.billable_days <= 0",
                (grace, rate, cap)).fetchone()[0]
            totals = conn_f.execute(
                "SELECT (SELECT COALESCE(SUM(assessed_cents), 0) "
                "FROM fines), "
                "(SELECT COALESCE(SUM(amount_cents), 0) "
                "FROM fine_transactions WHERE kind = 'payment'), "
                "(SELECT COALESCE(SUM(amount_cents), 0) "
                "FROM fine_transactions WHERE kind = 'waiver')"
            ).fetchone()
            assessed, paid, waived = (int(v) for v in totals)
            balance = assessed - paid - waived
            mix = dict(conn_f.execute(
                "SELECT CASE WHEN COALESCE(settled, 0) = 0 "
                "THEN 'unpaid' "
                "WHEN settled >= f.assessed_cents THEN 'full' "
                "ELSE 'partial' END, COUNT(*) FROM fines f LEFT JOIN "
                "(SELECT fine_id, SUM(amount_cents) settled "
                "FROM fine_transactions GROUP BY fine_id) t "
                "ON t.fine_id = f.id GROUP BY 1").fetchall())
            bounded_bad = conn_f.execute(
                "SELECT COUNT(*) FROM (SELECT f.id FROM fines f "
                "LEFT JOIN fine_transactions t ON t.fine_id = f.id "
                "GROUP BY f.id HAVING COALESCE(SUM(t.amount_cents), 0) "
                "> f.assessed_cents)").fetchone()[0]
            spot_member = conn_f.execute(
                "SELECT member_id, COUNT(*) c FROM fines GROUP BY "
                "member_id ORDER BY c DESC, member_id LIMIT 1"
            ).fetchone()[0]
            spot_independent = conn_f.execute(
                "SELECT COALESCE(SUM(CASE WHEN bal > 0 THEN bal "
                "ELSE 0 END), 0) FROM (SELECT f.assessed_cents "
                "- COALESCE(SUM(t.amount_cents), 0) AS bal FROM fines f "
                "LEFT JOIN fine_transactions t ON t.fine_id = f.id "
                "WHERE f.member_id = ? GROUP BY f.id)",
                (spot_member,)).fetchone()[0]
            spot_app = app_module.member_fine_balance_cents(
                conn_f, spot_member)
            app_rate = app_module.settings_rate_cents(conn_f)
            chain_bad = conn_f.execute(
                "SELECT COUNT(*) FROM fines f JOIN loans l "
                "ON l.id = f.loan_id WHERE l.member_id != f.member_id "
                "OR l.returned_on IS NULL OR l.member_id <= 25"
            ).fetchone()[0]
            ok = (
                rate == app_rate == 500
                and fine_ids == expected_ids
                and arith_bad == 0 and bounded_bad == 0
                and chain_bad == 0
                and paid > 0 and waived > 0 and balance >= 0
                and mix.get("partial", 0) > 0
                and mix.get("full", 0) > 0
                and mix.get("unpaid", 0) > 0
                and spot_independent == spot_app
            )
            return ok, (
                f"rate={rate} (app={app_rate}) fines={len(fine_ids)} "
                f"expected={len(expected_ids)} arith_bad={arith_bad} "
                f"assessed={assessed} paid={paid} waived={waived} "
                f"balance={balance} mix={mix} bounded_bad={bounded_bad} "
                f"spot_member={spot_member} "
                f"spot_independent={spot_independent} "
                f"spot_app={spot_app} chain_bad={chain_bad}"
            )

        def test_s6_reports_recomputed():
            live = _s6_live_setup()
            conn = live["conn"]
            report02 = app_module.REPORT_BY_NUMBER["02"]["sql"]
            report03 = app_module.REPORT_BY_NUMBER["03"]["sql"]
            summary03 = app_module.REPORT_BY_NUMBER["03"]["summary_sql"]
            # Compared AS RETURNED (not re-sorted): the report's own
            # ORDER BY must already produce count DESC, title ASC.
            top_report = [tuple(r) for r in conn.execute(report02)]
            top_indep = sorted(
                (tuple(r) for r in conn.execute(
                    "SELECT b.id, b.title, COUNT(l.id) FROM books b "
                    "LEFT JOIN copies c ON c.book_id = b.id "
                    "LEFT JOIN loans l ON l.copy_id = c.id "
                    "GROUP BY b.id")),
                key=lambda r: (-r[2], r[1], r[0]))[:5]
            overdue_report_ids = [
                r[0] for r in conn.execute(report03)]
            overdue_indep_ids = [
                r[0] for r in conn.execute(
                    "SELECT id FROM loans WHERE returned_on IS NULL "
                    "AND due_on < date('now', 'localtime') ORDER BY "
                    "CAST(julianday(date('now', 'localtime')) "
                    "- julianday(due_on) AS INTEGER) DESC, id")]
            summary_row = tuple(conn.execute(summary03).fetchone())
            summary_indep = tuple(conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(CAST("
                "julianday(date('now', 'localtime')) - julianday(due_on) "
                "AS INTEGER)), 0) FROM loans WHERE returned_on IS NULL "
                "AND due_on < date('now', 'localtime')").fetchone())
            c, saved = _s6_login_client()
            try:
                page = c.get("/reports")
                page_ok = (page.status_code == 200
                           and "Overdue report" in page.get_data(
                               as_text=True))
            finally:
                app_module.app.config["DB_PATH"] = saved
            ok = (
                top_report == top_indep
                and overdue_report_ids == overdue_indep_ids
                and len(overdue_report_ids) > 0
                and summary_row == summary_indep
                and page_ok
                and live["secs"] < 120
            )
            return ok, (
                f"top5_match={top_report == top_indep} top5={top_indep} "
                f"overdue_count={len(overdue_report_ids)} "
                f"first={overdue_report_ids[:1]} "
                f"last={overdue_report_ids[-1:]} "
                f"summary={summary_row} indep={summary_indep} "
                f"page_ok={page_ok} live_seed_secs={live['secs']:.2f}"
            )

        def test_s6_circulation_overdue_and_member():
            import time as _time

            live = _s6_live_setup()
            conn = live["conn"]
            expected_total = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL "
                "AND due_on < date('now', 'localtime')").fetchone()[0]
            total_pages = -(-expected_total // 15)

            def _ids(text):
                return list(dict.fromkeys(
                    int(x) for x in re.findall(
                        r'name="loan_id" value="(\d+)"', text)))

            def _expected_ids(offset):
                return [r[0] for r in conn.execute(
                    "SELECT id FROM loans WHERE returned_on IS NULL "
                    "AND due_on < date('now', 'localtime') "
                    "ORDER BY due_on, id LIMIT 15 OFFSET ?", (offset,))]

            plan_sql = (
                "SELECT l.id, l.copy_id, l.member_id, l.borrowed_on, "
                "l.due_on, l.renewal_count, m.name, m.course, b.id, "
                "b.title, b.author, b.category, c.accession_no, "
                "CAST(julianday(date('now', 'localtime')) "
                "- julianday(l.due_on) AS INTEGER) FROM loans l "
                "JOIN copies c ON c.id = l.copy_id "
                "JOIN books b ON b.id = c.book_id "
                "JOIN members m ON m.id = l.member_id "
                "WHERE l.returned_on IS NULL "
                "AND l.due_on < date('now', 'localtime') "
                "ORDER BY l.due_on, l.id LIMIT 15 OFFSET 0")
            plan_text = " | ".join(
                str(tuple(r)) for r in conn.execute(
                    "EXPLAIN QUERY PLAN " + plan_sql))
            spot_member = conn.execute(
                "SELECT f.member_id FROM fines f GROUP BY f.member_id "
                "HAVING SUM(f.assessed_cents) > COALESCE((SELECT "
                "SUM(t.amount_cents) FROM fine_transactions t "
                "JOIN fines f2 ON f2.id = t.fine_id "
                "WHERE f2.member_id = f.member_id), 0) "
                "ORDER BY f.member_id LIMIT 1"
            ).fetchone()[0]
            spot_balance = app_module.member_fine_balance_cents(
                conn, spot_member)
            spot_name = conn.execute(
                "SELECT name FROM members WHERE id = ?",
                (spot_member,)).fetchone()[0]
            c, saved = _s6_login_client()
            try:
                timings = {}
                t0 = _time.perf_counter()
                r1 = c.get("/circulation?status=overdue")
                timings["page1"] = _time.perf_counter() - t0
                text1 = r1.get_data(as_text=True)
                m1 = re.search(
                    r"Page (\d+) of (\d+) . (\d+) total", text1)
                pager1 = (tuple(int(m1.group(i)) for i in (1, 2, 3))
                          if m1 else None)
                ids1 = _ids(text1)
                t0 = _time.perf_counter()
                rlast = c.get(
                    f"/circulation?status=overdue&page={total_pages}")
                timings["last"] = _time.perf_counter() - t0
                text_last = rlast.get_data(as_text=True)
                mlast = re.search(
                    r"Page (\d+) of (\d+) . (\d+) total", text_last)
                pager_last = (tuple(int(mlast.group(i)) for i in (1, 2, 3))
                              if mlast else None)
                ids_last = _ids(text_last)
                mem = c.get(f"/members/{spot_member}")
                mem_text = mem.get_data(as_text=True)
                balance_text = f"{spot_balance / 100:,.2f}"
            finally:
                app_module.app.config["DB_PATH"] = saved
            last_size = expected_total - 15 * (total_pages - 1)
            ok = (
                r1.status_code == 200 and rlast.status_code == 200
                and pager1 == (1, total_pages, expected_total)
                and pager_last == (total_pages, total_pages,
                                   expected_total)
                and ids1 == _expected_ids(0)
                and ids_last == _expected_ids(15 * (total_pages - 1))
                and len(ids_last) == last_size
                and timings["page1"] < 2 and timings["last"] < 2
                and "idx_loans_returned_on_due_on" in plan_text
                and mem.status_code == 200
                and spot_balance > 0
                and spot_name in mem_text
                and balance_text in mem_text
            )
            return ok, (
                f"overdue_total={expected_total} pages={total_pages} "
                f"pager1={pager1} pager_last={pager_last} "
                f"page1_ids_match={ids1 == _expected_ids(0)} "
                f"last_size={len(ids_last)} (expected {last_size}) "
                f"timings={ {k: round(v, 3) for k, v in timings.items()} } "
                f"(each <2s) plan={plan_text} "
                f"member={spot_member} balance={balance_text} "
                f"shown={balance_text in mem_text}"
            )

        def test_s6_lazy_notifications():
            live = _s6_live_setup()
            probe = sqlite3.connect(
                f"file:{live['path']}?mode=ro", uri=True)
            try:
                before = probe.execute(
                    "SELECT COUNT(*) FROM notifications").fetchone()[0]
                pick = probe.execute(
                    "SELECT member_id FROM loans WHERE member_id > 25 "
                    "AND returned_on IS NULL AND due_on <= "
                    "date('now', 'localtime', '+3 days') "
                    "ORDER BY member_id LIMIT 1").fetchone()[0]
            finally:
                probe.close()
            c, saved = _s6_login_client(
                f"student{pick:04d}", "student123")
            try:
                page = c.get("/notifications")
                page_ok = page.status_code == 200
            finally:
                app_module.app.config["DB_PATH"] = saved
            probe = sqlite3.connect(
                f"file:{live['path']}?mode=ro", uri=True)
            try:
                after_total = probe.execute(
                    "SELECT COUNT(*) FROM notifications").fetchone()[0]
                after_member = probe.execute(
                    "SELECT COUNT(*) FROM notifications "
                    "WHERE member_id = ?", (pick,)).fetchone()[0]
                kinds = [r[0] for r in probe.execute(
                    "SELECT kind FROM notifications WHERE member_id = ? "
                    "ORDER BY id", (pick,))]
            finally:
                probe.close()
            ok = (
                before == 0 and page_ok and after_member > 0
                and after_total == after_member
                and set(kinds) <= {"due_soon", "overdue", "hold_ready",
                                   "hold_expired", "fine_assessed"}
            )
            return ok, (
                f"seeded_notifications={before} member={pick} "
                f"after_for_member={after_member} kinds={kinds} "
                f"page_ok={page_ok}"
            )

        def test_s6_migration_v6_and_indexes():
            from support import SCHEMA_VERSION as _SV
            from support import _run_migrations as _migrate

            six = {
                "idx_loans_returned_on_due_on",
                "idx_loans_member_id_returned_on",
                "idx_holds_book_id_status",
                "idx_holds_member_id_status",
                "idx_fines_member_id",
                "idx_users_role",
            }

            def _idxset(c):
                return {
                    r[0] for r in c.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index' AND tbl_name IN "
                        "('loans', 'holds', 'fines', 'users')")
                }

            conn_v = _make_v3_fixture("s6-v6.db")
            try:
                ensure_support_schema(conn_v)  # real v3 -> v6 state
                for name in sorted(six):
                    conn_v.execute(f"DROP INDEX {name}")
                conn_v.execute("PRAGMA user_version = 5")
                before = _v3_snapshot(conn_v)
                _migrate(conn_v)  # only step 6 runs
                after = _v3_snapshot(conn_v)
                version = conn_v.execute(
                    "PRAGMA user_version").fetchone()[0]
                migrated_set = _idxset(conn_v)
                migration_ok = (
                    _SV == 6 and version == 6 and before == after
                    and six <= migrated_set
                )
            finally:
                conn_v.close()

            # Legacy leg (S4b D-S4b-7 lesson): a narrow-CHECK copies
            # table rebuilt during the same ensure that stamps v6
            # must keep EVERY index -- including a pre-existing
            # custom one (generic preservation, not enumeration).
            legacy = sqlite3.connect(":memory:", isolation_level=None)
            try:
                legacy.executescript(
                    """
                    CREATE TABLE books (id INTEGER PRIMARY KEY,
                        title TEXT NOT NULL, author TEXT NOT NULL,
                        isbn TEXT NOT NULL UNIQUE, category TEXT NOT NULL);
                    CREATE TABLE copies (id INTEGER PRIMARY KEY,
                        book_id INTEGER NOT NULL REFERENCES books(id)
                            ON DELETE CASCADE,
                        accession_no TEXT NOT NULL UNIQUE,
                        status TEXT NOT NULL CHECK (status IN
                            ('available', 'on_loan')));
                    CREATE TABLE members (id INTEGER PRIMARY KEY,
                        name TEXT NOT NULL, course TEXT NOT NULL,
                        year_level INTEGER NOT NULL
                            CHECK (year_level BETWEEN 1 AND 4));
                    CREATE TABLE loans (id INTEGER PRIMARY KEY,
                        copy_id INTEGER NOT NULL REFERENCES copies(id),
                        member_id INTEGER NOT NULL
                            REFERENCES members(id),
                        borrowed_on TEXT NOT NULL, due_on TEXT NOT NULL,
                        returned_on TEXT,
                        CHECK (due_on >= borrowed_on),
                        CHECK (returned_on IS NULL
                            OR returned_on >= borrowed_on));
                    CREATE TABLE settings (key TEXT PRIMARY KEY,
                        value TEXT NOT NULL);
                    CREATE TABLE users (id INTEGER PRIMARY KEY,
                        username TEXT NOT NULL UNIQUE,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL CHECK (role IN
                            ('student', 'librarian')),
                        member_id INTEGER REFERENCES members(id)
                            ON DELETE SET NULL,
                        display_name TEXT NOT NULL);
                    CREATE TABLE holds (id INTEGER PRIMARY KEY,
                        member_id INTEGER NOT NULL
                            REFERENCES members(id),
                        book_id INTEGER NOT NULL REFERENCES books(id),
                        copy_id INTEGER REFERENCES copies(id),
                        status TEXT NOT NULL CHECK (status IN
                            ('queued', 'ready', 'fulfilled', 'expired',
                             'cancelled')),
                        placed_on TEXT NOT NULL, ready_on TEXT,
                        expires_on TEXT);
                    CREATE TABLE fines (id INTEGER PRIMARY KEY,
                        loan_id INTEGER NOT NULL UNIQUE
                            REFERENCES loans(id) ON DELETE CASCADE,
                        member_id INTEGER NOT NULL
                            REFERENCES members(id) ON DELETE CASCADE,
                        assessed_cents INTEGER NOT NULL
                            CHECK (assessed_cents > 0),
                        rate_cents INTEGER NOT NULL
                            CHECK (rate_cents > 0),
                        billable_days INTEGER NOT NULL
                            CHECK (billable_days > 0),
                        assessed_on TEXT NOT NULL);
                    CREATE TABLE fine_transactions (
                        id INTEGER PRIMARY KEY,
                        fine_id INTEGER NOT NULL REFERENCES fines(id)
                            ON DELETE CASCADE,
                        kind TEXT NOT NULL CHECK (kind IN
                            ('payment', 'waiver')),
                        amount_cents INTEGER NOT NULL
                            CHECK (amount_cents > 0),
                        created_on TEXT NOT NULL);
                    CREATE INDEX idx_copies_legacy_extra
                        ON copies(accession_no);
                    INSERT INTO books VALUES (1, 'Legacy Title',
                        'Legacy Author', '978-legacy', 'LegacyCat');
                    INSERT INTO copies VALUES (1, 1, 'A0001', 'available');
                    INSERT INTO copies VALUES (2, 1, 'A0002', 'on_loan');
                    INSERT INTO members VALUES (1, 'Legacy Member',
                        'BS Legacy', 2);
                    INSERT INTO loans VALUES (1, 2, 1, '2026-01-01',
                        '2026-01-15', '2026-01-20');
                    INSERT INTO settings VALUES
                        ('fine_per_day', '7.50');
                    INSERT INTO users VALUES (1, 'librarian', 'hash-sentinel',
                        'librarian', NULL, 'Elena Vargas');
                    INSERT INTO holds VALUES (1, 1, 1, NULL, 'queued',
                        '2026-01-01', NULL, NULL);
                    INSERT INTO fines VALUES (1, 1, 1, 250, 50, 5,
                        '2026-01-20');
                    INSERT INTO fine_transactions VALUES
                        (1, 1, 'payment', 100, '2026-01-21');
                    """
                )
                ensure_support_schema(legacy)
                legacy_indexes = {
                    r[0] for r in legacy.execute(
                        "SELECT name FROM sqlite_master "
                        "WHERE type = 'index'")
                }
                legacy_version = legacy.execute(
                    "PRAGMA user_version").fetchone()[0]
                legacy_rows = (
                    legacy.execute(
                        "SELECT id, book_id, accession_no, status "
                        "FROM copies ORDER BY id").fetchall(),
                    legacy.execute(
                        "SELECT * FROM loans ORDER BY id").fetchall(),
                    legacy.execute(
                        "SELECT COUNT(*) FROM holds").fetchone()[0],
                    legacy.execute(
                        "SELECT COUNT(*) FROM fines").fetchone()[0],
                    legacy.execute(
                        "SELECT value FROM settings "
                        "WHERE key = 'fine_per_day'").fetchone()[0],
                )
                expected_every = six | {
                    "idx_books_category", "idx_books_author",
                    "idx_copies_book_id", "idx_copies_status",
                    "idx_copies_book_id_status", "idx_copies_legacy_extra",
                    "idx_loans_member_id", "idx_loans_returned_on",
                    "idx_loans_one_active_per_copy",
                    "idx_holds_book_id", "idx_holds_member_id",
                    "idx_holds_copy_id",
                    "idx_fines_member", "idx_fine_tx_fine",
                    "sqlite_autoindex_books_1",
                    "sqlite_autoindex_copies_1",
                    "sqlite_autoindex_fines_1",
                    "sqlite_autoindex_users_1",
                }
                legacy_ok = (
                    legacy_version == _SV
                    and expected_every <= legacy_indexes
                    and legacy_rows[0] == [(1, 1, "A0001", "available"),
                                           (2, 1, "A0002", "on_loan")]
                    and legacy_rows[2] == 1 and legacy_rows[3] == 1
                    and legacy_rows[4] == "7.50"
                )
            finally:
                legacy.close()

            small = _s6_small_conn()
            try:
                small_set = _idxset(small)
            finally:
                small.close()
            full_set = _idxset(_s6_setup()["conn"])
            # The v3 fixture starts past migration 2, so it never had
            # that step's three loans indexes (same documented gap as
            # S4b's idx_copies_book_id); both fresh seeds carry them.
            fixture_gap = {
                "idx_loans_member_id", "idx_loans_returned_on",
                "idx_loans_one_active_per_copy",
            }
            ok = (
                migration_ok and legacy_ok
                and small_set == full_set
                and migrated_set == full_set - fixture_gap
            )
            return ok, (
                f"version={version} rows_identical={before == after} "
                f"six_in_migrated={sorted(six & migrated_set)} "
                f"legacy_ok={legacy_ok} "
                f"migrated={sorted(migrated_set)} "
                f"small_fresh={sorted(small_set)} "
                f"full_fresh={sorted(full_set)} "
                f"fresh_sets_equal={small_set == full_set} "
                f"migrated_eq_fresh_minus_fixture_gap="
                f"{migrated_set == full_set - fixture_gap}"
            )

        run_test(
            "PR-S6 FULL circulation counts (loans/holds/fines/copies)",
            test_s6_counts,
        )
        run_test(
            "PR-S6 FULL invariant battery + canonical byte-identity",
            test_s6_invariants,
        )
        run_test(
            "PR-S6 fines recomputed from loans/settings independently",
            test_s6_fines_recomputed,
        )
        run_test(
            "PR-S6 reports recomputed (overdue + top-5) on live build",
            test_s6_reports_recomputed,
        )
        run_test(
            "PR-S6 circulation overdue filter timed/paged + member balance",
            test_s6_circulation_overdue_and_member,
        )
        run_test(
            "PR-S6 lazy notifications generated for a generated member",
            test_s6_lazy_notifications,
        )
        run_test(
            "PR-S6 migration v6 + legacy index preservation + fresh sets",
            test_s6_migration_v6_and_indexes,
        )

        # ------------------------------------------------------------------
        # PR-S7a: Insights renders a bounded, labelled slice (Decision 9).
        # Every expectation here is recomputed from the raw tables with plain
        # Python -- no libdesk_math call and no app helper. The seam is
        # app_module.insights_data (the caller helper /insights renders) plus
        # the HTML the route itself emits, so a payload that never reaches the
        # page cannot pass.
        # ------------------------------------------------------------------
        _s7a_caps = {
            "members": app_module.INSIGHTS_MEMBER_SLICE,
            "books": app_module.INSIGHTS_BOOK_SLICE,
            "authors": app_module.INSIGHTS_AUTHOR_CAP,
        }

        def _s7a_like(term: str) -> str:
            # The escaped-LIKE rule, restated here so the check owns it.
            return "%" + (
                term.replace("\\", "\\\\")
                .replace("%", "\\%")
                .replace("_", "\\_")
            ) + "%"

        def _s7a_where(columns, term):
            if not term:
                return "", []
            like = _s7a_like(term)
            return (
                " WHERE " + " OR ".join(
                    f"{column} LIKE ? ESCAPE '\\'" for column in columns
                ),
                [like] * len(columns),
            )

        def _s7a_expect(conn, member_q="", book_q=""):
            """Independent slice ids, totals and every view's expected data."""
            mwhere, mparams = _s7a_where(["name"], member_q)
            bwhere, bparams = _s7a_where(["title", "author"], book_q)
            members = [r[0] for r in conn.execute(
                "SELECT id FROM members" + mwhere + " ORDER BY id LIMIT ?",
                [*mparams, _s7a_caps["members"]])]
            books = [r[0] for r in conn.execute(
                "SELECT id FROM books" + bwhere + " ORDER BY id LIMIT ?",
                [*bparams, _s7a_caps["books"]])]
            titles = {r[0]: r[1] for r in conn.execute(
                "SELECT id, title FROM books")}
            totals = {
                "members": conn.execute(
                    "SELECT COUNT(*) FROM members").fetchone()[0],
                "books": conn.execute("SELECT COUNT(*) FROM books").fetchone()[0],
                "authors": conn.execute(
                    "SELECT COUNT(DISTINCT author) FROM books").fetchone()[0],
                "copies": conn.execute(
                    "SELECT COUNT(*) FROM copies").fetchone()[0],
                "members_matched": conn.execute(
                    "SELECT COUNT(*) FROM members" + mwhere,
                    mparams).fetchone()[0],
                "books_matched": conn.execute(
                    "SELECT COUNT(*) FROM books" + bwhere,
                    bparams).fetchone()[0],
            }
            marks = ",".join("?" * len(books))
            member_marks = ",".join("?" * len(members))
            active = {(r[0], r[1]) for r in conn.execute(
                "SELECT DISTINCT l.member_id, c.book_id FROM loans l "
                "JOIN copies c ON c.id = l.copy_id WHERE l.returned_on IS NULL "
                f"AND c.book_id IN ({marks}) AND l.member_id IN ({member_marks})",
                [*books, *members])} if books and members else set()
            grid = [[1 if (member, book) in active else 0 for book in books]
                    for member in members]
            # Reader connections: the math core scans one column per reader,
            # so the reachable width of the slice is min(members, books).
            width = min(len(members), len(books))
            co = [[1 if any(grid[i][k] and grid[j][k] for k in range(width))
                   else 0 for j in range(len(members))]
                  for i in range(len(members))]
            # Demand vs free copies, per sliced title.
            demand = {r[0]: r[1] for r in conn.execute(
                "SELECT c.book_id, COUNT(DISTINCT l.member_id) FROM loans l "
                "JOIN copies c ON c.id = l.copy_id "
                f"WHERE c.book_id IN ({marks}) GROUP BY c.book_id", books,
            )} if books else {}
            free = {r[0]: r[1] for r in conn.execute(
                "SELECT book_id, COUNT(*) FROM copies WHERE status = 'available' "
                f"AND book_id IN ({marks}) GROUP BY book_id", books,
            )} if books else {}
            cases = sorted(
                ((book, demand.get(book, 0), free.get(book, 0)) for book in books),
                key=lambda row: (-(row[1] - row[2]), titles[row[0]]))
            cases = [
                {"book_id": book, "demand": want, "available": have,
                 "shortfall": want - have}
                for book, want, have in cases if want > have
            ]
            slice_copies = conn.execute(
                f"SELECT COUNT(*) FROM copies WHERE book_id IN ({marks})",
                books).fetchone()[0] if books else 0
            # Author closure: capped author set, then reachability (>=1 edge).
            # The cap rule picks by name (COLLATE NOCASE), but the math core
            # re-reads its temp table ORDER BY author (BINARY), so sort the
            # selected set that way before comparing node for node.
            authors = sorted(r[0] for r in conn.execute(
                "SELECT DISTINCT author FROM books" + bwhere
                + " ORDER BY author COLLATE NOCASE, author LIMIT ?",
                [*bparams, _s7a_caps["authors"]]))
            author_marks = ",".join("?" * len(authors))
            member_authors = {}
            if authors:
                for member_id, author in conn.execute(
                    "SELECT DISTINCT l.member_id, b.author FROM loans l "
                    "JOIN copies c ON c.id = l.copy_id "
                    "JOIN books b ON b.id = c.book_id "
                    f"WHERE b.author IN ({author_marks})", authors,
                ):
                    member_authors.setdefault(member_id, set()).add(author)
            index = {author: position for position, author in enumerate(authors)}
            edges = [set() for _ in authors]
            for borrowed in member_authors.values():
                for first in borrowed:
                    for second in borrowed:
                        edges[index[first]].add(index[second])
            closure = []
            for start in range(len(authors)):
                seen = set(edges[start])          # a path needs >= 1 edge
                stack = list(seen)
                while stack:
                    node = stack.pop()
                    for neighbour in edges[node]:
                        if neighbour not in seen:
                            seen.add(neighbour)
                            stack.append(neighbour)
                closure.append([1 if j in seen else 0 for j in range(len(authors))])
            direct = sum(len(row) for row in edges)
            new_pairs = sorted(
                (authors[i], authors[j]) for i in range(len(authors))
                for j in range(i + 1, len(authors))
                if closure[i][j] and j not in edges[i])
            return {
                "members": members, "books": books, "totals": totals,
                "grid": grid, "co": co, "width": width, "cases": cases,
                "slice_copies": slice_copies, "authors": authors,
                "closure": closure, "direct_ones": direct,
                "closure_ones": sum(map(sum, closure)),
                "new_pairs": new_pairs,
            }

        def _s7a_payload(conn, member_q="", book_q="", timings=None):
            try:
                return app_module.insights_data(
                    conn, member_q, book_q, timings=timings)
            finally:
                # Always drop the shadow, even when a view raises: the shared
                # FULL connection is reused by the records that follow.
                app_module._insights_drop_temp(conn)

        def _s7a_payload_matches(data, expect):
            """Compare every scoped view against the independent expectation."""
            problems = []
            if data["relation"]["matrix"] != expect["grid"]:
                problems.append("grid")
            if [row["id"] for row in data["relation"]["members"]] != expect["members"]:
                problems.append("grid_members")
            if [row["id"] for row in data["relation"]["books"]] != expect["books"]:
                problems.append("grid_books")
            if data["co_relation"]["matrix"] != expect["co"]:
                problems.append("connections")
            view_cases = [
                {"book_id": case["book_id"], "demand": case["demand"],
                 "available": case["available"], "shortfall": case["shortfall"]}
                for case in data["shortage"]["cases"]
            ]
            if view_cases != expect["cases"]:
                problems.append("demand")
            if data["product"]["copy_count"] != expect["slice_copies"]:
                problems.append("state_space")
            if data["closure"]["authors"] != expect["authors"]:
                problems.append("closure_authors")
            if data["closure"]["closure"] != expect["closure"]:
                problems.append("closure")
            if data["closure"]["original_ones"] != expect["direct_ones"]:
                problems.append("closure_direct")
            if data["closure"]["closure_ones"] != expect["closure_ones"]:
                problems.append("closure_ones")
            if [(pair["a"], pair["b"]) for pair in data["closure"]["new_pairs"]] \
                    != expect["new_pairs"]:
                problems.append("closure_new_pairs")
            return problems

        def test_s7a_full_timings():
            import time as _time

            conn = _full_setup()["conn"]
            timings = {}
            started = _time.perf_counter()
            _s7a_payload(conn, timings=timings)
            total = _time.perf_counter() - started
            c, saved = _full_login_client()
            try:
                t0 = _time.perf_counter()
                page = c.get("/insights")
                page_secs = _time.perf_counter() - t0
            finally:
                app_module.app.config["DB_PATH"] = saved
            views = ("grid", "connections", "state_space", "demand", "closure")
            missing = [view for view in views if view not in timings]
            ok = (
                page.status_code == 200
                and not missing
                and page_secs < 3.0
                and total < 3.0
                and all(timings[view] < 3.0 for view in views)
            )
            shown = ", ".join(f"{view} {timings.get(view, 0):.3f}s"
                              for view in views)
            return ok, (
                f"page {page_secs:.3f}s HTTP {page.status_code} payload "
                f"{total:.3f}s | {shown} | missing={missing} (budget 3.0s)"
            )

        def test_s7a_scope_labels():
            conn = _full_setup()["conn"]
            expect = _s7a_expect(conn)
            data = _s7a_payload(conn)
            totals = expect["totals"]
            members_label = f"{totals['members']:,} members"
            books_label = f"{totals['books']:,} books"
            authors_label = f"{totals['authors']:,} authors"
            copies_label = f"{totals['copies']:,} copies"
            c, saved = _full_login_client()
            try:
                page = c.get("/insights")
                html = " ".join(page.get_data(as_text=True).split())
            finally:
                app_module.app.config["DB_PATH"] = saved
            labels = {
                "banner": f"Showing {len(expect['members'])} of {members_label}",
                "banner_books": f"{len(expect['books'])} of {books_label}",
                "grid": f"Showing {len(expect['members'])} of {members_label}",
                "connections": (
                    f"Showing {len(expect['members'])} of {members_label} —"),
                "connections_scan": (
                    f"reads the first {expect['width']} of those "
                    f"{len(expect['books'])} titles"),
                "demand": (
                    f"Showing demand for {len(expect['books'])} of {books_label}"),
                "state_space": (
                    f"Copies of {len(expect['books'])} of {books_label}: "
                    f"{expect['slice_copies']} of {copies_label} in the "
                    "library"),
                "closure": (
                    f"Showing {len(expect['authors'])} of {authors_label}"),
                "closure_cap": (
                    f"the cap is {_s7a_caps['authors']}"),
                "scope_hint": "narrow with search",
                "mappings": "Whole library, not the slice",
            }
            if expect["cases"]:
                # The template prints this clause only when a shortage exists.
                labels["demand_top"] = (
                    f"Top {min(7, len(expect['cases']))} of "
                    f"{len(expect['cases'])} short titles are listed below")
            missing = [name for name, text in labels.items() if text not in html]
            # Totals must be the real table counts, and nothing generic.
            ok = (
                page.status_code == 200
                and not missing
                and "Showing 0 of" not in html
                and data["scope"]["members_total"] == totals["members"]
                and data["scope"]["books_total"] == totals["books"]
                and data["scope"]["authors_total"] == totals["authors"]
                and data["scope"]["copies_total"] == totals["copies"]
                and data["scope"]["members_shown"] == len(expect["members"])
                and data["scope"]["books_shown"] == len(expect["books"])
            )
            return ok, (
                f"HTTP {page.status_code} labels={len(labels) - len(missing)}/"
                f"{len(labels)} missing={missing} totals="
                f"{data['scope']['members_total']}/{data['scope']['books_total']}"
                f" authors={data['scope']['authors_total']} copies="
                f"{data['scope']['copies_total']}"
            )

        def test_s7a_search_narrowing():
            conn = _full_setup()["conn"]
            # A surname that matches fewer than the cap, found by SQL alone.
            surname, matches = "", 0
            for (name,) in conn.execute(
                    "SELECT name FROM members ORDER BY id LIMIT 200"):
                token = name.split()[-1]
                if not token.isalpha() or len(token) < 3:
                    continue
                count = conn.execute(
                    "SELECT COUNT(*) FROM members WHERE name LIKE ? ESCAPE '\\'",
                    (_s7a_like(token),)).fetchone()[0]
                if 1 <= count < _s7a_caps["members"]:
                    surname, matches = token, count
                    break
            book_term, book_matches = "", 0
            for (title,) in conn.execute(
                    "SELECT title FROM books ORDER BY id LIMIT 300"):
                token = title.split()[0].strip(".,:;'\"")
                if not token.isalpha() or len(token) < 5:
                    continue
                count = conn.execute(
                    "SELECT COUNT(*) FROM books WHERE title LIKE ? ESCAPE '\\' "
                    "OR author LIKE ? ESCAPE '\\'",
                    (_s7a_like(token),) * 2).fetchone()[0]
                if 1 <= count < _s7a_caps["books"]:
                    book_term, book_matches = token, count
                    break
            c, saved = _full_login_client()
            try:
                member_page = c.get(f"/insights?member_q={surname}")
                book_page = c.get(f"/insights?book_q={book_term}")
                both_page = c.get(
                    f"/insights?member_q={surname}&book_q={book_term}")
                member_html = member_page.get_data(as_text=True)
                book_html = book_page.get_data(as_text=True)
                both_html = " ".join(
                    both_page.get_data(as_text=True).split())
            finally:
                app_module.app.config["DB_PATH"] = saved
            member_scope = _s7a_payload(conn, member_q=surname)["scope"]
            book_scope = _s7a_payload(conn, book_q=book_term)["scope"]
            both_scope = _s7a_payload(
                conn, member_q=surname, book_q=book_term)["scope"]
            # Independent author count for the book_q page's closure label.
            book_authors_matched = conn.execute(
                "SELECT COUNT(DISTINCT author) FROM books"
                + _s7a_where(["title", "author"], book_term)[0],
                _s7a_where(["title", "author"], book_term)[1],
            ).fetchone()[0]
            # Intersection: members that match the surname AND books that
            # match the term, each capped -- recomputed by SQL here.
            both_expect = _s7a_expect(conn, surname, book_term)
            problems = (
                _s7a_payload_matches(
                    _s7a_payload(conn, member_q=surname),
                    _s7a_expect(conn, surname))
                + _s7a_payload_matches(
                    _s7a_payload(conn, book_q=book_term),
                    _s7a_expect(conn, book_q=book_term))
                + _s7a_payload_matches(
                    _s7a_payload(conn, member_q=surname, book_q=book_term),
                    both_expect)
            )
            ok = (
                member_page.status_code == 200
                and book_page.status_code == 200
                and both_page.status_code == 200
                and surname != "" and book_term != ""
                and member_scope["members_shown"] == min(
                    matches, _s7a_caps["members"])
                and member_scope["members_matched"] == matches
                and member_scope["books_shown"] == len(_s7a_expect(
                    conn, member_q=surname)["books"])
                and book_scope["books_shown"] == min(
                    book_matches, _s7a_caps["books"])
                and book_scope["books_matched"] == book_matches
                and both_scope["members_shown"] == member_scope["members_shown"]
                and both_scope["books_shown"] == book_scope["books_shown"]
                and not problems
                and f'value="{surname}"' in member_html
                and f'value="{book_term}"' in book_html
                and f'value="{surname}"' in both_html
                and f'value="{book_term}"' in both_html
                and f"({matches} match" in " ".join(member_html.split())
                and f"({book_matches} match" in " ".join(book_html.split())
                and f"authors ({book_authors_matched} match" in " ".join(
                    book_html.split())
                and book_authors_matched == book_scope["authors_matched"]
                and f"Showing {both_scope['members_shown']} of" in both_html
            )
            reflected = f'value="{surname}"' in member_html
            return ok, (
                f"member_q={surname!r} {member_scope['members_shown']} of "
                f"{member_scope['members_total']} (SQL count {matches}) | "
                f"book_q={book_term!r} {book_scope['books_shown']} of "
                f"{book_scope['books_total']} (SQL count {book_matches}) | "
                f"combined {both_scope['members_shown']}x"
                f"{both_scope['books_shown']} | mismatches={problems} | "
                f"params reflected={reflected}"
            )

        def test_s7a_brute_force_default_slice():
            conn = _full_setup()["conn"]
            expect = _s7a_expect(conn)
            timings = {}
            data = _s7a_payload(conn, timings=timings)
            problems = _s7a_payload_matches(data, expect)
            c, saved = _full_login_client()
            try:
                html = " ".join(
                    c.get("/insights").get_data(as_text=True).split())
            finally:
                app_module.app.config["DB_PATH"] = saved
            # The page must carry the same numbers the payload computed.
            ones = sum(map(sum, expect["grid"]))
            off_diagonal = sum(
                1 for i in range(len(expect["members"]))
                for j in range(len(expect["members"]))
                if i != j and expect["co"][i][j])
            html_bound = (
                f'<span class="badge navy">{ones} of '
                f'{len(expect["members"]) * len(expect["books"])}</span>' in html
                and f"{off_diagonal} between different readers" in html
                and f"<strong>{len(expect['cases'])}</strong>" in html
                and f"<strong>{expect['slice_copies'] * len(dm.LOAN_LENGTH_DAYS)}"
                f"</strong>" in html
            )
            ok = (
                not problems
                and len(expect["members"]) == _s7a_caps["members"]
                and len(expect["books"]) == _s7a_caps["books"]
                and len(expect["authors"]) == _s7a_caps["authors"]
                and expect["width"] == _s7a_caps["books"]
                and html_bound
            )
            return ok, (
                f"default slice {len(expect['members'])}x{len(expect['books'])}"
                f" grid ones={ones} connections={off_diagonal} demand_cases="
                f"{len(expect['cases'])} closure nodes={len(expect['authors'])} "
                f"ones={expect['closure_ones']} new_pairs="
                f"{len(expect['new_pairs'])} copies={expect['slice_copies']} | "
                f"mismatches={problems} html_bound={html_bound}"
            )

        def test_s7a_brute_force_narrowed_slice():
            conn = _full_setup()["conn"]
            term = conn.execute(
                "SELECT title FROM books WHERE id = 5000").fetchone()[0]
            term = term.split()[0].strip(".,:;'\"") or term
            member_term = conn.execute(
                "SELECT name FROM members WHERE id = 700").fetchone()[0]
            member_term = member_term.split()[-1]
            detail, reduced, problems = [], False, []
            for member_q, book_q in ((member_term, term), ("", term),
                                     (member_term, "")):
                expect = _s7a_expect(conn, member_q, book_q)
                data = _s7a_payload(conn, member_q, book_q)
                found = _s7a_payload_matches(data, expect)
                problems.extend(f"{member_q!r}/{book_q!r}:{name}"
                                for name in found)
                if (len(expect["members"]) < _s7a_caps["members"]
                        or len(expect["books"]) < _s7a_caps["books"]):
                    reduced = True
                detail.append(
                    f"{member_q!r}/{book_q!r} "
                    f"{len(expect['members'])}x{len(expect['books'])} "
                    f"width={expect['width']} nodes={len(expect['authors'])} "
                    f"cases={len(expect['cases'])}")
            return (
                not problems and reduced,
                "independently recomputed on narrowed slices: "
                + " | ".join(detail) + f" | mismatches={problems} "
                f"reduced={reduced}",
            )

        run_test(
            "PR-S7a FULL insights scoped: every view under 3s",
            test_s7a_full_timings,
        )
        run_test(
            "PR-S7a scope labels show real totals on every view",
            test_s7a_scope_labels,
        )
        run_test(
            "PR-S7a member_q/book_q narrowing vs independent SQL",
            test_s7a_search_narrowing,
        )
        run_test(
            "PR-S7a default slice equals brute-force recomputation",
            test_s7a_brute_force_default_slice,
        )
        run_test(
            "PR-S7a narrowed slices equal brute-force recomputation",
            test_s7a_brute_force_narrowed_slice,
        )

        # ------------------------------------------------------------------
        # PR-S7b: member-detail ready-to-borrow + recommendations are
        # SQL-filtered, policy-excluded in SQL and paged 15 rows at a time
        # (Decision 9). Every expectation below is recomputed from the raw
        # tables in plain Python; the page's data-* markers are the only
        # seam, so a payload that never reaches the HTML cannot pass.
        # ------------------------------------------------------------------
        _S7B_PAGE = 15
        _s7b_small = {}

        def _s7b_context(source):
            ctx = {
                "members": [r[0] for r in source.execute(
                    "SELECT id FROM members ORDER BY id")],
                "order": [r[0] for r in source.execute(
                    "SELECT id FROM books "
                    "ORDER BY title COLLATE NOCASE, id")],
                "available": {r[0] for r in source.execute(
                    "SELECT DISTINCT book_id FROM copies "
                    "WHERE status = 'available'")},
                "loan_counts": dict(source.execute(
                    "SELECT c.book_id, COUNT(*) FROM loans l "
                    "JOIN copies c ON c.id = l.copy_id "
                    "GROUP BY c.book_id")),
            }
            ctx["rank"] = {bid: i for i, bid in enumerate(ctx["order"])}
            active = source.execute(
                "SELECT l.member_id, c.book_id FROM loans l "
                "JOIN copies c ON c.id = l.copy_id "
                "WHERE l.returned_on IS NULL").fetchall()
            ctx["active_by_member"] = {}
            ctx["active_by_book"] = {}
            for mid, bid in active:
                ctx["active_by_member"].setdefault(mid, []).append(bid)
                ctx["active_by_book"].setdefault(bid, []).append(mid)
            ctx["read"] = {}
            for mid, bid in source.execute(
                "SELECT DISTINCT l.member_id, c.book_id FROM loans l "
                "JOIN copies c ON c.id = l.copy_id"
            ):
                ctx["read"].setdefault(mid, set()).add(bid)
            return ctx

        def _s7b_held(ctx, member_id):
            return set(ctx["active_by_member"].get(member_id, []))

        def _s7b_ready_ids(ctx, member_id):
            held = _s7b_held(ctx, member_id)
            return [bid for bid in ctx["order"]
                    if bid in ctx["available"] and bid not in held]

        def _s7b_peer_ids(ctx, member_id):
            mine = _s7b_held(ctx, member_id)
            read = ctx["read"].get(member_id, set())
            peers = set()
            for bid in mine:
                peers.update(
                    mid for mid in ctx["active_by_book"].get(bid, [])
                    if mid != member_id)
            scores = {}
            for peer in peers:
                for bid in ctx["active_by_member"].get(peer, []):
                    if bid in read or bid not in ctx["available"]:
                        continue
                    scores[bid] = scores.get(bid, 0) + 1
            return sorted(
                scores, key=lambda bid: (-scores[bid], ctx["rank"][bid]))

        def _s7b_popular_ids(ctx, member_id):
            read = ctx["read"].get(member_id, set())
            pool = [bid for bid in ctx["order"]
                    if bid in ctx["available"] and bid not in read]
            return sorted(
                pool,
                key=lambda bid: (
                    -ctx["loan_counts"].get(bid, 0), ctx["rank"][bid]))

        def _s7b_ids(html, marker):
            return [int(value) for value in re.findall(
                rf'data-{marker}="(\d+)"', html)]

        def _s7b_pager(html, label):
            match = re.search(
                r'aria-label="' + re.escape(label)
                + r'".*?Page (\d+) of (\d+) . (\d+) total', html, re.S)
            return (tuple(int(match.group(i)) for i in (1, 2, 3))
                    if match else None)

        def _s7b_full_member(ctx):
            return next(
                (mid for mid in ctx["members"]
                 if mid >= 26 and _s7b_held(ctx, mid)), None)

        def test_s7b_full_ready_to_borrow():
            import time as _time

            ctx = _s7b_context(_s6_live_setup()["conn"])
            member_id = _s7b_full_member(ctx)
            if member_id is None:
                return False, "no generated member with an active loan"
            expected = _s7b_ready_ids(ctx, member_id)
            pages = -(-len(expected) // _S7B_PAGE)
            c, saved = _s6_login_client()
            try:
                started = _time.perf_counter()
                first = c.get(f"/members/{member_id}")
                first_secs = _time.perf_counter() - started
                first_html = first.get_data(as_text=True)
                started = _time.perf_counter()
                last = c.get(f"/members/{member_id}?ready_page={pages}")
                last_secs = _time.perf_counter() - started
                last_html = last.get_data(as_text=True)
                visited = []
                for page in range(1, min(3, pages) + 1):
                    visited.extend(_s7b_ids(
                        c.get(f"/members/{member_id}?ready_page={page}")
                        .get_data(as_text=True), "eligible-book"))
            finally:
                app_module.app.config["DB_PATH"] = saved
            page1 = _s7b_ids(first_html, "eligible-book")
            last_ids = _s7b_ids(last_html, "eligible-book")
            pager = _s7b_pager(first_html, "Ready to borrow pages")
            prefix = expected[:len(visited)]
            ok = (
                first.status_code == 200
                and last.status_code == 200
                and first_secs < 2.0
                and last_secs < 2.0
                and len(expected) > _S7B_PAGE * 3
                and pager == (1, pages, len(expected))
                and page1 == expected[:_S7B_PAGE]
                and last_ids == expected[_S7B_PAGE * (pages - 1):]
                and visited == prefix
                and len(set(visited)) == len(visited)
            )
            return ok, (
                f"M{member_id} candidates={len(expected)} pages={pages} "
                f"page1={first_secs:.3f}s ({len(page1)} rows) last="
                f"{last_secs:.3f}s ({len(last_ids)} rows) pager={pager} "
                f"page-through {len(visited)} ids exact={visited == prefix} "
                f"| budget 2.0s"
            )

        def test_s7b_full_recommendations():
            import time as _time

            ctx = _s7b_context(_s6_live_setup()["conn"])
            member_id = _s7b_full_member(ctx)
            member_peers = _s7b_peer_ids(ctx, member_id)
            basis = "peers" if member_peers else "popular"
            expected = (
                member_peers if member_peers
                else _s7b_popular_ids(ctx, member_id))
            pages = -(-len(expected) // _S7B_PAGE)
            peers_member = next(
                (mid for mid in ctx["members"]
                 if mid >= 26 and _s7b_peer_ids(ctx, mid)), None)
            peers_expected = (
                _s7b_peer_ids(ctx, peers_member)
                if peers_member is not None else [])
            peers_pages = -(-len(peers_expected) // _S7B_PAGE)
            # A fallback-basis member carries the multi-page pool (the
            # co-borrower pool is small by construction).
            deep_member = next(
                (mid for mid in ctx["members"]
                 if mid >= 26 and not _s7b_peer_ids(ctx, mid)), None)
            deep_expected = (
                _s7b_popular_ids(ctx, deep_member)
                if deep_member is not None else [])
            deep_pages = -(-len(deep_expected) // _S7B_PAGE)
            c, saved = _s6_login_client()
            try:
                started = _time.perf_counter()
                first = c.get(f"/members/{member_id}")
                first_secs = _time.perf_counter() - started
                first_html = first.get_data(as_text=True)
                started = _time.perf_counter()
                last = c.get(f"/members/{member_id}?rec_page={pages}")
                last_secs = _time.perf_counter() - started
                last_html = last.get_data(as_text=True)
                deep_visited = []
                for page in range(1, min(3, deep_pages) + 1):
                    deep_visited.extend(_s7b_ids(
                        c.get(f"/members/{deep_member}?rec_page={page}")
                        .get_data(as_text=True), "rec-book"))
                started = _time.perf_counter()
                deep_last = c.get(
                    f"/members/{deep_member}?rec_page={deep_pages}")
                deep_last_secs = _time.perf_counter() - started
                deep_last_html = deep_last.get_data(as_text=True)
                peers_first = (
                    c.get(f"/members/{peers_member}").get_data(as_text=True)
                    if peers_member is not None else "")
                peers_last = (
                    c.get(f"/members/{peers_member}?rec_page={peers_pages}")
                    .get_data(as_text=True)
                    if peers_member is not None else "")
            finally:
                app_module.app.config["DB_PATH"] = saved
            page1 = _s7b_ids(first_html, "rec-book")
            pager = _s7b_pager(first_html, "Recommendation pages")
            basis_label = (
                "Books held by readers who share this member's titles."
                if basis == "peers"
                else "popular across the library right now")
            deep_prefix = deep_expected[:len(deep_visited)]
            deep_ok = (
                deep_member is not None
                and deep_pages > 3
                and _s7b_pager(deep_last_html, "Recommendation pages")
                == (deep_pages, deep_pages, len(deep_expected))
                and deep_visited == deep_prefix
                and len(set(deep_visited)) == len(deep_visited)
                and _s7b_ids(deep_last_html, "rec-book")
                == deep_expected[_S7B_PAGE * (deep_pages - 1):]
                and deep_last_secs < 2.0
                and "popular across the library right now"
                in " ".join(deep_last_html.split())
            )
            peers_ok = (
                peers_member is not None
                and _s7b_ids(peers_first, "rec-book")
                == peers_expected[:_S7B_PAGE]
                and _s7b_ids(peers_last, "rec-book")
                == peers_expected[_S7B_PAGE * (peers_pages - 1):]
                and _s7b_pager(peers_first, "Recommendation pages")
                == (1, peers_pages, len(peers_expected))
                and "Books held by readers who share this member's titles."
                in " ".join(peers_first.split())
            )
            ok = (
                first.status_code == 200
                and last.status_code == 200
                and first_secs < 2.0
                and last_secs < 2.0
                and pager == (1, pages, len(expected))
                and page1 == expected[:_S7B_PAGE]
                and _s7b_ids(last_html, "rec-book")
                == expected[_S7B_PAGE * (pages - 1):]
                and basis_label in " ".join(first_html.split())
                and deep_ok
                and peers_ok
            )
            return ok, (
                f"M{member_id} basis={basis} total={len(expected)} "
                f"pages={pages} page1={first_secs:.3f}s "
                f"({len(page1)} rows) last={last_secs:.3f}s pager={pager} | "
                f"fallback M{deep_member} total={len(deep_expected)} "
                f"pages={deep_pages} thru {len(deep_visited)} ids exact="
                f"{deep_visited == deep_prefix} last={deep_last_secs:.3f}s "
                f"ok={deep_ok} | co-borrower M{peers_member} total="
                f"{len(peers_expected)} pages={peers_pages} exact="
                f"{peers_ok} | budget 2.0s"
            )

        def test_s7b_policy_exclusions():
            ctx = _s7b_context(_s6_live_setup()["conn"])
            conn = _s6_live_setup()["conn"]
            member_id = _s7b_full_member(ctx)
            held = _s7b_held(ctx, member_id)
            unavailable = set(ctx["order"]) - ctx["available"]
            ready = _s7b_ready_ids(ctx, member_id)
            rec = _s7b_peer_ids(ctx, member_id)
            if not rec:
                rec = _s7b_popular_ids(ctx, member_id)
            held_proof = conn.execute(
                "SELECT COUNT(DISTINCT c.book_id) FROM loans l "
                "JOIN copies c ON c.id = l.copy_id "
                "WHERE l.member_id = ? AND l.returned_on IS NULL",
                (member_id,)).fetchone()[0]
            unavailable_proof = all(
                conn.execute(
                    "SELECT COUNT(*) FROM copies WHERE book_id = ? "
                    "AND status = 'available'", (bid,)).fetchone()[0] == 0
                for bid in list(unavailable)[:20])
            c, saved = _s6_login_client()
            try:
                html = c.get(f"/members/{member_id}").get_data(as_text=True)
                blocked_member = conn.execute(
                    "SELECT f.member_id FROM fines f "
                    "GROUP BY f.member_id "
                    "HAVING SUM(f.assessed_cents) > COALESCE((SELECT "
                    "SUM(t.amount_cents) FROM fine_transactions t "
                    "JOIN fines f2 ON f2.id = t.fine_id "
                    "WHERE f2.member_id = f.member_id), 0) "
                    "ORDER BY f.member_id LIMIT 1").fetchone()
                blocked_html = (
                    c.get(f"/members/{blocked_member[0]}")
                    .get_data(as_text=True)
                    if blocked_member else "")
            finally:
                app_module.app.config["DB_PATH"] = saved
            shown_ready = set(_s7b_ids(html, "eligible-book"))
            shown_rec = set(_s7b_ids(html, "rec-book"))
            blocked = " ".join(blocked_html.split())
            blocked_ok = (
                blocked_member is not None
                and "Borrowing is blocked for this member right now"
                in blocked
                and blocked.count("data-eligible-book=") > 0
            )
            excluded = held | unavailable
            ok = (
                held_proof == len(held)
                and len(held) > 0
                and len(unavailable) > 0
                and unavailable_proof
                and not (set(ready) & excluded)
                and not (set(rec) & excluded)
                and not (shown_ready & excluded)
                and not (shown_rec & excluded)
                and blocked_ok
            )
            return ok, (
                f"M{member_id} held={len(held)} (SQL {held_proof}) "
                f"unavailable={len(unavailable)} no-free-copy proof="
                f"{unavailable_proof} | absent from ready SQL/page="
                f"{len(set(ready) & excluded)}/{len(shown_ready & excluded)} "
                f"rec SQL/page={len(set(rec) & excluded)}/"
                f"{len(shown_rec & excluded)} | fine-blocked member "
                f"{blocked_member[0] if blocked_member else None} still "
                f"lists candidates={blocked_ok}"
            )

        def test_s7b_no_silent_truncation():
            ctx = _s7b_context(_s6_live_setup()["conn"])
            member_id = _s7b_full_member(ctx)
            ready = _s7b_ready_ids(ctx, member_id)
            rec = _s7b_peer_ids(ctx, member_id) or _s7b_popular_ids(
                ctx, member_id)
            product = len(ctx["members"]) * len(ctx["order"])
            ready_pages = -(-len(ready) // _S7B_PAGE)
            rec_pages = -(-len(rec) // _S7B_PAGE)
            c, saved = _s6_login_client()
            try:
                html = " ".join(
                    c.get(f"/members/{member_id}")
                    .get_data(as_text=True).split())
                second = _s7b_ids(
                    c.get(f"/members/{member_id}?ready_page=2")
                    .get_data(as_text=True), "eligible-book")
            finally:
                app_module.app.config["DB_PATH"] = saved
            labels = {
                "pairs": f"{len(ready):,} of {product:,} pairs",
                "ready_pager": f"Page 1 of {ready_pages} · "
                               f"{len(ready)} total",
                "rec_pager": f"Page 1 of {rec_pages} · {len(rec)} total",
            }
            missing = [name for name, text in labels.items()
                       if text not in html]
            ok = (
                not missing
                and product == 1500 * len(ctx["order"])
                and len(ready) > _S7B_PAGE
                and len(rec) > _S7B_PAGE
                and ready_pages == -(-len(ready) // _S7B_PAGE)
                and rec_pages == -(-len(rec) // _S7B_PAGE)
                and second == ready[_S7B_PAGE:_S7B_PAGE * 2]
            )
            return ok, (
                f"M{member_id} ready={len(ready)}/{product} pairs "
                f"rec={len(rec)} pages {ready_pages}/{rec_pages} "
                f"labels {len(labels) - len(missing)}/{len(labels)} "
                f"missing={missing} page2 exact="
                f"{second == ready[_S7B_PAGE:_S7B_PAGE * 2]}"
            )

        def _s7b_small_setup():
            if _s7b_small:
                return _s7b_small
            import contextlib as _ctx

            path = Path(temp_dir) / "s7b-small.db"
            saved = {k: os.environ.get(k) for k in _S5_ENV_KEYS}
            try:
                for k in _S5_ENV_KEYS:
                    os.environ.pop(k, None)
                os.environ["LIBDESK_DEV"] = "1"
                with _ctx.redirect_stderr(io.StringIO()):
                    seed.seed_database(
                        path, today=date.today(), verbose=False,
                        scale=seed_data.SMALL,
                    )
            finally:
                for k, value in saved.items():
                    if value is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = value
            conn_small = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            conn_small.row_factory = sqlite3.Row
            _s7b_small.update(path=path, conn=conn_small)
            return _s7b_small

        def _s7b_old_after(source):
            # The pre-change candidate_pairs loop, recreated here so the
            # old behaviour has a test instead of dead code.
            members = [r[0] for r in source.execute(
                "SELECT id FROM members ORDER BY id")]
            titles = [r[0] for r in source.execute(
                "SELECT id FROM books ORDER BY id")]
            active_pairs = {(r[0], r[1]) for r in source.execute(
                "SELECT DISTINCT l.member_id, c.book_id FROM loans l "
                "JOIN copies c ON c.id = l.copy_id "
                "WHERE l.returned_on IS NULL")}
            availability = {}
            for book_id in titles:
                owned = {r[0] for r in source.execute(
                    "SELECT id FROM copies WHERE book_id = ?", (book_id,))}
                busy = {r[0] for r in source.execute(
                    "SELECT id FROM copies WHERE book_id = ? "
                    "AND status != 'available'", (book_id,))}
                availability[book_id] = len(owned - busy)
            after = []
            for member_id in members:
                for book_id in titles:
                    if (member_id, book_id) in active_pairs:
                        continue
                    if availability[book_id] == 0:
                        continue
                    after.append((member_id, book_id))
            return after

        def _s7b_old_recommendations(source, member_id):
            active_books = {row[0] for row in source.execute(
                "SELECT DISTINCT c.book_id FROM loans l "
                "JOIN copies c ON c.id = l.copy_id "
                "WHERE l.member_id = ? AND l.returned_on IS NULL",
                (member_id,))}
            read_books = {row[0] for row in source.execute(
                "SELECT DISTINCT c.book_id FROM loans l "
                "JOIN copies c ON c.id = l.copy_id "
                "WHERE l.member_id = ?", (member_id,))}
            if active_books:
                marks = ", ".join("?" for _ in active_books)
                peer_ids = [row[0] for row in source.execute(
                    "SELECT DISTINCT l.member_id FROM loans l "
                    "JOIN copies c ON c.id = l.copy_id "
                    "WHERE l.returned_on IS NULL AND l.member_id <> ? "
                    f"AND c.book_id IN ({marks})",
                    [member_id, *active_books])]
                if peer_ids:
                    marks = ", ".join("?" for _ in peer_ids)
                    exclude = set(read_books) | set(active_books)
                    ex_marks = ", ".join("?" for _ in exclude)
                    ids = [row[0] for row in source.execute(
                        "SELECT b.id FROM loans l "
                        "JOIN copies c ON c.id = l.copy_id "
                        "JOIN books b ON b.id = c.book_id "
                        "WHERE l.returned_on IS NULL "
                        f"AND l.member_id IN ({marks}) "
                        f"AND b.id NOT IN ({ex_marks}) "
                        "GROUP BY b.id "
                        "HAVING (SELECT COUNT(*) FROM copies c2 "
                        "WHERE c2.book_id = b.id "
                        "AND c2.status = 'available') > 0 "
                        "ORDER BY COUNT(*) DESC, b.title COLLATE NOCASE",
                        [*peer_ids, *exclude])]
                    if ids:
                        return ids, "peers"
            popular = [row[0] for row in source.execute(
                "SELECT b.id FROM books b "
                "LEFT JOIN copies c ON c.book_id = b.id "
                "LEFT JOIN loans l ON l.copy_id = c.id "
                "GROUP BY b.id "
                "ORDER BY COUNT(l.id) DESC, b.title COLLATE NOCASE")]
            available = {row[0] for row in source.execute(
                "SELECT DISTINCT book_id FROM copies WHERE status = 'available'")}
            return [bid for bid in popular
                    if bid not in read_books and bid in available], "popular"

        def test_s7b_small_set_equality():
            s = _s7b_small_setup()
            small_conn = s["conn"]
            saved = app_module.app.config.get("DB_PATH")
            app_module.app.config["DB_PATH"] = str(s["path"])
            problems, summary = [], []
            try:
                c = app_module.app.test_client()
                login_with_csrf(c, "librarian", "library123")
                # The member page is read-only, so expectations read here
                # match every request the loop below makes.
                ctx = _s7b_context(small_conn)
                old_after = _s7b_old_after(small_conn)
                old_ready = {}
                for member_id, book_id in old_after:
                    old_ready.setdefault(member_id, set()).add(book_id)
                for member_id in ctx["members"]:
                    expected = _s7b_ready_ids(ctx, member_id)
                    pages = -(-len(expected) // _S7B_PAGE)
                    seen = []
                    for page in range(1, pages + 1):
                        seen.extend(_s7b_ids(
                            c.get(f"/members/{member_id}?ready_page={page}")
                            .get_data(as_text=True), "eligible-book"))
                    if (set(seen) != old_ready.get(member_id, set())
                            or len(seen) != len(expected)):
                        problems.append(f"ready M{member_id}")
                    old_rec, old_basis = _s7b_old_recommendations(
                        small_conn, member_id)
                    new_rec = _s7b_peer_ids(ctx, member_id)
                    new_basis = "peers"
                    if not new_rec:
                        new_rec = _s7b_popular_ids(ctx, member_id)
                        new_basis = "popular"
                    if set(new_rec) != set(old_rec) or new_basis != old_basis:
                        problems.append(f"rec-set M{member_id}")
                    rec_pages = -(-len(new_rec) // _S7B_PAGE)
                    seen_rec = []
                    for page in range(1, rec_pages + 1):
                        seen_rec.extend(_s7b_ids(
                            c.get(f"/members/{member_id}?rec_page={page}")
                            .get_data(as_text=True), "rec-book"))
                    if (set(seen_rec) != set(old_rec)
                            or len(seen_rec) != len(new_rec)):
                        problems.append(f"rec-page M{member_id}")
                    if len(old_rec) >= 4 and seen_rec[:4] != old_rec[:4]:
                        problems.append(f"rec-order M{member_id}")
                    summary.append(
                        f"{member_id}:{len(expected)}"
                        f"/{len(old_ready.get(member_id, set()))}"
                        f"/{len(old_rec)}{old_basis[0]}")
                # Targeted fixture: free a co-borrowed copy so the
                # co-borrower pool is non-empty on SMALL too, then compare
                # the old loop against the new pages on that state. Pick
                # (member, book) from the raw tables: a peer actively
                # holds book_id, shares an active title with member_id,
                # and member_id never read it while no copy is free.
                fixture_member, fixture_book = None, None
                for candidate in ctx["members"]:
                    mine = _s7b_held(ctx, candidate)
                    read = ctx["read"].get(candidate, set())
                    for book_id in ctx["order"]:
                        if book_id in ctx["available"] or book_id in read:
                            continue
                        borrowers = [
                            mid for mid in ctx["active_by_book"].get(book_id, [])
                            if mid != candidate]
                        if any(_s7b_held(ctx, mid) & mine
                               for mid in borrowers):
                            fixture_member, fixture_book = candidate, book_id
                            break
                    if fixture_member is not None:
                        break
                writer = sqlite3.connect(s["path"])
                try:
                    if fixture_book is not None:
                        writer.execute(
                            "UPDATE copies SET status = 'available' WHERE id = ("
                            "SELECT id FROM copies WHERE book_id = ? "
                            "AND status = 'on_loan' ORDER BY id LIMIT 1)",
                            (fixture_book,))
                        writer.commit()
                finally:
                    writer.close()
                ctx2 = _s7b_context(small_conn)
                old_rec2, old_basis2 = _s7b_old_recommendations(
                    small_conn, fixture_member)
                new_rec2 = _s7b_peer_ids(ctx2, fixture_member)
                new_basis2 = "peers" if new_rec2 else "popular"
                if not new_rec2:
                    new_rec2 = _s7b_popular_ids(ctx2, fixture_member)
                if (fixture_book is None
                        or set(new_rec2) != set(old_rec2)
                        or new_basis2 != old_basis2 or new_basis2 != "peers"
                        or fixture_book not in new_rec2):
                    problems.append(f"fixture-peers M{fixture_member}")
                fixture_expected = _s7b_ready_ids(ctx2, fixture_member)
                fixture_seen = []
                for page in range(
                        1, -(-len(fixture_expected) // _S7B_PAGE) + 1):
                    fixture_seen.extend(_s7b_ids(
                        c.get(f"/members/{fixture_member}?ready_page={page}")
                        .get_data(as_text=True), "eligible-book"))
                old_fixture_after = {
                    book for member, book in _s7b_old_after(small_conn)
                    if member == fixture_member}
                if set(fixture_seen) != old_fixture_after:
                    problems.append(f"fixture-ready M{fixture_member}")
                summary.append(
                    f"fixture M{fixture_member} book={fixture_book} "
                    f"ready={len(fixture_expected)} "
                    f"rec={len(old_rec2)}/{old_basis2}")
            finally:
                app_module.app.config["DB_PATH"] = saved
            return not problems, (
                "old full-loop logic re-created in the check, SMALL "
                "(25 members x 40 books): " + "; ".join(summary)
                + f" | problems={problems}")

        run_test(
            "PR-S7b FULL ready-to-borrow: SQL candidates paged, each <2s",
            test_s7b_full_ready_to_borrow,
        )
        run_test(
            "PR-S7b FULL recommendations: SQL ranking paged, each <2s",
            test_s7b_full_recommendations,
        )
        run_test(
            "PR-S7b policy exclusions hold in SQL (held + unavailable)",
            test_s7b_policy_exclusions,
        )
        run_test(
            "PR-S7b no silent truncation: real totals and page arithmetic",
            test_s7b_no_silent_truncation,
        )
        run_test(
            "PR-S7b SMALL candidate sets equal the old full-loop logic",
            test_s7b_small_set_equality,
        )

        # ------------------------------------------------------------------
        # PR-S8a: the staff dashboard's popular-books path at FULL scale.
        # popular_books is shared by the dashboard and Insights, so its
        # contract (columns, counts, order) must not move. The old direct
        # LEFT JOIN measured 24.5s (dashboard 24.1s) because returned loans
        # have no copy_id index; the fix is the D-S6-7 pre-aggregated shape
        # (D-S8a-1), not a new index.
        # ------------------------------------------------------------------

        def _s8a_nocase(value):
            # SQLite COLLATE NOCASE folds ASCII A-Z only.
            return "".join(
                chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch
                for ch in value)

        def _s8a_expected_rows(conn):
            """Old semantics recomputed independently of the helper's SQL."""
            copy_book = {
                copy_id: book_id for copy_id, book_id in conn.execute(
                    "SELECT id, book_id FROM copies")
            }
            owned, available = {}, {}
            for book_id, status in conn.execute(
                    "SELECT book_id, status FROM copies"):
                owned[book_id] = owned.get(book_id, 0) + 1
                if status == "available":
                    available[book_id] = available.get(book_id, 0) + 1
            loans = {}
            for (copy_id,) in conn.execute("SELECT copy_id FROM loans"):
                book_id = copy_book[copy_id]
                loans[book_id] = loans.get(book_id, 0) + 1
            rows = [
                (
                    book_id, title, author, category,
                    loans.get(book_id, 0),
                    owned.get(book_id, 0),
                    available.get(book_id, 0),
                )
                for book_id, title, author, category in conn.execute(
                    "SELECT id, title, author, category FROM books "
                    "ORDER BY id")
            ]
            rows.sort(key=lambda row: (-row[4], _s8a_nocase(row[1])))
            return rows

        def test_s8a_full_dashboard_timing():
            import time as _time

            live = _s6_live_setup()
            conn = live["conn"]
            sql = getattr(app_module, "POPULAR_BOOKS_SQL", "")
            started = _time.perf_counter()
            helper_rows = app_module.popular_books(conn, limit=5)
            helper_secs = _time.perf_counter() - started
            c, saved = _s6_login_client()
            try:
                page_times = []
                for _ in range(3):
                    t0 = _time.perf_counter()
                    page = c.get("/")
                    page_times.append(_time.perf_counter() - t0)
                page_times.sort()
            finally:
                app_module.app.config["DB_PATH"] = saved
            # Positional record: fail structurally on the old per-copy join
            # even before the timing assertion is read.
            shape_ok = (
                bool(sql)
                and "LEFT JOIN loans" not in sql
                and "GROUP BY c.book_id" in sql
                and len(helper_rows) == 5
            )
            ok = (
                page.status_code == 200
                and shape_ok
                and page_times[1] < 2.0
                and helper_secs < 2.0
                and live["secs"] < 120
            )
            return ok, (
                f"dashboard median {page_times[1]:.3f}s (min "
                f"{page_times[0]:.3f}s / 3 reps) HTTP {page.status_code}; "
                f"popular_books(5) {helper_secs:.4f}s; pre-aggregated "
                f"shape={shape_ok}; FULL seed re-assert {live['secs']:.2f}s "
                "(budgets 2.0s page/helper, 120s seed; old form 24.5s, "
                "D-S8a-1)"
            )

        def test_s8a_full_popular_rows_identical():
            from collections import Counter as _Counter

            conn = _s6_live_setup()["conn"]
            sql = getattr(app_module, "POPULAR_BOOKS_SQL", "")
            expected = _s8a_expected_rows(conn)
            actual_all = [
                tuple(row)
                for row in app_module.popular_books(conn, limit=10000)
            ]
            actual_top = [
                tuple(row) for row in app_module.popular_books(conn, limit=5)
            ]
            books_total = conn.execute(
                "SELECT COUNT(*) FROM books").fetchone()[0]
            totals = dict(conn.execute(
                "SELECT (SELECT COUNT(*) FROM loans) AS loans, "
                "(SELECT COUNT(*) FROM copies) AS owned, "
                "(SELECT COUNT(*) FROM copies WHERE status = 'available') "
                "AS available").fetchone())
            # The displayed order is total only while the top-5 sort keys
            # (loans, ASCII-NOCASE title) are unique; assert that.
            keys = [(-row[4], _s8a_nocase(row[1])) for row in expected[:5]]
            boundary_unique = len(set(keys)) == len(keys)
            ok = (
                # Equality is preservation, not new behaviour, so the record
                # is gated on the new shape: without D-S8a-1 it fails
                # structurally instead of proving the old code equals itself.
                bool(sql)
                and "LEFT JOIN loans" not in sql
                and len(expected) == books_total == 10000
                and _Counter(actual_all) == _Counter(expected)
                and actual_top == expected[:5]
                and boundary_unique
                and sum(row[4] for row in actual_all) == totals["loans"]
                and sum(row[5] for row in actual_all) == totals["owned"]
                and sum(row[6] for row in actual_all) == totals["available"]
            )
            top = [(row[0], row[1], row[4]) for row in actual_top]
            return ok, (
                f"new shape present={bool(sql)}; all {len(actual_all)} book "
                f"rows equal the independent Python recomputation "
                f"(loans/owned/available); totals "
                f"loans={totals['loans']} copies={totals['owned']} "
                f"available={totals['available']}; top5 {top} order "
                f"exact={actual_top == expected[:5]}, unique keys="
                f"{boundary_unique}"
            )

        def test_s8a_full_popular_plan():
            conn = _s6_live_setup()["conn"]
            sql = getattr(app_module, "POPULAR_BOOKS_SQL", "")
            if not sql:
                return False, "POPULAR_BOOKS_SQL missing (old per-copy join)"
            plan = [
                row[3] for row in conn.execute(
                    "EXPLAIN QUERY PLAN " + sql, (5,))
            ]
            text = " | ".join(plan)
            # Honest plan record: this is a query-shape fix, not a new
            # index. Loans are scanned once and joined to copies by rowid;
            # the 24.5s plan's "SCAN l LEFT-JOIN" (loans rescanned per copy)
            # must be gone. The pre-aggregated `pop` rows are looked up
            # through SQLite's automatic covering index (not a rescan), and
            # the remaining copies lookups are by name.
            ok = (
                plan.count("SCAN l") == 1
                and "SCAN l LEFT-JOIN" not in text
                and "SCAN pop" not in text
                and "SEARCH pop USING AUTOMATIC COVERING INDEX "
                    "(book_id=?)" in text
                and "SEARCH c USING INTEGER PRIMARY KEY (rowid=?)" in text
                and "SEARCH c USING COVERING INDEX idx_copies_book_id "
                    "(book_id=?)" in text
                and "SEARCH c USING COVERING INDEX idx_copies_book_id_status "
                    "(book_id=? AND status=?)" in text
            )
            return ok, f"plan (query shape, no new index): {text}"

        run_test(
            "PR-S8a FULL staff dashboard: popular books <2s, seed <120s",
            test_s8a_full_dashboard_timing,
        )
        run_test(
            "PR-S8a popular-books rows equal the independent recomputation",
            test_s8a_full_popular_rows_identical,
        )
        run_test(
            "PR-S8a popular-books plan: one loans pass, indexed lookup",
            test_s8a_full_popular_plan,
        )

        # ------------------------------------------------------------------
        # PR-S8 (Decision 11): consolidated FULL end-state gate. Every
        # expectation below is recomputed HERE from the committed
        # seed_books.jsonl, the seed_data distribution/spec tables, the
        # settings row, and the app constants -- never copied from the
        # generator's internals (the S4b bucket helper is re-derived
        # above, not called through seed functions). SMALL keeps its
        # expectation table (seed_data.SMALL.expected_counts, asserted
        # at the top of this file) and never enters this section.
        # ------------------------------------------------------------------
        def test_s8_full_end_state():
            import json as _json
            from collections import Counter as _Counter
            from decimal import Decimal as _Decimal

            conn_f = _s6_setup()["conn"]  # pristine build, seed day fixed
            full = seed_data.FULL
            small = seed_data.SMALL
            records = [
                _json.loads(line)
                for line in (
                    Path(__file__).resolve().parent / "seed_books.jsonl"
                ).read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            file_categories = _Counter(r["category"] for r in records)
            real_isbn = 0
            for rec in records:
                if rec.get("isbn13") is not None:
                    try:
                        seed_data.normalize_isbn13(rec["isbn13"])
                        real_isbn += 1
                    except seed_data.SeedBookError:
                        pass
            anonymous = sum(
                1 for r in records
                if r["author"].strip().lower() == "anonymous")
            db_books = conn_f.execute(
                "SELECT COUNT(*) FROM books").fetchone()[0]
            db_book_rows = [tuple(r) for r in conn_f.execute(
                "SELECT id, title, author, isbn, category FROM books "
                "ORDER BY id")]
            file_book_rows = [
                (i, r["title"], r["author"],
                 r["isbn13"] if r["isbn13"] is not None else r["source_id"],
                 r["category"])
                for i, r in enumerate(records, start=1)
            ]
            source_counts = _Counter(r["source"] for r in records)
            min_cat = min(file_categories.items(), key=lambda kv: kv[1])
            max_cat = max(file_categories.items(), key=lambda kv: kv[1])
            expected_gen, exp_preflip = _s4b_expected_generated()
            copy_status = dict(conn_f.execute(
                "SELECT status, COUNT(*) FROM copies GROUP BY status"
            ).fetchall())
            # Canonical available copies from the SMALL spec (90 copies,
            # 28 on loan), never read back from the DB under test.
            canon_available = (
                small.copies_target - small.canonical_active_loans)
            expected_copies = dict(exp_preflip)
            expected_copies["available"] = (
                exp_preflip["available"] - full.generated_active_loans
                - seed_data.HOLD_STATUS_MIX["ready"] + canon_available)
            expected_copies["on_loan"] = (
                full.generated_active_loans + small.canonical_active_loans)
            expected_copies["held"] = seed_data.HOLD_STATUS_MIX["ready"]
            copies_total = conn_f.execute(
                "SELECT COUNT(*) FROM copies").fetchone()[0]
            members_total = conn_f.execute(
                "SELECT COUNT(*) FROM members").fetchone()[0]
            member1 = conn_f.execute(
                "SELECT name FROM members WHERE id = 1").fetchone()[0]
            role_counts = dict(conn_f.execute(
                "SELECT role, COUNT(*) FROM users GROUP BY role").fetchall())
            split = dict(conn_f.execute(
                "SELECT (member_id > 25) || ':' || "
                "(returned_on IS NULL), COUNT(*) FROM loans "
                "GROUP BY 1").fetchall())
            gen_overdue = conn_f.execute(
                "SELECT COUNT(*) FROM loans WHERE member_id > 25 "
                "AND returned_on IS NULL AND due_on < ?",
                (_S6_SEED_DAY,)).fetchone()[0]
            total_overdue = conn_f.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL "
                "AND due_on < ?", (_S6_SEED_DAY,)).fetchone()[0]
            hold_mix = dict(conn_f.execute(
                "SELECT status, COUNT(*) FROM holds GROUP BY status"
            ).fetchall())
            raw_rate = conn_f.execute(
                "SELECT value FROM settings WHERE key = 'fine_per_day'"
            ).fetchone()[0]
            rate_cents = int((_Decimal(raw_rate) * 100).to_integral_value())
            grace = app_module.FINE_GRACE_DAYS
            expected_fines = conn_f.execute(
                "SELECT COUNT(*) FROM loans WHERE member_id > 25 "
                "AND returned_on IS NOT NULL AND "
                "CAST(julianday(returned_on) - julianday(due_on) "
                "AS INTEGER) > ?", (grace,)).fetchone()[0]
            expected_assessed = conn_f.execute(
                "SELECT COALESCE(SUM("
                "(CAST(julianday(returned_on) - julianday(due_on) "
                "AS INTEGER) - ?) * ?), 0) FROM loans "
                "WHERE member_id > 25 AND returned_on IS NOT NULL AND "
                "CAST(julianday(returned_on) - julianday(due_on) "
                "AS INTEGER) > ?", (grace, rate_cents, grace)).fetchone()[0]
            fine_totals = conn_f.execute(
                "SELECT COUNT(*), COALESCE(SUM(assessed_cents), 0) "
                "FROM fines").fetchone()
            tx_kinds = dict(conn_f.execute(
                "SELECT kind, COALESCE(SUM(amount_cents), 0) "
                "FROM fine_transactions GROUP BY kind").fetchall())
            _ext = seed_data.LOAN_RENEWAL_EXTENSION_DAYS
            invariants = {
                "one_active_per_copy": (
                    "SELECT COUNT(*) FROM (SELECT copy_id FROM loans "
                    "WHERE returned_on IS NULL GROUP BY copy_id "
                    "HAVING COUNT(*) > 1)"),
                "max5_active_per_member": (
                    "SELECT COUNT(*) FROM (SELECT member_id FROM loans "
                    "WHERE returned_on IS NULL GROUP BY member_id "
                    f"HAVING COUNT(*) > {seed_data.MAX_ACTIVE_LOANS_PER_MEMBER})"),
                "no_dup_active_title_per_member": (
                    "SELECT COUNT(*) FROM (SELECT l.member_id, c.book_id "
                    "FROM loans l JOIN copies c ON c.id = l.copy_id "
                    "WHERE l.returned_on IS NULL "
                    "GROUP BY l.member_id, c.book_id HAVING COUNT(*) > 1)"),
                "generated_onloan_iff_active": (
                    "SELECT COUNT(*) FROM copies c WHERE c.id > 90 AND ("
                    "(c.status = 'on_loan' AND NOT EXISTS (SELECT 1 FROM "
                    "loans l WHERE l.copy_id = c.id AND l.returned_on IS NULL)) "
                    "OR (c.status <> 'on_loan' AND EXISTS (SELECT 1 FROM "
                    "loans l WHERE l.copy_id = c.id "
                    "AND l.returned_on IS NULL)))"),
                "generated_held_iff_ready": (
                    "SELECT COUNT(*) FROM copies c WHERE c.id > 90 AND ("
                    "(c.status = 'held' AND NOT EXISTS (SELECT 1 FROM "
                    "holds h WHERE h.copy_id = c.id AND h.status = 'ready')) "
                    "OR (c.status <> 'held' AND EXISTS (SELECT 1 FROM "
                    "holds h WHERE h.copy_id = c.id "
                    "AND h.status = 'ready')))"),
                "generated_loan_dates_ordered": (
                    "SELECT COUNT(*) FROM loans WHERE member_id > 25 AND "
                    "(due_on <= borrowed_on OR (returned_on IS NOT NULL "
                    "AND returned_on <= borrowed_on))"),
                "generated_renewal_arithmetic": (
                    "SELECT COUNT(*) FROM loans WHERE member_id > 25 AND "
                    "(renewal_count NOT BETWEEN 0 AND 2 OR "
                    "CAST(julianday(due_on) - julianday(borrowed_on) "
                    f"AS INTEGER) - {_ext} * renewal_count "
                    "NOT IN (7, 14, 21))"),
                "fine_only_on_returned_overdue": (
                    "SELECT COUNT(*) FROM fines f JOIN loans l "
                    "ON l.id = f.loan_id WHERE l.returned_on IS NULL "
                    "OR CAST(julianday(l.returned_on) - julianday(l.due_on) "
                    f"AS INTEGER) <= {grace}"),
                "fine_assessed_eq_billable_x_rate": (
                    "SELECT COUNT(*) FROM fines f JOIN loans l "
                    "ON l.id = f.loan_id WHERE f.billable_days != "
                    "CAST(julianday(l.returned_on) - julianday(l.due_on) "
                    f"AS INTEGER) - {grace} OR f.assessed_cents != "
                    "f.billable_days * f.rate_cents"),
                "fine_pay_waive_within_assessed": (
                    "SELECT COUNT(*) FROM (SELECT f.id FROM fines f "
                    "LEFT JOIN fine_transactions t ON t.fine_id = f.id "
                    "GROUP BY f.id HAVING COALESCE(SUM(t.amount_cents), 0) "
                    "> f.assessed_cents)"),
                "exactly_one_student_per_member": (
                    "SELECT COUNT(*) FROM members m WHERE "
                    "(SELECT COUNT(*) FROM users u WHERE "
                    "u.member_id = m.id AND u.role = 'student') != 1"),
                "staff_member_id_null": (
                    "SELECT COUNT(*) FROM users WHERE "
                    "role IN ('librarian', 'admin') "
                    "AND member_id IS NOT NULL"),
                "usernames_unique_nocase": (
                    "SELECT COUNT(*) FROM (SELECT username FROM users "
                    "GROUP BY username COLLATE NOCASE "
                    "HAVING COUNT(*) > 1)"),
                "roles_subset": (
                    "SELECT COUNT(*) FROM users WHERE role NOT IN "
                    "('student', 'librarian', 'admin')"),
            }
            invariant_results = {
                name: conn_f.execute(sql).fetchone()[0]
                for name, sql in invariants.items()
            }
            ok = (
                db_books == len(records) == full.books_target
                and db_book_rows == file_book_rows
                and len(file_categories) >= 90
                and min_cat[1] >= 25
                and max_cat[1] / len(records) <= 0.08
                and real_isbn / len(records) >= 0.60
                and anonymous / len(records) <= 0.02
                and copies_total == 90 + expected_gen
                and copy_status == expected_copies
                and members_total == full.members
                and member1 == "Alicia Ramos"
                and role_counts == {
                    "student": full.student_users,
                    "librarian": full.librarian_users,
                    "admin": full.admin_users,
                }
                and split.get("0:1") == small.canonical_active_loans
                and split.get("0:0") == small.canonical_returned_loans
                and split.get("1:1") == full.generated_active_loans
                and split.get("1:0") == full.generated_returned_loans
                and total_overdue == gen_overdue + small.canonical_overdue_loans
                and hold_mix == seed_data.HOLD_STATUS_MIX
                and fine_totals[0] == expected_fines
                and fine_totals[1] == expected_assessed
                and tx_kinds.get("payment", 0) + tx_kinds.get("waiver", 0)
                <= fine_totals[1]
                and not any(invariant_results.values())
            )
            return ok, (
                f"books={db_books}==jsonl={len(records)} sources={dict(source_counts)} "
                f"cats={len(file_categories)} min={min_cat} max={max_cat} "
                f"({max_cat[1] / len(records):.2%}) real_isbn={real_isbn} "
                f"({real_isbn / len(records):.2%}) anonymous={anonymous} | "
                f"copies={copies_total} (90+{expected_gen}) {copy_status} | "
                f"members={members_total} m1={member1} users={role_counts} | "
                f"loans split={split} overdue_active={total_overdue} "
                f"(gen {gen_overdue}+canon {small.canonical_overdue_loans}) | "
                f"holds={hold_mix} | fines={fine_totals[0]} assessed={fine_totals[1]}c "
                f"(recomputed={expected_assessed}c rate={rate_cents}c) "
                f"pay={tx_kinds.get('payment', 0)}c waive={tx_kinds.get('waiver', 0)}c | "
                f"invariants({len(invariant_results)})={invariant_results}"
            )

        def test_s8_full_timings_consolidated():
            import time as _time

            live = _s6_live_setup()
            budgets = {
                "catalog_search": ("/catalog?q=Computer", 2.0),
                "catalog_deep": ("/catalog?page=667", 2.0),
                "members_page": ("/members", 2.0),
                "members_deep": ("/members?page=100", 2.0),
                "circulation_overdue": ("/circulation?status=overdue", 2.0),
                "insights": ("/insights", 3.0),
                "member_detail": ("/members/26", 2.0),
                "dashboard": ("/", 2.0),
            }
            c, saved = _s6_login_client()
            try:
                measured, statuses = {}, {}
                for label, (path, _budget) in budgets.items():
                    started = _time.perf_counter()
                    resp = c.get(path)
                    measured[label] = _time.perf_counter() - started
                    statuses[label] = resp.status_code
            finally:
                app_module.app.config["DB_PATH"] = saved
            ok = (
                all(status == 200 for status in statuses.values())
                and all(measured[label] < budget
                        for label, (_p, budget) in budgets.items())
                and live["secs"] <= 120
            )
            table = "; ".join(
                f"{label}={measured[label]:.3f}s/<{budgets[label][1]:g}s "
                f"(HTTP {statuses[label]})" for label in budgets)
            return ok, (
                f"FULL seed={live['secs']:.2f}s/<=120s | {table}"
            )

        run_test(
            "PR-S8 FULL end-state: JSONL/distribution recomputation + invariant battery",
            test_s8_full_end_state,
        )
        run_test(
            "PR-S8 FULL timings consolidated: all hot pages within budget",
            test_s8_full_timings_consolidated,
        )
        if _s7b_small:
            _s7b_small["conn"].close()
        if _s6live:
            _s6live["conn"].close()
        if _s6:
            _s6["conn"].close()
        if _full:
            _full["conn"].close()

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
