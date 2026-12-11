"""LibDesk acceptance checks.

Run:
    python check.py

The script builds a temporary database from seed.py, points the Flask app at
it, and exercises both the discrete-mathematics layer and the real borrow /
return endpoints. It never touches the demo database.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path
from werkzeug.security import generate_password_hash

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
            client.get("/logout")
            client.post("/login", data={"username": "student", "password": "student123"})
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
            client.get("/logout")
            client.post("/login", data={"username": "student2", "password": "student123"})
            page = client.get(f"/fines/{_fine_id}/receipt", follow_redirects=False)
            ok = page.status_code == 404
            return ok, f"other student (member 2) refused member-1 receipt as 404 ({page.status_code})"

        def test_receipt_anon_redirect():
            client.get("/logout")
            page = client.get(f"/fines/{_fine_id}/receipt", follow_redirects=False)
            ok = page.status_code == 302 and "/login" in (page.headers.get("Location") or "")
            return ok, "anonymous redirected to login"

        def test_receipt_nonexistent_404():
            client.get("/logout")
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
            "SELECT id FROM loans WHERE member_id = 2 AND returned_on IS NULL ORDER BY id LIMIT 1"
        ).fetchone()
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
