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
            # Runs after the librarian-only tests above, before any student
            # portal load: the seeded database starts with zero rows.
            count = conn.execute(
                "SELECT COUNT(*) FROM notifications"
            ).fetchone()[0]
            return count == 0, f"notifications at first student load: {count}"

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
            loan_a, loan_b = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM loans WHERE member_id = 2 "
                    "AND returned_on IS NULL ORDER BY id LIMIT 2"
                )
            ]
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
            due4 = notif_rows(2, loan_b)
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
            conn.execute(
                "UPDATE loans SET due_on = ? WHERE id = ?",
                ((today - timedelta(days=1)).isoformat(), loan_m1),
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
            ok = len(overdue) == 1 and len(returned_rows) == 0
            return ok, (
                f"overdue rows={len(overdue)} (loaded twice), "
                f"returned-loan rows={len(returned_rows)}"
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
            return len(rows) == 0, (
                f"rows for loan returned inside the window: {len(rows)}"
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
            leaked_title = (
                f"Due soon: {title}" in html or other["body"] in html
            )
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
            for _ in range(2):
                notif["student2"].get("/notifications")
            counts = {
                kind: conn.execute(
                    "SELECT COUNT(*) FROM notifications "
                    "WHERE member_id = 2 AND kind = ?",
                    (kind,),
                ).fetchone()[0]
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

        conn.close()

    print()
    print("=" * 72)
    total = passed + failed
    print(f"RESULT: {passed}/{total} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
