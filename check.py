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

        # ------------------------------------------------------------------
        # Loan renewals (PR-23): server policy, boundaries, authz, migration
        # ------------------------------------------------------------------
        today = date.today()
        loan_days = int(
            conn.execute(
                "SELECT value FROM settings WHERE key = 'default_loan_days'"
            ).fetchone()[0]
        )
        target_loan_id = conn.execute(
            "SELECT id FROM loans WHERE member_id = 1 "
            "AND returned_on IS NULL ORDER BY id LIMIT 1"
        ).fetchone()[0]
        spare_loan_id = conn.execute(
            "SELECT id FROM loans WHERE returned_on IS NULL "
            "AND copy_id <> (SELECT copy_id FROM loans WHERE id = ?) "
            "AND member_id <> 1 ORDER BY id LIMIT 1",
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
            legacy_path = Path(temp_dir) / "legacy.db"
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
                conn.execute(
                    "INSERT INTO users (username, password_hash, role, "
                    "member_id, display_name) VALUES (?, ?, 'student', 2, ?)",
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
