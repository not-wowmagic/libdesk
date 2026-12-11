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
        # Holds (Decision D3: FIFO queue per title, 7-day pickup, max 3)
        # ------------------------------------------------------------------
        today_iso = date.today().isoformat()
        in_seven_days = (date.today() + timedelta(days=7)).isoformat()

        for member_id in range(2, 10):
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
            seed.seed_database(fresh_path, verbose=False)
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
            response = client.post(
                "/return", data={"loan_id": loan[0]}, follow_redirects=True
            )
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
            response = desk.post(
                "/borrow",
                data={"member_id": 3, "copy_id": 4, "days": 14},
                follow_redirects=True,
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
            desk = actor_client(librarian=True)
            response = desk.post(
                "/borrow",
                data={"member_id": 1, "copy_id": 4, "days": 14},
                follow_redirects=True,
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
            desk.post(
                "/return", data={"loan_id": loan[0]}, follow_redirects=True
            )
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
                response = anon.post(
                    "/holds",
                    data={"book_id": 2, "csrf_token": "x"},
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
            desk.post(
                "/catalog/14/copies", data={"copies": 1}, follow_redirects=True
            )
            other_copy = conn.execute(
                "SELECT id FROM copies WHERE book_id = 14 ORDER BY id DESC "
                "LIMIT 1"
            ).fetchone()[0]
            response = desk.post(
                "/borrow",
                data={"member_id": 9, "copy_id": other_copy, "days": 14},
                follow_redirects=True,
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
            desk.post(
                "/catalog/add",
                data={
                    "title": "Holds Delete Probe",
                    "author": "Probe Author",
                    "isbn": "9789999999999",
                    "category": "Proofs",
                    "copies": 1,
                },
                follow_redirects=True,
            )
            book_id = conn.execute(
                "SELECT id FROM books WHERE isbn = '9789999999999'"
            ).fetchone()[0]
            place_hold(actor_client(member_id=4), book_id)
            if active_hold(4, book_id) is None:
                return False, "setup failed: no hold on probe book"
            response = desk.post(
                f"/catalog/{book_id}/delete", follow_redirects=True
            )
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
            desk.post(
                "/members/add",
                data={
                    "name": "Delete Probe",
                    "course": "BS Computer Science",
                    "year_level": 2,
                },
                follow_redirects=True,
            )
            probe_id = conn.execute(
                "SELECT id FROM members WHERE name = 'Delete Probe'"
            ).fetchone()[0]
            place_hold(desk, 15, member_id=probe_id)
            hold = active_hold(probe_id, 15)
            if hold is None:
                return False, "setup failed: no desk hold for probe member"
            refused = desk.post(
                f"/members/{probe_id}/delete", follow_redirects=True
            )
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
            removed = desk.post(
                f"/members/{probe_id}/delete", follow_redirects=True
            )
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
