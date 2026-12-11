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
            return (who or client).post(
                "/borrow",
                data={"member_id": member_id, "copy_id": copy_id, "days": 14},
                follow_redirects=True,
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
                anon_response = app_module.app.test_client().post(
                    "/borrow",
                    data={"member_id": member_id, "copy_id": copy_id, "days": 14},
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
