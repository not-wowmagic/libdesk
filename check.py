"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import app as app_module
import libdesk_math as dm
import seed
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
        seed.seed_database(db_path, verbose=False)

        app_module.app.config.update(
            TESTING=True,
            DB_PATH=str(db_path),
            SECRET_KEY="libdesk-check-secret",
        )
        client = app_module.app.test_client()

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
        expected_seed_counts = {
            "books": 40,
            "copies": 90,
            "members": 25,
            "loans": 40,
            "active": 28,
            "overdue": 12,
        }
        record(
            "seed counts match the brief",
            seed_counts == expected_seed_counts,
            f"actual={seed_counts}",
        )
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
                    and available == owned - on_loan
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
        # Borrow and return through the real HTTP endpoints
        # ------------------------------------------------------------------
        def test_borrow_return():
            candidate = conn.execute(
                """
                SELECT c.id AS copy_id, c.book_id, c.accession_no, m.id AS member_id
                FROM copies c
                CROSS JOIN members m
                WHERE c.status = 'available'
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
                return False, "no eligible available copy found"

            copy_id = candidate["copy_id"]
            book_id = candidate["book_id"]
            member_id = candidate["member_id"]
            accession = candidate["accession_no"]

            before = len(dm.available_copies(conn, book_id)[2])
            borrow_page = client.post(
                "/borrow",
                data={"member_id": member_id, "copy_id": copy_id, "days": 14},
                follow_redirects=True,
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

            return_page = client.post(
                "/return",
                data={"loan_id": loan["id"], "member_id": member_id},
                follow_redirects=True,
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

            before_available = len(dm.available_copies(conn, book_id)[2])
            before_active = conn.execute(
                "SELECT COUNT(*) FROM loans WHERE returned_on IS NULL"
            ).fetchone()[0]
            response = client.post(
                "/borrow",
                data={"member_id": member_id, "copy_id": copy_id, "days": 14},
                follow_redirects=True,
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
            c.post("/login", data={"username": username, "password": password})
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
                created = student.post(
                    "/announcements",
                    data={"title": "STUDENT-SHOULD-FAIL", "body": "x",
                          "csrf_token": "x"},
                    follow_redirects=False,
                )
                deleted = student.post(
                    f"/announcements/{keep_id}/delete",
                    data={"csrf_token": "x"}, follow_redirects=False,
                )
                student_html = student.get("/").get_data(as_text=True)
                anon = app_module.app.test_client()
                anon_get = anon.get("/announcements")
                anon_post = anon.post(
                    "/announcements",
                    data={"title": "ANON-SHOULD-FAIL", "body": "x",
                          "csrf_token": "x"},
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
        # Run the checks
        # ------------------------------------------------------------------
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
            "borrowing decrements by 1 and returning restores availability",
            test_borrow_return,
        )
        run_test("borrowing an already-loaned copy is refused", test_refused_borrow)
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
