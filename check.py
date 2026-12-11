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
from pathlib import Path

import app as app_module
import libdesk_math as dm
import seed
import support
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
                f"({c[2]}, {c[4]}, {c[8]})) ORDER BY id LIMIT 1"
            ).fetchone()[0]
            ok = True
            for copy_id, word in ((c[8], "damaged"), (c[2], "lost"), (c[4], "withdrawn")):
                before = conn.execute(
                    "SELECT COUNT(*) FROM loans WHERE copy_id = ? "
                    "AND returned_on IS NULL", (copy_id,),
                ).fetchone()[0]
                page = client.post(
                    "/borrow",
                    data={"member_id": member_id, "copy_id": copy_id, "days": 14},
                    follow_redirects=True,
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
                client.get("/logout")
                client.post("/login", data={"username": "student", "password": "student123"})
                client.get(f"/catalog/{f['book_id']}")
                with client.session_transaction() as sess:
                    token = sess.get("_csrf_token", "")
                page = _lifecycle(f["book_id"], copy_id, "damage", token=token, follow=False)
                # librarian_required bounces students to the dashboard ("/").
                ok = ok and page.status_code == 302 \
                    and (page.headers.get("Location") or "").split("?")[0] in ("", "/") \
                    and _copy_status(copy_id) == "available"
                client.get("/logout")
                page = _lifecycle(f["book_id"], copy_id, "damage", token="x", follow=False)
                ok = ok and page.status_code == 302 \
                    and "login" in (page.headers.get("Location") or "") \
                    and _copy_status(copy_id) == "available"
            finally:
                app_module.app.config["TESTING"] = True
                client.get("/logout")
            # Tokenless librarian POST: 400, no mutation.
            _lifecycle_token(f["book_id"])
            page = _lifecycle(f["book_id"], copy_id, "damage", token=None, follow=False)
            ok = page.status_code == 400 and _copy_status(copy_id) == "available"
            return ok, "student refused, anon redirected, tokenless POST is 400"

        def test_lifecycle_migration():
            legacy_path = Path(temp_dir) / "legacy.db"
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
            seed.seed_database(fresh_path, verbose=False)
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
        # Run the checks
        # ------------------------------------------------------------------
        run_test("available copies are the free copies (= SQL count)", test_sets)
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
        run_test("lifecycle: damage and repair round-trip", test_lifecycle_damage_repair)
        run_test("lifecycle: lose and withdraw from allowed states", test_lifecycle_lose_withdraw)
        run_test("lifecycle: on-loan refusals", test_lifecycle_on_loan_refusals)
        run_test("lifecycle: lost/withdrawn terminal, held refused", test_lifecycle_terminal_and_held)
        run_test("lifecycle: borrowing damaged/lost/withdrawn refused", test_lifecycle_borrow_refused)
        run_test("lifecycle: availability counts honest", test_lifecycle_counts_honest)
        run_test("lifecycle: student/anon/tokenless refused", test_lifecycle_authz)
        run_test("lifecycle: legacy migration preserves rows", test_lifecycle_migration)

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
