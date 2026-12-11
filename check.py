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
            page = client.post(
                "/return",
                data={"loan_id": loan["id"], "member_id": loan["member_id"]},
                follow_redirects=True,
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
            count = conn.execute("SELECT COUNT(*) FROM fines").fetchone()[0]
            return count == 0, f"seeded fines={count} (no retroactive fines)"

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
            ok = ok and sql_balance == 200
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
            client.get("/logout")
            client.post("/login", data={"username": "student", "password": "student123"})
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
            page = client.post(
                f"/fines/{fine['id']}/pay",
                data={"amount": "1.00"},
                follow_redirects=False,
            )
            ok = page.status_code == 302 and _tx_count(fine["id"]) == before
            return ok, "student payment refused (redirect), no mutation"

        def test_fine_anon_redirect():
            client.get("/logout")
            page = client.get("/my-loans", follow_redirects=False)
            pay = client.post(
                f"/fines/{fine_state['plus4']['id']}/pay",
                data={"amount": "1.00"},
                follow_redirects=False,
            )
            ok = page.status_code == 302 and pay.status_code == 302
            return ok, "anonymous redirected to login for view and payment"

        def test_fine_tokenless_400():
            fine = fine_state["plus4"]
            client.post("/login", data={"username": "librarian", "password": "library123"})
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
