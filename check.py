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
from pathlib import Path

import app as app_module
import libdesk_math as dm
import seed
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
            borrow_page = csrf_post(
                client, "/borrow",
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
                client, "/return", {"loan_id": loan["id"], "member_id": member_id}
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
            response = csrf_post(
                client, "/borrow",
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
                       "isbn": "978csrfprobe777", "category": "Probe", "copies": 1},
                      token_page="/catalog")
            row = conn.execute(
                "SELECT id FROM books WHERE isbn = '978csrfprobe777'"
            ).fetchone()
            book_id = row["id"] if row else None
            steps.append(("add_book", book_id is not None))
            if book_id:
                csrf_post(c, f"/catalog/{book_id}/edit",
                          {"title": "CSRF Probe Edited", "author": "Probe",
                           "isbn": "978csrfprobe777", "category": "Probe"},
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
            # Always restore the demo password before reporting.
            csrf_post(c, "/settings/password",
                      {"current_password": probe_pw, "new_password": "library123",
                       "confirm_password": "library123"}, token_page="/settings")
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
